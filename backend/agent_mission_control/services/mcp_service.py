"""Decoupled domain service for the Mission Control MCP Server.

Zero FastMCP, FastAPI, or stdio dependencies: every operation is a plain
Python method returning JSON-serializable dicts, backed by the shared SQLite
database, ExecutionService, and FindingTracker.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from agent_mission_control.adapters import AVAILABLE_BACKENDS, get_adapter
from agent_mission_control.core.backend_detector import BackendDetector
from agent_mission_control.core.config import UNSET
from agent_mission_control.core.context_compiler import ContextCompiler
from agent_mission_control.core.db import Database
from agent_mission_control.core.execution import ExecutionService
from agent_mission_control.core.finding_tracker import FindingTracker
from agent_mission_control.core.github_ingest import fetch_pull_request
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import Task, TaskStatus
from agent_mission_control.core.paths import (
    get_db_path,
    get_runtime_dir,
    get_worktrees_dir,
    maybe_import_legacy_db,
)
from agent_mission_control.core.worktree import WorktreeManager
from agent_mission_control.services._mcp_helpers import (
    MAX_WAIT_SEC as _MAX_WAIT_SEC,
    SEVERITY_ORDER as _SEVERITY_ORDER,
    attach_policy_to_jury_result,
    build_completed_review_payload,
    build_launch_failed_payload,
    build_launch_started_payload,
    build_running_progress_payload,
    create_and_compile_mcp_task,
    error_payload as _error_payload,
    format_backend_check,
    prepare_new_jury_task,
    resolve_mcp_preset,
    run_agents_check,
    select_mcp_reviewer,
    serialize_finding_summary,
    static_probe_backend as _static_probe_backend,
    validate_blind_jury_args,
    validate_identifier,
    validate_language,
    validate_repo_path,
    validate_start_review_optional_fields,
    validate_update_finding_args,
    validate_verify_findings_args,
    validate_wait_review_args,
)
from agent_mission_control.services._sdk_helpers import (
    collect_generated_paths,
    sanitize_exception_message,
)
from agent_mission_control.services.artifact_store import ArtifactStore
from agent_mission_control.services.blind_jury_service import BlindJuryService
from agent_mission_control.services.review_result_service import ReviewResultService
from agent_mission_control.services.verification_service import VerificationService

logger = logging.getLogger(__name__)

_ACTIVE_STATUSES = {TaskStatus.INGESTING, TaskStatus.RUNNING, TaskStatus.VALIDATING}


@dataclass
class _LaunchRecord:
    task_id: str
    expected_round_index: int
    selected_backend: str
    selection_reason: str
    selection_note: str | None
    started_at: float = field(default_factory=time.time)
    finished: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    run_id: str | None = None
    error: str | None = None


class McpReviewService:
    """Orchestrates Mission Control reviews for MCP tools over shared SQLite state.

    Coexistence invariant:
    - Does NOT acquire Web Workbench's ``DataDirLock``.
    - Does NOT run global ``recover_stale_tasks`` or ``prune_startup_worktrees``.
    - Tracks only tasks launched by this MCP process and cleans up only those
      on :meth:`shutdown`.
    """

    def __init__(
        self,
        *,
        db: Database,
        mission: MissionEngine,
        execution: ExecutionService,
        worktrees: WorktreeManager,
        artifacts: ArtifactStore,
        contexts: ContextCompiler,
        detect_all_fn: Callable[[], list[Any]] | None = None,
        detect_backend_fn: Callable[[str], Any] | None = None,
        probe_backend_fn: Callable[..., dict[str, Any]] | None = None,
        pr_fetcher: Callable[[str], Any] = fetch_pull_request,
        poll_interval_sec: float = 0.25,
        verification: VerificationService | None = None,
        blind_jury: BlindJuryService | None = None,
    ):
        self.db = db
        self.mission = mission
        self.execution = execution
        self.worktrees = worktrees
        self.artifacts = artifacts
        self.contexts = contexts
        self._detect_all = detect_all_fn or BackendDetector.detect_all
        self._detect_backend = detect_backend_fn or BackendDetector.detect_backend
        self._probe_backend = probe_backend_fn or _static_probe_backend
        self._pr_fetcher = pr_fetcher
        self._poll_interval_sec = max(0.02, float(poll_interval_sec))
        self.verification = verification or VerificationService(
            db=db,
            mission=mission,
            worktrees=worktrees,
            artifacts=artifacts,
            adapters=execution.adapters,
            execution=execution,
            adapter_factory=execution.adapter_factory,
            detect_all_fn=self._detect_all,
        )
        self.blind_jury = blind_jury or BlindJuryService(
            db=db,
            mission=mission,
            worktrees=worktrees,
            artifacts=artifacts,
            contexts=contexts,
            adapters=execution.adapters,
            execution=execution,
            adapter_factory=execution.adapter_factory,
            detect_all_fn=self._detect_all,
        )

        self._lock = threading.Lock()
        self._launches: dict[str, _LaunchRecord] = {}
        self._pending_ops: dict[str, tuple[str, str]] = {}
        self._owned_task_ids: set[str] = set()

    @classmethod
    def from_shared_paths(cls) -> McpReviewService:
        """Build a service connected to the shared platform SQLite DB & runtime."""
        checkout_root = Path(__file__).resolve().parent.parent.parent.parent
        extra_roots = [checkout_root] if (checkout_root / 'pyproject.toml').is_file() else []
        maybe_import_legacy_db(extra_roots=extra_roots)

        db = Database(str(get_db_path()))
        mission = MissionEngine(db)
        runtime_root = str(get_runtime_dir())
        adapters = {name: get_adapter(name) for name in AVAILABLE_BACKENDS}
        worktrees = WorktreeManager(runtime_root, worktrees_root=str(get_worktrees_dir()))
        artifacts = ArtifactStore(runtime_root)
        contexts = ContextCompiler(artifacts)
        execution = ExecutionService(
            db=db,
            mission=mission,
            adapters=adapters,
            worktrees=worktrees,
            artifacts=artifacts,
            contexts=contexts,
            adapter_factory=lambda name, *, model=None, variant=None, reasoning=None: get_adapter(
                name, model=model, variant=variant, reasoning=reasoning,
            ),
        )
        return cls(
            db=db,
            mission=mission,
            execution=execution,
            worktrees=worktrees,
            artifacts=artifacts,
            contexts=contexts,
        )

    def _generated_paths(self, repo_path: str) -> list[str]:
        return collect_generated_paths(
            repo_path,
            artifacts=self.artifacts,
            worktrees=self.worktrees,
            db=self.db,
        )

    def _known_backends(self) -> set[str]:
        known = set(AVAILABLE_BACKENDS)
        execution = getattr(self, 'execution', None)
        adapters = getattr(execution, 'adapters', None) if execution is not None else None
        if isinstance(adapters, dict):
            known.update(adapters.keys())
        return known

    @staticmethod
    def _format_backend_check(name: str, cap: Any, probe: dict[str, Any]) -> dict[str, Any]:
        return format_backend_check(name, cap, probe)

    # ── Tool 1: check_agents ─────────────────────────────────────────

    def check_agents(self, backend: str | None = None) -> dict[str, Any]:
        """Run non-LLM static detection and probes against local coding CLIs."""
        return run_agents_check(
            backend,
            known_backends=self._known_backends(),
            detect_backend_fn=self._detect_backend,
            detect_all_fn=self._detect_all,
            probe_backend_fn=self._probe_backend,
        )

    # ── Tool 2: start_review ─────────────────────────────────────────

    def start_review(
        self,
        *,
        repo_path: str | None = None,
        task_id: str | None = None,
        pr_url: str | None = None,
        base: str | None = None,
        backend: str | None = None,
        exclude_agent: str | None = None,
        model: str | None = None,
        reasoning: str | None = None,
        focus: str | None = None,
        preset: str | None = None,
        note: str | None = None,
        language: str = 'en',
    ) -> dict[str, Any]:
        """Create a review task (or continue an existing task_id) and start a round."""
        clean_language, err = validate_language(language)
        if err is not None:
            return err
        assert clean_language is not None

        clean_task_id, err = validate_identifier(task_id, field_name='task_id', error_code='invalid_task_id', required=False)
        if err is not None:
            return err

        existing_task: Task | None = None
        if clean_task_id:
            existing_task = self.db.get_task(clean_task_id)
            if existing_task is None:
                return _error_payload('task_not_found', f'Task not found: {clean_task_id}')
            if self.execution.is_active(clean_task_id):
                return _error_payload(
                    'round_already_active',
                    f'A review round is already active for task {clean_task_id}. Call wait_review or abort_review first.',
                    task_id=clean_task_id,
                )

        repo_str, err = validate_repo_path(repo_path, fallback_repo=existing_task.repo_path if existing_task else '')
        if err is not None:
            return err
        assert repo_str is not None

        fields, err = validate_start_review_optional_fields(
            focus=focus,
            preset=preset,
            backend=backend,
            exclude_agent=exclude_agent,
            model=model,
            reasoning=reasoning,
            note=note,
            pr_url=pr_url,
            base=base,
            is_existing_task=existing_task is not None,
        )
        if err is not None:
            return err

        preset_resolved, err = resolve_mcp_preset(
            fields['preset'],
            repo_path=repo_str,
            focus=fields['focus'] or '',
            is_existing_task=existing_task is not None,
        )
        if err is not None:
            return err
        assert preset_resolved is not None
        clean_focus, includes, excludes, clean_preset = preset_resolved

        try:
            installed_names = [cap.name for cap in self._detect_all()]
        except Exception as exc:
            return _error_payload('backend_detection_failed', sanitize_exception_message(exc))

        selection, err = select_mcp_reviewer(
            repo_path=repo_str,
            existing_task=existing_task,
            requested=fields['backend'],
            exclude_agent=fields['exclude_agent'],
            installed_names=installed_names,
            known_backends=self._known_backends(),
        )
        if err is not None:
            return err

        if existing_task is not None:
            task = existing_task
        else:
            task_or_err = self._create_task(
                repo_path=repo_str, pr_url=fields['pr_url'], base=fields['base'],
                backend=selection.backend, model=fields['model'], reasoning=fields['reasoning'],
                language=clean_language, review_focus=clean_focus,
                include_paths=includes, exclude_paths=excludes, preset=clean_preset,
            )
            if isinstance(task_or_err, dict):
                return task_or_err
            task = task_or_err

        return self._spawn_review_launch(
            task=task, existing_task=existing_task, selection=selection,
            clean_language=clean_language, clean_focus=clean_focus, clean_preset=clean_preset,
            fields=fields, model_provided=model is not None,
            reasoning_provided=reasoning is not None, focus_provided=focus is not None,
        )

    def _spawn_review_launch(
        self,
        *,
        task: Task,
        existing_task: Task | None,
        selection: Any,
        clean_language: str,
        clean_focus: str,
        clean_preset: str | None,
        fields: dict[str, str | None],
        model_provided: bool,
        reasoning_provided: bool,
        focus_provided: bool,
    ) -> dict[str, Any]:
        expected_round = len(self.db.list_runs(task.id)) + 1
        launch = _LaunchRecord(
            task_id=task.id,
            expected_round_index=expected_round,
            selected_backend=selection.backend,
            selection_reason=selection.reason,
            selection_note=selection.note,
        )

        with self._lock:
            existing_launch = self._launches.get(task.id)
            if existing_launch is not None and not existing_launch.finished.is_set():
                return _error_payload(
                    'round_already_active',
                    f'A review launch is already in progress for task {task.id}.',
                    task_id=task.id,
                )
            self._launches[task.id] = launch
            self._pending_ops.pop(task.id, None)
            self._owned_task_ids.add(task.id)

        def _launch_worker() -> None:
            try:
                run = self.execution.start_task(
                    task.id,
                    review_note=fields['note'],
                    language=clean_language,
                    backend=selection.backend,
                    model=fields['model'] if model_provided else UNSET,
                    reasoning=fields['reasoning'] if reasoning_provided else UNSET,
                    review_focus=clean_focus if (focus_provided or clean_preset is not None) else None,
                )
                launch.run_id = run.id
                if clean_preset is not None and existing_task is not None:
                    try:
                        self.mission.append_event(
                            task_id=task.id,
                            kind='task.review_preset_applied',
                            payload={'preset': clean_preset},
                        )
                    except Exception:
                        logger.debug('Failed to append preset audit event for task %s', task.id, exc_info=True)
            except BaseException as exc:
                launch.error = sanitize_exception_message(exc)
            finally:
                launch.finished.set()

        thread = threading.Thread(target=_launch_worker, name=f'amc-mcp-launch-{task.id[:8]}', daemon=True)
        launch.thread = thread
        try:
            thread.start()
        except BaseException as exc:
            launch.error = sanitize_exception_message(exc)
            launch.finished.set()
            with self._lock:
                if self._launches.get(task.id) is launch:
                    self._launches.pop(task.id, None)
            return build_launch_failed_payload(
                task_id=task.id,
                error_message=launch.error,
                latest=None,
                selection=selection,
            )

        launch.finished.wait(timeout=0.15)
        if launch.finished.is_set() and launch.error is not None:
            return build_launch_failed_payload(
                task_id=task.id,
                error_message=launch.error,
                latest=self.db.get_task(task.id),
                selection=selection,
            )

        return build_launch_started_payload(
            task=self.db.get_task(task.id) or task,
            expected_round=expected_round,
            selection=selection,
        )

    def _create_task(
        self,
        *,
        repo_path: str,
        pr_url: str | None,
        base: str | None,
        backend: str,
        model: str | None,
        reasoning: str | None,
        language: str,
        review_focus: str,
        include_paths: list[str] | None = None,
        exclude_paths: list[str] | None = None,
        preset: str | None = None,
    ) -> Task | dict[str, Any]:
        return create_and_compile_mcp_task(
            db=self.db, mission=self.mission, artifacts=self.artifacts, contexts=self.contexts,
            pr_fetcher=self._pr_fetcher, generated_paths_fn=self._generated_paths,
            repo_path=repo_path, pr_url=pr_url, base=base, backend=backend,
            model=model, reasoning=reasoning, language=language, review_focus=review_focus,
            include_paths=include_paths, exclude_paths=exclude_paths, preset=preset,
        )

    # ── Pending async operation coordination ─────────────────────────

    def _is_round_still_running(self, task_id: str, task: Task) -> bool:
        with self._lock:
            launch = self._launches.get(task_id)
        if launch is not None and not launch.finished.is_set():
            return True
        if self.execution.is_active(task_id):
            return True
        return task.status in _ACTIVE_STATUSES

    def _pop_pending_op_if_matching(self, task_id: str, pending_op: tuple[str, str]) -> None:
        with self._lock:
            if self._pending_ops.get(task_id) == pending_op:
                self._pending_ops.pop(task_id, None)

    def _await_op_result(
        self,
        task_id: str,
        pending_op: tuple[str, str],
        wait_fn: Callable[[], dict[str, Any] | None],
        *,
        task: Task | None = None,
    ) -> dict[str, Any] | None:
        op_kind, _op_id = pending_op
        try:
            finished = wait_fn()
        except Exception as exc:
            self._pop_pending_op_if_matching(task_id, pending_op)
            return _error_payload(
                f'{op_kind}_error',
                sanitize_exception_message(exc),
                done=True,
                operation=op_kind,
                task_id=task_id,
            )
        if finished is None:
            return None
        self._pop_pending_op_if_matching(task_id, pending_op)
        result_payload = {**finished, 'done': True, 'operation': op_kind}
        if op_kind == 'blind_jury':
            result_payload = attach_policy_to_jury_result(task or self.db.get_task(task_id), result_payload)
        return result_payload

    def _wait_pending_operation(
        self,
        clean_id: str,
        task: Task,
        pending_op: tuple[str, str],
        clamped_wait: float,
    ) -> dict[str, Any] | None:
        op_kind, op_id = pending_op
        if op_kind == 'verification':
            wait_fn = lambda: self.verification.wait(clean_id, timeout=clamped_wait, verification_id=op_id)
            is_running_fn = lambda: self.verification.is_verifying(clean_id)
            id_field = 'verification_id'
        elif op_kind == 'blind_jury':
            wait_fn = lambda: self.blind_jury.wait(clean_id, timeout=clamped_wait, jury_id=op_id)
            is_running_fn = lambda: self.blind_jury.is_running(clean_id)
            id_field = 'jury_id'
        else:
            return None

        settled = self._await_op_result(clean_id, pending_op, wait_fn, task=task)
        if settled is not None:
            return settled
        if not is_running_fn():
            self._pop_pending_op_if_matching(clean_id, pending_op)
            return None

        latest = self.db.get_task(clean_id) or task
        return {
            'ok': True,
            'done': False,
            'operation': op_kind,
            id_field: op_id,
            'task_id': clean_id,
            'status': latest.status.value,
            'stage': latest.current_stage,
            'next_step': f"Call wait_review(task_id='{clean_id}') again.",
        }

    def _register_and_wait_pending_op(
        self,
        *,
        task_id: str,
        op_kind: str,
        op_id: str,
        started: dict[str, Any],
        clamped_wait: float,
        wait_fn: Callable[[], dict[str, Any] | None],
        pending_label: str,
    ) -> dict[str, Any]:
        pending_op = (op_kind, op_id)
        with self._lock:
            self._launches.pop(task_id, None)
            self._owned_task_ids.add(task_id)
            if op_id:
                self._pending_ops[task_id] = pending_op

        if clamped_wait > 0:
            settled = self._await_op_result(task_id, pending_op, wait_fn)
            if settled is not None:
                return settled

        return {
            **started,
            'done': False,
            'operation': op_kind,
            'next_step': f"Call wait_review(task_id='{task_id}') to wait for {pending_label}.",
        }

    # ── Tool 3: wait_review ──────────────────────────────────────────

    def wait_review(
        self,
        *,
        task_id: str,
        wait_sec: int = 25,
        min_severity: str | None = None,
    ) -> dict[str, Any]:
        """Bounded server-side long-poll for review progress or final findings."""
        validated, err = validate_wait_review_args(
            task_id=task_id,
            wait_sec=wait_sec,
            min_severity=min_severity,
        )
        if err is not None:
            return err
        assert validated is not None
        clean_id, clamped_wait, min_level = validated

        task = self.db.get_task(clean_id)
        if task is None:
            return _error_payload('task_not_found', f'Task not found: {clean_id}')

        with self._lock:
            pending_op = self._pending_ops.get(clean_id)
        if pending_op is not None:
            op_result = self._wait_pending_operation(clean_id, task, pending_op, clamped_wait)
            if op_result is not None:
                return op_result

        deadline = time.monotonic() + clamped_wait
        while self._is_round_still_running(clean_id, task):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(self._poll_interval_sec, remaining))
            latest = self.db.get_task(clean_id)
            if latest is None:
                return _error_payload('task_not_found', f'Task was deleted: {clean_id}')
            task = latest

        with self._lock:
            launch = self._launches.get(clean_id)

        runs = self.db.list_runs(clean_id)
        latest_run = runs[-1] if runs else None
        events = self.db.list_events(clean_id)

        if self._is_round_still_running(clean_id, task):
            return build_running_progress_payload(
                task_id=clean_id,
                task=task,
                latest_run=latest_run,
                launch=launch,
                run_count=len(runs),
                important_events=ReviewResultService.important_events(events),
            )

        task = ReviewResultService.backfill_task(db=self.db, task=task)
        return build_completed_review_payload(
            task_id=clean_id,
            task=task,
            latest_run=latest_run,
            launch=launch,
            events=events,
            tracked_findings=self.db.list_findings(clean_id),
            min_level=min_level,
        )

    # ── Tool 4: update_finding ───────────────────────────────────────

    def update_finding(
        self,
        *,
        task_id: str,
        finding_id: str,
        action: str,
    ) -> dict[str, Any]:
        """Update a finding's human disposition (resolve, dismiss, or reopen) in SQLite."""
        validated, err = validate_update_finding_args(
            task_id=task_id,
            finding_id=finding_id,
            action=action,
        )
        if err is not None:
            return err
        assert validated is not None
        clean_task_id, clean_finding_id, clean_action = validated

        task = self.db.get_task(clean_task_id)
        if task is None:
            return _error_payload('task_not_found', f'Task not found: {clean_task_id}')
        ReviewResultService.backfill_task(db=self.db, task=task)

        try:
            updated = FindingTracker.set_user_status(
                db=self.db,
                task_id=clean_task_id,
                finding_id=clean_finding_id,
                action=clean_action,
            )
        except KeyError as exc:
            return _error_payload('finding_not_found', sanitize_exception_message(exc))
        except ValueError as exc:
            return _error_payload('invalid_action', sanitize_exception_message(exc))

        self.mission.append_event(
            task_id=clean_task_id,
            kind='finding.status_changed',
            payload={
                'finding_id': updated.id,
                'status': updated.status.value,
                'system_status': updated.system_status.value,
                'user_status': updated.user_status.value if updated.user_status is not None else None,
                'path': updated.path,
                'line': updated.line,
                'title': updated.title,
            },
        )
        return {
            'ok': True,
            'task_id': clean_task_id,
            'finding': serialize_finding_summary(updated),
            'finding_counts': FindingTracker.counts(self.db.list_findings(clean_task_id)),
        }

    # ── Tool 5: verify_findings ──────────────────────────────────────

    def verify_findings(
        self,
        *,
        task_id: str,
        backend: str | None = None,
        model: str | None = None,
        reasoning: str | None = None,
        finding_ids: list[str] | None = None,
        language: str = 'en',
        wait_sec: int = 25,
    ) -> dict[str, Any]:
        """Run 1-pass Cold Falsification on a task's findings using a second local CLI."""
        args, err = validate_verify_findings_args(
            task_id=task_id,
            backend=backend,
            model=model,
            reasoning=reasoning,
            finding_ids=finding_ids,
            language=language,
            wait_sec=wait_sec,
            known_backends=self._known_backends(),
        )
        if err is not None:
            return err
        assert args is not None
        clean_id: str = args['task_id']
        clamped_wait: float = args['wait_sec']

        try:
            started = self.verification.start_verification(
                clean_id,
                backend=args['backend'],
                model=args['model'],
                reasoning=args['reasoning'],
                finding_ids=args['finding_ids'],
                language=args['language'],
            )
        except KeyError as exc:
            return _error_payload('task_not_found', sanitize_exception_message(exc))
        except ValueError as exc:
            return _error_payload('invalid_verification_request', sanitize_exception_message(exc))
        except RuntimeError as exc:
            return _error_payload('verification_unavailable', sanitize_exception_message(exc))

        ver_id = str(started.get('verification_id') or '')
        return self._register_and_wait_pending_op(
            task_id=clean_id,
            op_kind='verification',
            op_id=ver_id,
            started=started,
            clamped_wait=clamped_wait,
            wait_fn=lambda: self.verification.wait(clean_id, timeout=clamped_wait, verification_id=ver_id or None),
            pending_label='verification results',
        )

    # ── Tool 6: run_blind_jury ───────────────────────────────────────

    def run_blind_jury(
        self,
        *,
        task_id: str | None = None,
        repo_path: str | None = None,
        pr_url: str | None = None,
        base: str | None = None,
        backends: list[str] | None = None,
        falsify_disagreements: bool = True,
        focus: str | None = None,
        preset: str | None = None,
        language: str = 'en',
        wait_sec: int = 25,
    ) -> dict[str, Any]:
        """Run same-snapshot Blind Dual-Review + optional targeted disagreement Cold Falsification."""
        args, err = validate_blind_jury_args(
            task_id=task_id,
            pr_url=pr_url,
            base=base,
            backends=backends,
            focus=focus,
            preset=preset,
            language=language,
            wait_sec=wait_sec,
            known_backends_fn=self._known_backends,
        )
        if err is not None:
            return err
        assert args is not None
        clean_lang: str = args['language']
        clean_id: str | None = args['task_id']
        clamped_wait: float = args['wait_sec']
        clean_backends: list[str] | None = args['backends']
        fields: dict[str, str | None] = args['fields']

        if clean_id is None:
            clean_id, err = prepare_new_jury_task(
                repo_path=repo_path,
                pr_url=fields['pr_url'],
                base=fields['base'],
                focus=fields['focus'],
                preset=fields['preset'],
                language=clean_lang,
                backends=clean_backends,
                resolve_jurors_fn=self.blind_jury._resolve_jurors,
                create_task_fn=self._create_task,
            )
            if err is not None:
                return err
            assert clean_id is not None

        try:
            started = self.blind_jury.start_jury(
                clean_id,
                backends=clean_backends,
                falsify_disagreements=bool(falsify_disagreements),
                language=clean_lang,
            )
        except KeyError as exc:
            return _error_payload('task_not_found', sanitize_exception_message(exc))
        except ValueError as exc:
            return _error_payload('invalid_jury_request', sanitize_exception_message(exc))
        except RuntimeError as exc:
            return _error_payload('jury_unavailable', sanitize_exception_message(exc))

        jury_id = str(started.get('jury_id') or '')
        return self._register_and_wait_pending_op(
            task_id=clean_id,
            op_kind='blind_jury',
            op_id=jury_id,
            started=started,
            clamped_wait=clamped_wait,
            wait_fn=lambda: self.blind_jury.wait(clean_id, timeout=clamped_wait, jury_id=jury_id or None),
            pending_label='blind jury results',
        )

    # ── Tool 7: abort_review ─────────────────────────────────────────

    def abort_review(self, *, task_id: str) -> dict[str, Any]:
        """Abort an in-flight preflight/review round, verification, or blind jury."""
        clean_id, err = validate_identifier(task_id, field_name='task_id', error_code='invalid_task_id', required=True)
        if err is not None:
            return err
        assert clean_id is not None

        task = self.db.get_task(clean_id)
        if task is None:
            return _error_payload('task_not_found', f'Task not found: {clean_id}')

        with self._lock:
            launch = self._launches.get(clean_id)

        if launch is not None and not launch.finished.is_set() and not self.execution.is_active(clean_id):
            deadline = time.monotonic() + 0.5
            while (
                not launch.finished.is_set()
                and not self.execution.is_active(clean_id)
                and time.monotonic() < deadline
            ):
                time.sleep(0.02)

        aborted = False
        for abort_fn in (
            lambda: self.execution.abort_task(clean_id),
            lambda: self.verification.abort_verification(clean_id),
            lambda: self.blind_jury.abort_jury(clean_id),
        ):
            try:
                if abort_fn():
                    aborted = True
                    break
            except Exception:
                logger.exception('Error while aborting task %s', clean_id)

        if aborted and launch is not None:
            launch.finished.wait(timeout=3.0)

        latest = self.db.get_task(clean_id) or task
        return {
            'ok': True,
            'task_id': clean_id,
            'aborted': aborted,
            'status': latest.status.value,
            'stage': latest.current_stage,
        }

    # ── Lifecycle teardown ───────────────────────────────────────────

    def shutdown(self) -> None:
        """Abort only active reviews/verifications/juries launched by this MCP process."""
        with self._lock:
            owned = list(self._owned_task_ids)
            launches = [self._launches[tid] for tid in owned if tid in self._launches]
        for tid in owned:
            for check_and_abort in (
                lambda t=tid: self.execution.is_active(t) and self.execution.abort_task(t),
                lambda t=tid: self.verification.is_verifying(t) and self.verification.abort_verification(t),
                lambda t=tid: self.blind_jury.is_running(t) and self.blind_jury.abort_jury(t),
            ):
                try:
                    check_and_abort()
                except Exception:
                    pass
        for launch in launches:
            if launch.thread is not None and launch.thread.is_alive():
                launch.thread.join(timeout=2.0)
