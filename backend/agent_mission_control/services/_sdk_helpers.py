"""Shared internal orchestration helpers for :mod:`agent_mission_control.sdk`
and :mod:`agent_mission_control.services.mcp_service`.

Keeps task ingestion, scope persistence, incremental reconciliation state,
inline direct-API execution helpers, and sensitive-text redaction single-source
without introducing circular imports or breaking public monkeypatch contracts.
"""
from __future__ import annotations

import json
import re
import time
from collections import defaultdict, deque
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Callable

from agent_mission_control.core.config import load_repo_config
from agent_mission_control.core.finding_tracker import (
    FindingTracker,
    compute_fingerprint,
    diff_modified_ranges,
    normalize_finding_path,
)
from agent_mission_control.core.gate_policy import SuppressionRule, evaluate_policy
from agent_mission_control.core.github_ingest import is_github_pr_url
from agent_mission_control.core.models import (
    FindingStatus as TrackedFindingStatus,
    ReviewFinding,
    ReviewResult,
    ReviewVerdict,
    Run,
    Task,
    TaskStatus,
    TrackedFinding,
)
from agent_mission_control.core.path_filter import filter_review_paths
from agent_mission_control.core.proc import run_text
from agent_mission_control.core.round_plan import (
    ContinuationDecision,
    RoundDisposition,
    RoundPlan,
    compute_round_disposition,
    evaluate_continuation,
)
from agent_mission_control.services.local_review_service import build_local_review_source
from agent_mission_control.services.review_history import ReviewHistoryStore, StoredFinding

_TRACEBACK_RE = re.compile(
    r'Traceback \(most recent call last\):[\s\S]*?(?=\n[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Interrupt):|\Z)',
    re.MULTILINE,
)
_CONTROL_CHARS_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_ANSI_ESCAPE_RE = re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-~]')
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization / Bearer / Basic headers
    (re.compile(r'(?i)\b(Authorization\s*:\s*)(?:Bearer|Basic|Token)\s+[^\s,\'";]+'), r'\1[REDACTED]'),
    (re.compile(r'(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}'), r'\1 [REDACTED]'),
    (re.compile(r'(?i)\b(x-api-key|api-key)\s*:\s*[^\s,\'";]+'), r'\1: [REDACTED]'),
    # URL embedded user:pass@host
    (re.compile(r'(https?://)([^/\s:@]+):([^/\s@]+)@'), r'\1[REDACTED]@'),
    # Known token/key prefixes (GitHub, OpenAI, Anthropic, AWS, Google, Slack)
    (re.compile(r'\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{12,}\b'), '[REDACTED]'),
    (re.compile(r'\bgithub_pat_[A-Za-z0-9_]{16,}\b'), '[REDACTED]'),
    (re.compile(r'\bsk-(?:ant-|proj-)?[A-Za-z0-9._-]{16,}\b'), '[REDACTED]'),
    (re.compile(r'\bAIza[0-9A-Za-z_-]{20,}\b'), '[REDACTED]'),
    (re.compile(r'\bAKIA[0-9A-Z]{16}\b'), '[REDACTED]'),
    (re.compile(r'\bxox[baprs]-[0-9A-Za-z-]{12,}\b'), '[REDACTED]'),
    # Key-value secret assignments (env/query/config)
    (
        re.compile(
            r'(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|'
            r'secret[_-]?key|client[_-]?secret|private[_-]?key|password)\s*([=:])\s*'
            r'["\']?([^\s\'",;&}{]+)["\']?'
        ),
        r'\1\2[REDACTED]',
    ),
    (
        re.compile(r'(?i)(?<!\w)(token)\s*=\s*["\']?([^\s\'",;&}{]{6,})["\']?'),
        r'\1=[REDACTED]',
    ),
)


def redact_sensitive_text(text: str, *, max_chars: int = 2000) -> str:
    """Strip tracebacks, control sequences, and host secrets from user-facing error text."""
    if not isinstance(text, str):
        text = str(text)
    cleaned = _ANSI_ESCAPE_RE.sub('', text)
    cleaned = _CONTROL_CHARS_RE.sub('', cleaned)
    if 'Traceback (most recent call last):' in cleaned:
        lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
        # Keep only the final exception summary line rather than internal stack frames.
        cleaned = lines[-1] if lines else 'Internal error'
        cleaned = _TRACEBACK_RE.sub('', cleaned).strip() or 'Internal error'
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    cleaned = cleaned.strip()
    if max_chars > 0 and len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 3].rstrip() + '...'
    return cleaned


def sanitize_exception_message(exc: BaseException, *, fallback: str = 'Internal error') -> str:
    """Produce a safe, secret-redacted error message for an exception."""
    raw = str(exc).strip()
    if not raw:
        return f'{exc.__class__.__name__}: {fallback}'
    cleaned = redact_sensitive_text(raw)
    return cleaned or f'{exc.__class__.__name__}: {fallback}'


def resolve_repo_exclude_paths(
    repo_path: str,
    explicit_excludes: list[str] | None = None,
) -> list[str]:
    """Merge `.amc.yaml` `review.exclude_paths` with explicit exclude globs (order-preserving)."""
    repo_cfg = load_repo_config(repo_path)
    repo_review = repo_cfg.get('review') if isinstance(repo_cfg, dict) else {}
    repo_excludes = repo_review.get('exclude_paths', []) if isinstance(repo_review, dict) else []
    if not isinstance(repo_excludes, (list, tuple)):
        repo_excludes = []
    merged = [str(item) for item in repo_excludes if isinstance(item, str) and item.strip()]
    for item in explicit_excludes or []:
        if isinstance(item, str) and item.strip():
            merged.append(item)
    return list(dict.fromkeys(merged))


def collect_generated_paths(
    repo_path: str,
    *,
    artifacts: Any,
    worktrees: Any,
    db: Any,
) -> list[str]:
    """Collect deduplicated runtime/worktree/DB paths inside ``repo_path`` to exclude from snapshots."""
    repo = Path(repo_path).resolve()
    worktrees_root = artifacts.runtime_root / 'worktrees'
    if not worktrees_root.is_absolute():
        worktrees_root = repo / worktrees_root
    paths = [
        (artifacts.runtime_root / 'tasks').resolve(),
        worktrees_root.resolve(),
        worktrees._worktrees_root_for_repo(str(repo)).resolve(),
        *(p.resolve() for p in db.generated_paths()),
    ]
    excluded: list[str] = []
    seen: set[str] = set()
    for path in paths:
        try:
            rel = path.relative_to(repo).as_posix()
        except ValueError:
            continue
        if rel not in seen:
            seen.add(rel)
            excluded.append(rel)
    return excluded


def write_review_scope_artifact(
    artifacts: Any,
    task_id: str,
    *,
    include_paths: list[str] | None,
    exclude_paths: list[str],
    excluded_files: list[str],
    preset: str | None = None,
) -> None:
    """Persist ``context/review_scope.json`` when scope filters or presets are active."""
    if not (include_paths or exclude_paths or excluded_files or preset is not None):
        return
    scope: dict[str, Any] = {
        'include_paths': list(include_paths or []),
        'exclude_paths': list(exclude_paths),
        'excluded_files': list(excluded_files),
    }
    if preset is not None:
        scope['preset'] = preset
    artifacts.write_text(task_id, 'context/review_scope.json', json.dumps(scope))


def ingest_pr_task(
    *,
    mission: Any,
    artifacts: Any,
    repo_path: str,
    pr_url: str,
    pr_fetcher: Callable[[str], Any],
    backend: str,
    model: str | None,
    reasoning: str | None,
    language: str,
    review_focus: str,
    include_paths: list[str] | None = None,
    exclude_paths: list[str] | None = None,
) -> tuple[Task, list[str]]:
    """Fetch, filter, and persist a GitHub PR review task + context artifacts."""
    if not is_github_pr_url(pr_url):
        raise ValueError(f'Invalid GitHub PR URL: {pr_url}')

    pull_request = pr_fetcher(pr_url)
    changed_files, excluded_files = filter_review_paths(
        pull_request.changed_files,
        include_patterns=include_paths or (),
        exclude_patterns=exclude_paths or (),
    )
    if excluded_files:
        allowed = set(changed_files)
        pull_request = replace(
            pull_request,
            files=[item for item in pull_request.files if str(item.get('filename', '')).strip() in allowed],
            review_comments=[
                item for item in pull_request.review_comments
                if not item.get('path') or item['path'] in allowed
            ],
        )

    description = pull_request.to_description(review_focus=review_focus)
    raw_pr = pull_request.raw_pr
    task = mission.create_task(
        title=pull_request.task_title,
        repo_path=repo_path,
        description=description,
        source_type='pull_request',
        source_url=pr_url,
        backend=backend,
        model=model,
        reasoning=reasoning,
        language=language,
        review_focus=review_focus,
        pr_owner=pull_request.owner,
        pr_repo=pull_request.repo,
        pr_number=pull_request.pr_number,
        pr_head_ref=str(raw_pr.get('head', {}).get('ref') or '') or None,
        pr_head_sha=str(raw_pr.get('head', {}).get('sha') or '') or None,
        pr_base_ref=str(raw_pr.get('base', {}).get('ref') or '') or None,
        review_paths=changed_files,
    )

    pr_json_path = artifacts.write_text(task.id, 'context/pull_request.json', pull_request.to_json())
    pr_md_path = artifacts.write_text(task.id, 'context/pull_request.md', description)
    mission.append_event(
        task_id=task.id,
        kind='task.pull_request_ingested',
        payload={
            'source_url': pr_url,
            'artifact_paths': [pr_json_path, pr_md_path],
            'changed_files': len(changed_files),
            'excluded_files': list(excluded_files),
        },
    )
    return task, list(excluded_files)


def ingest_local_task(
    *,
    mission: Any,
    artifacts: Any,
    repo_path: str,
    base: str | None,
    backend: str,
    model: str | None,
    reasoning: str | None,
    language: str,
    review_focus: str,
    generated_paths: list[str],
    context: dict | None = None,
    include_paths: list[str] | None = None,
    exclude_paths: list[str] | None = None,
) -> tuple[Task, list[str]]:
    """Snapshot local changes and persist a local_diff review task + patch artifact."""
    local = build_local_review_source(
        repo_path,
        base=base,
        review_focus=review_focus,
        context=context,
        generated_paths=generated_paths,
        include_paths=include_paths,
        exclude_paths=exclude_paths,
    )
    task = mission.create_task(
        title=local.title,
        repo_path=repo_path,
        description=local.description,
        source_type='local_diff',
        source_url=None,
        backend=backend,
        model=model,
        reasoning=reasoning,
        language=language,
        review_focus=review_focus,
        pr_base_ref=local.base_branch,
        review_paths=local.changed_files,
        uncovered_submodules=local.uncovered_submodules,
        local_head_sha=local.head_sha,
        local_snapshot_sha=local.snapshot_sha,
    )
    diff_path = artifacts.write_text(task.id, 'context/local_diff.patch', local.diff_text)
    mission.append_event(
        task_id=task.id,
        kind='task.local_diff_ingested',
        payload={
            'base_branch': local.base_branch,
            'artifact_paths': [diff_path],
            'changed_files': len(local.changed_files),
            'uncovered_submodules': local.uncovered_submodules,
            'diff_size_bytes': len(local.diff_text.encode('utf-8')),
            'excluded_files': list(local.excluded_files),
        },
    )
    return task, list(local.excluded_files)


def finding_key(finding: ReviewFinding | StoredFinding) -> tuple[str, str, str, str, int | None]:
    return finding.path or '', finding.category, finding.summary, finding.severity, finding.line


def apply_review_policy(
    report: Any,
    *,
    fail_on: str | None,
    fail_on_new: bool,
    suppression_rules: list[SuppressionRule],
) -> Any:
    """Evaluate gate policy and suppressions against a ``ReviewReport`` without mutating findings."""
    statuses: dict[tuple[str, str, str, str, int | None], deque[str]] = defaultdict(deque)
    for status in report.finding_statuses:
        statuses[finding_key(status.finding)].append(status.status)
    findings = []
    for finding in report.findings:
        matching = statuses.get(finding_key(finding))
        findings.append({**finding.model_dump(), 'status': matching.popleft()} if matching else finding)
    findings.extend({**asdict(finding), 'status': 'unverified'} for finding in report.unverified_findings)
    policy = evaluate_policy(
        findings,
        fail_on=fail_on,
        fail_on_new=fail_on_new,
        suppression_rules=suppression_rules,
        verdict=report.verdict,
        has_error=report.error is not None,
    )
    report.policy = policy.to_dict()
    if fail_on is not None or fail_on_new or policy.suppressed_findings:
        report.passed = policy.gate_passed
    return report


def build_next_round_prior_findings(result: ReviewResult, disposition: Any) -> list[StoredFinding]:
    """Carry forward all unresolved findings (current round + retained unverified) to the next round."""
    next_prior: list[StoredFinding] = []
    seen_keys: set[tuple[str, int | None]] = set()
    for rf in result.findings:
        fp = compute_fingerprint(rf.path, rf.category, rf.summary)
        key = (fp, rf.line if (rf.line is not None and rf.line > 0) else None)
        sf = StoredFinding(
            severity=rf.severity,
            path=rf.path or '',
            line=rf.line,
            summary=rf.summary,
            fingerprint=fp,
            category=rf.category,
        )
        if key not in seen_keys:
            seen_keys.add(key)
            next_prior.append(sf)
    for uf in disposition.unverified_findings:
        uf_fp = uf.fingerprint or compute_fingerprint(uf.path, uf.category, uf.summary)
        uf_key = (uf_fp, uf.line if (uf.line is not None and uf.line > 0) else None)
        if uf_key not in seen_keys:
            seen_keys.add(uf_key)
            next_prior.append(uf)
    return next_prior


def build_final_report_summary(
    result_summary: str,
    disposition_note: str | None,
    uncovered_submodules: list[str],
) -> str:
    parts = [result_summary]
    if disposition_note:
        parts.append(disposition_note)
    if uncovered_submodules:
        parts.append(
            'Coverage warning: uncommitted changes inside git submodule(s) '
            f'({", ".join(uncovered_submodules)}) are not included in the parent snapshot and were not reviewed.'
        )
    return '\n\n'.join(part for part in parts if part).strip()


def task_was_scoped(artifacts: Any, task_id: str) -> bool:
    """Return True if ``task_id`` was filtered by include/exclude scope rules or a preset."""
    scope_file = artifacts.task_dir(task_id) / 'context' / 'review_scope.json'
    if not scope_file.is_file():
        return False
    try:
        data = json.loads(scope_file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    return bool(data.get('include_paths') or data.get('excluded_files') or data.get('preset'))


def load_prior_local_state(
    db: Any,
    artifacts: Any,
    repo: Path,
) -> tuple[str | None, list[StoredFinding]]:
    """Read prior local_diff SHA and open findings from SQLite (or read-only legacy store)."""
    resolved_repo = str(repo.resolve())
    local_tasks = []
    for t in db.list_tasks():
        if t.source_type != 'local_diff' or t.latest_review_result is None:
            continue
        try:
            task_repo = str(Path(t.repo_path).resolve()) if t.repo_path else ''
        except (OSError, ValueError):
            continue
        if task_repo == resolved_repo and not task_was_scoped(artifacts, t.id):
            local_tasks.append(t)

    if local_tasks:
        local_tasks.sort(key=lambda t: (t.updated_at, t.created_at), reverse=True)
        prev_task = local_tasks[0]
        prev_sha = prev_task.local_head_sha
        all_runs = db.list_runs(prev_task.id)
        completed_runs = [
            r
            for r in all_runs
            if r.status == 'completed'
            and r.review_revision
            and (
                r.review_result is None
                or r.review_result.verdict in {ReviewVerdict.CLEAR, ReviewVerdict.CONCERNS}
            )
        ]
        candidate_sha: str | None = None
        if completed_runs:
            candidate_sha = completed_runs[-1].review_revision
        elif not all_runs and prev_task.local_snapshot_sha:
            candidate_sha = prev_task.local_snapshot_sha
        if candidate_sha:
            check = run_text(
                ['git', 'cat-file', '-e', f'{candidate_sha}^{{commit}}'],
                cwd=resolved_repo,
                timeout=5,
            )
            if check.returncode == 0:
                prev_sha = candidate_sha
        open_statuses = {
            TrackedFindingStatus.NEW,
            TrackedFindingStatus.PERSISTENT,
            TrackedFindingStatus.UNVERIFIED,
            TrackedFindingStatus.LIKELY_FIXED,
        }
        tracked = [f for f in db.list_findings(prev_task.id) if f.status in open_statuses]
        stored = [
            StoredFinding(
                severity=f.severity,
                path=f.path or '',
                line=f.line,
                summary=f.title,
                fingerprint=f.fingerprint,
                category=f.category,
            )
            for f in tracked
        ]
        return prev_sha, stored

    legacy_dir = repo / ReviewHistoryStore.STORE_DIR
    if (legacy_dir / ReviewHistoryStore.HISTORY_FILE).is_file() or (
        legacy_dir / ReviewHistoryStore.LATEST_FILE
    ).is_file():
        legacy = ReviewHistoryStore(str(repo))
        return (
            legacy.get_last_reviewed_sha(mode='local_diff'),
            legacy.get_previous_findings(mode='local_diff'),
        )
    return None, []


def persist_sdk_review_state(
    db: Any,
    *,
    task: Task,
    result: ReviewResult,
    retained_findings: list[StoredFinding],
    likely_fixed_findings: list[StoredFinding] | None = None,
) -> None:
    """Persist task's final ReviewResult and tracked findings into SQLite."""
    with db.locked():
        fresh = db.get_task(task.id) or task
        fresh.latest_review_result = result
        fresh.updated_at = time.time()
        db.save_task(fresh)

        existing = db.list_findings(task.id)
        used_fps = {item.fingerprint for item in existing}
        now = fresh.updated_at
        to_save: list[TrackedFinding] = []
        if not existing and result.findings:
            for idx, finding in enumerate(result.findings):
                fp = compute_fingerprint(finding.path, finding.category, finding.summary)
                if fp in used_fps:
                    fp = f'{fp[:12]}-{idx}'
                used_fps.add(fp)
                to_save.append(
                    TrackedFinding(
                        task_id=task.id,
                        fingerprint=fp,
                        category=finding.category,
                        severity=finding.severity,
                        path=normalize_finding_path(finding.path),
                        line=finding.line if (finding.line is not None and finding.line > 0) else None,
                        title=finding.summary,
                        detail=finding.detail or finding.summary,
                        first_round=1,
                        last_round=1,
                        status=TrackedFindingStatus.NEW,
                        system_status=TrackedFindingStatus.NEW,
                        user_status=None,
                        created_at=now,
                        updated_at=now,
                    )
                )

        def _append_carried(items: list[StoredFinding], status: TrackedFindingStatus) -> None:
            for carried in items:
                fp = carried.fingerprint or compute_fingerprint(carried.path, carried.category, carried.summary)
                if fp in used_fps:
                    continue
                used_fps.add(fp)
                to_save.append(
                    TrackedFinding(
                        task_id=task.id,
                        fingerprint=fp,
                        category=carried.category,
                        severity=carried.severity,
                        path=normalize_finding_path(carried.path),
                        line=carried.line if (carried.line is not None and carried.line > 0) else None,
                        title=carried.summary,
                        detail=carried.summary,
                        first_round=1,
                        last_round=1,
                        status=status,
                        system_status=status,
                        user_status=None,
                        created_at=now,
                        updated_at=now,
                    )
                )

        _append_carried(retained_findings, TrackedFindingStatus.UNVERIFIED)
        _append_carried(likely_fixed_findings or [], TrackedFindingStatus.LIKELY_FIXED)
        if to_save:
            db.save_findings(to_save)


def prepare_inline_context(
    db: Any,
    worktrees: Any,
    contexts: Any,
    task: Task,
    *,
    language: str,
) -> tuple[Any, str, dict[str, object]]:
    """Compile context and build prompt for inline direct-API reviews with guaranteed worktree cleanup."""
    compile_started_at = time.perf_counter()
    if task.source_type == 'local_diff':
        branch_name, worktree_path, _ = worktrees.ensure_worktree(task)
        task.branch_name = branch_name
        task.worktree_path = worktree_path
        db.save_task(task)
        try:
            compiled = contexts.compile_task(task, worktree_path=worktree_path)
        finally:
            try:
                worktrees.cleanup_worktree(task)
            finally:
                task.branch_name = None
                task.worktree_path = None
                db.save_task(task)
    else:
        compiled = contexts.compile_task(task, worktree_path=task.repo_path)
    compile_context_ms = int((time.perf_counter() - compile_started_at) * 1000)

    prompt_started_at = time.perf_counter()
    prompt = contexts.build_prompt(task, compiled, language=language)
    prompt_build_ms = int((time.perf_counter() - prompt_started_at) * 1000)
    metrics: dict[str, object] = {
        'context_compile_ms': compile_context_ms,
        'prompt_build_ms': prompt_build_ms,
        'context_markdown_bytes': compiled.markdown_bytes,
        'context_json_bytes': compiled.json_bytes,
        'prompt_bytes': len(prompt.encode('utf-8')),
        'changed_file_count': len(task.review_paths),
        'patch_count': len(compiled.payload.get('review', {}).get('file_patches', []) or []),
        'candidate_file_count': len(compiled.payload.get('candidate_files', []) or []),
        'snippet_count': len(compiled.payload.get('related_snippets', []) or []),
        'top_level_entry_count': len(compiled.payload.get('repo', {}).get('top_level_entries', []) or []),
        'recent_commit_count': len(compiled.payload.get('repo', {}).get('recent_commits', []) or []),
    }
    return compiled, prompt, metrics


def persist_inline_review_run(
    db: Any,
    mission: Any,
    *,
    task: Task,
    backend_name: str,
    result: ReviewResult,
    response_text: str,
    metrics: dict[str, object],
    start_time: float,
) -> Run:
    """Persist Run, latest ReviewResult, TrackedFindings, and audit events for an inline review."""
    from agent_mission_control.services.review_result_service import ReviewResultService

    run = Run(
        task_id=task.id,
        backend=backend_name,
        round_index=len(db.list_runs(task.id)) + 1,
        review_revision=task.local_snapshot_sha or task.pr_head_sha,
        status='completed',
        review_result=result,
        metrics=metrics,
        started_at=start_time,
        ended_at=time.time(),
        exit_code=0,
    )
    db.save_run(run)
    task = db.get_task(task.id) or task
    runs = db.list_runs(task.id)
    task.last_run_id = run.id
    task.latest_review_result = ReviewResultService.latest_result(runs)
    task.updated_at = time.time()
    db.save_task(task)
    FindingTracker.sync_round(db=db, task=task, run=run, all_runs=runs)

    mission.append_event(
        task_id=task.id,
        run_id=run.id,
        kind='agent.text',
        payload={'text': response_text[:5000]},
    )
    mission.append_event(
        task_id=task.id,
        run_id=run.id,
        kind='review.result_extracted',
        payload={
            'verdict': result.verdict.value if hasattr(result.verdict, 'value') else str(result.verdict),
            'finding_count': result.finding_count,
            'parse_mode': result.parse_mode,
            'mode': 'direct_api',
        },
    )
    mission.append_event(
        task_id=task.id,
        run_id=run.id,
        kind='review.metrics_collected',
        payload={'stage': 'finish', **metrics},
    )
    mission.set_stage(task.id, status=TaskStatus.COMPLETED, stage='review_done')
    return run


def infer_review_focus(repo_path: str, base: str) -> str:
    """Auto-infer up to 3 review focus areas from recent commits and changed file paths."""
    result = run_text(
        ['git', 'log', '--oneline', '-10', f'{base}..HEAD'],
        cwd=repo_path,
        timeout=10,
    )
    if result.returncode != 0:
        return ''

    messages = result.stdout.lower()
    focus_parts: list[str] = []
    if 'security' in messages or 'auth' in messages or 'token' in messages:
        focus_parts.append('security')
    if 'perf' in messages or 'optim' in messages or 'speed' in messages:
        focus_parts.append('performance')
    if 'fix' in messages or 'bug' in messages or 'patch' in messages:
        focus_parts.append('correctness')
    if 'refactor' in messages:
        focus_parts.append('maintainability')
    if 'test' in messages:
        focus_parts.append('test coverage')

    file_result = run_text(
        ['git', 'diff', '--name-only', f'{base}..HEAD'],
        cwd=repo_path,
        timeout=10,
    )
    if file_result.returncode == 0:
        files = file_result.stdout.lower()
        if 'test' in files and 'test' not in ' '.join(focus_parts):
            focus_parts.append('test quality')
        if 'migration' in files or 'schema' in files:
            focus_parts.append('data integrity')
        if 'api' in files or 'route' in files:
            focus_parts.append('API design')

    return ', '.join(focus_parts[:3]) if focus_parts else ''


def build_frozen_round_plan(
    *,
    task: Task,
    candidate_base: str | None,
    selected_base: str | None,
    base_reason: str,
    backend_name: str,
    explicit_backend: str | None,
    is_incremental: bool,
    previous_sha: str | None,
    previous_findings: list[StoredFinding],
) -> RoundPlan:
    """Freeze the immutable RoundPlan before dispatching any review round."""
    return RoundPlan(
        candidate_base=candidate_base,
        selected_base=task.pr_base_ref or selected_base,
        base_reason=base_reason,
        target_revision=task.local_snapshot_sha or task.pr_head_sha,
        changed_files=tuple(task.review_paths),
        selected_backend=backend_name,
        selection_reason='explicit' if explicit_backend else 'configured_default',
        incremental_active=is_incremental,
        prior_baseline_sha=previous_sha,
        prior_finding_count=len(previous_findings),
        uncovered_submodules=tuple(task.uncovered_submodules),
    )


def reconcile_round_outcome(
    *,
    repo_path: str,
    task: Task | None,
    round_plan: RoundPlan,
    result: ReviewResult,
    reconcile_incremental: bool,
    prior_findings: list[StoredFinding],
    prior_sha: str | None,
    rounds_executed: int,
    max_rounds: int,
    continuation_policy: str,
) -> tuple[RoundDisposition, ContinuationDecision, str | None]:
    """Compute round disposition and continuation decision against prior baseline."""
    target_rev = (task.local_snapshot_sha or task.pr_head_sha) if task else round_plan.target_revision
    diff_state = (
        diff_modified_ranges(repo_path, prior_sha, target_rev)
        if (reconcile_incremental and prior_findings and prior_sha and target_rev and prior_sha != target_rev)
        else None
    )
    disposition = compute_round_disposition(
        result,
        is_incremental=reconcile_incremental,
        previous_findings=prior_findings,
        diff_state=diff_state,
    )
    continuation = evaluate_continuation(
        disposition=disposition,
        rounds_executed=rounds_executed,
        max_rounds=max_rounds,
        has_error=False,
        policy=continuation_policy,
    )
    return disposition, continuation, target_rev


def execute_inline_review(
    *,
    repo_path: str,
    pr_url: str | None,
    base: str | None,
    review_focus: str,
    context: dict | None,
    bounded_timeout: float,
    start_time: float,
    language: str,
    backend_name: str,
    db: Any,
    mission: Any,
    execution: Any,
    worktrees: Any,
    contexts: Any,
    create_task_fn: Callable[..., Task],
    detect_branch_fn: Callable[[str], str],
    infer_focus_fn: Callable[[str, str], str],
    report_cls: type[Any],
) -> Any:
    """Execute one-shot direct-API inline review with lease discipline and sanitized errors."""
    from agent_mission_control.adapters.direct_api_adapter import (
        DirectAPIAdapter,
        resolve_direct_api_config,
    )
    from agent_mission_control.services.review_result_service import ReviewResultService

    try:
        if not isinstance(repo_path, str) or '\x00' in repo_path:
            raise ValueError('invalid repo_path')
        repo = Path(repo_path).resolve()
    except (OSError, ValueError) as exc:
        return report_cls(
            task_id='',
            verdict=ReviewVerdict.FAILED,
            passed=False,
            error={
                'code': 'create_failed',
                'message': sanitize_exception_message(exc),
                'recoverable': False,
            },
        )

    api_config = resolve_direct_api_config(load_repo_config(str(repo)))
    if not api_config.is_valid():
        return report_cls(
            task_id='',
            verdict=ReviewVerdict.FAILED,
            passed=False,
            error={
                'code': 'config_error',
                'message': (
                    'Direct API config incomplete. Need base_url, api_key, and model. '
                    'Configure in ~/.codex/config.toml or ~/.config/amc/config.yaml '
                    '(backend.direct_api section).'
                ),
                'recoverable': False,
            },
        )

    inferred_focus = review_focus
    try:
        if not review_focus and not pr_url:
            inferred_focus = infer_focus_fn(str(repo), base or detect_branch_fn(str(repo)))
        task = create_task_fn(
            repo_path,
            pr_url=pr_url,
            base=base,
            review_focus=inferred_focus,
            context=context,
        )
    except Exception as exc:
        return report_cls(
            task_id='',
            verdict=ReviewVerdict.FAILED,
            passed=False,
            error={
                'code': 'create_failed',
                'message': sanitize_exception_message(exc),
                'recoverable': False,
            },
        )

    reserved = False
    if hasattr(execution, 'try_reserve_task'):
        reserved = execution.try_reserve_task(task.id, 'inline_review')
        if not reserved:
            return report_cls(
                task_id=task.id,
                verdict=ReviewVerdict.FAILED,
                passed=False,
                error={
                    'code': 'task_busy',
                    'message': 'Task is currently busy with another active operation.',
                    'recoverable': True,
                },
            )

    try:
        try:
            _compiled, prompt, metrics = prepare_inline_context(
                db, worktrees, contexts, task, language=language,
            )
        except Exception as exc:
            return report_cls(
                task_id=task.id,
                verdict=ReviewVerdict.FAILED,
                passed=False,
                error={
                    'code': 'compile_failed',
                    'message': sanitize_exception_message(exc),
                    'recoverable': False,
                },
            )

        mission.append_event(
            task_id=task.id,
            kind='review.metrics_collected',
            payload={'stage': 'prepare', **metrics},
        )

        try:
            api_config.timeout = bounded_timeout
            adapter = DirectAPIAdapter(api_config)
            llm_started_at = time.perf_counter()
            response_text = adapter.call_llm(prompt)
            metrics['llm_wall_time_ms'] = int((time.perf_counter() - llm_started_at) * 1000)
            metrics['response_text_bytes'] = len(response_text.encode('utf-8'))
        except Exception as exc:
            return report_cls(
                task_id=task.id,
                verdict=ReviewVerdict.FAILED,
                passed=False,
                duration_sec=time.time() - start_time,
                error={
                    'code': 'api_error',
                    'message': sanitize_exception_message(exc),
                    'recoverable': True,
                },
                metrics=metrics,
            )

        if not response_text.strip():
            return report_cls(
                task_id=task.id,
                verdict=ReviewVerdict.INCONCLUSIVE,
                passed=False,
                duration_sec=time.time() - start_time,
                error={
                    'code': 'empty_response',
                    'message': 'LLM returned empty response',
                    'recoverable': True,
                },
                metrics=metrics,
            )

        parse_started_at = time.perf_counter()
        result = ReviewResultService.parse_raw_text(response_text, language=language)
        metrics['parse_result_ms'] = int((time.perf_counter() - parse_started_at) * 1000)
        metrics['round_duration_ms'] = int((time.time() - start_time) * 1000)

        persist_inline_review_run(
            db,
            mission,
            task=task,
            backend_name=backend_name,
            result=result,
            response_text=response_text,
            metrics=metrics,
            start_time=start_time,
        )

        return report_cls(
            task_id=task.id,
            verdict=result.verdict,
            passed=result.verdict == ReviewVerdict.CLEAR,
            findings=result.findings,
            finding_count=result.finding_count,
            severity_counts=result.severity_counts,
            summary=result.summary,
            rounds_executed=1,
            duration_sec=time.time() - start_time,
            can_continue=False,
            inferred_focus=inferred_focus,
            metrics=metrics,
        )
    finally:
        if reserved:
            try:
                execution.release_task(task.id, 'inline_review')
            except Exception:
                pass
