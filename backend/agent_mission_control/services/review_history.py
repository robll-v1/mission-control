"""
Review History Store — Persistent review history for incremental review.

Stores review results in `.amc/reviews/` directory within the repository,
enabling:
- Incremental diff (only review new changes since last review)
- Finding dedup (detect persistent vs resolved vs new findings)
- Context inference (use commit history for auto-focus)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from agent_mission_control.core.finding_matcher import (
    DiffRevisionState,
    MATCH_THRESHOLD,
    match_finding_lists,
    score_finding_pair,
)


@dataclass
class StoredFinding:
    """A finding stored in review history."""
    severity: str
    path: str
    line: int | None = None
    summary: str = ''
    fingerprint: str = ''  # computed for dedup
    category: str = ''
    detail: str = ''

    def compute_fingerprint(self) -> str:
        """Generate fingerprint for fuzzy matching."""
        # Normalize: lowercase severity + path + first 40 chars of summary
        parts = [
            self.severity.lower(),
            self.path or '',
            self.summary[:40].lower().strip(),
        ]
        self.fingerprint = '|'.join(parts)
        return self.fingerprint


@dataclass
class ReviewRecord:
    """A single review session record."""
    review_id: str
    timestamp: float
    head_sha: str  # HEAD commit at review time
    base_ref: str  # base branch or commit
    mode: str  # 'pr' or 'local_diff'
    pr_url: str | None = None
    focus: str = ''
    verdict: str = ''  # clear, concerns, failed
    findings: list[StoredFinding] = field(default_factory=list)
    finding_count: int = 0
    duration_sec: float = 0.0
    changed_files: list[str] = field(default_factory=list)
    commit_range: str = ''  # e.g. "abc1234..def5678"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class FindingStatus:
    """Finding with resolution status."""
    finding: StoredFinding
    status: str  # 'new', 'persistent', 'resolved'
    since_round: int = 0  # which review round first found this
    code_modified: bool = False  # whether the relevant code was modified


class ReviewHistoryStore:
    """Manages review history for a repository.

    Data stored in `<repo>/.amc/reviews/`:
    - history.json: list of all review records
    - latest.json: most recent review (quick access)
    """

    MAX_RECORDS = 50
    STORE_DIR = '.amc/reviews'
    HISTORY_FILE = 'history.json'
    LATEST_FILE = 'latest.json'

    def __init__(self, repo_path: str):
        self.repo_path = Path(repo_path).resolve()
        self.store_dir = self.repo_path / self.STORE_DIR
        self.store_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def get_latest(self) -> ReviewRecord | None:
        """Get the most recent review record."""
        latest_file = self.store_dir / self.LATEST_FILE
        if not latest_file.exists():
            return None
        try:
            data = json.loads(latest_file.read_text(encoding='utf-8'))
            return self._dict_to_record(data)
        except (json.JSONDecodeError, KeyError):
            return None

    def get_history(self, limit: int = 20) -> list[ReviewRecord]:
        """Get review history (most recent first)."""
        history_file = self.store_dir / self.HISTORY_FILE
        if not history_file.exists():
            return []
        try:
            data = json.loads(history_file.read_text(encoding='utf-8'))
            records = [self._dict_to_record(d) for d in data]
            return records[-limit:][::-1]  # most recent first
        except (json.JSONDecodeError, KeyError):
            return []

    def _latest_for_mode(self, mode: str | None) -> ReviewRecord | None:
        """Most recent record, optionally restricted to one review mode.

        latest.json is overwritten by every review, PR or local, so the
        local-diff incremental flow must scan history.json instead of blindly
        trusting it — otherwise a PR review's SHA and findings leak into the
        next local review as unverified noise.
        """
        if mode is None:
            return self.get_latest()
        for record in self.get_history(limit=self.MAX_RECORDS):
            if record.mode == mode:
                return record
        return None

    def get_last_reviewed_sha(self, mode: str | None = None) -> str | None:
        """Get the HEAD SHA from the last review (optionally of a given mode)."""
        latest = self._latest_for_mode(mode)
        return latest.head_sha if latest else None

    def get_previous_findings(self, mode: str | None = None) -> list[StoredFinding]:
        """Get findings from the most recent review (optionally of a given mode)."""
        latest = self._latest_for_mode(mode)
        return latest.findings if latest else []

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def save_review(self, record: ReviewRecord) -> None:
        """Save a review record to history."""
        # Compute fingerprints
        for f in record.findings:
            f.compute_fingerprint()

        record_dict = self._record_to_dict(record)

        # Update latest
        latest_file = self.store_dir / self.LATEST_FILE
        latest_file.write_text(
            json.dumps(record_dict, indent=2, ensure_ascii=False),
            encoding='utf-8',
        )

        # Append to history
        history_file = self.store_dir / self.HISTORY_FILE
        history = []
        if history_file.exists():
            try:
                history = json.loads(history_file.read_text(encoding='utf-8'))
            except json.JSONDecodeError:
                history = []

        history.append(record_dict)

        # Keep max 50 records
        if len(history) > self.MAX_RECORDS:
            history = history[-self.MAX_RECORDS:]

        history_file.write_text(
            json.dumps(history, indent=2, ensure_ascii=False),
            encoding='utf-8',
        )

    # ------------------------------------------------------------------
    # Finding comparison
    # ------------------------------------------------------------------

    def compare_findings(
        self,
        new_findings: list[StoredFinding],
        previous_findings: list[StoredFinding] | None = None,
        *,
        mode: str | None = None,
        diff_state: DiffRevisionState | None = None,
    ) -> dict[str, list[FindingStatus]]:
        """Compare new findings against previous to determine status.

        Uses the unified ``core.finding_matcher`` kernel with globally optimal
        1-to-1 assignment so cross-agent / cross-language / renamed findings
        match accurately regardless of list ordering.

        Returns dict with keys: 'new', 'persistent', 'unverified', 'resolved'.
        """
        if previous_findings is None:
            previous_findings = self.get_previous_findings(mode=mode)

        # Findings from the tracker already carry their canonical fingerprint.
        for finding in (*new_findings, *previous_findings):
            if not finding.fingerprint:
                finding.compute_fingerprint()

        result: dict[str, list[FindingStatus]] = {
            'new': [],
            'persistent': [],
            'unverified': [],
            'resolved': [],
        }

        assignments = match_finding_lists(
            new_findings,
            previous_findings,
            diff_state=diff_state,
            same_snapshot=False,
        )
        matched_new: dict[int, int] = {new_idx: prev_idx for new_idx, prev_idx, _res in assignments}
        matched_previous: set[int] = set(matched_new.values())

        for new_idx, new_f in enumerate(new_findings):
            prev_idx = matched_new.get(new_idx)
            if prev_idx is not None:
                prev_f = previous_findings[prev_idx]
                matched_finding = (
                    replace(new_f, fingerprint=prev_f.fingerprint)
                    if (prev_f.fingerprint and '|' not in prev_f.fingerprint and prev_f.fingerprint != new_f.fingerprint)
                    else new_f
                )
                result['persistent'].append(FindingStatus(
                    finding=matched_finding,
                    status='persistent',
                    since_round=0,  # caller can set this
                ))
            else:
                result['new'].append(FindingStatus(
                    finding=new_f,
                    status='new',
                ))

        # A finding absent from this incremental result was outside the reviewed scope.
        for idx, prev_f in enumerate(previous_findings):
            if idx not in matched_previous:
                result['unverified'].append(FindingStatus(
                    finding=prev_f,
                    status='unverified',
                ))

        return result

    def _find_best_match(
        self,
        finding: StoredFinding,
        candidates: list[StoredFinding],
        excluded: set[int],
        *,
        diff_state: DiffRevisionState | None = None,
    ) -> int | None:
        """Find best matching finding from candidates via the unified matcher."""
        best_score = 0.0
        best_idx = None

        for idx, candidate in enumerate(candidates):
            if idx in excluded:
                continue

            score = self._similarity(finding, candidate, diff_state=diff_state)
            if score > best_score and score >= MATCH_THRESHOLD:
                best_score = score
                best_idx = idx

        return best_idx

    def _similarity(
        self,
        a: StoredFinding,
        b: StoredFinding,
        *,
        diff_state: DiffRevisionState | None = None,
    ) -> float:
        """Compute normalized similarity score between two findings (0.0 - 1.0)."""
        return score_finding_pair(
            a,
            b,
            diff_state=diff_state,
            same_snapshot=False,
        ).score

    # ------------------------------------------------------------------
    # Fix verification (Layer 1: code change detection)
    # ------------------------------------------------------------------

    def check_code_modified(
        self,
        findings: list[StoredFinding],
        since_sha: str,
    ) -> list[tuple[StoredFinding, bool]]:
        """Check whether the code at each finding's location was modified since a given SHA.

        Returns list of (finding, was_modified) tuples.
        Layer 1 of fix verification: determines if code was even touched.
        """
        modified_files, ranges_by_file, ranges_complete = self._diff_state_since(since_sha)
        results = []
        for finding in findings:
            if not finding.path:
                results.append((finding, False))
                continue
            if finding.path not in modified_files:
                results.append((finding, False))
                continue
            if finding.line is None:
                results.append((finding, True))
                continue
            if not ranges_complete:
                results.append((finding, True))
                continue
            modified = self._line_in_modified_ranges(
                finding.line,
                ranges_by_file.get(finding.path, []),
            )
            results.append((finding, modified))

        return results

    def _diff_state_since(self, since_sha: str) -> tuple[set[str], dict[str, list[tuple[int, int]]], bool]:
        modified_files_result = subprocess.run(
            ['git', 'diff', '--name-only', f'{since_sha}..HEAD'],
            capture_output=True, text=True, cwd=str(self.repo_path), timeout=10,
        )
        modified_files = {
            line.strip()
            for line in modified_files_result.stdout.splitlines()
            if line.strip()
        } if modified_files_result.returncode == 0 else set()

        patch_result = subprocess.run(
            ['git', 'diff', f'{since_sha}..HEAD', '-U0'],
            capture_output=True, text=True, cwd=str(self.repo_path), timeout=10,
        )
        if patch_result.returncode != 0:
            return modified_files, {}, False

        ranges_by_file: dict[str, list[tuple[int, int]]] = {}
        current_path: str | None = None
        for diff_line in patch_result.stdout.splitlines():
            if diff_line.startswith('diff --git '):
                current_path = None
                continue
            if diff_line.startswith('+++ b/'):
                current_path = diff_line[6:].strip()
                continue
            if not current_path or not diff_line.startswith('@@'):
                continue
            match = re.match(r'^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@', diff_line)
            if not match:
                continue
            old_start = int(match.group(1))
            old_count = int(match.group(2) or 1)
            ranges_by_file.setdefault(current_path, []).append((old_start, old_count))

        return modified_files, ranges_by_file, True

    @staticmethod
    def _line_in_modified_ranges(line: int, ranges: list[tuple[int, int]]) -> bool:
        for start, count in ranges:
            if start - 5 <= line <= start + count + 5:
                return True
        return False

    # ------------------------------------------------------------------
    # Serialization
    # ------------------------------------------------------------------

    @staticmethod
    def _record_to_dict(record: ReviewRecord) -> dict:
        d = {
            'review_id': record.review_id,
            'timestamp': record.timestamp,
            'head_sha': record.head_sha,
            'base_ref': record.base_ref,
            'mode': record.mode,
            'pr_url': record.pr_url,
            'focus': record.focus,
            'verdict': record.verdict,
            'finding_count': record.finding_count,
            'duration_sec': record.duration_sec,
            'changed_files': record.changed_files,
            'commit_range': record.commit_range,
            'metadata': record.metadata,
            'findings': [
                {
                    'severity': f.severity,
                    'path': f.path,
                    'line': f.line,
                    'summary': f.summary,
                    'fingerprint': f.fingerprint,
                    **({'category': f.category} if f.category else {}),
                    **({'detail': f.detail} if f.detail else {}),
                }
                for f in record.findings
            ],
        }
        return d

    @staticmethod
    def _dict_to_record(d: dict) -> ReviewRecord:
        findings = [
            StoredFinding(
                severity=f['severity'],
                path=f.get('path', ''),
                line=f.get('line'),
                summary=f.get('summary', ''),
                fingerprint=f.get('fingerprint', ''),
                category=f.get('category', ''),
                detail=f.get('detail', ''),
            )
            for f in d.get('findings', [])
        ]
        return ReviewRecord(
            review_id=d['review_id'],
            timestamp=d['timestamp'],
            head_sha=d['head_sha'],
            base_ref=d['base_ref'],
            mode=d['mode'],
            pr_url=d.get('pr_url'),
            focus=d.get('focus', ''),
            verdict=d.get('verdict', ''),
            findings=findings,
            finding_count=d.get('finding_count', len(findings)),
            duration_sec=d.get('duration_sec', 0.0),
            changed_files=d.get('changed_files', []),
            commit_range=d.get('commit_range', ''),
            metadata=d.get('metadata', {}),
        )
