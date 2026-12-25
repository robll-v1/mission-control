"""
ReviewEngine — High-level SDK for Agent Skill integration.

Usage:
    from agent_mission_control.sdk import ReviewEngine

    engine = ReviewEngine()
    result = engine.review("/path/to/repo", pr_url="https://github.com/.../pull/123")
    print(result.verdict, result.findings)
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from agent_mission_control.adapters import AVAILABLE_BACKENDS, get_adapter
from agent_mission_control.core.config import UNSET, _UnsetType, load_repo_config, resolve_backend_config
from agent_mission_control.core.context_compiler import ContextCompiler
from agent_mission_control.core.db import Database
from agent_mission_control.core.execution import ExecutionService
from agent_mission_control.core.finding_tracker import FindingTracker
from agent_mission_control.core.gate_policy import (
    SuppressionRule,
    load_effective_fail_on,
    load_suppression_rules,
)
from agent_mission_control.core.github_ingest import fetch_pull_request, is_github_pr_url
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import (
    Event,
    ReviewFinding,
    ReviewResult,
    ReviewVerdict,
    Run,
    Task,
    TaskStatus,
    TrackedFinding,
)
from agent_mission_control.core.paths import (
    get_db_path,
    get_runtime_dir,
    get_worktrees_dir,
    maybe_import_legacy_db,
)
from agent_mission_control.core.presets import merge_preset_options, resolve_preset
from agent_mission_control.core.proc import run_text
from agent_mission_control.core.round_plan import (
    ContinuationDecision,
    RoundDisposition,
    RoundPlan,
)
from agent_mission_control.core.validation import ValidationService
from agent_mission_control.core.worktree import WorktreeManager
from agent_mission_control.services._sdk_helpers import (
    apply_review_policy,
    build_final_report_summary,
    build_frozen_round_plan,
    build_next_round_prior_findings,
    collect_generated_paths,
    execute_inline_review,
    finding_key as _finding_key,
    infer_review_focus,
    ingest_local_task,
    ingest_pr_task,
    load_prior_local_state,
    persist_sdk_review_state,
    reconcile_round_outcome,
    resolve_repo_exclude_paths,
    sanitize_exception_message,
    task_was_scoped,
    write_review_scope_artifact,
)
from agent_mission_control.services.artifact_store import ArtifactStore
from agent_mission_control.services.local_review_service import (
    get_commit_messages,
    get_local_changed_files,
    get_local_diff,
    resolve_base_branch,
)
from agent_mission_control.services.review_history import (
    FindingStatus,
    ReviewHistoryStore,
    ReviewRecord,
    StoredFinding,
)
from agent_mission_control.services.review_result_service import ReviewResultService

_sleep = time.sleep


@dataclass
class ReviewReport:
    """Structured output from a complete review session."""
    task_id: str
    verdict: ReviewVerdict
    passed: bool
    findings: list[ReviewFinding] = field(default_factory=list)
    finding_count: int = 0
    severity_counts: dict[str, int] = field(default_factory=dict)
    summary: str = ''
    rounds_executed: int = 0
    duration_sec: float = 0.0
    can_continue: bool = False
    error: dict | None = None
    # Incremental review fields
    finding_statuses: list[FindingStatus] = field(default_factory=list)
    resolved_findings: list[StoredFinding] = field(default_factory=list)
    unverified_findings: list[StoredFinding] = field(default_factory=list)
    likely_fixed_findings: list[StoredFinding] = field(default_factory=list)
    is_incremental: bool = False
    previous_sha: str | None = None
    inferred_focus: str = ''
    metrics: dict[str, object] = field(default_factory=dict)
    # Decoupled round-plan / disposition / continuation contracts
    raw_verdict: ReviewVerdict | None = None
    round_plan: RoundPlan | None = None
    disposition: RoundDisposition | None = None
    continuation: ContinuationDecision | None = None
    uncovered_submodules: list[str] = field(default_factory=list)
    excluded_files: list[str] = field(default_factory=list)
    policy: dict | None = None


def _apply_review_policy(
    report: ReviewReport,
    *,
    fail_on: str | None,
    fail_on_new: bool,
    suppression_rules: list[SuppressionRule],
) -> ReviewReport:
    return apply_review_policy(
        report,
        fail_on=fail_on,
        fail_on_new=fail_on_new,
        suppression_rules=suppression_rules,
    )


def _validate_positive_timeout(timeout_sec: float) -> float:
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
        raise ValueError('timeout_sec must be a positive number')
    value = float(timeout_sec)
    if not math.isfinite(value) or value <= 0:
        raise ValueError('timeout_sec must be a positive number')
    return value


class ReviewEngine:
    """High-level SDK wrapping mission-control's core engine.

    Provides a clean interface for:
    - Creating review tasks (PR or local-diff mode)
    - Starting and monitoring review rounds
    - Extracting structured findings
    - One-shot review convenience method
    """

    def __init__(
        self,
        *,
        db_path: str | None = None,
        runtime_root: str | None = None,
        worktrees_root: str | None = None,
        language: str = 'en',
        backend: str | None = None,
        model: str | None = None,
        reasoning: str | None = None,
    ):
        self.language = language
        self._explicit_backend = backend
        self._explicit_model = model
        self._explicit_reasoning = reasoning
        initial = self._resolve_review_config('.')
        self.backend_name = str(initial['backend'])
        self.model = initial['model']
        self.reasoning = initial['variant']
        self._last_excluded_files: list[str] = []

        if db_path is None:
            maybe_import_legacy_db()
            resolved_db_path = str(get_db_path())
        else:
            resolved_db_path = db_path
        if runtime_root is None:
            resolved_runtime_root = str(get_runtime_dir())
            resolved_worktrees_root = worktrees_root if worktrees_root is not None else str(get_worktrees_dir())
        else:
            resolved_runtime_root = runtime_root
            resolved_worktrees_root = worktrees_root

        self._db = Database(resolved_db_path)
        self._engine = MissionEngine(self._db)
        if self.backend_name == 'direct_api':
            self._adapters = {}
        else:
            self._adapters = {
                self.backend_name: get_adapter(
                    self.backend_name,
                    model=self.model,
                    variant=self.reasoning,
                    reasoning=self.reasoning,
                )
            }
        self._worktrees = WorktreeManager(resolved_runtime_root, worktrees_root=resolved_worktrees_root)
        self._artifacts = ArtifactStore(resolved_runtime_root)
        self._contexts = ContextCompiler(self._artifacts)
        self._execution = ExecutionService(
            db=self._db,
            mission=self._engine,
            adapters=self._adapters,
            worktrees=self._worktrees,
            artifacts=self._artifacts,
            contexts=self._contexts,
            default_backend=self._explicit_backend,
            default_model=self._explicit_model,
            default_reasoning=self._explicit_reasoning,
            adapter_factory=self._make_adapter,
        )
        self._validation = ValidationService(
            db=self._db,
            mission=self._engine,
            artifacts=self._artifacts,
        )

    def close(self) -> None:
        """Close the underlying SQLite database connection cleanly."""
        self._db.close()

    def __enter__(self) -> ReviewEngine:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _make_adapter(
        self,
        name: str,
        *,
        model: str | None = None,
        variant: str | None = None,
        reasoning: str | None = None,
        _resolved: bool = False,
    ):
        if _resolved:
            return get_adapter(name, model=model, variant=variant, reasoning=reasoning)
        matches_explicit = self._explicit_backend is None or self._explicit_backend == name
        eff_model = (self._explicit_model or model) if matches_explicit else model
        eff_reasoning = (
            (self._explicit_reasoning if self._explicit_reasoning is not None else (reasoning if reasoning is not None else variant))
            if matches_explicit
            else (reasoning if reasoning is not None else variant)
        )
        return get_adapter(name, model=eff_model, variant=eff_reasoning, reasoning=eff_reasoning)

    def _resolve_model(self, repo_path: str = '.') -> str | None:
        """Resolve the model from env var or merged config."""
        return self._resolve_review_config(repo_path)['model']

    def _resolve_review_config(self, repo_path: str, *, backend: str | None = None) -> dict:
        return resolve_backend_config(
            repo_path,
            backend=backend if backend is not None else self._explicit_backend,
            model=self._explicit_model,
            reasoning=self._explicit_reasoning,
        )

    # ------------------------------------------------------------------
    # Task creation
    # ------------------------------------------------------------------

    def create_task(
        self,
        repo_path: str,
        *,
        pr_url: str | None = None,
        base: str | None = None,
        review_focus: str = '',
        context: dict | None = None,
        include_paths: list[str] | None = None,
        exclude_paths: list[str] | None = None,
        preset: str | None = None,
    ) -> Task:
        """Create a review task (PR mode if ``pr_url`` is provided, else local-diff mode)."""
        self._last_excluded_files = []
        repo = Path(repo_path).resolve()
        if not repo.exists():
            raise ValueError(f'repo_path does not exist: {repo_path}')

        resolved = self._resolve_review_config(str(repo))
        self.backend_name = str(resolved['backend'])
        self.model = resolved['model']

        if preset is not None:
            resolved_preset = resolve_preset(preset, repo_path=str(repo))
            review_focus, include_paths, exclude_paths = merge_preset_options(
                resolved_preset,
                review_focus=review_focus,
                include_paths=include_paths,
                exclude_paths=exclude_paths,
            )
            preset = resolved_preset.name
        else:
            preset = None

        effective_excludes = resolve_repo_exclude_paths(str(repo), exclude_paths)
        if pr_url:
            task = self._create_pr_task(str(repo), pr_url, review_focus, include_paths, effective_excludes)
        else:
            task = self._create_local_task(str(repo), base, review_focus, context, include_paths, effective_excludes)

        write_review_scope_artifact(
            self._artifacts,
            task.id,
            include_paths=include_paths,
            exclude_paths=effective_excludes,
            excluded_files=self._last_excluded_files,
            preset=preset,
        )
        return task

    def _create_pr_task(
        self,
        repo_path: str,
        pr_url: str,
        review_focus: str,
        include_paths=None,
        exclude_paths=None,
    ) -> Task:
        """Create task from a GitHub PR URL."""
        task, excluded = ingest_pr_task(
            mission=self._engine,
            artifacts=self._artifacts,
            repo_path=repo_path,
            pr_url=pr_url,
            pr_fetcher=fetch_pull_request,
            backend=self.backend_name,
            model=self._explicit_model,
            reasoning=self._explicit_reasoning,
            language=self.language,
            review_focus=review_focus,
            include_paths=include_paths,
            exclude_paths=exclude_paths,
        )
        self._last_excluded_files = excluded
        return task

    def _create_local_task(
        self,
        repo_path: str,
        base: str | None,
        review_focus: str,
        context: dict | None,
        include_paths=None,
        exclude_paths=None,
    ) -> Task:
        """Create task from local git diff (no PR URL needed)."""
        task, excluded = ingest_local_task(
            mission=self._engine,
            artifacts=self._artifacts,
            repo_path=repo_path,
            base=base,
            backend=self.backend_name,
            model=self._explicit_model,
            reasoning=self._explicit_reasoning,
            language=self.language,
            review_focus=review_focus,
            context=context,
            generated_paths=self._generated_paths_for_repo(repo_path),
            include_paths=include_paths,
            exclude_paths=exclude_paths,
        )
        self._last_excluded_files = excluded
        return task

    # ------------------------------------------------------------------
    # Review execution
    # ------------------------------------------------------------------

    def start_review(
        self,
        task_id: str,
        *,
        prompt: str | None = None,
        review_note: str | None = None,
        backend: str | None | _UnsetType = UNSET,
        model: str | None | _UnsetType = UNSET,
        reasoning: str | None | _UnsetType = UNSET,
        language: str | None = None,
    ) -> Run:
        """Start a review round. Returns immediately; review runs in background thread."""
        return self._execution.start_task(
            task_id,
            prompt=prompt,
            review_note=review_note,
            backend=backend,
            model=model,
            reasoning=reasoning,
            language=language if language is not None else self.language,
        )

    def _require_task(self, task_id: str) -> Task:
        task = self._db.get_task(task_id)
        if task is None:
            raise KeyError(f'task not found: {task_id}')
        return ReviewResultService.backfill_task(db=self._db, task=task)

    def poll_status(self, task_id: str) -> dict:
        """Get current task status and progress."""
        task = self._require_task(task_id)
        events = self._db.list_events(task_id)
        runs = self._db.list_runs(task_id)
        latest_event = events[-1] if events else None
        return {
            'task_id': task_id,
            'status': task.status,
            'stage': task.current_stage,
            'rounds': len(runs),
            'latest_event': latest_event.kind if latest_event else None,
            'verdict': task.latest_review_result.verdict if task.latest_review_result else None,
            'finding_count': task.latest_review_result.finding_count if task.latest_review_result else 0,
        }

    def wait_for_completion(
        self,
        task_id: str,
        *,
        timeout_sec: float = 600,
        poll_interval: float = 2.0,
    ) -> Task:
        """Block until task reaches a terminal state or timeout."""
        if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)) or not math.isfinite(timeout_sec) or timeout_sec < 0:
            raise ValueError('timeout_sec must be a non-negative finite number')
        if isinstance(poll_interval, bool) or not isinstance(poll_interval, (int, float)) or not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError('poll_interval must be a positive finite number')

        terminal_states = {
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.ABORTED,
            TaskStatus.WAITING_HUMAN,
        }
        deadline = time.monotonic() + float(timeout_sec)

        while True:
            task = self._require_task(task_id)
            if task.status in terminal_states and not self._execution.is_active(task_id):
                return task
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            _sleep(min(float(poll_interval), remaining))

        raise TimeoutError(f'Task {task_id} did not complete within {timeout_sec}s')

    def get_findings(self, task_id: str) -> list[ReviewFinding]:
        """Get structured findings from latest completed round."""
        task = self._require_task(task_id)
        return task.latest_review_result.findings if task.latest_review_result else []

    def get_tracked_findings(self, task_id: str) -> list[TrackedFinding]:
        """Get first-class cross-round findings stored in SQLite for a task."""
        self._require_task(task_id)
        return self._db.list_findings(task_id)

    def update_finding_status(self, task_id: str, finding_id: str, action: str) -> TrackedFinding:
        """Apply a user status action ('resolve', 'dismiss', or 'reopen') to a tracked finding."""
        self._require_task(task_id)
        return FindingTracker.set_user_status(
            db=self._db,
            task_id=task_id,
            finding_id=finding_id,
            action=action,
        )

    def get_result(self, task_id: str) -> ReviewResult | None:
        """Get full ReviewResult from latest round."""
        task = self._require_task(task_id)
        return task.latest_review_result

    def stream_events(self, task_id: str, *, since_seq: int = 0) -> Iterator[Event]:
        """Yield events for a task since a given sequence number."""
        for event in self._db.list_events(task_id):
            if event.seq > since_seq:
                yield event

    def abort(self, task_id: str) -> bool:
        """Abort an active review."""
        return self._execution.abort_task(task_id)

    def _safe_abort(self, task_id: str) -> None:
        try:
            self.abort(task_id)
        except Exception:
            pass

    def validate(self, task_id: str, *, mode: str = 'standard') -> dict:
        """Run validation checks (build, test, lint)."""
        self._validation.start_validation(task_id, mode=mode)
        task = self.wait_for_completion(task_id, timeout_sec=300)
        checks = self._db.list_check_runs(task_id)
        return {
            'task_id': task_id,
            'status': task.status,
            'checks': [
                {
                    'name': c.name,
                    'status': c.status,
                    'exit_code': c.exit_code,
                    'duration_sec': c.duration_sec,
                }
                for c in checks
            ],
            'all_passed': all(c.status == 'passed' for c in checks),
        }

    def cleanup(self, task_id: str) -> dict:
        """Clean up worktree and resources for a task."""
        return self._execution.cleanup_task_worktree(task_id, reason='sdk_cleanup')

    # ------------------------------------------------------------------
    # Convenience: one-shot review
    # ------------------------------------------------------------------

    def review(
        self,
        repo_path: str,
        *,
        pr_url: str | None = None,
        base: str | None = None,
        review_focus: str = '',
        context: dict | None = None,
        max_rounds: int = 1,
        timeout_sec: float = 600,
        incremental: bool = True,
        continuation_policy: str = 'stop_on_aggregate_clear',
        include_paths: list[str] | None = None,
        exclude_paths: list[str] | None = None,
        preset: str | None = None,
        fail_on: str | None = None,
        fail_on_new: bool = False,
    ) -> ReviewReport:
        """One-shot review: freeze RoundPlan -> execute -> reconcile disposition -> evaluate continuation."""
        start_time = time.time()
        try:
            if not isinstance(repo_path, str) or '\x00' in repo_path:
                raise ValueError('invalid repo_path')
            repo = Path(repo_path).resolve()
        except (OSError, ValueError) as exc:
            return _apply_review_policy(
                ReviewReport(
                    task_id='',
                    verdict=ReviewVerdict.FAILED,
                    passed=False,
                    error={'code': 'create_failed', 'message': sanitize_exception_message(exc), 'recoverable': False},
                ),
                fail_on=load_effective_fail_on(None, cli_fail_on=fail_on),
                fail_on_new=fail_on_new,
                suppression_rules=load_suppression_rules(None),
            )

        def finish_report(**fields) -> ReviewReport:
            return _apply_review_policy(
                ReviewReport(**fields),
                fail_on=load_effective_fail_on(str(repo), cli_fail_on=fail_on),
                fail_on_new=fail_on_new,
                suppression_rules=load_suppression_rules(str(repo)),
            )

        if isinstance(max_rounds, bool) or not isinstance(max_rounds, int) or max_rounds < 1:
            return finish_report(
                task_id='',
                verdict=ReviewVerdict.FAILED,
                passed=False,
                error={'code': 'invalid_arguments', 'message': 'max_rounds must be an integer >= 1', 'recoverable': False},
            )
        try:
            bounded_timeout = _validate_positive_timeout(timeout_sec)
        except ValueError as exc:
            return finish_report(
                task_id='',
                verdict=ReviewVerdict.FAILED,
                passed=False,
                error={'code': 'invalid_arguments', 'message': str(exc), 'recoverable': False},
            )

        resolved = self._resolve_review_config(str(repo))
        self.backend_name = str(resolved['backend'])
        self.model = resolved['model']

        candidate_base = base
        previous_sha: str | None = None
        previous_findings: list[StoredFinding] = []
        is_incremental = False
        has_explicit_scope = bool(include_paths or exclude_paths or preset)
        base_reason = 'pull_request' if pr_url else ('explicit_base' if base else 'auto_detected_branch')
        if incremental and not pr_url and not has_explicit_scope:
            previous_sha, previous_findings = self._load_prior_local_state(repo)
            if previous_sha:
                is_incremental = True
                base = previous_sha
                base_reason = 'incremental_prior_baseline'

        inferred_focus = review_focus
        if not review_focus and not preset and not pr_url:
            inferred_focus = self._infer_review_focus(str(repo), base or 'main')

        try:
            task = self.create_task(
                repo_path,
                pr_url=pr_url,
                base=base,
                review_focus=inferred_focus,
                context=context,
                include_paths=include_paths,
                exclude_paths=exclude_paths,
                preset=preset,
            )
        except Exception as exc:
            return finish_report(
                task_id='',
                verdict=ReviewVerdict.FAILED,
                passed=False,
                error={'code': 'create_failed', 'message': sanitize_exception_message(exc), 'recoverable': False},
                excluded_files=list(getattr(self, '_last_excluded_files', [])),
            )

        if self._last_excluded_files:
            is_incremental = False
            previous_sha = None
            previous_findings = []
            base_reason = 'pull_request' if pr_url else ('explicit_base' if candidate_base else 'auto_detected_branch')

        round_plan = build_frozen_round_plan(
            task=task,
            candidate_base=candidate_base,
            selected_base=base,
            base_reason=base_reason,
            backend_name=self.backend_name,
            explicit_backend=self._explicit_backend,
            is_incremental=is_incremental,
            previous_sha=previous_sha,
            previous_findings=previous_findings,
        )
        self._engine.append_event(task_id=task.id, kind='review.plan_frozen', payload=round_plan.to_dict())

        rounds_executed = 0
        result: ReviewResult | None = None
        disposition: RoundDisposition | None = None
        continuation: ContinuationDecision | None = None
        round_prior_findings = list(previous_findings)
        round_prior_sha = previous_sha
        round_reconcile = bool(is_incremental and previous_findings)

        for round_idx in range(max_rounds):
            try:
                self.start_review(task.id)
                task = self.wait_for_completion(task.id, timeout_sec=bounded_timeout)
                rounds_executed += 1
            except TimeoutError:
                self._safe_abort(task.id)
                return finish_report(
                    task_id=task.id,
                    verdict=ReviewVerdict.FAILED,
                    passed=False,
                    rounds_executed=rounds_executed,
                    duration_sec=time.time() - start_time,
                    error={
                        'code': 'timeout',
                        'message': f'Round {round_idx + 1} timed out after {bounded_timeout:g}s',
                        'recoverable': True,
                    },
                    round_plan=round_plan,
                    excluded_files=list(self._last_excluded_files),
                )
            except KeyboardInterrupt:
                self._safe_abort(task.id)
                raise
            except Exception as exc:
                if self._execution.is_active(task.id):
                    self._safe_abort(task.id)
                return finish_report(
                    task_id=task.id,
                    verdict=ReviewVerdict.FAILED,
                    passed=False,
                    rounds_executed=rounds_executed,
                    duration_sec=time.time() - start_time,
                    error={'code': 'execution_error', 'message': sanitize_exception_message(exc), 'recoverable': False},
                    round_plan=round_plan,
                    excluded_files=list(self._last_excluded_files),
                )

            result = self.get_result(task.id)
            if result is None:
                break

            disposition, continuation, target_rev = reconcile_round_outcome(
                repo_path=str(repo),
                task=task,
                round_plan=round_plan,
                result=result,
                reconcile_incremental=round_reconcile,
                prior_findings=round_prior_findings,
                prior_sha=round_prior_sha,
                rounds_executed=rounds_executed,
                max_rounds=max_rounds,
                continuation_policy=continuation_policy,
            )
            if not continuation.should_continue:
                break

            round_prior_findings = build_next_round_prior_findings(result, disposition)
            round_prior_sha = target_rev
            round_reconcile = bool(round_prior_findings)

        if result is None:
            result = self.get_result(task.id)
        if result is None:
            return finish_report(
                task_id=task.id,
                verdict=ReviewVerdict.INCONCLUSIVE,
                passed=False,
                rounds_executed=rounds_executed,
                duration_sec=time.time() - start_time,
                error={'code': 'no_result', 'message': 'Review completed but no result extracted', 'recoverable': True},
                round_plan=round_plan,
                excluded_files=list(self._last_excluded_files),
            )

        if disposition is None or continuation is None:
            disposition, continuation, _ = reconcile_round_outcome(
                repo_path=str(repo),
                task=task,
                round_plan=round_plan,
                result=result,
                reconcile_incremental=is_incremental,
                prior_findings=previous_findings,
                prior_sha=previous_sha,
                rounds_executed=rounds_executed,
                max_rounds=max_rounds,
                continuation_policy=continuation_policy,
            )

        latest_runs = self._db.list_runs(task.id)
        latest_run = latest_runs[-1] if latest_runs else None
        metrics: dict[str, object] = dict(latest_run.metrics) if latest_run and latest_run.metrics else {}
        unverified_findings = list(disposition.unverified_findings)
        likely_fixed_findings = list(disposition.likely_fixed_findings)
        fresh_task_for_cov = self._db.get_task(task.id) or task
        uncovered_submodules = list(fresh_task_for_cov.uncovered_submodules)

        self._persist_sdk_review_state(
            task=task,
            result=result,
            retained_findings=unverified_findings,
            likely_fixed_findings=likely_fixed_findings,
        )

        return finish_report(
            task_id=task.id,
            verdict=disposition.aggregate_verdict,
            passed=disposition.passed,
            findings=result.findings,
            finding_count=result.finding_count + len(unverified_findings),
            severity_counts=dict(disposition.severity_counts),
            summary=build_final_report_summary(result.summary, disposition.summary_note, uncovered_submodules),
            rounds_executed=rounds_executed,
            duration_sec=time.time() - start_time,
            can_continue=not disposition.passed and rounds_executed < max_rounds,
            finding_statuses=list(disposition.all_statuses),
            resolved_findings=[],
            unverified_findings=unverified_findings,
            likely_fixed_findings=likely_fixed_findings,
            is_incremental=is_incremental,
            previous_sha=previous_sha,
            inferred_focus=inferred_focus,
            metrics=metrics,
            raw_verdict=disposition.raw_verdict,
            round_plan=round_plan,
            disposition=disposition,
            continuation=continuation,
            uncovered_submodules=uncovered_submodules,
            excluded_files=list(self._last_excluded_files),
        )

    # ------------------------------------------------------------------
    # Inline review (direct LLM API — no subprocess)
    # ------------------------------------------------------------------

    def review_inline(
        self,
        repo_path: str,
        *,
        pr_url: str | None = None,
        base: str | None = None,
        review_focus: str = '',
        context: dict | None = None,
        timeout_sec: float = 300,
    ) -> ReviewReport:
        """One-shot review using direct LLM API call (no agent subprocess)."""
        start_time = time.time()
        try:
            bounded_timeout = _validate_positive_timeout(timeout_sec)
        except ValueError as exc:
            return ReviewReport(
                task_id='',
                verdict=ReviewVerdict.FAILED,
                passed=False,
                error={'code': 'invalid_arguments', 'message': str(exc), 'recoverable': False},
            )
        return execute_inline_review(
            repo_path=repo_path,
            pr_url=pr_url,
            base=base,
            review_focus=review_focus,
            context=context,
            bounded_timeout=bounded_timeout,
            start_time=start_time,
            language=self.language,
            backend_name=self.backend_name,
            db=self._db,
            mission=self._engine,
            execution=self._execution,
            worktrees=self._worktrees,
            contexts=self._contexts,
            create_task_fn=self.create_task,
            detect_branch_fn=self._detect_default_branch,
            infer_focus_fn=self._infer_review_focus,
            report_cls=ReviewReport,
        )

    # ------------------------------------------------------------------
    # Incremental state & local diff helpers
    # ------------------------------------------------------------------

    def _task_was_scoped(self, task_id: str) -> bool:
        return task_was_scoped(self._artifacts, task_id)

    def _load_prior_local_state(self, repo: Path) -> tuple[str | None, list[StoredFinding]]:
        return load_prior_local_state(self._db, self._artifacts, repo)

    @staticmethod
    def _compare_stored_findings(
        new_findings: list[StoredFinding],
        previous_findings: list[StoredFinding],
    ) -> dict[str, list[FindingStatus]]:
        store = object.__new__(ReviewHistoryStore)
        return store.compare_findings(new_findings, previous_findings=previous_findings)

    def _persist_sdk_review_state(
        self,
        *,
        task: Task,
        result: ReviewResult,
        retained_findings: list[StoredFinding],
        likely_fixed_findings: list[StoredFinding] | None = None,
    ) -> None:
        persist_sdk_review_state(
            self._db,
            task=task,
            result=result,
            retained_findings=retained_findings,
            likely_fixed_findings=likely_fixed_findings,
        )

    @staticmethod
    def _detect_default_branch(repo_path: str) -> str:
        return resolve_base_branch(repo_path)

    @staticmethod
    def _get_local_changed_files(repo_path: str, base: str) -> list[str]:
        return get_local_changed_files(repo_path, base)

    @staticmethod
    def _get_local_diff(repo_path: str, base: str) -> str:
        return get_local_diff(repo_path, base)

    @staticmethod
    def _get_commit_messages(repo_path: str, base: str) -> list[str]:
        return get_commit_messages(repo_path, base)

    def _generated_paths_for_repo(self, repo_path: str) -> list[str]:
        return collect_generated_paths(
            repo_path,
            artifacts=self._artifacts,
            worktrees=self._worktrees,
            db=self._db,
        )

    @staticmethod
    def _get_head_sha(repo_path: str) -> str | None:
        result = run_text(['git', 'rev-parse', 'HEAD'], cwd=repo_path, timeout=10)
        return result.stdout.strip() if result.returncode == 0 else None

    @staticmethod
    def _infer_review_focus(repo_path: str, base: str) -> str:
        return infer_review_focus(repo_path, base)
