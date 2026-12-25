"""First-class cross-round Finding tracker backed by SQLite.

Implements the P3 state machine contract:
- Primary key: normalized ``path + category + title`` fingerprint (per task),
  with line-aware scoring so duplicate titles in the same file never swap user
  states when reordered.
- Fallback matching across agent / language switches and git file renames:
  same file (or renamed target) + category, or same severity within ±5 lines,
  or title similarity, or shared modified diff hunk between
  ``prev_round.review_revision`` and ``curr_round.review_revision`` (marking
  ``location_changed``).
- ``Likely fixed`` verification strictly compares
  ``prev_round.review_revision..curr_round.review_revision`` (never ``HEAD``),
  skips empty/inconclusive/failed/aborted rounds, and NEVER automatically marks
  a finding ``resolved``.
- Idempotent per-round sync tracked via ``finding_sync_state`` so upgrades
  catch up prior unsynced rounds before syncing a new round and replaying a
  round never promotes ``new`` to ``persistent``.
- User terminal states:
  * ``dismissed`` stays ``dismissed`` if re-reported in a later round (sets
    ``mentioned_after_dismiss=True`` and updates ``last_round``).
  * ``resolved`` automatically reopens to ``persistent`` (``reopened=True``)
    if re-reported in a later round.
  * Both support Undo/Reopen back to the underlying ``system_status``.
"""
from __future__ import annotations

import hashlib
import re
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

from agent_mission_control.core.config import (
    UNSET,
    _UnsetType,
    resolve_semantic_matching_config,
)
from agent_mission_control.core.db import Database
from agent_mission_control.core.finding_matcher import (
    DiffRevisionState,
    MatchResult,
    compute_fingerprint,
    is_generic_category,
    line_touches_hunks as _line_touches_hunks,
    match_finding_lists,
    normalize_category,
    normalize_finding_path,
    normalize_line as _normalize_line,
    normalize_title,
    project_old_line as _project_old_line,
    same_hunk_pair as _same_hunk_pair,
    score_finding_pair,
)
from agent_mission_control.core.models import (
    FindingStatus,
    ReviewFinding,
    ReviewVerdict,
    Run,
    Task,
    TrackedFinding,
)
from agent_mission_control.core.proc import run_text

_HUNK_HEADER_RE = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')

_OPEN_STATUSES = {
    FindingStatus.NEW,
    FindingStatus.PERSISTENT,
    FindingStatus.UNVERIFIED,
    FindingStatus.LIKELY_FIXED,
}
_SYNCABLE_VERDICTS = {ReviewVerdict.CLEAR, ReviewVerdict.CONCERNS}


def _existing_snapshot_signature(
    existing_list: list[TrackedFinding],
) -> tuple[tuple[Any, ...], ...]:
    return tuple(
        (
            e.id,
            e.fingerprint,
            e.path,
            e.line,
            e.category,
            e.severity,
            e.title,
            e.detail,
            e.last_round,
        )
        for e in existing_list
    )


def _resolve_semantic_judge(semantic_judge: Any, *, task: Task | None = None) -> Any:
    if not isinstance(semantic_judge, _UnsetType):
        return semantic_judge
    repo_path = getattr(task, 'repo_path', None) if task is not None else None
    trust_repo = getattr(task, 'source_type', '') != 'pull_request' if task is not None else True
    cfg = resolve_semantic_matching_config(repo_path, trust_repo_config=trust_repo)
    if not cfg['enabled']:
        return None
    from agent_mission_control.services.semantic_matcher import build_semantic_judge_from_config

    return build_semantic_judge_from_config(repo_path, trust_repo_config=trust_repo)


def diff_modified_ranges(
    repo_path: str,
    old_rev: str | None,
    new_rev: str | None,
) -> DiffRevisionState:
    """Inspect ``git diff -M old_rev..new_rev`` in ``repo_path``.

    Tracks modified files, deleted files, renames (``old_path -> new_path``),
    and per-file ``(old_start, old_count, new_start, new_count)`` hunks keyed
    by BOTH old and new paths. Never compares against ``HEAD``.
    """
    empty = DiffRevisionState(set(), set(), {}, {}, True)
    if not repo_path or not old_rev or not new_rev or old_rev == new_rev:
        return empty

    status_res = run_text(
        ['git', '-c', 'core.quotepath=false', 'diff', '-M', '--name-status', '-z', f'{old_rev}..{new_rev}'],
        cwd=repo_path,
        timeout=15,
    )
    if status_res.returncode != 0:
        return DiffRevisionState(set(), set(), {}, {}, False)

    modified_files: set[str] = set()
    deleted_files: set[str] = set()
    renames: dict[str, str] = {}

    tokens = status_res.stdout.split('\0')
    i = 0
    while i < len(tokens):
        code = tokens[i]
        i += 1
        if not code:
            continue
        if code.startswith(('R', 'C')):
            if i + 1 >= len(tokens):
                break
            old_p = normalize_finding_path(tokens[i]) or tokens[i]
            new_p = normalize_finding_path(tokens[i + 1]) or tokens[i + 1]
            i += 2
            if code.startswith('R'):
                renames[old_p] = new_p
            # Only mark modified if content changed (similarity < 100%).
            if code != 'R100':
                modified_files.add(old_p)
                modified_files.add(new_p)
        else:
            if i >= len(tokens):
                break
            path = normalize_finding_path(tokens[i]) or tokens[i]
            i += 1
            modified_files.add(path)
            if code.startswith('D'):
                deleted_files.add(path)

    if not modified_files and not renames:
        return DiffRevisionState(modified_files, deleted_files, renames, {}, True)

    patch_res = run_text(
        ['git', '-c', 'core.quotepath=false', 'diff', '-M', f'{old_rev}..{new_rev}', '-U0'],
        cwd=repo_path,
        timeout=15,
    )
    if patch_res.returncode != 0:
        return DiffRevisionState(modified_files, deleted_files, renames, {}, False)

    hunks_by_path: dict[str, list[tuple[int, int, int, int]]] = {}
    old_path: str | None = None
    new_path: str | None = None
    in_header = False
    hunk_old_rem = 0
    hunk_new_rem = 0
    for line in patch_res.stdout.splitlines():
        if line.startswith('diff --git '):
            old_path = None
            new_path = None
            in_header = True
            hunk_old_rem = hunk_new_rem = 0
            continue
        if in_header:
            if line.startswith('--- a/'):
                old_path = normalize_finding_path(line[6:].strip())
                continue
            if line.startswith('--- /dev/null'):
                old_path = None
                continue
            if line.startswith('+++ b/'):
                new_path = normalize_finding_path(line[6:].strip())
                continue
            if line.startswith('+++ /dev/null'):
                new_path = None
                continue
            if line.startswith('@@'):
                in_header = False
            elif line.startswith(('rename from ', 'rename to ')):
                if line.startswith('rename from '):
                    old_path = normalize_finding_path(line[12:].strip())
                else:
                    new_path = normalize_finding_path(line[10:].strip())
                continue
            else:
                continue
        if hunk_old_rem or hunk_new_rem:
            if line.startswith(' '):
                hunk_old_rem = max(0, hunk_old_rem - 1)
                hunk_new_rem = max(0, hunk_new_rem - 1)
            elif line.startswith('-'):
                hunk_old_rem = max(0, hunk_old_rem - 1)
            elif line.startswith('+'):
                hunk_new_rem = max(0, hunk_new_rem - 1)
            continue
        if not line.startswith('@@'):
            continue
        match = _HUNK_HEADER_RE.match(line)
        if not match:
            continue
        old_start = int(match.group(1))
        old_count = int(match.group(2)) if match.group(2) is not None else 1
        new_start = int(match.group(3))
        new_count = int(match.group(4)) if match.group(4) is not None else 1
        hunk_old_rem, hunk_new_rem = old_count, new_count
        hunk = (old_start, old_count, new_start, new_count)
        for target in {p for p in (old_path, new_path) if p}:
            hunks_by_path.setdefault(target, []).append(hunk)

    return DiffRevisionState(modified_files, deleted_files, renames, hunks_by_path, True)


def _is_syncable_run(run: Run) -> bool:
    """Only completed rounds with a real CLEAR/CONCERNS result may reconcile findings.

    Aborted, failed, empty-output (``parse_mode == 'none'``), or inconclusive
    rounds must never downgrade prior findings to ``likely_fixed``/``unverified``.
    """
    if run.status != 'completed' or run.review_result is None:
        return False
    if run.review_result.parse_mode == 'none':
        return False
    return run.review_result.verdict in _SYNCABLE_VERDICTS


def _collect_prior_revisions(
    *,
    db: Database,
    task_id: str,
    runs: list[Run],
    current_run: Run | None = None,
    fallback_prev_revision: str | None = None,
) -> tuple[dict[int, str], str | None]:
    """Collect per-round and chronologically latest prior revisions across Runs and Blind Juries.

    Handles both new ``jury.completed`` events carrying ``jury_round`` and legacy
    events without ``jury_round``, using event sequence numbers when available
    and ``(effective_round, timestamp)`` ordering otherwise so newer Blind Jury
    revisions are never overwritten by older Runs.
    """
    events = db.list_events(task_id)
    run_seqs: dict[str, list[int]] = {}
    for ev in events:
        if ev.run_id:
            run_seqs.setdefault(ev.run_id, []).append(ev.seq)

    current_run_min_seq: int | None = None
    if current_run is not None and current_run.id in run_seqs:
        current_run_min_seq = min(run_seqs[current_run.id])

    rev_by_round: dict[int, tuple[int | None, float, str]] = {}
    candidates: list[tuple[int, int | None, float, str]] = []
    max_prior_run_round = 0

    for item in runs:
        if not _is_syncable_run(item) or not item.review_revision:
            continue
        if current_run is not None and (item.round_index >= current_run.round_index or item.id == current_run.id):
            continue
        max_prior_run_round = max(max_prior_run_round, item.round_index)
        seq = max(run_seqs[item.id]) if item.id in run_seqs else None
        ts = float(item.ended_at or item.started_at or 0.0)
        rev_by_round[item.round_index] = (seq, ts, item.review_revision)
        candidates.append((item.round_index, seq, ts, item.review_revision))

    for ev in events:
        if ev.kind != 'jury.completed':
            continue
        if current_run_min_seq is not None and ev.seq >= current_run_min_seq:
            continue
        jury_rev = str(ev.payload.get('review_revision') or '').strip()
        if not jury_rev:
            continue
        raw_round = ev.payload.get('jury_round')
        jury_round = (
            int(raw_round)
            if (isinstance(raw_round, int) and not isinstance(raw_round, bool) and raw_round >= 1)
            else None
        )
        ev_ts = float(ev.ts or 0.0)
        if jury_round is not None:
            existing = rev_by_round.get(jury_round)
            if existing is None:
                rev_by_round[jury_round] = (ev.seq, ev_ts, jury_rev)
            else:
                ext_seq, ext_ts, _ext_rev = existing
                if (ext_seq is not None and ev.seq > ext_seq) or (ext_seq is None and ev_ts >= ext_ts):
                    rev_by_round[jury_round] = (ev.seq, ev_ts, jury_rev)
        eff_round = jury_round if jury_round is not None else max_prior_run_round
        candidates.append((eff_round, ev.seq, ev_ts, jury_rev))

    final_by_round = {r: rev for r, (_seq, _ts, rev) in rev_by_round.items()}
    prev_completed_rev: str | None = fallback_prev_revision
    if candidates:
        if all(seq is not None for _r, seq, _ts, _rev in candidates):
            best = max(candidates, key=lambda c: (c[1] or 0, c[0], c[2]))
        else:
            best = max(candidates, key=lambda c: (c[0], c[2], c[1] or 0))
        prev_completed_rev = best[3]

    return final_by_round, prev_completed_rev


class FindingTracker:
    @staticmethod
    def counts(findings: list[TrackedFinding]) -> dict[str, int]:
        counts = {
            'all': len(findings),
            'open': 0,
            'new': 0,
            'persistent': 0,
            'unverified': 0,
            'likely_fixed': 0,
            'resolved': 0,
            'dismissed': 0,
        }
        for item in findings:
            key = item.status.value if isinstance(item.status, FindingStatus) else str(item.status)
            if key in counts:
                counts[key] += 1
            if item.status in _OPEN_STATUSES:
                counts['open'] += 1
        return counts

    @staticmethod
    def _match_score(
        incoming: ReviewFinding,
        existing: TrackedFinding,
        diff_state: DiffRevisionState,
    ) -> float:
        """Compute match confidence between an incoming and existing finding.

        Delegates to the shared ``core.finding_matcher`` kernel so cross-agent,
        cross-language, rename, hunk-projection, and proximity scoring stay
        consistent across FindingTracker, BlindJuryService, and ReviewHistoryStore.
        """
        result = score_finding_pair(
            incoming,
            existing,
            diff_state=diff_state,
            same_snapshot=False,
        )
        return result.score if result.matched else 0.0

    @staticmethod
    def _reconcile_in_tx(
        *,
        db: Database,
        task: Task,
        incoming_list: list[ReviewFinding],
        target_round: int,
        synced_round_to_store: int | None,
        now: float,
        rev_by_round: dict[int, str],
        prev_completed_rev: str | None,
        get_diff: Callable[[str | None], DiffRevisionState],
        reconcile_absent: bool = True,
        precomputed_assignments: list[tuple[int, int, MatchResult]] | None = None,
        precomputed_existing_sig: tuple[tuple[Any, ...], ...] | None = None,
    ) -> tuple[list[TrackedFinding], list[TrackedFinding]]:
        existing_list = db.list_findings(task.id)
        if (
            precomputed_assignments is not None
            and precomputed_existing_sig is not None
            and _existing_snapshot_signature(existing_list) == precomputed_existing_sig
        ):
            assignments = precomputed_assignments
        else:
            assignments = match_finding_lists(
                incoming_list,
                existing_list,
                diff_state_for_pair=lambda _inc_idx, ext_idx: get_diff(
                    rev_by_round.get(existing_list[ext_idx].last_round) or prev_completed_rev
                ),
                same_snapshot=False,
            )
        matched_inc: dict[int, int] = {inc_idx: ext_idx for inc_idx, ext_idx, _res in assignments}
        matched_ext: set[int] = {ext_idx for _inc_idx, ext_idx, _res in assignments}

        to_save: list[TrackedFinding] = []
        used_fps = {ext.fingerprint for ext in existing_list}
        tracked_for_incoming: dict[int, TrackedFinding] = {}

        # 1. Update matched existing findings (preserving id, fingerprint, first_round).
        for inc_idx, ext_idx in matched_inc.items():
            inc = incoming_list[inc_idx]
            ext = existing_list[ext_idx]
            inc_path = normalize_finding_path(inc.path)
            inc_line = _normalize_line(inc.line)
            inc_cat = normalize_category(inc.category)
            if not inc_cat or (
                is_generic_category(inc_cat) and ext.category and not is_generic_category(ext.category)
            ):
                inc_cat = ext.category or inc_cat

            loc_changed = False
            prev_path = ext.previous_path
            prev_line = ext.previous_line
            if (inc_path and ext.path and inc_path != ext.path) or (
                inc_line is not None and ext.line is not None and inc_line != ext.line
            ):
                loc_changed = True
                prev_path = ext.path
                prev_line = ext.line

            ext.category = inc_cat
            ext.severity = inc.severity
            ext.path = inc_path if inc_path is not None else ext.path
            ext.line = inc_line if inc_line is not None else ext.line
            ext.title = inc.summary
            ext.detail = inc.detail or inc.summary
            ext.last_round = max(ext.last_round, target_round)
            ext.location_changed = loc_changed
            ext.previous_path = prev_path
            ext.previous_line = prev_line
            ext.system_status = FindingStatus.PERSISTENT
            ext.updated_at = now

            if ext.user_status == FindingStatus.DISMISSED:
                ext.status = FindingStatus.DISMISSED
                ext.mentioned_after_dismiss = True
                ext.reopened = False
            elif ext.user_status == FindingStatus.RESOLVED:
                ext.user_status = None
                ext.status = FindingStatus.PERSISTENT
                ext.reopened = True
                ext.mentioned_after_dismiss = False
            else:
                ext.status = FindingStatus.PERSISTENT
                ext.reopened = False
                ext.mentioned_after_dismiss = False

            to_save.append(ext)
            tracked_for_incoming[inc_idx] = ext

        # 2. Insert brand-new findings from this round.
        # Disambiguate duplicate (path, category, title) deterministically by line
        # rather than array position so reordering never changes fingerprints.
        unmatched_base_counts = Counter(
            compute_fingerprint(incoming_list[i].path, incoming_list[i].category, incoming_list[i].summary)
            for i in range(len(incoming_list))
            if i not in matched_inc
        )
        for inc_idx, inc in enumerate(incoming_list):
            if inc_idx in matched_inc:
                continue
            inc_path = normalize_finding_path(inc.path)
            inc_line = _normalize_line(inc.line)
            base_fp = compute_fingerprint(inc_path, inc.category, inc.summary)
            if unmatched_base_counts[base_fp] > 1 and inc_line is not None:
                fp = hashlib.sha256(f'{base_fp}:L{inc_line}'.encode('utf-8')).hexdigest()[:16]
            else:
                fp = base_fp
            salt = 0
            while fp in used_fps:
                salt += 1
                fp = hashlib.sha256(f'{base_fp}:r{target_round}:{inc_line or 0}:{salt}'.encode('utf-8')).hexdigest()[:16]
            used_fps.add(fp)
            created = TrackedFinding(
                task_id=task.id,
                fingerprint=fp,
                category=normalize_category(inc.category),
                severity=inc.severity,
                path=inc_path,
                line=inc_line,
                title=inc.summary,
                detail=inc.detail or inc.summary,
                first_round=target_round,
                last_round=target_round,
                status=FindingStatus.NEW,
                system_status=FindingStatus.NEW,
                user_status=None,
                location_changed=False,
                reopened=False,
                mentioned_after_dismiss=False,
                created_at=now,
                updated_at=now,
            )
            to_save.append(created)
            tracked_for_incoming[inc_idx] = created

        # 3. Reconcile existing findings absent from this round -> likely_fixed or unverified.
        if reconcile_absent:
            for ext_idx, ext in enumerate(existing_list):
                if ext_idx in matched_ext:
                    continue
                old_rev = rev_by_round.get(ext.last_round) or prev_completed_rev
                diff_state = get_diff(old_rev)
                code_modified = False
                ext_path = normalize_finding_path(ext.path)
                if ext_path:
                    if ext_path in diff_state.deleted_files:
                        code_modified = True
                    elif ext_path in diff_state.modified_files:
                        if ext.line is None or ext.line <= 0:
                            code_modified = True
                        elif not diff_state.ranges_complete:
                            code_modified = True
                        else:
                            code_modified = _line_touches_hunks(ext.line, diff_state.hunks_by_path.get(ext_path, []))

                next_system = FindingStatus.LIKELY_FIXED if code_modified else FindingStatus.UNVERIFIED
                ext.system_status = next_system
                ext.reopened = False
                ext.updated_at = now
                if ext.user_status is not None:
                    ext.status = ext.user_status
                else:
                    ext.status = next_system
                to_save.append(ext)

        db.save_findings(to_save, task_id=task.id, synced_round=synced_round_to_store)
        ordered_incoming = [tracked_for_incoming[i] for i in range(len(incoming_list))]
        return ordered_incoming, db.list_findings(task.id)

    @staticmethod
    def sync_jury_findings(
        *,
        db: Database,
        task: Task,
        incoming_list: list[ReviewFinding],
        review_revision: str | None,
        reconcile_absent: bool = True,
        now: float | None = None,
        fallback_prev_revision: str | None = None,
        semantic_judge: Any = UNSET,
    ) -> tuple[list[TrackedFinding], list[TrackedFinding], int]:
        """Reconcile Blind Jury merged findings through FindingTracker semantics.

        Catches up any unsynced prior completed Runs first, matches merged
        findings against existing tracked findings via the unified matcher
        (preserving ``id``, ``fingerprint``, and ``first_round`` while updating
        ``last_round``, location, and user-state transitions), and keeps
        ``finding_sync_state`` consistent so neither prior nor subsequent normal
        rounds are skipped or replayed. Returns ``(ordered_incoming, all_findings, jury_round)``.
        """
        resolved_judge = _resolve_semantic_judge(semantic_judge, task=task)

        # Phase 1: catch up any unsynced prior runs (without holding db.locked() across I/O),
        # then snapshot prior revisions & existing findings under a short db.locked().
        FindingTracker.backfill_task_findings(
            db=db,
            task=task,
            semantic_judge=resolved_judge,
        )
        with db.locked():
            runs = db.list_runs(task.id)
            rev_by_round, prev_completed_rev = _collect_prior_revisions(
                db=db,
                task_id=task.id,
                runs=runs,
                current_run=None,
                fallback_prev_revision=fallback_prev_revision,
            )
            existing_list = db.list_findings(task.id)
            existing_sig = _existing_snapshot_signature(existing_list)

        # Phase 2: run git diffs and semantic judge strictly OUTSIDE db.locked() and
        # SQLite transactions so concurrent API/SSE reads never block during LLM I/O.
        ts = now if now is not None else time.time()
        diff_cache: dict[tuple[str | None, str | None], DiffRevisionState] = {}

        def get_diff(old_rev: str | None) -> DiffRevisionState:
            key = (old_rev, review_revision)
            if key not in diff_cache:
                diff_cache[key] = diff_modified_ranges(task.repo_path, old_rev, review_revision)
            return diff_cache[key]

        for old_rev in {*rev_by_round.values(), prev_completed_rev}:
            get_diff(old_rev)
        for ext in existing_list:
            get_diff(rev_by_round.get(ext.last_round) or prev_completed_rev)

        precomputed_assignments: list[tuple[int, int, MatchResult]] | None = None
        precomputed_existing_sig: tuple[tuple[Any, ...], ...] | None = None
        if resolved_judge is not None and incoming_list and existing_list:
            precomputed_existing_sig = existing_sig
            precomputed_assignments = match_finding_lists(
                incoming_list,
                existing_list,
                diff_state_for_pair=lambda _inc_idx, ext_idx: get_diff(
                    rev_by_round.get(existing_list[ext_idx].last_round) or prev_completed_rev
                ),
                same_snapshot=False,
                semantic_judge=resolved_judge,
            )

        # Phase 3: re-acquire locks briefly for the atomic commit, re-reading fresh state.
        with db.locked():
            with db.immediate_transaction():
                fresh_runs = db.list_runs(task.id)
                fresh_existing = db.list_findings(task.id)
                if _existing_snapshot_signature(fresh_existing) != existing_sig:
                    rev_by_round, prev_completed_rev = _collect_prior_revisions(
                        db=db,
                        task_id=task.id,
                        runs=fresh_runs,
                        current_run=None,
                        fallback_prev_revision=fallback_prev_revision,
                    )
                max_syncable_run_round = max(
                    (item.round_index for item in fresh_runs if _is_syncable_run(item)),
                    default=0,
                )
                max_existing_round = max((ext.last_round for ext in fresh_existing), default=0)
                synced_run_round = max_syncable_run_round if max_syncable_run_round > 0 else 0
                if fresh_existing or max_syncable_run_round > 0:
                    target_round = max(max_existing_round, max_syncable_run_round) + 1
                else:
                    target_round = 1
                ordered_incoming, all_findings = FindingTracker._reconcile_in_tx(
                    db=db,
                    task=task,
                    incoming_list=incoming_list,
                    target_round=target_round,
                    synced_round_to_store=synced_run_round,
                    now=ts,
                    rev_by_round=rev_by_round,
                    prev_completed_rev=prev_completed_rev,
                    get_diff=get_diff,
                    reconcile_absent=reconcile_absent,
                    precomputed_assignments=precomputed_assignments,
                    precomputed_existing_sig=precomputed_existing_sig,
                )
                return ordered_incoming, all_findings, target_round

    @staticmethod
    def sync_round(
        *,
        db: Database,
        task: Task,
        run: Run,
        all_runs: list[Run] | None = None,
        semantic_judge: Any = UNSET,
    ) -> list[TrackedFinding]:
        """Idempotently reconcile a completed round's findings into SQLite ``findings``.

        If earlier completed rounds have not been synced yet (for example right
        after upgrading a pre-P3 database), replays those earlier rounds first
        in ascending ``round_index`` order before reconciling ``run``.
        """
        resolved_judge = _resolve_semantic_judge(semantic_judge, task=task)
        with db.locked():
            if not _is_syncable_run(run):
                return db.list_findings(task.id)

            runs = all_runs if all_runs is not None else db.list_runs(task.id)
            last_synced = db.get_synced_round(task.id)
            if run.round_index <= last_synced:
                return db.list_findings(task.id)

            # Catch up any earlier unsynced completed rounds first so pre-upgrade
            # Round 1 findings are never dropped when Round 2 runs after upgrade.
            earlier_unsynced = [
                item
                for item in runs
                if last_synced < item.round_index < run.round_index and _is_syncable_run(item)
            ]
            earlier_unsynced.sort(key=lambda item: item.round_index)

        for earlier in earlier_unsynced:
            FindingTracker._sync_single_round(
                db=db,
                task=task,
                run=earlier,
                runs=[r for r in runs if r.round_index <= earlier.round_index],
                semantic_judge=resolved_judge,
            )

        return FindingTracker._sync_single_round(
            db=db,
            task=task,
            run=run,
            runs=runs,
            semantic_judge=resolved_judge,
        )

    @staticmethod
    def _sync_single_round(
        *,
        db: Database,
        task: Task,
        run: Run,
        runs: list[Run],
        semantic_judge: Any = None,
    ) -> list[TrackedFinding]:
        # Phase 1: short read-only snapshot under db.locked().
        with db.locked():
            if not _is_syncable_run(run):
                return db.list_findings(task.id)
            if run.round_index <= db.get_synced_round(task.id):
                return db.list_findings(task.id)

            rev_by_round, prev_completed_rev = _collect_prior_revisions(
                db=db,
                task_id=task.id,
                runs=runs,
                current_run=run,
            )
            existing_list = db.list_findings(task.id)
            existing_sig = _existing_snapshot_signature(existing_list)

        curr_rev = run.review_revision
        incoming_list = list(run.review_result.findings or [])
        now = run.ended_at or time.time()

        # Phase 2: compute git diffs and semantic judge matches strictly OUTSIDE db.locked()
        # and SQLite write transactions so concurrent readers never block.
        diff_cache: dict[tuple[str | None, str | None], DiffRevisionState] = {}

        def get_diff(old_rev: str | None) -> DiffRevisionState:
            key = (old_rev, curr_rev)
            if key not in diff_cache:
                diff_cache[key] = diff_modified_ranges(task.repo_path, old_rev, curr_rev)
            return diff_cache[key]

        for old_rev in {*rev_by_round.values(), prev_completed_rev}:
            get_diff(old_rev)
        for ext in existing_list:
            get_diff(rev_by_round.get(ext.last_round) or prev_completed_rev)

        precomputed_assignments: list[tuple[int, int, MatchResult]] | None = None
        precomputed_existing_sig: tuple[tuple[Any, ...], ...] | None = None
        if semantic_judge is not None and incoming_list and existing_list:
            precomputed_existing_sig = existing_sig
            precomputed_assignments = match_finding_lists(
                incoming_list,
                existing_list,
                diff_state_for_pair=lambda _inc_idx, ext_idx: get_diff(
                    rev_by_round.get(existing_list[ext_idx].last_round) or prev_completed_rev
                ),
                same_snapshot=False,
                semantic_judge=semantic_judge,
            )

        # Phase 3: atomic commit under db.locked() + BEGIN IMMEDIATE with idempotency re-check.
        with db.locked():
            with db.immediate_transaction():
                if run.round_index <= db.get_synced_round(task.id):
                    return db.list_findings(task.id)
                _ordered, all_findings = FindingTracker._reconcile_in_tx(
                    db=db,
                    task=task,
                    incoming_list=incoming_list,
                    target_round=run.round_index,
                    synced_round_to_store=run.round_index,
                    now=now,
                    rev_by_round=rev_by_round,
                    prev_completed_rev=prev_completed_rev,
                    get_diff=get_diff,
                    reconcile_absent=True,
                    precomputed_assignments=precomputed_assignments,
                    precomputed_existing_sig=precomputed_existing_sig,
                )
                return all_findings

    @staticmethod
    def _sync_single_round_locked(
        *,
        db: Database,
        task: Task,
        run: Run,
        runs: list[Run],
        semantic_judge: Any = None,
    ) -> list[TrackedFinding]:
        """Backward-compatible entry point delegating to :meth:`_sync_single_round`."""
        return FindingTracker._sync_single_round(
            db=db,
            task=task,
            run=run,
            runs=runs,
            semantic_judge=semantic_judge,
        )

    @staticmethod
    def backfill_task_findings(
        *,
        db: Database,
        task: Task,
        rounds: list[Run] | None = None,
        semantic_judge: Any = UNSET,
    ) -> list[TrackedFinding]:
        """Sync any unsynced completed rounds into SQLite ``findings`` (idempotent)."""
        resolved_judge = _resolve_semantic_judge(semantic_judge, task=task)
        with db.locked():
            runs = rounds if rounds is not None else db.list_runs(task.id)
            last_synced = db.get_synced_round(task.id)
            unsynced = [
                run
                for run in runs
                if run.round_index > last_synced and _is_syncable_run(run)
            ]
            if not unsynced:
                return db.list_findings(task.id)
            unsynced.sort(key=lambda r: r.round_index)

        for run in unsynced:
            FindingTracker._sync_single_round(
                db=db,
                task=task,
                run=run,
                runs=[r for r in runs if r.round_index <= run.round_index],
                semantic_judge=resolved_judge,
            )
        return db.list_findings(task.id)

    @staticmethod
    def set_user_status(
        *,
        db: Database,
        task_id: str,
        finding_id: str,
        action: str,
    ) -> TrackedFinding:
        """Apply a user-initiated status change (resolve / dismiss / reopen)."""
        normalized = (action or '').strip().lower()
        if normalized in {'resolve', 'resolved'}:
            target_user: FindingStatus | None = FindingStatus.RESOLVED
        elif normalized in {'dismiss', 'dismissed'}:
            target_user = FindingStatus.DISMISSED
        elif normalized in {'reopen', 'undo', 'open'}:
            target_user = None
        else:
            raise ValueError(
                f"invalid finding action: {action!r} (expected 'resolve', 'dismiss', or 'reopen')"
            )

        with db.immediate_transaction():
            finding = db.get_finding(task_id, finding_id)
            if finding is None:
                raise KeyError(f'finding not found: {finding_id}')
            finding.user_status = target_user
            finding.status = target_user if target_user is not None else finding.system_status
            finding.reopened = False
            finding.mentioned_after_dismiss = False
            finding.updated_at = time.time()
            db.save_finding(finding)
            return finding
