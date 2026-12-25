from __future__ import annotations

import inspect
import json
import logging
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from agent_mission_control.adapters.base import RunnerAdapter, resolve_executable
from agent_mission_control.core.config import (
    UNSET,
    SettingsResolver,
    _UnsetType,
    ensure_pr_backend_safe,
    load_repo_config,
    resolve_backend_config,
)
from agent_mission_control.core.context_compiler import (
    DEFAULT_REVIEW_LANGUAGE,
    ContextCompiler,
    normalize_review_language,
)
from agent_mission_control.core.db import Database
from agent_mission_control.core.finding_tracker import FindingTracker
from agent_mission_control.core.github_ingest import fetch_pull_request
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import EventLevel, Run, RunSettings, Task, TaskStatus
from agent_mission_control.core.path_filter import filter_review_paths, filter_unified_diff
from agent_mission_control.core.proc import (
    _close_pipes_if_idle,
    mark_termination_requested,
    spawn_managed_process,
    terminate_process_tree,
    wait_for_process_exit,
)
from agent_mission_control.core.command_guard import prepare_static_review_env, scrub_subprocess_env
from agent_mission_control.core.worktree import WorktreeManager
from agent_mission_control.services.artifact_store import ArtifactStore
from agent_mission_control.services.local_review_service import capture_local_snapshot, detect_dirty_submodules
from agent_mission_control.services.review_result_service import ReviewResultService

logger = logging.getLogger(__name__)


def _strip_embedded_review_focus(description: str, old_focus: str) -> str:
    """Remove a stale baked-in review focus block when a round overrides focus."""
    cleaned_old = old_focus.strip()
    if not description or not cleaned_old:
        return description
    escaped = re.escape(cleaned_old)
    updated = re.sub(rf'\n\n## Review Focus\n\s*{escaped}\s*(?=\n|$)', '', description)
    updated = re.sub(rf'(?:^|\n)Review focus:\s*{escaped}\s*(?=\n|$)', '', updated)
    return updated.strip('\n') if updated != description else description


class IdleTimeoutError(RuntimeError):
    pass


class PreflightError(RuntimeError):
    pass


class RoundCancelledError(RuntimeError):
    """The round was aborted before its review agent started.

    Raised on the starting thread (preflight, prepare, handoff) and by the
    worker when the cancel lands before it launches the agent.
    """


class BackendUnavailableError(RuntimeError):
    """The requested backend has no adapter registered on this server.

    Distinct from "task not found" so the API can answer 409 instead of 404 and
    the user is not sent looking for a task that exists.
    """


class PullRequestRefreshError(RuntimeError):
    pass


@dataclass
class ActiveProcess:
    task_id: str
    run_id: str | None
    process: subprocess.Popen[str] | None
    worker: threading.Thread | None
    # Set by abort_task, in the same db-locked section that writes ABORTED.
    # Preflight and prepare run on the start caller's thread with no review
    # process to kill, so that thread (and later the worker) checks the flag
    # at every step instead.
    cancel_requested: bool = False
    # 'preflight' -> 'prepare' -> 'running'. Written under the db lock, so
    # abort_task reads it consistently; it labels the abort event and tells
    # a failed launch whether there is a worktree to clean up.
    phase: str = 'preflight'
    # Signalled alongside cancel_requested so probe/stream waits wake immediately.
    cancel_event: threading.Event = field(default_factory=threading.Event)
    # Per-round untrusted-PR backend override (None = fall back to service/env/global).
    allow_unsafe_pr_backend: bool | None = None


class ExecutionService:
    def __init__(
        self,
        *,
        db: Database,
        mission: MissionEngine,
        adapters: dict[str, RunnerAdapter],
        worktrees: WorktreeManager,
        artifacts: ArtifactStore,
        contexts: ContextCompiler,
        adapter_factory=None,
        default_backend: str | None = None,
        default_model: str | None = None,
        default_reasoning: str | None = None,
        allow_unsafe_pr_backend: bool | None = None,
    ):
        self.db = db
        self.mission = mission
        self.adapters = adapters
        self.worktrees = worktrees
        self.artifacts = artifacts
        self.contexts = contexts
        self.adapter_factory = adapter_factory
        self._default_backend = default_backend
        self._default_model = default_model
        self._default_reasoning = default_reasoning
        self.allow_unsafe_pr_backend = allow_unsafe_pr_backend
        self._lock = threading.Lock()
        self._active: dict[str, ActiveProcess] = {}
        self._busy_ops: dict[str, str] = {}
        self._lease_owner_id = f'exec-{os.getpid()}-{uuid4().hex[:12]}'

    def try_reserve_task(self, task_id: str, reason: str) -> bool:
        """Atomically reserve an exclusive per-task slot shared across threads and OS processes."""
        with self._lock:
            if task_id in self._active or task_id in self._busy_ops:
                return False
            self._busy_ops[task_id] = reason
        try:
            acquired = self.db.acquire_task_lease(task_id, self._lease_owner_id, reason)
        except Exception:
            with self._lock:
                if self._busy_ops.get(task_id) == reason:
                    self._busy_ops.pop(task_id, None)
            raise
        if not acquired:
            with self._lock:
                if self._busy_ops.get(task_id) == reason:
                    self._busy_ops.pop(task_id, None)
            return False
        return True

    def release_task(self, task_id: str, reason: str | None = None) -> None:
        """Release a reservation acquired via :meth:`try_reserve_task`.

        Releases the cross-process SQLite lease BEFORE clearing local state so
        a transient DB error preserves retryability instead of stranding the lease.
        """
        with self._lock:
            current = self._busy_ops.get(task_id)
            should_release = current is not None and (reason is None or current == reason)
        if not should_release:
            return
        self.db.release_task_lease(task_id, self._lease_owner_id)
        with self._lock:
            current = self._busy_ops.get(task_id)
            if current is not None and (reason is None or current == reason):
                self._busy_ops.pop(task_id, None)

    def _get_run(self, task_id: str, run_id: str) -> Run | None:
        get_run = getattr(self.db, 'get_run', None)
        if callable(get_run):
            return get_run(run_id, task_id=task_id)
        return next((r for r in self.db.list_runs(task_id) if r.id == run_id), None)

    def _count_runs(self, task_id: str) -> int:
        count_runs = getattr(self.db, 'count_runs', None)
        if callable(count_runs):
            return int(count_runs(task_id))
        return len(self.db.list_runs(task_id))

    def _list_run_events(self, task_id: str, run_id: str) -> list:
        try:
            return self.db.list_events(task_id, run_id=run_id)
        except TypeError:
            return self.db.list_events(task_id)

    def _release_slot_and_lease(
        self,
        task_id: str,
        *,
        expected: ActiveProcess | None = None,
    ) -> None:
        """Release the SQLite cross-process lease BEFORE clearing the local slot.

        Releasing the DB lease first ensures that once the local slot is freed,
        another thread in this process cannot immediately observe an empty
        ``_active`` entry while the SQLite lease is still held.
        """
        with self._lock:
            current = self._active.get(task_id)
            owned = current is not None and (expected is None or current is expected)
        if not owned:
            return
        try:
            self.db.release_task_lease(task_id, self._lease_owner_id)
        finally:
            with self._lock:
                current = self._active.get(task_id)
                if current is not None and (expected is None or current is expected):
                    self._active.pop(task_id, None)

    def is_active(self, task_id: str) -> bool:
        with self._lock:
            if task_id in self._active or task_id in self._busy_ops:
                return True
        return self.db.get_task_lease(task_id) is not None

    def start_task(
        self,
        task_id: str,
        prompt: str | None = None,
        review_note: str | None = None,
        language: str | None | _UnsetType = UNSET,
        *,
        backend: str | None | _UnsetType = UNSET,
        model: str | None | _UnsetType = UNSET,
        reasoning: str | None | _UnsetType = UNSET,
        review_focus: str | None = None,
        allow_unsafe_pr_backend: bool | None = None,
    ) -> Run:
        if not isinstance(language, _UnsetType) and language is not None:
            normalize_review_language(language)
        task = self.db.get_task(task_id)
        if task is None:
            raise KeyError(f'task not found: {task_id}')
        # Constructor-level explicit defaults (e.g. ReviewEngine / `amc review
        # --model --reasoning`) sit ABOVE env (AMC_MODEL/AMC_REASONING) for the
        # matching agent, while still yielding to explicit per-round overrides
        # (including `None` resets) and isolating cleanly on cross-agent switches.
        settings = SettingsResolver.resolve(
            task.repo_path,
            round_agent=backend,
            round_model=model,
            round_reasoning=reasoning,
            round_language=language,
            round_focus=review_focus,
            round_note=review_note,
            explicit_agent=self._default_backend,
            explicit_model=self._default_model,
            explicit_reasoning=self._default_reasoning,
            review_agent=task.backend,
            review_model=task.model,
            review_reasoning=task.reasoning,
            review_language=task.language,
            review_focus=task.review_focus,
        )
        if settings.agent not in self.adapters and self.adapter_factory is None:
            raise BackendUnavailableError(
                f'backend adapter not found: {settings.agent}. '
                f'Available: {", ".join(sorted(self.adapters)) or "(none)"}'
            )
        eff_allow_unsafe = (
            allow_unsafe_pr_backend
            if allow_unsafe_pr_backend is not None
            else self.allow_unsafe_pr_backend
        )
        with self._lock:
            if task_id in self._active or task_id in self._busy_ops:
                raise RuntimeError('a review round or exclusive operation is already in progress for this task')
            # Reserve the slot atomically with the check. All the prepare work
            # below used to happen before registration, so two concurrent
            # starts could both pass the check and launch rounds into the
            # same worktree.
            placeholder = ActiveProcess(
                task_id=task_id,
                run_id=None,
                process=None,
                worker=None,
                allow_unsafe_pr_backend=eff_allow_unsafe,
            )
            self._active[task_id] = placeholder
        try:
            lease_acquired = self.db.acquire_task_lease(task_id, self._lease_owner_id, 'review')
        except Exception:
            with self._lock:
                if self._active.get(task_id) is placeholder:
                    self._active.pop(task_id, None)
            raise
        if not lease_acquired:
            with self._lock:
                if self._active.get(task_id) is placeholder:
                    self._active.pop(task_id, None)
            raise RuntimeError(
                'a review round or exclusive operation is already in progress for this task (held by another process)'
            )
        # Re-check task existence AFTER acquiring the exclusive slot so a
        # concurrent delete that won the race is never revived by this start.
        try:
            latest_task = self.db.get_task(task_id)
        except BaseException:
            self._release_slot_and_lease(task_id, expected=placeholder)
            raise
        if latest_task is None:
            self._release_slot_and_lease(task_id, expected=placeholder)
            raise KeyError(f'task not found: {task_id}')
        task = latest_task
        try:
            return self._launch_round(
                task,
                prompt,
                review_note,
                settings,
                placeholder,
            )
        except BaseException as exc:
            try:
                # Settle the task while the slot is still held: once it is
                # released a restart may begin, and this cleanup must not
                # remove the restarted round's worktree or overwrite its stage.
                self._finish_failed_launch(task_id, placeholder, exc)
            except Exception:
                logger.exception('failed to settle task %s after an unsuccessful launch', task_id)
            finally:
                # Pop only our own reservation: if the entry was replaced
                # (a started round re-registers with its real process), it
                # belongs to that round and must survive this unwind.
                self._release_slot_and_lease(task_id, expected=placeholder)
            raise

    def _build_adapter(self, settings: RunSettings) -> RunnerAdapter | None:
        if self.adapter_factory is None:
            return self.adapters.get(settings.agent)
        sig = inspect.signature(self.adapter_factory)
        params = sig.parameters
        accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {'model': settings.model, 'variant': settings.reasoning}
        if accepts_varkw or 'reasoning' in params:
            kwargs['reasoning'] = settings.reasoning
        if accepts_varkw or '_resolved' in params:
            kwargs['_resolved'] = True
        return self.adapter_factory(settings.agent, **kwargs)

    @staticmethod
    def _raise_if_cancelled(placeholder: ActiveProcess) -> None:
        if placeholder.cancel_requested:
            raise RoundCancelledError('review round was cancelled before the review agent started')

    def _advance(self, placeholder: ActiveProcess, *, stage: str, phase: str) -> Task:
        """Enter the next prepare stage unless the round was cancelled.

        abort_task sets cancel_requested and writes ABORTED in one db-locked
        section, and this check-and-write holds the same lock. So either the
        abort comes after this write and replaces it, or this check sees it;
        a cancel can no longer be overwritten by the stage that follows it.
        """
        with self.db.locked():
            self._raise_if_cancelled(placeholder)
            placeholder.phase = phase
            return self.mission.set_stage(placeholder.task_id, status=TaskStatus.INGESTING, stage=stage)

    def _launch_round(
        self,
        task: Task,
        prompt: str | None,
        review_note: str | None,
        settings: RunSettings,
        placeholder: ActiveProcess,
    ) -> Run:
        # Show the round straight away. Preflight alone may take up to 150s,
        # and the Web UI only offers to abort a round it can see.
        task = self._advance(placeholder, stage='preflight', phase='preflight')
        try:
            adapter = self._build_adapter(settings)
        except KeyError as exc:
            raise BackendUnavailableError(f'backend adapter not found: {settings.agent}') from exc
        if adapter is None:
            raise BackendUnavailableError(f'backend adapter not found: {settings.agent}')

        # Reflect effective model/reasoning actually accepted by the adapter
        # (e.g. Copilot degrades unsupported reasoning to None).
        effective_model = getattr(adapter, 'model', settings.model)
        effective_reasoning = (
            getattr(adapter, 'reasoning', getattr(adapter, 'variant', None))
            if hasattr(adapter, 'reasoning') or hasattr(adapter, 'variant')
            else settings.reasoning
        )
        effective_settings = settings.model_copy(
            update={'model': effective_model, 'reasoning': effective_reasoning}
        )
        language = effective_settings.language

        self._preflight_check(task, adapter=adapter)
        ensure_pr_backend_safe(
            task,
            adapter,
            allow_unsafe_pr_backend=placeholder.allow_unsafe_pr_backend,
        )

        task = self._advance(placeholder, stage='prepare_review', phase='prepare')
        task = self._refresh_pull_request_snapshot(task)
        if task.source_type == 'local_diff':
            task = self._refresh_local_snapshot(task)
        # Not a correctness guard (the handoff below re-checks under the
        # lock), just no point creating a worktree for a cancelled round.
        self._raise_if_cancelled(placeholder)
        branch_name, worktree_path, revision = self.worktrees.ensure_worktree(task)
        task.branch_name = branch_name
        task.worktree_path = worktree_path
        # Compile context & build prompt with this round's effective backend
        # and review_focus. When a round overrides focus, strip any stale
        # baked-in focus section from description so the model does not receive
        # conflicting instructions.
        round_description = (
            _strip_embedded_review_focus(task.description, task.review_focus)
            if effective_settings.focus != task.review_focus
            else task.description
        )
        round_task = task.model_copy(
            update={
                'backend': effective_settings.agent,
                'review_focus': effective_settings.focus,
                'description': round_description,
            }
        )
        compile_started_at = time.perf_counter()
        compiled = self.contexts.compile_task(round_task, worktree_path=worktree_path)
        compile_context_ms = int((time.perf_counter() - compile_started_at) * 1000)
        prompt_build_ms = 0
        prompt_text = prompt
        if prompt_text is None:
            prompt_started_at = time.perf_counter()
            prompt_text = self.contexts.build_prompt(
                round_task, compiled, review_note=review_note, language=language,
            )
            prompt_build_ms = int((time.perf_counter() - prompt_started_at) * 1000)
        prepare_metrics = {
            'context_compile_ms': compile_context_ms,
            'prompt_build_ms': prompt_build_ms,
            'context_markdown_bytes': compiled.markdown_bytes,
            'context_json_bytes': compiled.json_bytes,
            'prompt_bytes': len(prompt_text.encode('utf-8')),
            'changed_file_count': len(task.review_paths),
            'patch_count': len(compiled.payload.get('review', {}).get('file_patches', []) or []),
            'candidate_file_count': len(compiled.payload.get('candidate_files', []) or []),
            'snippet_count': len(compiled.payload.get('related_snippets', []) or []),
            'top_level_entry_count': len(compiled.payload.get('repo', {}).get('top_level_entries', []) or []),
            'recent_commit_count': len(compiled.payload.get('repo', {}).get('recent_commits', []) or []),
        }
        self.mission.append_event(
            task_id=task.id,
            kind='task.review_context_compiled',
            payload={
                'markdown_path': compiled.markdown_path,
                'json_path': compiled.json_path,
                'candidate_files': len(compiled.payload.get('candidate_files', [])),
                'worktree_path': worktree_path,
                'review_revision': revision,
                'pr_head_sha': task.pr_head_sha,
                **prepare_metrics,
            },
        )

        idle_timeout_sec = self._idle_timeout_seconds(task.repo_path)
        # Handoff: the last cancel check, the Run, the task fields and RUNNING
        # form one db-locked section, so an abort lands either before it
        # (and no Run is created) or after it, when the Run is visible to
        # abort_task and the worker honours the flag before launching.
        with self.db.locked():
            self._raise_if_cancelled(placeholder)
            round_index = self._count_runs(task.id) + 1
            run = Run(
                task_id=task.id,
                backend=effective_settings.agent,
                model=effective_settings.model,
                reasoning=effective_settings.reasoning,
                language=language,
                settings=effective_settings,
                round_index=round_index,
                review_note=(review_note or '').strip(),
                review_revision=revision,
                metrics=prepare_metrics,
                started_at=time.time(),
                status='running',
            )
            self.db.save_run(run)
            placeholder.run_id = run.id
            placeholder.phase = 'running'
            self.mission.update_task(
                task.id, branch_name=branch_name, worktree_path=worktree_path, last_run_id=run.id,
            )
            self.mission.set_stage(task.id, status=TaskStatus.RUNNING, stage='review_in_progress')
            self.mission.append_event(
                task_id=task.id,
                run_id=run.id,
                kind='review.metrics_collected',
                payload={'stage': 'prepare', **prepare_metrics},
            )
        worker = threading.Thread(
            target=self._run_task,
            args=(
                task.id,
                run.id,
                round_index,
                prompt_text,
                idle_timeout_sec,
                language,
                adapter,
            ),
            daemon=True,
        )
        with self._lock:
            placeholder.worker = worker
        worker.start()
        return run

    def _finish_failed_launch(self, task_id: str, placeholder: ActiveProcess, exc: BaseException) -> None:
        """Leave a round that never reached its worker in a final state.

        A cancelled round keeps the ABORTED that abort_task wrote (set_stage
        will not leave it); anything else becomes FAILED with an error event
        naming the phase, because the task was already showing as INGESTING.
        """
        cancelled = placeholder.cancel_requested
        if placeholder.run_id is not None:
            # Only reachable if the handoff broke after creating the Run (a
            # database or thread-start error); never leave it 'running'.
            run = self._get_run(task_id, placeholder.run_id)
            if run is not None and run.status == 'running':
                run.status = 'aborted' if cancelled else 'failed'
                run.ended_at = time.time()
                self.db.save_run(run)
        if placeholder.phase != 'preflight':
            # Prepare may have refreshed or created this task's worktree.
            task = self.db.get_task(task_id)
            if task is not None:
                try:
                    self.worktrees.cleanup_worktree(task)
                except Exception:
                    logger.exception('failed to clean up the worktree of task %s', task_id)
                self.mission.update_task(task_id, branch_name=None, worktree_path=None)
        if not cancelled:
            self.mission.append_event(
                task_id=task_id,
                run_id=placeholder.run_id,
                kind='error',
                level=EventLevel.ERROR,
                payload={
                    'message': str(exc) or exc.__class__.__name__,
                    'type': exc.__class__.__name__,
                    'phase': placeholder.phase,
                },
            )
        self.mission.set_stage(
            task_id,
            status=TaskStatus.FAILED,
            stage='preflight_failed' if placeholder.phase == 'preflight' else 'review_prepare_failed',
        )

    def abort_task(self, task_id: str) -> bool:
        """Cancel the task's current round, wherever it is.

        Returns False only when there is nothing left to cancel: no round, a
        round whose cancel was already accepted, or a round that finished.
        """
        with self._lock:
            active = self._active.get(task_id)
            if active is None:
                return False
            with self.db.locked():
                if active.cancel_requested or self.db.get_task(task_id) is None:
                    return False
                if active.run_id is not None:
                    run = self._get_run(task_id, active.run_id)
                    if run is None or run.status != 'running':
                        # Finalisation takes this lock too, so a round that
                        # already completed cannot accept a late abort while
                        # its worktree is being cleaned up.
                        return False
                # Claim teardown ownership BEFORE publishing ABORTED / control.accepted
                # so a concurrent wait_for_process_exit cannot reap a fast-exiting
                # leader between publishing the cancel and calling _terminate_process.
                process = active.process
                if process is not None:
                    mark_termination_requested(process)
                # The flag and ABORTED are published together. Every stage
                # change on the starting thread checks the flag under this
                # lock, and the worker checks it before launching the agent.
                active.cancel_requested = True
                active.cancel_event.set()
                self.mission.set_stage(task_id, status=TaskStatus.ABORTED, stage='aborted')
                self.mission.append_event(
                    task_id=task_id,
                    run_id=active.run_id,
                    kind='control.accepted',
                    payload={'action': 'abort', 'phase': active.phase},
                )
        if process is not None:
            self._terminate_process(process)
        return True

    def _persist_round_result(self, task_id: str, run: Run, language: str) -> bool:
        """Commit the result and task state together with respect to abort."""
        with self.db.locked():
            task = self.db.get_task(task_id)
            was_aborted = task is not None and task.status == TaskStatus.ABORTED
            if was_aborted:
                run.status = 'aborted'
                # Partial agent output must never certify a cancelled review.
                run.review_result = ReviewResultService.extract_result(
                    events=self._list_run_events(task_id, run.id), run=run, language=language
                )
            self.db.save_run(run)
            if task is not None:
                runs = self.db.list_runs(task_id)
                if not was_aborted and run.status == 'completed':
                    # Ensure any legacy pre-P3 completed runs missing review_result
                    # are extracted from events BEFORE syncing this newer round, so
                    # their findings are never skipped by last_synced_round.
                    missing_earlier = [
                        r
                        for r in runs
                        if r.round_index < run.round_index
                        and r.status == 'completed'
                        and r.review_result is None
                    ]
                    if missing_earlier:
                        all_events = self.db.list_events(task_id)
                        for earlier in missing_earlier:
                            earlier_lang = ReviewResultService._run_language(all_events, earlier.id)
                            earlier.review_result = ReviewResultService.extract_result(
                                events=all_events, run=earlier, language=earlier_lang
                            )
                            self.db.save_run(earlier)
                        runs = self.db.list_runs(task_id)
                task.latest_review_result = ReviewResultService.latest_result(runs)
                self.db.save_task(task)
                if not was_aborted:
                    completed = run.status == 'completed'
                    if completed:
                        FindingTracker.sync_round(
                            db=self.db,
                            task=task,
                            run=run,
                            all_runs=runs,
                        )
                    self.mission.set_stage(
                        task_id,
                        status=TaskStatus.WAITING_HUMAN if completed else TaskStatus.FAILED,
                        stage='awaiting_next_round' if completed else 'review_failed',
                    )
            return was_aborted

    def cleanup_task_worktree(self, task_id: str, *, reason: str = 'manual') -> dict[str, object]:
        if not self.try_reserve_task(task_id, 'cleanup'):
            raise RuntimeError('cannot clean up worktree while an operation is active for this task')
        try:
            task = self.db.get_task(task_id)
            if task is None:
                raise KeyError(f'task not found: {task_id}')
            runs = self.db.list_runs(task_id)
            latest_run = runs[-1] if runs else None
            return self._cleanup_task_worktree(
                task,
                run_id=latest_run.id if latest_run is not None else None,
                round_index=latest_run.round_index if latest_run is not None else None,
                reason=reason,
            )
        finally:
            self.release_task(task_id, 'cleanup')

    def _run_task(
        self,
        task_id: str,
        run_id: str,
        round_index: int,
        prompt: str,
        idle_timeout_sec: int,
        language: str = 'en',
        adapter=None,
    ) -> None:
        task: Task | None = None
        run: Run | None = None
        proc: subprocess.Popen[str] | None = None
        stdout_thread: threading.Thread | None = None
        stderr_thread: threading.Thread | None = None
        stop_pumps = threading.Event()
        try:
            task = self.db.get_task(task_id)
            run = self._get_run(task_id, run_id)
            if task is None or run is None:
                return

            # An abort accepted during the handoff found no process to kill;
            # it is honoured here, before any agent exists.
            slot_allow_unsafe = self.allow_unsafe_pr_backend
            with self._lock:
                slot = self._active.get(task.id)
                if slot is not None:
                    self._raise_if_cancelled(slot)
                    if slot.allow_unsafe_pr_backend is not None:
                        slot_allow_unsafe = slot.allow_unsafe_pr_backend
            adapter = adapter or self.adapters[run.backend]
            ensure_pr_backend_safe(task, adapter, allow_unsafe_pr_backend=slot_allow_unsafe)
            cmd = adapter.make_command(task=task, prompt=prompt)
            llm_started_at = time.perf_counter()
            agent_event_count = 0
            agent_text_bytes = 0
            round_started_payload: dict[str, Any] = {
                'entrypoint': cmd[:4],
                'backend': run.backend,
                # The model and reasoning effort handed to the agent CLI;
                # None means the CLI's own default.
                'model': getattr(adapter, 'model', run.model),
                'reasoning': getattr(adapter, 'reasoning', run.reasoning),
                'language': language,
                'worktree_path': task.worktree_path,
                'idle_timeout_sec': idle_timeout_sec,
                'round_index': round_index,
                'review_revision': run.review_revision,
                'pr_head_sha': task.pr_head_sha,
            }
            if run.settings is not None:
                round_started_payload['settings'] = run.settings.model_dump()
            self.mission.append_event(
                task_id=task.id,
                run_id=run.id,
                kind='review.round_started',
                payload=round_started_payload,
            )
            extra_env_fn = getattr(adapter, 'extra_env', None)
            adapter_extra_env = extra_env_fn(task=task) if callable(extra_env_fn) else None
            proc = spawn_managed_process(
                cmd,
                cwd=task.worktree_path or task.repo_path,
                # The prompt is an argument, but every CLI also reads a
                # non-TTY stdin: codex exec appends it to the prompt, opencode
                # reads it to EOF first, claude waits 3s for it. An inherited
                # pipe that never closes would block or stall the round.
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding='utf-8',
                errors='replace',
                bufsize=1,
                env=prepare_static_review_env(
                    self.worktrees.runtime_root,
                    backend=getattr(adapter, 'name', run.backend),
                    extra_env=adapter_extra_env,
                ),
            )
            with self._lock:
                slot = self._active.get(task.id)
                if slot is None:
                    slot = ActiveProcess(task_id=task.id, run_id=run.id, process=None, worker=None, phase='running')
                    self._active[task.id] = slot
                # Register on the same slot so a cancel accepted while the
                # agent was spawning is not lost with a replaced entry.
                slot.process = proc
                slot.worker = threading.current_thread()
                cancelled_while_spawning = slot.cancel_requested
                if cancelled_while_spawning:
                    mark_termination_requested(proc)
            if cancelled_while_spawning:
                # abort_task had no process to kill. Stopping it here lets the
                # normal exit path below finalise the round as aborted.
                self._terminate_process(proc)

            # Bounded queue caps RAM under chatty CLIs while explicit EOF
            # sentinels wake the consumer immediately on pipe close (eliminating
            # the 500ms queue timeout stall on every completed/aborted round).
            line_queue: queue.Queue[tuple[str, str | None]] = queue.Queue(maxsize=2048)
            last_activity_at = time.monotonic()

            def _put_eof(stream_name: str) -> None:
                while True:
                    try:
                        line_queue.put(('__eof__', stream_name), timeout=0.05)
                        return
                    except queue.Full:
                        if stop_pumps.is_set():
                            try:
                                line_queue.get_nowait()
                            except queue.Empty:
                                pass

            def pump(stream_name: str, stream) -> None:
                if stream is None:
                    _put_eof(stream_name)
                    return
                try:
                    for line in iter(stream.readline, ''):
                        while not stop_pumps.is_set():
                            try:
                                line_queue.put((stream_name, line), timeout=0.1)
                                break
                            except queue.Full:
                                continue
                        if stop_pumps.is_set():
                            break
                except Exception:
                    pass
                finally:
                    try:
                        stream.close()
                    except Exception:
                        pass
                    _put_eof(stream_name)

            stdout_thread = threading.Thread(target=pump, args=('stdout', proc.stdout), daemon=True)
            stderr_thread = threading.Thread(target=pump, args=('stderr', proc.stderr), daemon=True)
            stdout_thread.start()
            stderr_thread.start()
            open_streams = 2

            while open_streams > 0 or not line_queue.empty():
                remaining_idle = idle_timeout_sec - (time.monotonic() - last_activity_at)
                if remaining_idle <= 0 and line_queue.empty():
                    stop_pumps.set()
                    self.mission.append_event(
                        task_id=task.id,
                        run_id=run.id,
                        kind='warning',
                        level=EventLevel.WARNING,
                        payload={
                            'message': f'No new output for {idle_timeout_sec}s; terminating stalled review round',
                            'reason': 'idle_timeout',
                            'round_index': round_index,
                        },
                    )
                    self._terminate_process(proc)
                    raise IdleTimeoutError(f'No new output for {idle_timeout_sec}s')
                try:
                    stream_name, line = line_queue.get(timeout=min(0.1, max(0.01, remaining_idle)))
                except queue.Empty:
                    # Do NOT call proc.poll() while reader threads are alive:
                    # reaping the leader before pipes hit EOF would release its
                    # PID/PGID and hide any grandchild still holding the pipes.
                    if open_streams == 0 and line_queue.empty():
                        break
                    continue

                if stream_name == '__eof__':
                    open_streams = max(0, open_streams - 1)
                    continue
                if line is None:
                    continue

                last_activity_at = time.monotonic()
                events = adapter.parse_stdout_line(line) if stream_name == 'stdout' else adapter.parse_stderr_line(line)
                for event in events:
                    agent_event_count += 1
                    text = event.payload.get('text')
                    if event.kind == 'agent.text' and isinstance(text, str):
                        agent_text_bytes += len(text.encode('utf-8'))
                    if 'session_id' in event.payload and not run.backend_session_id:
                        run.backend_session_id = str(event.payload['session_id'])
                        self.db.save_run(run)
                    self.mission.append_event(
                        task_id=task.id,
                        run_id=run.id,
                        kind=event.kind,
                        level=EventLevel(event.level),
                        payload=event.payload,
                    )

            stdout_thread.join(timeout=2.0)
            stderr_thread.join(timeout=2.0)
            exit_code = wait_for_process_exit(proc, timeout=5)
            run.ended_at = time.time()
            run.exit_code = exit_code
            run.status = 'completed' if exit_code == 0 else 'failed'
            parse_started_at = time.perf_counter()
            run.review_result = ReviewResultService.extract_result(
                events=self._list_run_events(task_id, run.id), run=run, language=language
            )
            parse_result_ms = int((time.perf_counter() - parse_started_at) * 1000)
            run.metrics.update({
                'llm_wall_time_ms': int((time.perf_counter() - llm_started_at) * 1000),
                'parse_result_ms': parse_result_ms,
                'agent_event_count': agent_event_count,
                'agent_text_bytes': agent_text_bytes,
                'round_duration_ms': int((run.ended_at - run.started_at) * 1000),
            })
            was_aborted = self._persist_round_result(task.id, run, language)

            if run.review_result is not None:
                self.mission.append_event(
                    task_id=task.id,
                    run_id=run.id,
                    kind='review.result_extracted',
                    level=EventLevel.WARNING if run.review_result.verdict == 'concerns' else EventLevel.INFO,
                    payload={
                        'round_index': round_index,
                        'verdict': run.review_result.verdict,
                        'finding_count': run.review_result.finding_count,
                        'severity_counts': run.review_result.severity_counts,
                        'parse_mode': run.review_result.parse_mode,
                        'summary': run.review_result.summary,
                    },
                )
            self.mission.append_event(
                task_id=task.id,
                run_id=run.id,
                kind='review.metrics_collected',
                payload={'stage': 'finish', **run.metrics},
            )

            self.mission.append_event(
                task_id=task.id,
                run_id=run.id,
                kind='review.round_finished',
                level=EventLevel.INFO if exit_code == 0 else EventLevel.ERROR,
                payload={
                    'exit_code': exit_code,
                    'session_id': run.backend_session_id,
                    'round_index': round_index,
                    **({'reason': 'aborted'} if was_aborted else {}),
                    'verdict': run.review_result.verdict if run.review_result is not None else None,
                    'finding_count': run.review_result.finding_count if run.review_result is not None else 0,
                    'severity_counts': run.review_result.severity_counts if run.review_result is not None else {},
                },
            )
        except Exception as exc:
            stop_pumps.set()
            if proc is not None and proc.returncode is None:
                self._terminate_process(proc)
            if task is None or run is None:
                logger.exception('review worker failed before loading task/run %s/%s', task_id, run_id)
                return
            run.ended_at = time.time()
            run.exit_code = -2 if isinstance(exc, IdleTimeoutError) else -1
            run.status = 'failed'
            parse_started_at = time.perf_counter()
            run.review_result = ReviewResultService.extract_result(
                events=self._list_run_events(task_id, run.id), run=run, language=language
            )
            parse_result_ms = int((time.perf_counter() - parse_started_at) * 1000)
            llm_elapsed_ms = int((time.perf_counter() - llm_started_at) * 1000) if 'llm_started_at' in locals() else 0
            run.metrics.update({
                'llm_wall_time_ms': llm_elapsed_ms,
                'parse_result_ms': parse_result_ms,
                'agent_event_count': agent_event_count if 'agent_event_count' in locals() else 0,
                'agent_text_bytes': agent_text_bytes if 'agent_text_bytes' in locals() else 0,
                'round_duration_ms': int((run.ended_at - run.started_at) * 1000),
            })
            was_aborted = self._persist_round_result(task.id, run, language)
            if not was_aborted:
                # A cancelled round is reported by control.accepted and the
                # 'aborted' round_finished below; it is not an error.
                self.mission.append_event(
                    task_id=task.id,
                    run_id=run.id,
                    kind='error',
                    level=EventLevel.ERROR,
                    payload={'message': str(exc), 'type': exc.__class__.__name__, 'round_index': round_index},
                )
            self.mission.append_event(
                task_id=task.id,
                run_id=run.id,
                kind='review.metrics_collected',
                payload={'stage': 'finish', **run.metrics},
            )
            self.mission.append_event(
                task_id=task.id,
                run_id=run.id,
                kind='review.round_finished',
                level=EventLevel.ERROR,
                payload={
                    'exit_code': run.exit_code,
                    'session_id': run.backend_session_id,
                    'reason': 'aborted' if was_aborted else ('idle_timeout' if isinstance(exc, IdleTimeoutError) else 'exception'),
                    'round_index': round_index,
                    'verdict': run.review_result.verdict if run.review_result is not None else 'failed',
                    'finding_count': run.review_result.finding_count if run.review_result is not None else 0,
                },
            )
        finally:
            stop_pumps.set()
            if stdout_thread is not None:
                stdout_thread.join(timeout=2.0)
            if stderr_thread is not None:
                stderr_thread.join(timeout=2.0)
            if proc is not None:
                _close_pipes_if_idle(proc, ((stdout_thread, proc.stdout), (stderr_thread, proc.stderr)))
            try:
                if task is not None and self._should_auto_cleanup_worktree(task.repo_path):
                    self._cleanup_task_worktree(
                        task,
                        run_id=run.id if run is not None else None,
                        round_index=round_index,
                        reason='round_finished',
                    )
            finally:
                self._release_slot_and_lease(task_id)

    @staticmethod
    def _terminate_process(proc: subprocess.Popen[str]) -> None:
        terminate_process_tree(proc)

    def _preflight_check(
        self,
        task: Task,
        *,
        adapter: RunnerAdapter | None = None,
        # 150s, not 60s: the first call after a backend's background service
        # cold-starts (observed with opencode) can exceed 60s.
        probe_timeout_sec: int = 150,
        allow_unsafe_pr_backend: bool | None = None,
    ) -> None:
        adapter = adapter or self.adapters.get(task.backend)
        if adapter is None:
            raise BackendUnavailableError(
                f'backend adapter not configured: {task.backend}. '
                f'Available: {", ".join(sorted(self.adapters)) or "(none)"}'
            )
        # The reserved slot (if this call is part of start_task) carries the
        # cancellation flag, per-round override, and receives the probe process.
        # Standalone calls (tests, manual probes) simply run uncancellable.
        with self._lock:
            active = self._active.get(task.id)

        if allow_unsafe_pr_backend is not None:
            eff_allow_unsafe = allow_unsafe_pr_backend
        elif active is not None and active.allow_unsafe_pr_backend is not None:
            eff_allow_unsafe = active.allow_unsafe_pr_backend
        else:
            eff_allow_unsafe = self.allow_unsafe_pr_backend
        ensure_pr_backend_safe(task, adapter, allow_unsafe_pr_backend=eff_allow_unsafe)

        backend_name = adapter.name
        # The backend key and the program name differ for most adapters
        # (claude-code -> claude, copilot -> gh); probing the key would reject
        # a CLI that is installed and working.
        executable = adapter.executable_name()
        # resolve_executable() is what make_command() uses to launch, and it
        # honours PATHEXT so npm/gh/codex .cmd shims resolve on Windows. It
        # returns the bare name unchanged when nothing was found.
        if resolve_executable(executable) == executable and shutil.which(executable) is None:
            raise PreflightError(
                f'{executable} (backend "{backend_name}") is not installed or not in PATH. '
                f'Install it before starting a review.'
            )

        probe = adapter.probe_command()
        if probe is not None:
            if active is not None:
                self._raise_if_cancelled(active)
            try:
                # Managed spawn (not subprocess.run) so the probe is visible in
                # the active slot, bound to its own process group / Windows Job
                # Object before executing, and cleanly cancellable.
                extra_env_fn = getattr(adapter, 'extra_env', None)
                probe_extra_env = extra_env_fn(task=task) if callable(extra_env_fn) else None
                probe_proc = spawn_managed_process(
                    probe,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    cwd=task.repo_path,
                    env=scrub_subprocess_env(
                        backend=backend_name,
                        extra_env=probe_extra_env,
                    ),
                )
            except FileNotFoundError:
                raise PreflightError(f'{executable} executable not found.')
            cancelled_before_register = False
            with self._lock:
                if active is not None:
                    if active.cancel_requested:
                        # Abort landed while we were spawning: claim ownership
                        # under self._lock, then tear down outside the lock.
                        mark_termination_requested(probe_proc)
                        cancelled_before_register = True
                    else:
                        active.process = probe_proc
            if cancelled_before_register:
                self._terminate_process(probe_proc)
                _close_pipes_if_idle(probe_proc)
                raise RoundCancelledError('review round was cancelled before the preflight probe started')
            try:
                stdout_text, stderr_text = self._await_probe(
                    probe_proc,
                    active=active,
                    probe_timeout_sec=probe_timeout_sec,
                    executable=executable,
                )
            except BaseException:
                # Covers Ctrl+C in `amc review`: the probe runs in its own
                # session, so the terminal's SIGINT never reached it.
                self._terminate_process(probe_proc)
                raise
            finally:
                with self._lock:
                    if active is not None and active.process is probe_proc:
                        active.process = None
            if active is not None and active.cancel_requested:
                raise RoundCancelledError('review round was cancelled while the preflight probe was finishing')
            if probe_proc.returncode != 0:
                stderr_preview = (stderr_text or '').strip()[:300]
                raise PreflightError(
                    f'{executable} preflight test failed (exit {probe_proc.returncode}). '
                    f'Check your API key and configuration. stderr: {stderr_preview}'
                )

        self.mission.append_event(
            task_id=task.id,
            kind='task.preflight_passed',
            payload={'backend': backend_name, 'executable': executable},
        )

    def _await_probe(
        self,
        probe_proc: subprocess.Popen[str],
        *,
        active: ActiveProcess | None,
        probe_timeout_sec: int,
        executable: str,
    ) -> tuple[str, str]:
        """Wait for the probe while watching for cancellation and timeout.

        Reads stdout/stderr on daemon threads and reaps via
        ``wait_for_process_exit`` instead of ``Popen.communicate``, so a
        concurrent ``abort_task`` termination retains exclusive reap ownership
        until the entire process group has been torn down.
        """
        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []
        streams_done = threading.Event()
        streams_lock = threading.Lock()
        remaining_streams = 2

        def drain(stream, target: list[str]) -> None:
            nonlocal remaining_streams
            try:
                if stream is not None:
                    data = stream.read()
                    if data:
                        target.append(data)
            except Exception:
                pass
            finally:
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
                with streams_lock:
                    remaining_streams -= 1
                    if remaining_streams <= 0:
                        streams_done.set()

        stdout_thread = threading.Thread(target=drain, args=(probe_proc.stdout, stdout_chunks), daemon=True)
        stderr_thread = threading.Thread(target=drain, args=(probe_proc.stderr, stderr_chunks), daemon=True)
        stdout_thread.start()
        stderr_thread.start()

        deadline = time.monotonic() + probe_timeout_sec
        try:
            while True:
                now = time.monotonic()
                cancelled = active is not None and active.cancel_requested
                if cancelled or now >= deadline:
                    self._terminate_process(probe_proc)
                    stdout_thread.join(timeout=2)
                    stderr_thread.join(timeout=2)
                    if cancelled:
                        raise RoundCancelledError(
                            'review round was cancelled while the preflight probe was running'
                        ) from None
                    raise PreflightError(
                        f'{executable} preflight test timed out after {probe_timeout_sec}s. '
                        f'The LLM backend may be unreachable or still cold-starting.'
                    ) from None

                remaining = deadline - now
                if streams_done.is_set() and not stdout_thread.is_alive() and not stderr_thread.is_alive():
                    try:
                        wait_for_process_exit(probe_proc, timeout=min(0.1, max(0.01, remaining)))
                        return ''.join(stdout_chunks), ''.join(stderr_chunks)
                    except subprocess.TimeoutExpired:
                        continue

                streams_done.wait(timeout=min(0.025, max(0.005, remaining)))
        finally:
            _close_pipes_if_idle(probe_proc, ((stdout_thread, probe_proc.stdout), (stderr_thread, probe_proc.stderr)))

    @staticmethod
    def _idle_timeout_seconds(repo_path: str) -> int:
        cfg = load_repo_config(repo_path)
        execution_cfg = cfg.get('execution', {}) if isinstance(cfg, dict) else {}
        try:
            timeout = int(execution_cfg.get('idle_timeout_sec', 180))
        except (TypeError, ValueError):
            timeout = 180
        return max(timeout, 30)

    @staticmethod
    def _should_auto_cleanup_worktree(repo_path: str) -> bool:
        cfg = load_repo_config(repo_path)
        worktree_cfg = cfg.get('worktree', {}) if isinstance(cfg, dict) else {}
        return bool(worktree_cfg.get('auto_cleanup', True))

    def _cleanup_task_worktree(
        self,
        task: Task,
        *,
        run_id: str | None,
        round_index: int | None,
        reason: str,
    ) -> dict[str, object]:
        result = self.worktrees.cleanup_worktree(task)
        fresh_task = self.db.get_task(task.id) or task
        if not result.get('exists_after'):
            fresh_task.worktree_path = None
        if result.get('branch_removed') and (fresh_task.branch_name or '') == f'review/{task.id}':
            fresh_task.branch_name = None
        fresh_task.updated_at = time.time()
        self.db.save_task(fresh_task)

        self.mission.append_event(
            task_id=task.id,
            run_id=run_id,
            kind='task.worktree_cleaned' if not result['errors'] else 'task.worktree_cleanup_failed',
            level=EventLevel.INFO if not result['errors'] else EventLevel.WARNING,
            payload={
                'reason': reason,
                'round_index': round_index,
                'worktree_path': result['worktree_path'],
                'removed': result['removed'],
                'branch_name': result['branch_name'],
                'branch_removed': result['branch_removed'],
                'errors': result['errors'],
            },
        )
        return result

    def _review_scope(self, task: Task) -> dict | None:
        path = self.artifacts.task_dir(task.id) / 'context' / 'review_scope.json'
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        return {
            'include_paths': list(data.get('include_paths') or []),
            'exclude_paths': list(data.get('exclude_paths') or []),
        }

    def _refresh_pull_request_snapshot(self, task: Task) -> Task:
        if task.source_type != 'pull_request' or not task.source_url:
            return task

        previous_head_sha = task.pr_head_sha
        previous_changed_files = len(task.review_paths)
        try:
            pull_request = fetch_pull_request(task.source_url)
        except Exception as exc:
            self.mission.append_event(
                task_id=task.id,
                kind='task.pull_request_refresh_failed',
                level=EventLevel.ERROR,
                payload={'source_url': task.source_url, 'message': str(exc)},
            )
            raise PullRequestRefreshError(f'failed to refresh latest PR snapshot: {exc}') from exc

        scope = self._review_scope(task)
        if scope is not None:
            from dataclasses import replace

            kept, _ = filter_review_paths(pull_request.changed_files, include_patterns=scope['include_paths'], exclude_patterns=scope['exclude_paths'])
            allowed = set(kept)
            pull_request = replace(
                pull_request,
                files=[item for item in pull_request.files if str(item.get('filename', '')).strip() in allowed],
                review_comments=[item for item in pull_request.review_comments if not item.get('path') or item['path'] in allowed],
            )
        raw_pr = pull_request.raw_pr
        # Field update, not save_task(task): `task` was read before the
        # network call, and saving it would roll back an abort made meanwhile.
        task = self.mission.update_task(
            task.id,
            title=pull_request.task_title,
            description=pull_request.to_description(review_focus=task.review_focus),
            pr_owner=pull_request.owner,
            pr_repo=pull_request.repo,
            pr_number=pull_request.pr_number,
            pr_head_ref=str(raw_pr.get('head', {}).get('ref') or '') or None,
            pr_head_sha=str(raw_pr.get('head', {}).get('sha') or '') or None,
            pr_base_ref=str(raw_pr.get('base', {}).get('ref') or '') or None,
            review_paths=pull_request.changed_files,
        )

        pr_json_path = self.artifacts.write_text(task.id, 'context/pull_request.json', pull_request.to_json())
        pr_md_path = self.artifacts.write_text(
            task.id,
            'context/pull_request.md',
            task.description,
        )
        self.mission.append_event(
            task_id=task.id,
            kind='task.pull_request_refreshed',
            payload={
                'source_url': task.source_url,
                'previous_head_sha': previous_head_sha,
                'head_sha': task.pr_head_sha,
                'head_changed': previous_head_sha != task.pr_head_sha,
                'changed_files': len(task.review_paths),
                'previous_changed_files': previous_changed_files,
                'reviews': len(pull_request.reviews),
                'comments': len(pull_request.issue_comments) + len(pull_request.review_comments),
                'artifact_paths': [pr_json_path, pr_md_path],
            },
        )
        return self.db.get_task(task.id) or task

    def _refresh_local_snapshot(self, task: Task) -> Task:
        """Recapture local changes before every review round."""
        repo = Path(task.repo_path).resolve()
        candidates = [
            self.artifacts.runtime_root / 'tasks',
            self.worktrees._worktrees_root_for_repo(task.repo_path),
            *self.db.generated_paths(),
        ]
        generated_paths: list[str] = []
        for path in candidates:
            absolute = path.resolve()
            try:
                generated_paths.append(absolute.relative_to(repo).as_posix())
            except ValueError:
                continue
        previous_head = task.local_head_sha
        previous_snapshot = task.local_snapshot_sha
        head_sha, snapshot_sha, base, changed_files, patch = capture_local_snapshot(
            str(repo), task.pr_base_ref, generated_paths=generated_paths,
        )
        scope = self._review_scope(task)
        if scope is not None:
            changed_files, _ = filter_review_paths(changed_files, include_patterns=scope['include_paths'], exclude_patterns=scope['exclude_paths'])
            patch = filter_unified_diff(patch, set(changed_files))
        uncovered_submodules = detect_dirty_submodules(str(repo))
        # Field update, not save_task(task): saving the object read before
        # the snapshot would roll back an abort accepted while it was taken.
        task = self.mission.update_task(
            task.id,
            local_head_sha=head_sha,
            local_snapshot_sha=snapshot_sha,
            pr_base_ref=base,
            review_paths=changed_files,
            uncovered_submodules=uncovered_submodules,
        )
        patch_path = self.artifacts.write_text(task.id, 'context/local_diff.patch', patch)
        self.mission.append_event(
            task_id=task.id,
            kind='task.local_snapshot_refreshed',
            payload={
                'previous_head_sha': previous_head,
                'head_sha': head_sha,
                'previous_snapshot_sha': previous_snapshot,
                'snapshot_sha': snapshot_sha,
                'changed_files': len(changed_files),
                'uncovered_submodules': uncovered_submodules,
                'artifact_path': patch_path,
            },
        )
        if uncovered_submodules:
            self.mission.append_event(
                task_id=task.id,
                kind='task.uncovered_submodules_detected',
                level=EventLevel.WARNING,
                payload={
                    'submodules': uncovered_submodules,
                    'message': (
                        'Uncommitted changes inside git submodule(s) are not included in the '
                        f'parent snapshot and are uncovered by this review: {", ".join(uncovered_submodules)}'
                    ),
                },
            )
        return self.db.get_task(task.id) or task
