"""Resilient, batch-queried review statistics aggregation and Markdown rendering."""
from __future__ import annotations

import json
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from agent_mission_control.core.db import Database
from agent_mission_control.core.models import FindingStatus, Run, Task

logger = logging.getLogger(__name__)

_CLOSED_STATUSES = {FindingStatus.RESOLVED.value, FindingStatus.DISMISSED.value}
_VALID_FALSIFICATION_STANCES = ('confirmed', 'disputed', 'uncertain')
_SQLITE_IN_CHUNK = 500
_UNSAFE_REPO_RE = re.compile(r'[\x00-\x1f\x7f\u0085\u2028\u2029]')
_LINE_BREAK_RE = re.compile(r'[\r\n\u0085\u2028\u2029]+')


def _value(value: Any) -> str:
    return str(getattr(value, 'value', value))


def _resolve_repo_path_safe(raw_path: str | None) -> str | None:
    if not isinstance(raw_path, str):
        return None
    cleaned = raw_path.strip()
    if not cleaned or _UNSAFE_REPO_RE.search(cleaned):
        return None
    try:
        return str(Path(cleaned).expanduser().resolve())
    except (OSError, ValueError, RuntimeError):
        return None


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _chunked(items: list[str], size: int = _SQLITE_IN_CHUNK) -> Iterable[list[str]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


@dataclass(frozen=True)
class _TaskSummaryRow:
    id: str
    repo_path: str | None
    status: str
    source_type: str
    verdict: str | None
    created_at: float
    updated_at: float


@dataclass(frozen=True)
class _RunSummaryRow:
    backend: str
    status: str
    started_at: float | None
    ended_at: float | None


def _parse_task_blob(row_id: str, raw_data: Any) -> _TaskSummaryRow | None:
    if not isinstance(raw_data, str):
        return None
    try:
        task = Task.model_validate_json(raw_data)
        verdict = _value(task.latest_review_result.verdict) if task.latest_review_result is not None else None
        return _TaskSummaryRow(
            id=task.id,
            repo_path=task.repo_path,
            status=_value(task.status),
            source_type=_value(task.source_type),
            verdict=verdict,
            created_at=_finite_float(task.created_at) or 0.0,
            updated_at=_finite_float(task.updated_at) or 0.0,
        )
    except Exception:
        # Attempt partial JSON salvage when schema fields drifted or blob is partial.
        try:
            obj = json.loads(raw_data)
        except (TypeError, ValueError):
            logger.warning('Skipping corrupted task JSON blob for task_id=%s', row_id)
            return None
        if not isinstance(obj, dict):
            logger.warning('Skipping non-object task JSON blob for task_id=%s', row_id)
            return None
        tid = str(obj.get('id') or row_id).strip()
        if not tid:
            return None
        latest_res = obj.get('latest_review_result')
        verdict: str | None = None
        if isinstance(latest_res, dict) and latest_res.get('verdict'):
            verdict = str(latest_res['verdict'])
        return _TaskSummaryRow(
            id=tid,
            repo_path=obj.get('repo_path') if isinstance(obj.get('repo_path'), str) else None,
            status=str(obj.get('status') or 'unknown'),
            source_type=str(obj.get('source_type') or 'unknown'),
            verdict=verdict,
            created_at=_finite_float(obj.get('created_at')) or 0.0,
            updated_at=_finite_float(obj.get('updated_at')) or 0.0,
        )


def _parse_run_blob(raw_data: Any) -> _RunSummaryRow | None:
    if not isinstance(raw_data, str):
        return None
    try:
        run = Run.model_validate_json(raw_data)
        return _RunSummaryRow(
            backend=_value(run.backend),
            status=_value(run.status),
            started_at=_finite_float(run.started_at),
            ended_at=_finite_float(run.ended_at),
        )
    except Exception:
        try:
            obj = json.loads(raw_data)
        except (TypeError, ValueError):
            logger.warning('Skipping corrupted run JSON blob')
            return None
        if not isinstance(obj, dict):
            return None
        return _RunSummaryRow(
            backend=str(obj.get('backend') or 'unknown'),
            status=str(obj.get('status') or 'unknown'),
            started_at=_finite_float(obj.get('started_at')),
            ended_at=_finite_float(obj.get('ended_at')),
        )


def _compute_stats_sql(
    db: Database,
    *,
    resolved_repo: str | None,
    limit_tasks: int | None,
) -> dict[str, Any]:
    with db.locked():
        task_rows_raw = db.conn.execute('SELECT id, data FROM tasks').fetchall()

    tasks: list[_TaskSummaryRow] = []
    for row in task_rows_raw:
        parsed = _parse_task_blob(str(row['id']), row['data'])
        if parsed is None:
            continue
        if resolved_repo is not None:
            if _resolve_repo_path_safe(parsed.repo_path) != resolved_repo:
                continue
        tasks.append(parsed)

    if limit_tasks is not None:
        tasks.sort(key=lambda t: (t.updated_at, t.created_at, t.id), reverse=True)
        tasks = tasks[: max(0, int(limit_tasks))]

    task_statuses: Counter[str] = Counter()
    source_types: Counter[str] = Counter()
    verdicts: Counter[str] = Counter()
    backends: Counter[str] = Counter()
    finding_severities: Counter[str] = Counter()
    finding_statuses: Counter[str] = Counter()
    attestation_stances: Counter[str] = Counter()

    total_runs = completed_runs = failed_runs = 0
    durations: list[float] = []
    findings_total = findings_closed = 0
    attestations_total = falsifications_total = jury_consensus = 0

    for task in tasks:
        task_statuses[task.status] += 1
        source_types[task.source_type] += 1
        if task.verdict is not None:
            verdicts[task.verdict] += 1

    task_ids = [t.id for t in tasks]
    if task_ids:
        existing_finding_keys: set[tuple[str, str]] = set()
        indep_by_finding: dict[tuple[str, str], dict[str, set[str]]] = {}

        with db.locked():
            for chunk in _chunked(task_ids):
                placeholders = ','.join('?' for _ in chunk)

                for rrow in db.conn.execute(
                    f'SELECT data FROM runs WHERE task_id IN ({placeholders})',
                    chunk,
                ).fetchall():
                    run = _parse_run_blob(rrow['data'])
                    if run is None:
                        continue
                    total_runs += 1
                    backends[run.backend] += 1
                    if run.status == 'completed':
                        completed_runs += 1
                        if run.ended_at is not None and run.started_at is not None:
                            durations.append(max(0.0, run.ended_at - run.started_at))
                    elif run.status == 'failed':
                        failed_runs += 1

                for frow in db.conn.execute(
                    f'SELECT id, task_id, severity, status FROM findings WHERE task_id IN ({placeholders})',
                    chunk,
                ).fetchall():
                    findings_total += 1
                    sev = str(frow['severity'] or 'unknown').strip().lower() or 'unknown'
                    st = str(frow['status'] or 'unknown').strip() or 'unknown'
                    finding_severities[sev] += 1
                    finding_statuses[st] += 1
                    if st in _CLOSED_STATUSES:
                        findings_closed += 1
                    existing_finding_keys.add((str(frow['task_id']), str(frow['id'])))

                for arow in db.conn.execute(
                    f'''
                    SELECT task_id, finding_id, kind, stance, backend, review_revision
                    FROM finding_attestations
                    WHERE task_id IN ({placeholders})
                    ''',
                    chunk,
                ).fetchall():
                    attestations_total += 1
                    kind = str(arow['kind'] or 'falsification')
                    if kind == 'falsification':
                        falsifications_total += 1
                        stance = str(arow['stance'] or '').strip().lower()
                        if stance in _VALID_FALSIFICATION_STANCES:
                            attestation_stances[stance] += 1
                    elif kind == 'independent_review':
                        backend = str(arow['backend'] or '').strip()
                        fkey = (str(arow['task_id']), str(arow['finding_id']))
                        if backend and fkey in existing_finding_keys:
                            rev_key = str(arow['review_revision'] or '')
                            indep_by_finding.setdefault(fkey, {}).setdefault(rev_key, set()).add(backend)

        for by_revision in indep_by_finding.values():
            if any(len(reviewers) >= 2 for reviewers in by_revision.values()):
                jury_consensus += 1

    return _format_stats_payload(
        resolved_repo=resolved_repo,
        task_count=len(tasks),
        task_statuses=task_statuses,
        source_types=source_types,
        verdicts=verdicts,
        total_runs=total_runs,
        completed_runs=completed_runs,
        failed_runs=failed_runs,
        durations=durations,
        backends=backends,
        findings_total=findings_total,
        findings_closed=findings_closed,
        finding_severities=finding_severities,
        finding_statuses=finding_statuses,
        attestations_total=attestations_total,
        falsifications_total=falsifications_total,
        attestation_stances=attestation_stances,
        jury_consensus=jury_consensus,
    )


def _format_stats_payload(
    *,
    resolved_repo: str | None,
    task_count: int,
    task_statuses: Counter[str],
    source_types: Counter[str],
    verdicts: Counter[str],
    total_runs: int,
    completed_runs: int,
    failed_runs: int,
    durations: list[float],
    backends: Counter[str],
    findings_total: int,
    findings_closed: int,
    finding_severities: Counter[str],
    finding_statuses: Counter[str],
    attestations_total: int,
    falsifications_total: int,
    attestation_stances: Counter[str],
    jury_consensus: int,
) -> dict[str, Any]:
    def sorted_counts(counts: Counter[str]) -> dict[str, int]:
        return dict(sorted(counts.items()))

    return {
        'scope': {'repo_path': resolved_repo, 'tasks_analyzed': task_count},
        'tasks': {
            'total': task_count,
            'by_status': sorted_counts(task_statuses),
            'by_source_type': sorted_counts(source_types),
            'by_verdict': sorted_counts(verdicts),
        },
        'rounds': {
            'total': total_runs,
            'completed': completed_runs,
            'failed': failed_runs,
            'avg_duration_sec': (sum(durations) / len(durations)) if durations else None,
            'by_backend': sorted_counts(backends),
        },
        'findings': {
            'total': findings_total,
            'open': max(0, findings_total - findings_closed),
            'closed': findings_closed,
            'by_severity': sorted_counts(finding_severities),
            'by_status': sorted_counts(finding_statuses),
        },
        'verification': {
            'total_attestations': attestations_total,
            'falsification_by_stance': {key: attestation_stances[key] for key in _VALID_FALSIFICATION_STANCES},
            'confirmed_rate': (attestation_stances['confirmed'] / falsifications_total) if falsifications_total > 0 else None,
            'disputed_rate': (attestation_stances['disputed'] / falsifications_total) if falsifications_total > 0 else None,
            'blind_jury_consensus_findings': jury_consensus,
        },
    }


def compute_review_stats(
    db: Database,
    *,
    repo_path: str | None = None,
    limit_tasks: int | None = None,
) -> dict[str, Any]:
    """Compute aggregate review metrics with resilient JSON parsing and batched SQLite reads."""
    has_repo_filter = repo_path is not None and bool(str(repo_path).strip())
    resolved_repo = _resolve_repo_path_safe(repo_path) if has_repo_filter else None
    if has_repo_filter and resolved_repo is None:
        # An unresolvable/malformed repo_path filter must match 0 tasks, never leak all repositories.
        return _format_stats_payload(
            resolved_repo=None,
            task_count=0,
            task_statuses=Counter(),
            source_types=Counter(),
            verdicts=Counter(),
            total_runs=0,
            completed_runs=0,
            failed_runs=0,
            durations=[],
            backends=Counter(),
            findings_total=0,
            findings_closed=0,
            finding_severities=Counter(),
            finding_statuses=Counter(),
            attestations_total=0,
            falsifications_total=0,
            attestation_stances=Counter(),
            jury_consensus=0,
        )

    # Fast batched SQL path with per-row corrupted-JSON resilience for real SQLite Database.
    if hasattr(db, 'conn') and hasattr(db, 'locked'):
        return _compute_stats_sql(db, resolved_repo=resolved_repo, limit_tasks=limit_tasks)

    # Duck-typed fallback for synthetic/in-memory stubs without SQLite connection.
    tasks = db.list_tasks()
    if resolved_repo is not None:
        tasks = [task for task in tasks if _resolve_repo_path_safe(task.repo_path) == resolved_repo]
    if limit_tasks is not None:
        tasks = sorted(
            tasks,
            key=lambda t: (_finite_float(getattr(t, 'updated_at', 0.0)) or 0.0, _finite_float(getattr(t, 'created_at', 0.0)) or 0.0, t.id),
            reverse=True,
        )[: max(0, int(limit_tasks))]

    task_statuses: Counter[str] = Counter()
    source_types: Counter[str] = Counter()
    verdicts: Counter[str] = Counter()
    backends: Counter[str] = Counter()
    finding_severities: Counter[str] = Counter()
    finding_statuses: Counter[str] = Counter()
    attestation_stances: Counter[str] = Counter()
    total_runs = completed_runs = failed_runs = 0
    durations: list[float] = []
    findings_total = findings_closed = 0
    attestations_total = falsifications_total = jury_consensus = 0

    for task in tasks:
        task_statuses[_value(task.status)] += 1
        source_types[_value(task.source_type)] += 1
        result = task.latest_review_result
        if result is not None:
            verdicts[_value(result.verdict)] += 1
        runs = db.list_runs(task.id)
        total_runs += len(runs)
        for run in runs:
            backends[_value(run.backend)] += 1
            status = _value(run.status)
            if status == 'completed':
                completed_runs += 1
                started = _finite_float(run.started_at)
                ended = _finite_float(run.ended_at)
                if started is not None and ended is not None:
                    durations.append(max(0.0, ended - started))
            elif status == 'failed':
                failed_runs += 1
        findings = db.list_findings(task.id)
        findings_total += len(findings)
        task_attestations = db.list_attestations(task.id)
        attestations_total += len(task_attestations)
        for attestation in task_attestations:
            if attestation.kind != 'falsification':
                continue
            falsifications_total += 1
            stance = _value(attestation.stance).lower()
            if stance in _VALID_FALSIFICATION_STANCES:
                attestation_stances[stance] += 1
        for finding in findings:
            severity = _value(finding.severity).lower()
            status = _value(finding.status)
            finding_severities[severity] += 1
            finding_statuses[status] += 1
            if status in _CLOSED_STATUSES:
                findings_closed += 1
            by_revision: dict[str, set[str]] = {}
            for att in finding.attestations:
                if att.kind == 'independent_review' and att.backend:
                    rev_key = str(getattr(att, 'review_revision', None) or '')
                    by_revision.setdefault(rev_key, set()).add(att.backend)
            if any(len(reviewers) >= 2 for reviewers in by_revision.values()):
                jury_consensus += 1

    return _format_stats_payload(
        resolved_repo=resolved_repo,
        task_count=len(tasks),
        task_statuses=task_statuses,
        source_types=source_types,
        verdicts=verdicts,
        total_runs=total_runs,
        completed_runs=completed_runs,
        failed_runs=failed_runs,
        durations=durations,
        backends=backends,
        findings_total=findings_total,
        findings_closed=findings_closed,
        finding_severities=finding_severities,
        finding_statuses=finding_statuses,
        attestations_total=attestations_total,
        falsifications_total=falsifications_total,
        attestation_stances=attestation_stances,
        jury_consensus=jury_consensus,
    )


def _md_cell(value: Any) -> str:
    return _LINE_BREAK_RE.sub(' ', str(value)).replace('|', r'\|')


def render_stats_markdown(stats: dict[str, Any]) -> str:
    scope = stats.get('scope') if isinstance(stats.get('scope'), dict) else {}
    repo_label = _LINE_BREAK_RE.sub(' ', str(scope.get('repo_path') or 'all repositories'))
    analyzed = scope.get('tasks_analyzed', 0)
    lines = [
        'Mission Control Review Statistics',
        '',
        f'Scope: {repo_label} ({analyzed} tasks)',
        '',
        '| Area | Metric | Value |',
        '| --- | --- | --- |',
    ]
    for section in ('tasks', 'rounds', 'findings', 'verification'):
        section_data = stats.get(section)
        if not isinstance(section_data, dict):
            continue
        for key, value in section_data.items():
            if isinstance(value, dict):
                for nested_key, nested_value in value.items():
                    lines.append(f'| {section} | {_md_cell(key)}.{_md_cell(nested_key)} | {_md_cell(nested_value)} |')
            else:
                lines.append(f'| {section} | {_md_cell(key)} | {_md_cell(value)} |')
    return '\n'.join(lines) + '\n'
