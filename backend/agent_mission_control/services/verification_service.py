"""Decoupled cross-model Cold Falsification execution service.

Sibling to :class:`agent_mission_control.core.validation.ValidationService`:
- Shares the per-task exclusive reservation slot on ``ExecutionService`` so
  reviews, validations, verifications, and task deletions never race.
- Runs against the exact frozen snapshot worktree (never refreshes the local
  snapshot) so primary reviewer and verifier inspect byte-identical code.
- Executes strictly 1 bounded pass (no infinite agent debate loops).
- Never mutates ``TrackedFinding.status`` or auto-dismisses findings; persists
  independent evidence rows in SQLite ``finding_attestations``.
"""
from __future__ import annotations

import inspect
import logging
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from uuid import uuid4

from agent_mission_control.adapters.base import RunnerAdapter
from agent_mission_control.core.backend_detector import BackendDetector
from agent_mission_control.core.config import UNSET, SettingsResolver
from agent_mission_control.core.context_compiler import normalize_review_language
from agent_mission_control.core.db import Database
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import (
    EventLevel,
    FindingAttestation,
    FindingStatus,
    RunSettings,
    Task,
    TaskStatus,
    TrackedFinding,
)
from agent_mission_control.core.proc import (
    mark_termination_requested,
    run_managed_line_process,
    run_text,
    terminate_process_tree,
    wait_for_process_exit,
)
from agent_mission_control.core.command_guard import prepare_static_review_env
from agent_mission_control.core.reviewer_selection import select_reviewer_backend
from agent_mission_control.core.verification_protocol import (
    build_falsification_prompt,
    parse_falsification_output,
    summarize_attestations,
)
from agent_mission_control.core.worktree import WorktreeManager
from agent_mission_control.services.artifact_store import ArtifactStore
from agent_mission_control.services.review_result_service import ReviewResultService

logger = logging.getLogger(__name__)

_OPEN_FINDING_STATUSES = {
    FindingStatus.NEW,
    FindingStatus.PERSISTENT,
    FindingStatus.UNVERIFIED,
    FindingStatus.LIKELY_FIXED,
}


@dataclass
class _ActiveVerification:
    id: str
    task_id: str
    backend: str
    model: str | None
    reasoning: str | None
    cross_model: bool
    selection_reason: str
    selection_note: str | None
    started_at: float = field(default_factory=time.time)
    process: subprocess.Popen[str] | None = None
    cancel_requested: bool = False
    done: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None
    error: str | None = None


class VerificationService:
    """Runs bounded single-pass cross-model Cold Falsification on tracked findings."""

    def __init__(
        self,
        *,
        db: Database,
        mission: MissionEngine,
        worktrees: WorktreeManager,
        artifacts: ArtifactStore,
        adapters: dict[str, RunnerAdapter],
        execution=None,
        adapter_factory: Callable[..., RunnerAdapter] | None = None,
        detect_all_fn: Callable[[], list[Any]] | None = None,
    ):
        self.db = db
        self.mission = mission
        self.worktrees = worktrees
        self.artifacts = artifacts
        self.adapters = adapters
        self.execution = execution
        self.adapter_factory = adapter_factory
        self._detect_all = detect_all_fn or BackendDetector.detect_all

        self._lock = threading.Lock()
        self._active: dict[str, _ActiveVerification] = {}
        self._by_id: dict[str, _ActiveVerification] = {}

    def is_verifying(self, task_id: str) -> bool:
        with self._lock:
            entry = self._active.get(task_id)
            return entry is not None and not entry.done.is_set()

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

    def _primary_backend_for_task(self, task: Task) -> str:
        runs = self.db.list_runs(task.id)
        for run in reversed(runs):
            if run.status in ('completed', 'finished') and run.backend:
                return run.backend
        if runs and runs[-1].backend:
            return runs[-1].backend
        return task.backend

    def _select_targets(
        self,
        task_id: str,
        finding_ids: list[str] | None,
    ) -> list[TrackedFinding]:
        all_findings = self.db.list_findings(task_id)
        if finding_ids:
            wanted = {fid.strip() for fid in finding_ids if fid and fid.strip()}
            selected = [f for f in all_findings if f.id in wanted]
            if not selected:
                raise ValueError('none of the requested finding_ids exist on this task')
            return selected
        open_findings = [f for f in all_findings if f.status in _OPEN_FINDING_STATUSES]
        if not open_findings:
            raise ValueError('no open findings to verify')
        return open_findings

    def start_verification(
        self,
        task_id: str,
        *,
        backend: str | None = None,
        model: str | None = None,
        reasoning: str | None = None,
        finding_ids: list[str] | None = None,
        language: str = 'en',
        timeout_sec: float = 180.0,
    ) -> dict[str, Any]:
        """Validate inputs, reserve the task slot, and start 1-pass Cold Falsification."""
        clean_lang = normalize_review_language(language)
        task = self.db.get_task(task_id)
        if task is None:
            raise KeyError(f'task not found: {task_id}')
        task = ReviewResultService.backfill_task(db=self.db, task=task)

        targets = self._select_targets(task_id, finding_ids)
        primary_backend = self._primary_backend_for_task(task)
        requested_backend = (backend or '').strip() or None
        if requested_backend and requested_backend.lower() == 'auto':
            requested_backend = None

        installed_names = [cap.name for cap in self._detect_all()]
        selection = select_reviewer_backend(
            requested=requested_backend,
            exclude=primary_backend if requested_backend is None else None,
            installed=installed_names,
        )
        if selection.backend is None:
            raise RuntimeError(
                selection.note
                or 'No supported coding agent CLI detected on PATH for verification.'
            )

        resolved_settings = SettingsResolver.resolve(
            task.repo_path,
            round_agent=selection.backend,
            round_model=(model.strip() or None) if model is not None else UNSET,
            round_reasoning=(reasoning.strip() or None) if reasoning is not None else UNSET,
            round_language=clean_lang,
        )
        if resolved_settings.agent not in self.adapters and self.adapter_factory is None:
            raise RuntimeError(f'verifier backend adapter not found: {resolved_settings.agent}')

        cross_model = resolved_settings.agent != primary_backend
        selection_note = selection.note
        if not cross_model and not selection_note:
            selection_note = (
                f'Verifier backend ({resolved_settings.agent}) matches primary reviewer '
                f'({primary_backend}); running cold-context verification without cross-vendor diversity.'
            )

        reserved = False
        if self.execution is not None and hasattr(self.execution, 'try_reserve_task'):
            if not self.execution.try_reserve_task(task_id, 'verification'):
                raise RuntimeError('task is currently busy; wait for the active operation to finish')
            reserved = True

        verification_id = uuid4().hex[:12]
        active = _ActiveVerification(
            id=verification_id,
            task_id=task_id,
            backend=resolved_settings.agent,
            model=resolved_settings.model,
            reasoning=resolved_settings.reasoning,
            cross_model=cross_model,
            selection_reason=selection.reason,
            selection_note=selection_note,
        )

        with self._lock:
            self._active[task_id] = active
            self._by_id[verification_id] = active
            if len(self._by_id) > 256:
                for old_id in list(self._by_id.keys()):
                    if old_id != verification_id and self._by_id[old_id].done.is_set():
                        self._by_id.pop(old_id, None)
                        if len(self._by_id) <= 256:
                            break

        try:
            worker = threading.Thread(
                target=self._run_guarded,
                args=(active, task, targets, resolved_settings, primary_backend, float(timeout_sec), reserved),
                name=f'amc-verify-{task_id[:8]}',
                daemon=True,
            )
            worker.start()
        except BaseException:
            active.done.set()
            with self._lock:
                if self._active.get(task_id) is active:
                    self._active.pop(task_id, None)
            if reserved and self.execution is not None:
                self.execution.release_task(task_id, 'verification')
            raise

        return {
            'ok': True,
            'verification_id': verification_id,
            'task_id': task_id,
            'primary_backend': primary_backend,
            'verifier_backend': resolved_settings.agent,
            'model': resolved_settings.model,
            'reasoning': resolved_settings.reasoning,
            'cross_model': cross_model,
            'selection_reason': selection.reason,
            'selection_note': selection_note,
            'target_finding_ids': [f.id for f in targets],
            'target_count': len(targets),
        }

    def wait(
        self,
        task_id: str,
        timeout: float | None = None,
        *,
        verification_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            active = self._by_id.get(verification_id) if verification_id else self._active.get(task_id)
        if active is None:
            return None
        active.done.wait(timeout=timeout)
        if not active.done.is_set():
            return None
        return active.result

    def run_verification_sync(
        self,
        task_id: str,
        *,
        backend: str | None = None,
        model: str | None = None,
        reasoning: str | None = None,
        finding_ids: list[str] | None = None,
        language: str = 'en',
        timeout_sec: float = 180.0,
    ) -> dict[str, Any]:
        """Run 1-pass Cold Falsification synchronously and return its structured summary."""
        started = self.start_verification(
            task_id,
            backend=backend,
            model=model,
            reasoning=reasoning,
            finding_ids=finding_ids,
            language=language,
            timeout_sec=timeout_sec,
        )
        with self._lock:
            active = self._active.get(task_id)
        if active is not None:
            active.done.wait(timeout=max(5.0, float(timeout_sec) + 15.0))
            if active.result is not None:
                return active.result
            if active.error:
                return {**started, 'ok': False, 'error': active.error}
        return {**started, 'ok': False, 'error': 'verification did not produce a result'}

    def abort_verification(self, task_id: str) -> bool:
        with self._lock:
            active = self._active.get(task_id)
            if active is None or active.done.is_set() or active.cancel_requested:
                return False
            active.cancel_requested = True
            proc = active.process

        if proc is not None:
            mark_termination_requested(proc)
            terminate_process_tree(proc, grace_sec=2.0)
            try:
                wait_for_process_exit(proc, timeout=3.0)
            except subprocess.TimeoutExpired:
                pass
        return True

    def _run_guarded(
        self,
        active: _ActiveVerification,
        task: Task,
        targets: list[TrackedFinding],
        settings: RunSettings,
        primary_backend: str,
        timeout_sec: float,
        reserved: bool,
    ) -> None:
        prev_status = task.status
        prev_stage = task.current_stage
        try:
            active.result = self._execute_verification(
                active, task, targets, settings, primary_backend, timeout_sec
            )
        except Exception as exc:
            active.error = str(exc)
            active.result = {
                'ok': False,
                'verification_id': active.id,
                'task_id': task.id,
                'verifier_backend': active.backend,
                'cross_model': active.cross_model,
                'error': str(exc),
            }
            logger.exception('Verification %s failed for task %s', active.id, task.id)
            try:
                self.mission.append_event(
                    task_id=task.id,
                    kind='verification.failed',
                    level=EventLevel.ERROR,
                    payload={
                        'verification_id': active.id,
                        'backend': active.backend,
                        'cross_model': active.cross_model,
                        'error': str(exc),
                    },
                )
            except Exception:
                pass
        finally:
            # Restore task to an interactive state without clobbering existing findings.
            try:
                latest = self.db.get_task(task.id)
                if latest is not None and latest.status == TaskStatus.VALIDATING:
                    restored_status = (
                        prev_status
                        if prev_status in (TaskStatus.WAITING_HUMAN, TaskStatus.COMPLETED, TaskStatus.CONTEXT_READY)
                        else TaskStatus.WAITING_HUMAN
                    )
                    restored_stage = (
                        'verification_completed'
                        if (active.result and active.result.get('ok'))
                        else ('verification_aborted' if active.cancel_requested else prev_stage)
                    )
                    self.mission.set_stage(task.id, status=restored_status, stage=restored_stage)
            except Exception:
                logger.exception('Failed to restore task %s stage after verification', task.id)
            try:
                if reserved and self.execution is not None:
                    self.execution.release_task(task.id, 'verification')
            finally:
                active.done.set()

    def _create_ephemeral_worktree(self, task: Task, revision: str, suffix: str) -> tuple[str, bool, str]:
        """Create a fresh isolated detached worktree at ``revision`` for Cold Falsification."""
        wt_root = self.worktrees._worktrees_root_for_repo(task.repo_path)
        wt_root.mkdir(parents=True, exist_ok=True)
        path = wt_root / f'{task.id}-{suffix}'
        if path.exists():
            run_text(['git', '-C', task.repo_path, 'worktree', 'remove', '--force', str(path)], timeout=15)
            shutil.rmtree(path, ignore_errors=True)
        res = run_text(
            ['git', '-C', task.repo_path, 'worktree', 'add', '--detach', str(path), revision],
            timeout=30,
        )
        if res.returncode == 0 and path.is_dir():
            return str(path), True, ''
        err_msg = (res.stderr or res.stdout or f'git worktree add exited {res.returncode}').strip()
        return '', False, err_msg

    def _remove_ephemeral_worktree(self, repo_path: str, wt_path: str) -> None:
        if not wt_path:
            return
        try:
            run_text(['git', '-C', repo_path, 'worktree', 'remove', '--force', wt_path], timeout=15)
        except Exception:
            pass
        shutil.rmtree(wt_path, ignore_errors=True)

    def _resolve_frozen_revision(self, task: Task) -> str:
        candidate = (
            task.local_snapshot_sha
            if task.source_type in ('local_diff', 'local')
            else (task.pr_head_sha or task.local_snapshot_sha)
        )
        if candidate:
            probe = run_text(
                ['git', '-C', task.repo_path, 'rev-parse', '--verify', f'{candidate}^{{commit}}'],
                timeout=15,
            )
            if probe.returncode == 0:
                return candidate
        _branch, _wt, revision = self.worktrees.ensure_worktree(task)
        return revision

    def _execute_verification(
        self,
        active: _ActiveVerification,
        task: Task,
        targets: list[TrackedFinding],
        settings: RunSettings,
        primary_backend: str,
        timeout_sec: float,
    ) -> dict[str, Any]:
        adapter = self._build_adapter(settings)
        if adapter is None:
            raise RuntimeError(f'verifier backend adapter not found: {settings.agent}')

        effective_model = getattr(adapter, 'model', settings.model)
        effective_reasoning = (
            getattr(adapter, 'reasoning', getattr(adapter, 'variant', None))
            if hasattr(adapter, 'reasoning') or hasattr(adapter, 'variant')
            else settings.reasoning
        )
        active.model = effective_model
        active.reasoning = effective_reasoning

        self.mission.set_stage(task.id, status=TaskStatus.VALIDATING, stage='verifying_findings')
        self.mission.append_event(
            task_id=task.id,
            kind='verification.started',
            payload={
                'verification_id': active.id,
                'primary_backend': primary_backend,
                'backend': settings.agent,
                'model': effective_model,
                'reasoning': effective_reasoning,
                'cross_model': active.cross_model,
                'selection_reason': active.selection_reason,
                'target_count': len(targets),
                'finding_ids': [f.id for f in targets],
            },
        )

        if active.cancel_requested:
            return self._record_aborted(active, task.id)

        # Always check out a fresh clean detached worktree at the exact frozen
        # revision instead of reusing task.worktree_path, which could contain
        # uncommitted edits or untracked files left behind by a prior run/user.
        revision = self._resolve_frozen_revision(task)
        if active.cancel_requested:
            return self._record_aborted(active, task.id)

        verify_wt, ok_wt, wt_err = self._create_ephemeral_worktree(
            task, revision, f'verify-{active.id}',
        )
        if not ok_wt:
            raise RuntimeError(f'Failed to prepare clean verification worktree at {revision[:12]}: {wt_err}')

        try:
            if active.cancel_requested:
                return self._record_aborted(active, task.id)

            prompt_text = build_falsification_prompt(targets, language=settings.language)
            self.artifacts.write_text(
                task.id,
                f'verification/prompt-{active.id}.md',
                prompt_text,
            )

            isolated_task = task.model_copy(update={'worktree_path': verify_wt, 'repo_path': verify_wt})
            cmd = adapter.make_command(task=isolated_task, prompt=prompt_text)
            env = prepare_static_review_env(
                self.artifacts.task_dir(task.id) / 'policy-bin',
                base_env=None,
            )

            if active.cancel_requested:
                return self._record_aborted(active, task.id)

            text_parts: list[str] = []

            def _on_spawn(proc: subprocess.Popen[Any]) -> bool:
                with self._lock:
                    active.process = proc
                    return active.cancel_requested

            def _on_cleanup(_proc: subprocess.Popen[Any]) -> None:
                with self._lock:
                    active.process = None

            def _on_stdout_line(raw_line: str) -> None:
                for ev in adapter.parse_stdout_line(raw_line):
                    if ev.kind == 'agent.text':
                        chunk = ev.payload.get('text')
                        if isinstance(chunk, str) and chunk:
                            text_parts.append(chunk)

            stdout_text, stderr_text, returncode, timed_out = run_managed_line_process(
                cmd,
                cwd=verify_wt,
                env=env,
                timeout_sec=timeout_sec,
                is_cancelled=lambda: active.cancel_requested,
                on_spawn=_on_spawn,
                on_cleanup=_on_cleanup,
                on_stdout_line=_on_stdout_line,
            )

            if active.cancel_requested:
                return self._record_aborted(active, task.id)
            if timed_out:
                raise TimeoutError(f'Verification timed out after {int(timeout_sec)}s')

            raw_combined = '\n'.join(text_parts).strip() or stdout_text.strip()
            self.artifacts.write_text(
                task.id,
                f'verification/falsification-{active.id}.md',
                raw_combined,
            )

            if returncode not in (0, None) and not raw_combined:
                err_tail = stderr_text.strip()[-400:]
                raise RuntimeError(
                    f'Verifier CLI `{settings.agent}` exited with code {returncode}'
                    + (f': {err_tail}' if err_tail else '')
                )
        finally:
            self._remove_ephemeral_worktree(task.repo_path, verify_wt)

        ordered_ids = [f.id for f in targets]
        parsed, parse_mode = parse_falsification_output(raw_combined, ordered_finding_ids=ordered_ids)
        now = time.time()
        attestations = [
            FindingAttestation(
                task_id=task.id,
                finding_id=item.finding_id,
                kind='falsification',
                stance=item.stance,
                backend=settings.agent,
                model=effective_model,
                reasoning=effective_reasoning,
                cross_model=active.cross_model,
                review_revision=revision,
                rationale=item.rationale,
                evidence=item.evidence,
                trigger_path=item.trigger_path,
                created_at=now,
            )
            for item in parsed
        ]
        self.db.save_attestations(attestations)

        updated_findings = self.db.list_findings(task.id)
        summary = summarize_attestations(updated_findings)

        self.mission.append_event(
            task_id=task.id,
            kind='verification.completed',
            payload={
                'verification_id': active.id,
                'primary_backend': primary_backend,
                'backend': settings.agent,
                'model': effective_model,
                'reasoning': effective_reasoning,
                'cross_model': active.cross_model,
                'selection_reason': active.selection_reason,
                'review_revision': revision,
                'parse_mode': parse_mode,
                'summary': summary,
            },
        )
        return {
            'ok': True,
            'verification_id': active.id,
            'task_id': task.id,
            'primary_backend': primary_backend,
            'verifier_backend': settings.agent,
            'model': effective_model,
            'reasoning': effective_reasoning,
            'cross_model': active.cross_model,
            'selection_reason': active.selection_reason,
            'selection_note': active.selection_note,
            'review_revision': revision,
            'parse_mode': parse_mode,
            'summary': summary,
            'attestations': [a.model_dump() for a in attestations],
        }

    def _record_aborted(self, active: _ActiveVerification, task_id: str) -> dict[str, Any]:
        self.mission.append_event(
            task_id=task_id,
            kind='verification.aborted',
            level=EventLevel.WARNING,
            payload={
                'verification_id': active.id,
                'backend': active.backend,
            },
        )
        return {
            'ok': False,
            'aborted': True,
            'verification_id': active.id,
            'task_id': task_id,
            'verifier_backend': active.backend,
            'error': 'verification aborted',
        }
