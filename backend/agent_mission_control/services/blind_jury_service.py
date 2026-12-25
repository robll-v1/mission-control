"""Same-snapshot Blind Dual-Review Jury + Targeted Disagreement Cold Falsification.

Sibling to :class:`agent_mission_control.services.verification_service.VerificationService`:
- Requires at least 2 distinct local coding agent CLIs (never fakes a 2-model
  jury with 1 CLI).
- Shares ``ExecutionService``'s per-task exclusive slot so reviews, validations,
  verifications, blind juries, and deletes never race.
- Runs Juror A and Juror B blindly in parallel against isolated detached read-only
  worktrees checked out at the exact same frozen snapshot revision.
- Merges findings across jurors without ever silently dropping 1/2 unique catches:
  * 2/2 Consensus -> 2 ``independent_review`` attestations (zero extra tokens spent).
  * 1/2 Unique -> 1 ``independent_review`` attestation, plus optional 1-pass Cold
    Falsification by the *other* juror (gracefully degrades to ``uncertain`` on
    falsification error/timeout so the blind jury result is never lost).
"""
from __future__ import annotations

import inspect
import logging
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable
from uuid import uuid4

from agent_mission_control.adapters import get_adapter as _get_registered_adapter
from agent_mission_control.adapters.base import RunnerAdapter
from agent_mission_control.core.backend_detector import BackendDetector
from agent_mission_control.core.config import (
    UNSET,
    SettingsResolver,
    UnsafePRBackendError,
    _UnsetType,
    ensure_pr_backend_safe,
    is_unsafe_pr_backend_allowed,
)
from agent_mission_control.core.context_compiler import ContextCompiler, normalize_review_language
from agent_mission_control.core.db import Database
from agent_mission_control.core.finding_matcher import (
    findings_match as _shared_findings_match,
    is_generic_category,
    match_finding_lists,
    normalize_category,
)
from agent_mission_control.core.finding_tracker import FindingTracker
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import (
    AttestationStance,
    EventLevel,
    FindingAttestation,
    FindingStatus,
    ReviewFinding,
    ReviewResult,
    ReviewVerdict,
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
from agent_mission_control.core.reviewer_selection import REVIEWER_PRIORITY, normalize_agent_name
from agent_mission_control.core.verification_protocol import (
    build_falsification_prompt,
    parse_falsification_output,
    summarize_attestations,
)
from agent_mission_control.core.worktree import WorktreeManager
from agent_mission_control.services.artifact_store import ArtifactStore
from agent_mission_control.services.review_result_service import ReviewResultService
from agent_mission_control.services.semantic_matcher import build_semantic_judge_from_config

logger = logging.getLogger(__name__)

_SEVERITY_RANK = {'critical': 0, 'high': 1, 'medium': 2, 'low': 3}


@dataclass
class _JurorOutcome:
    backend: str
    model: str | None
    reasoning: str | None
    result: ReviewResult | None = None
    raw_text: str = ''
    error: str | None = None
    duration_sec: float = 0.0


@dataclass
class _ActiveJury:
    id: str
    task_id: str
    jurors: tuple[str, str]
    falsify_disagreements: bool
    allow_unsafe_pr_backend: bool | None = None
    started_at: float = field(default_factory=time.time)
    processes: list[subprocess.Popen[str]] = field(default_factory=list)
    cancel_requested: bool = False
    done: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None
    error: str | None = None


def _findings_match(a: ReviewFinding, b: ReviewFinding) -> bool:
    """Determine whether two jurors independently reported the same underlying issue.

    Routes through the unified ``core.finding_matcher`` kernel with
    ``same_snapshot=True`` so both jurors inspecting the exact same frozen
    snapshot commit never merge distinct distant locations, while still
    handling cross-agent category drift, adjacent severity drift, and
    cross-language code-symbol anchors.
    """
    return _shared_findings_match(a, b, same_snapshot=True)


def _higher_severity(sev_a: str, sev_b: str) -> str:
    return sev_a if _SEVERITY_RANK.get(sev_a.lower(), 9) <= _SEVERITY_RANK.get(sev_b.lower(), 9) else sev_b


def _preferred_category(cat_a: str, cat_b: str) -> str:
    norm_a = normalize_category(cat_a)
    norm_b = normalize_category(cat_b)
    if norm_a and not is_generic_category(norm_a):
        return cat_a
    if norm_b and not is_generic_category(norm_b):
        return cat_b
    return cat_a or cat_b


def merge_jury_findings(
    juror_a: str,
    findings_a: list[ReviewFinding],
    juror_b: str,
    findings_b: list[ReviewFinding],
    *,
    semantic_judge: Any = UNSET,
) -> list[tuple[ReviewFinding, list[str]]]:
    """Pure cross-juror merge returning ``(canonical_finding, [reporting_jurors])``."""
    resolved_judge = (
        build_semantic_judge_from_config(None, trust_repo_config=False)
        if isinstance(semantic_judge, _UnsetType)
        else semantic_judge
    )
    assignments = match_finding_lists(
        findings_a,
        findings_b,
        same_snapshot=True,
        semantic_judge=resolved_judge,
    )
    match_for_a: dict[int, int] = {idx_a: idx_b for idx_a, idx_b, _res in assignments}
    matched_b: set[int] = set(match_for_a.values())
    merged: list[tuple[ReviewFinding, list[str]]] = []

    for idx_a, fa in enumerate(findings_a):
        idx_b = match_for_a.get(idx_a)
        if idx_b is not None:
            fb = findings_b[idx_b]
            canonical = ReviewFinding(
                severity=_higher_severity(fa.severity, fb.severity),
                summary=fa.summary or fb.summary,
                path=fa.path or fb.path,
                line=fa.line if (fa.line and fa.line > 0) else fb.line,
                detail=fa.detail if len(fa.detail or '') >= len(fb.detail or '') else fb.detail,
                category=_preferred_category(fa.category, fb.category),
            )
            merged.append((canonical, [juror_a, juror_b]))
        else:
            merged.append((fa, [juror_a]))

    for idx_b, fb in enumerate(findings_b):
        if idx_b not in matched_b:
            merged.append((fb, [juror_b]))

    return merged


class BlindJuryService:
    """Runs 2 blind independent reviewers on the same snapshot + targeted disagreement falsification."""

    def __init__(
        self,
        *,
        db: Database,
        mission: MissionEngine,
        worktrees: WorktreeManager,
        artifacts: ArtifactStore,
        contexts: ContextCompiler,
        adapters: dict[str, RunnerAdapter],
        execution=None,
        adapter_factory: Callable[..., RunnerAdapter] | None = None,
        detect_all_fn: Callable[[], list[Any]] | None = None,
        allow_unsafe_pr_backend: bool | None = None,
        semantic_judge: Any = UNSET,
    ):
        self.db = db
        self.mission = mission
        self.worktrees = worktrees
        self.artifacts = artifacts
        self.contexts = contexts
        self.adapters = adapters
        self.execution = execution
        self.adapter_factory = adapter_factory
        self._detect_all = detect_all_fn or BackendDetector.detect_all
        self.allow_unsafe_pr_backend = allow_unsafe_pr_backend
        self.semantic_judge = semantic_judge

        self._lock = threading.Lock()
        self._active: dict[str, _ActiveJury] = {}
        self._by_id: dict[str, _ActiveJury] = {}

    def is_running(self, task_id: str) -> bool:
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

    def _resolve_semantic_judge(self, task: Task) -> Any:
        if not isinstance(self.semantic_judge, _UnsetType):
            return self.semantic_judge
        return build_semantic_judge_from_config(
            task.repo_path,
            trust_repo_config=(getattr(task, 'source_type', '') != 'pull_request'),
        )

    def _effective_allow_unsafe(self, override: bool | None) -> bool | None:
        if override is not None:
            return bool(override)
        if self.allow_unsafe_pr_backend is not None:
            return bool(self.allow_unsafe_pr_backend)
        if self.execution is not None:
            exec_flag = getattr(self.execution, 'allow_unsafe_pr_backend', None)
            if exec_flag is not None:
                return bool(exec_flag)
        return None

    def _inspect_adapter_for_safety(self, backend_name: str, repo_path: str) -> RunnerAdapter | None:
        existing = self.adapters.get(backend_name)
        if existing is not None:
            return existing
        if self.adapter_factory is not None:
            settings = SettingsResolver.resolve(repo_path, round_agent=backend_name)
            return self._build_adapter(settings)
        try:
            return _get_registered_adapter(backend_name)
        except KeyError:
            return None

    def _resolve_jurors(
        self,
        requested: list[str] | None,
        *,
        task: Task | None = None,
        allow_unsafe_pr_backend: bool | None = None,
    ) -> tuple[str, str]:
        if requested:
            cleaned: list[str] = []
            for raw in requested:
                norm = normalize_agent_name(raw)
                if norm and norm not in cleaned:
                    cleaned.append(norm)
            if len(cleaned) < 2:
                raise ValueError(
                    'Blind jury requires at least 2 distinct reviewer backends '
                    '(e.g. ["codex", "claude-code"]).'
                )
            return cleaned[0], cleaned[1]

        installed = []
        seen: set[str] = set()
        for cap in self._detect_all():
            norm = normalize_agent_name(getattr(cap, 'name', None))
            if norm and norm not in seen:
                seen.add(norm)
                installed.append(norm)
        rank = {name: idx for idx, name in enumerate(REVIEWER_PRIORITY)}
        installed.sort(key=lambda name: (rank.get(name, len(REVIEWER_PRIORITY)), name))
        if (
            task is not None
            and task.source_type == 'pull_request'
            and not is_unsafe_pr_backend_allowed(allow_unsafe_pr_backend=allow_unsafe_pr_backend)
        ):
            pr_safe = [
                name for name in installed
                if bool(getattr(self._inspect_adapter_for_safety(name, task.repo_path), 'supports_untrusted_pr', False))
            ]
            if len(pr_safe) < 2:
                unsafe_detected = [name for name in installed if name not in pr_safe]
                raise UnsafePRBackendError(
                    f'Refusing untrusted pull_request blind jury: at least 2 PR-safe backends '
                    f'("codex", "claude-code") are required, found {len(pr_safe)} '
                    f'({", ".join(pr_safe) or "none"}; excluded unsafe backends: '
                    f'{", ".join(unsafe_detected) or "none"}). Use a PR-safe backend ("codex", '
                    f'"claude-code", or "direct-api"), or explicitly opt in with '
                    f'--allow-unsafe-pr-backend / allow_unsafe_pr_backend=True / '
                    f'AMC_ALLOW_UNSAFE_PR_BACKEND=1.'
                )
            return pr_safe[0], pr_safe[1]
        if len(installed) < 2:
            raise RuntimeError(
                f'Blind jury requires at least 2 installed local agent CLIs '
                f'(detected: {", ".join(installed) or "none"}). '
                'Install a second CLI (codex, claude, opencode, or gh copilot) to use blind dual-review.'
            )
        return installed[0], installed[1]

    def start_jury(
        self,
        task_id: str,
        *,
        backends: list[str] | None = None,
        falsify_disagreements: bool = True,
        language: str = 'en',
        timeout_sec: float = 180.0,
        parallel: bool = True,
        allow_unsafe_pr_backend: bool | None = None,
    ) -> dict[str, Any]:
        """Validate 2 distinct jurors, reserve the task slot, and launch Blind Jury."""
        clean_lang = normalize_review_language(language)
        task = self.db.get_task(task_id)
        if task is None:
            raise KeyError(f'task not found: {task_id}')

        eff_allow_unsafe = self._effective_allow_unsafe(allow_unsafe_pr_backend)
        juror_a, juror_b = self._resolve_jurors(
            backends,
            task=task,
            allow_unsafe_pr_backend=eff_allow_unsafe,
        )
        for j in (juror_a, juror_b):
            if j not in self.adapters and self.adapter_factory is None:
                raise RuntimeError(f'juror backend adapter not found: {j}')
            if task.source_type == 'pull_request':
                adapter_for_check = self._inspect_adapter_for_safety(j, task.repo_path)
                if adapter_for_check is None:
                    raise RuntimeError(f'juror backend adapter not found: {j}')
                ensure_pr_backend_safe(
                    task,
                    adapter_for_check,
                    allow_unsafe_pr_backend=eff_allow_unsafe,
                )

        reserved = False
        if self.execution is not None and hasattr(self.execution, 'try_reserve_task'):
            if not self.execution.try_reserve_task(task_id, 'blind_jury'):
                raise RuntimeError('task is currently busy; wait for the active operation to finish')
            reserved = True

        jury_id = uuid4().hex[:12]
        active = _ActiveJury(
            id=jury_id,
            task_id=task_id,
            jurors=(juror_a, juror_b),
            falsify_disagreements=bool(falsify_disagreements),
            allow_unsafe_pr_backend=eff_allow_unsafe,
        )
        with self._lock:
            self._active[task_id] = active
            self._by_id[jury_id] = active
            if len(self._by_id) > 256:
                for old_id in list(self._by_id.keys()):
                    if old_id != jury_id and self._by_id[old_id].done.is_set():
                        self._by_id.pop(old_id, None)
                        if len(self._by_id) <= 256:
                            break

        try:
            worker = threading.Thread(
                target=self._run_guarded,
                args=(active, task, clean_lang, float(timeout_sec), bool(parallel), reserved),
                name=f'amc-jury-{task_id[:8]}',
                daemon=True,
            )
            worker.start()
        except BaseException:
            active.done.set()
            with self._lock:
                if self._active.get(task_id) is active:
                    self._active.pop(task_id, None)
            if reserved and self.execution is not None:
                self.execution.release_task(task_id, 'blind_jury')
            raise

        return {
            'ok': True,
            'jury_id': jury_id,
            'task_id': task_id,
            'jurors': [juror_a, juror_b],
            'falsify_disagreements': bool(falsify_disagreements),
            'snapshot_sha': task.local_snapshot_sha or task.pr_head_sha,
        }

    def wait(
        self,
        task_id: str,
        timeout: float | None = None,
        *,
        jury_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            active = self._by_id.get(jury_id) if jury_id else self._active.get(task_id)
        if active is None:
            return None
        active.done.wait(timeout=timeout)
        if not active.done.is_set():
            return None
        return active.result

    def run_jury_sync(
        self,
        task_id: str,
        *,
        backends: list[str] | None = None,
        falsify_disagreements: bool = True,
        language: str = 'en',
        timeout_sec: float = 180.0,
        parallel: bool = True,
        allow_unsafe_pr_backend: bool | None = None,
    ) -> dict[str, Any]:
        started = self.start_jury(
            task_id,
            backends=backends,
            falsify_disagreements=falsify_disagreements,
            language=language,
            timeout_sec=timeout_sec,
            parallel=parallel,
            allow_unsafe_pr_backend=allow_unsafe_pr_backend,
        )
        with self._lock:
            active = self._active.get(task_id)
        if active is not None:
            # Budget covers initial review (1x parallel or 2x sequential) + up to 2
            # targeted falsification passes on 1/2 disagreements + cleanup buffer.
            phase_multiplier = (3 if parallel else 4) if falsify_disagreements else (1 if parallel else 2)
            wait_budget = max(15.0, float(timeout_sec) * phase_multiplier + 30.0)
            active.done.wait(timeout=wait_budget)
            if not active.done.is_set():
                self.abort_jury(task_id)
                active.done.wait(timeout=5.0)
                return {**started, 'ok': False, 'error': f'blind jury timed out after {int(wait_budget)}s'}
            if active.result is not None:
                return active.result
            if active.error:
                return {**started, 'ok': False, 'error': active.error}
        return {**started, 'ok': False, 'error': 'blind jury did not produce a result'}

    def abort_jury(self, task_id: str) -> bool:
        with self._lock:
            active = self._active.get(task_id)
            if active is None or active.done.is_set() or active.cancel_requested:
                return False
            active.cancel_requested = True
            procs = list(active.processes)

        for proc in procs:
            mark_termination_requested(proc)
            terminate_process_tree(proc, grace_sec=2.0)
            try:
                wait_for_process_exit(proc, timeout=3.0)
            except subprocess.TimeoutExpired:
                pass
        return True

    def _run_guarded(
        self,
        active: _ActiveJury,
        task: Task,
        language: str,
        timeout_sec: float,
        parallel: bool,
        reserved: bool,
    ) -> None:
        prev_status = task.status
        prev_stage = task.current_stage
        try:
            active.result = self._execute_jury(active, task, language, timeout_sec, parallel)
        except Exception as exc:
            active.error = str(exc)
            active.result = {
                'ok': False,
                'jury_id': active.id,
                'task_id': task.id,
                'jurors': list(active.jurors),
                'error': str(exc),
            }
            logger.exception('Blind jury %s failed for task %s', active.id, task.id)
            try:
                self.mission.append_event(
                    task_id=task.id,
                    kind='jury.failed',
                    level=EventLevel.ERROR,
                    payload={'jury_id': active.id, 'jurors': list(active.jurors), 'error': str(exc)},
                )
            except Exception:
                pass
        finally:
            try:
                latest = self.db.get_task(task.id)
                if latest is not None and latest.status == TaskStatus.VALIDATING:
                    restored_status = (
                        prev_status
                        if prev_status in (TaskStatus.WAITING_HUMAN, TaskStatus.COMPLETED, TaskStatus.CONTEXT_READY)
                        else TaskStatus.WAITING_HUMAN
                    )
                    restored_stage = (
                        'jury_completed'
                        if (active.result and active.result.get('ok'))
                        else ('jury_aborted' if active.cancel_requested else prev_stage)
                    )
                    self.mission.set_stage(task.id, status=restored_status, stage=restored_stage)
            except Exception:
                logger.exception('Failed to restore task %s stage after blind jury', task.id)
            try:
                if reserved and self.execution is not None:
                    self.execution.release_task(task.id, 'blind_jury')
            finally:
                active.done.set()

    def _create_ephemeral_worktree(self, task: Task, revision: str, suffix: str) -> tuple[str, bool, str]:
        """Create an isolated detached worktree at ``revision`` for one juror."""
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

    def _run_subprocess_text(
        self,
        active: _ActiveJury,
        *,
        task: Task,
        adapter: RunnerAdapter,
        prompt_text: str,
        cwd: str,
        timeout_sec: float,
    ) -> tuple[str, int | None, bool, str]:
        """Execute an adapter command safely inside the isolated ephemeral worktree ``cwd``."""
        if active.cancel_requested:
            return '', None, False, 'aborted'

        # Bind BOTH worktree_path and repo_path to the isolated ephemeral worktree so
        # adapter flags (Codex --cd, Claude/Copilot --add-dir) never point back to the
        # user's live working directory.
        ensure_pr_backend_safe(
            task,
            adapter,
            allow_unsafe_pr_backend=active.allow_unsafe_pr_backend,
        )
        isolated_task = task.model_copy(update={'worktree_path': cwd, 'repo_path': cwd})
        cmd = adapter.make_command(task=isolated_task, prompt=prompt_text)
        extra_env_fn = getattr(adapter, 'extra_env', None)
        adapter_extra_env = extra_env_fn(task=isolated_task) if callable(extra_env_fn) else None
        env = prepare_static_review_env(
            self.artifacts.task_dir(task.id) / 'policy-bin',
            base_env=None,
            backend=getattr(adapter, 'name', None),
            extra_env=adapter_extra_env,
        )

        text_parts: list[str] = []

        def _on_spawn(proc: subprocess.Popen[Any]) -> bool:
            with self._lock:
                active.processes.append(proc)
                return active.cancel_requested

        def _on_cleanup(proc: subprocess.Popen[Any]) -> None:
            with self._lock:
                if proc in active.processes:
                    active.processes.remove(proc)

        def _on_stdout_line(raw_line: str) -> None:
            for ev in adapter.parse_stdout_line(raw_line):
                if ev.kind == 'agent.text':
                    chunk = ev.payload.get('text')
                    if isinstance(chunk, str) and chunk:
                        text_parts.append(chunk)

        stdout_text, stderr_text, returncode, timed_out = run_managed_line_process(
            cmd,
            cwd=cwd,
            env=env,
            timeout_sec=timeout_sec,
            is_cancelled=lambda: active.cancel_requested,
            on_spawn=_on_spawn,
            on_cleanup=_on_cleanup,
            on_stdout_line=_on_stdout_line,
        )
        if active.cancel_requested:
            return '', returncode, False, 'aborted'

        combined = '\n'.join(text_parts).strip() or stdout_text.strip()
        err_tail = stderr_text.strip()[-400:]
        return combined, returncode, timed_out, err_tail

    def _run_one_juror(
        self,
        active: _ActiveJury,
        *,
        task: Task,
        juror_backend: str,
        prompt_text: str,
        cwd: str,
        language: str,
        timeout_sec: float,
    ) -> _JurorOutcome:
        started = time.time()
        settings = SettingsResolver.resolve(
            task.repo_path,
            round_agent=juror_backend,
            round_model=UNSET,
            round_reasoning=UNSET,
            round_language=language,
        )
        adapter = self._build_adapter(settings)
        if adapter is None:
            return _JurorOutcome(
                backend=juror_backend,
                model=settings.model,
                reasoning=settings.reasoning,
                error=f'adapter not found: {juror_backend}',
                duration_sec=time.time() - started,
            )
        eff_model = getattr(adapter, 'model', settings.model)
        eff_reasoning = (
            getattr(adapter, 'reasoning', getattr(adapter, 'variant', None))
            if hasattr(adapter, 'reasoning') or hasattr(adapter, 'variant')
            else settings.reasoning
        )
        raw_text, returncode, timed_out, err_tail = self._run_subprocess_text(
            active,
            task=task,
            adapter=adapter,
            prompt_text=prompt_text,
            cwd=cwd,
            timeout_sec=timeout_sec,
        )
        if active.cancel_requested:
            return _JurorOutcome(
                backend=juror_backend,
                model=eff_model,
                reasoning=eff_reasoning,
                error='aborted',
                duration_sec=time.time() - started,
            )
        if timed_out:
            return _JurorOutcome(
                backend=juror_backend,
                model=eff_model,
                reasoning=eff_reasoning,
                error=f'juror {juror_backend} timed out after {int(timeout_sec)}s',
                duration_sec=time.time() - started,
            )
        self.artifacts.write_text(
            task.id,
            f'jury/juror-{juror_backend}-{active.id}.md',
            raw_text,
        )
        if returncode not in (0, None):
            detail_tail = err_tail or raw_text[-300:].strip()
            return _JurorOutcome(
                backend=juror_backend,
                model=eff_model,
                reasoning=eff_reasoning,
                raw_text=raw_text,
                error=f'juror {juror_backend} exited with code {returncode}' + (f': {detail_tail}' if detail_tail else ''),
                duration_sec=time.time() - started,
            )
        parsed = ReviewResultService.parse_raw_text(raw_text, language=language)
        return _JurorOutcome(
            backend=juror_backend,
            model=eff_model,
            reasoning=eff_reasoning,
            result=parsed,
            raw_text=raw_text,
            duration_sec=time.time() - started,
        )

    def _falsify_subset(
        self,
        active: _ActiveJury,
        *,
        task: Task,
        targets: list[TrackedFinding],
        verifier_backend: str,
        worktree_path: str,
        revision: str,
        language: str,
        timeout_sec: float,
    ) -> list[FindingAttestation]:
        """Run 1-pass Cold Falsification on a 1/2 disagreement subset with graceful degradation."""
        if not targets or active.cancel_requested:
            return []

        settings = SettingsResolver.resolve(
            task.repo_path,
            round_agent=verifier_backend,
            round_model=UNSET,
            round_reasoning=UNSET,
            round_language=language,
        )
        adapter = self._build_adapter(settings)
        if adapter is None:
            return self._degraded_uncertain(
                task.id, targets, verifier_backend, None, None, revision,
                f'Verifier adapter `{verifier_backend}` unavailable; original 1/2 finding preserved.',
                time.time(),
            )

        eff_model = getattr(adapter, 'model', settings.model)
        eff_reasoning = (
            getattr(adapter, 'reasoning', getattr(adapter, 'variant', None))
            if hasattr(adapter, 'reasoning') or hasattr(adapter, 'variant')
            else settings.reasoning
        )
        prompt_text = build_falsification_prompt(targets, language=language)
        raw_text, returncode, timed_out, err_tail = self._run_subprocess_text(
            active,
            task=task,
            adapter=adapter,
            prompt_text=prompt_text,
            cwd=worktree_path,
            timeout_sec=timeout_sec,
        )
        if active.cancel_requested:
            return []
        now = time.time()
        if timed_out or (returncode not in (0, None) and not raw_text):
            reason = (
                f'Disagreement falsification by {verifier_backend} timed out after {int(timeout_sec)}s; original 1/2 finding preserved.'
                if timed_out
                else f'Disagreement falsification by {verifier_backend} failed (exit {returncode}); original 1/2 finding preserved.'
            )
            self.mission.append_event(
                task_id=task.id,
                kind='verification.failed',
                level=EventLevel.WARNING,
                payload={
                    'jury_id': active.id,
                    'backend': verifier_backend,
                    'error': reason,
                    'detail': err_tail,
                },
            )
            return self._degraded_uncertain(
                task.id, targets, verifier_backend, eff_model, eff_reasoning, revision, reason, now,
            )

        self.artifacts.write_text(
            task.id,
            f'jury/falsify-{verifier_backend}-{active.id}.md',
            raw_text,
        )
        parsed, _mode = parse_falsification_output(raw_text, ordered_finding_ids=[f.id for f in targets])
        return [
            FindingAttestation(
                task_id=task.id,
                finding_id=item.finding_id,
                kind='falsification',
                stance=item.stance,
                backend=verifier_backend,
                model=eff_model,
                reasoning=eff_reasoning,
                cross_model=True,
                review_revision=revision,
                rationale=item.rationale,
                evidence=item.evidence,
                trigger_path=item.trigger_path,
                created_at=now,
            )
            for item in parsed
        ]

    @staticmethod
    def _degraded_uncertain(
        task_id: str,
        targets: list[TrackedFinding],
        backend: str,
        model: str | None,
        reasoning: str | None,
        revision: str,
        reason: str,
        now: float,
    ) -> list[FindingAttestation]:
        return [
            FindingAttestation(
                task_id=task_id,
                finding_id=f.id,
                kind='falsification',
                stance=AttestationStance.UNCERTAIN,
                backend=backend,
                model=model,
                reasoning=reasoning,
                cross_model=True,
                review_revision=revision,
                rationale=reason,
                created_at=now,
            )
            for f in targets
        ]

    def _execute_jury(
        self,
        active: _ActiveJury,
        task: Task,
        language: str,
        timeout_sec: float,
        parallel: bool,
    ) -> dict[str, Any]:
        juror_a, juror_b = active.jurors
        self.mission.set_stage(task.id, status=TaskStatus.VALIDATING, stage='blind_jury_running')
        self.mission.append_event(
            task_id=task.id,
            kind='jury.started',
            payload={
                'jury_id': active.id,
                'jurors': [juror_a, juror_b],
                'falsify_disagreements': active.falsify_disagreements,
            },
        )
        if active.cancel_requested:
            return self._record_aborted(active, task.id)

        _branch, primary_wt, revision = self.worktrees.ensure_worktree(task)
        if active.cancel_requested:
            return self._record_aborted(active, task.id)

        compiled = self.contexts.compile_task(task, worktree_path=primary_wt)
        prompt_text = self.contexts.build_prompt(task, compiled, language=language)

        ephemeral_worktrees: list[str] = []
        try:
            wt_a, created_a, err_wt_a = self._create_ephemeral_worktree(task, revision, f'jury-a-{active.id[:6]}')
            if created_a:
                ephemeral_worktrees.append(wt_a)
            else:
                raise RuntimeError(
                    f'Failed to create isolated worktree for juror {juror_a}: {err_wt_a}'
                )
            wt_b, created_b, err_wt_b = self._create_ephemeral_worktree(task, revision, f'jury-b-{active.id[:6]}')
            if created_b:
                ephemeral_worktrees.append(wt_b)
            else:
                raise RuntimeError(
                    f'Failed to create isolated worktree for juror {juror_b}: {err_wt_b}'
                )
            cwd_a = wt_a
            cwd_b = wt_b

            if parallel:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_a = pool.submit(
                        self._run_one_juror,
                        active,
                        task=task,
                        juror_backend=juror_a,
                        prompt_text=prompt_text,
                        cwd=cwd_a,
                        language=language,
                        timeout_sec=timeout_sec,
                    )
                    fut_b = pool.submit(
                        self._run_one_juror,
                        active,
                        task=task,
                        juror_backend=juror_b,
                        prompt_text=prompt_text,
                        cwd=cwd_b,
                        language=language,
                        timeout_sec=timeout_sec,
                    )
                    outcome_a = fut_a.result()
                    outcome_b = fut_b.result()
            else:
                outcome_a = self._run_one_juror(
                    active, task=task, juror_backend=juror_a,
                    prompt_text=prompt_text, cwd=cwd_a, language=language, timeout_sec=timeout_sec,
                )
                outcome_b = self._run_one_juror(
                    active, task=task, juror_backend=juror_b,
                    prompt_text=prompt_text, cwd=cwd_b, language=language, timeout_sec=timeout_sec,
                )

            if active.cancel_requested:
                return self._record_aborted(active, task.id)

            if outcome_a.error and outcome_b.error:
                raise RuntimeError(
                    f'Both jurors failed: {juror_a} ({outcome_a.error}); {juror_b} ({outcome_b.error})'
                )

            findings_a = list(outcome_a.result.findings) if outcome_a.result else []
            findings_b = list(outcome_b.result.findings) if outcome_b.result else []
            effective_semantic_judge = self._resolve_semantic_judge(task)
            merged = merge_jury_findings(
                juror_a,
                findings_a,
                juror_b,
                findings_b,
                semantic_judge=effective_semantic_judge,
            )

            # Reconcile merged findings through FindingTracker so prior findings
            # match via the shared matcher (preserving id/fingerprint/first_round,
            # updating last_round/status/location, and keeping finding_sync_state consistent).
            now = time.time()
            both_jurors_complete = (
                outcome_a.error is None
                and outcome_b.error is None
                and outcome_a.result is not None
                and outcome_b.result is not None
                and outcome_a.result.verdict in {ReviewVerdict.CLEAR, ReviewVerdict.CONCERNS}
                and outcome_b.result.verdict in {ReviewVerdict.CLEAR, ReviewVerdict.CONCERNS}
            )
            matched_tracked, _all_tracked, jury_round = FindingTracker.sync_jury_findings(
                db=self.db,
                task=task,
                incoming_list=[rf for rf, _reps in merged],
                review_revision=revision,
                reconcile_absent=both_jurors_complete,
                now=now,
                semantic_judge=effective_semantic_judge,
            )

            indep_attestations: list[FindingAttestation] = []
            consensus_ids: list[str] = []
            unique_a_findings: list[TrackedFinding] = []
            unique_b_findings: list[TrackedFinding] = []
            outcome_map = {juror_a: outcome_a, juror_b: outcome_b}

            for (_rf, reporters), tf in zip(merged, matched_tracked):
                is_consensus = len(reporters) >= 2
                if is_consensus:
                    consensus_ids.append(tf.id)
                elif reporters == [juror_a]:
                    unique_a_findings.append(tf)
                elif reporters == [juror_b]:
                    unique_b_findings.append(tf)

                for rep in reporters:
                    out = outcome_map[rep]
                    indep_attestations.append(
                        FindingAttestation(
                            task_id=task.id,
                            finding_id=tf.id,
                            kind='independent_review',
                            stance=AttestationStance.CONFIRMED,
                            backend=rep,
                            model=out.model,
                            reasoning=out.reasoning,
                            cross_model=is_consensus,
                            review_revision=revision,
                            rationale=(
                                f'Independently reported by both {juror_a} and {juror_b} (2/2 consensus).'
                                if is_consensus
                                else f'Independently reported by {rep} (1/2 unique finding).'
                            ),
                            evidence=f'{tf.path}:{tf.line}' if (tf.path and tf.line) else (tf.path or ''),
                            created_at=now,
                        )
                    )

            if indep_attestations:
                self.db.save_attestations(indep_attestations)

            # Targeted Cold Falsification ONLY on 1/2 disagreements (0 extra tokens on 2/2 consensus!)
            falsification_attestations: list[FindingAttestation] = []
            if active.falsify_disagreements and not active.cancel_requested:
                if unique_a_findings and outcome_b.error is None:
                    falsification_attestations.extend(
                        self._falsify_subset(
                            active,
                            task=task,
                            targets=unique_a_findings,
                            verifier_backend=juror_b,
                            worktree_path=cwd_b,
                            revision=revision,
                            language=language,
                            timeout_sec=timeout_sec,
                        )
                    )
                if unique_b_findings and outcome_a.error is None and not active.cancel_requested:
                    falsification_attestations.extend(
                        self._falsify_subset(
                            active,
                            task=task,
                            targets=unique_b_findings,
                            verifier_backend=juror_a,
                            worktree_path=cwd_a,
                            revision=revision,
                            language=language,
                            timeout_sec=timeout_sec,
                        )
                    )
                if falsification_attestations:
                    self.db.save_attestations(falsification_attestations)

            if active.cancel_requested:
                return self._record_aborted(active, task.id)

            final_findings = self.db.list_findings(task.id)
            att_summary = summarize_attestations(final_findings)
            # Honesty invariant: only return CLEAR/passed=True when BOTH jurors
            # completed without error and produced a valid CLEAR verdict.
            juror_a_valid_clear = (
                outcome_a.error is None
                and outcome_a.result is not None
                and outcome_a.result.verdict == ReviewVerdict.CLEAR
            )
            juror_b_valid_clear = (
                outcome_b.error is None
                and outcome_b.result is not None
                and outcome_b.result.verdict == ReviewVerdict.CLEAR
            )
            incomplete_notes: list[str] = []
            for j_name, j_out in ((juror_a, outcome_a), (juror_b, outcome_b)):
                if j_out.error:
                    incomplete_notes.append(f'{j_name} failed ({j_out.error})')
                elif j_out.result is None or j_out.result.verdict in (
                    ReviewVerdict.FAILED,
                    ReviewVerdict.INCONCLUSIVE,
                ):
                    raw_v = j_out.result.verdict.value if j_out.result is not None else 'no_result'
                    incomplete_notes.append(f'{j_name} returned {raw_v}')

            if merged:
                verdict = ReviewVerdict.CONCERNS
            elif juror_a_valid_clear and juror_b_valid_clear:
                verdict = ReviewVerdict.CLEAR
            else:
                verdict = ReviewVerdict.INCONCLUSIVE

            summary_text = (
                f'Blind jury ({juror_a} + {juror_b}): {len(merged)} finding(s) '
                f'({len(consensus_ids)} consensus 2/2, {len(unique_a_findings)} unique to {juror_a}, '
                f'{len(unique_b_findings)} unique to {juror_b}).'
            )
            if incomplete_notes:
                summary_text = f'{summary_text} Incomplete review: {"; ".join(incomplete_notes)}.'

            # Update latest_review_result on task so Web / API / MCP see unified verdict
            with self.db.locked():
                fresh = self.db.get_task(task.id)
                if fresh is not None:
                    sev_counts: dict[str, int] = {}
                    for rf, _reps in merged:
                        sev_counts[rf.severity] = sev_counts.get(rf.severity, 0) + 1
                    fresh.latest_review_result = ReviewResult(
                        verdict=verdict,
                        summary=summary_text,
                        findings=[rf for rf, _reps in merged],
                        severity_counts=sev_counts,
                        finding_count=len(merged),
                        parse_mode='json',
                    )
                    fresh.updated_at = time.time()
                    self.db.save_task(fresh)

            self.mission.append_event(
                task_id=task.id,
                kind='jury.completed',
                payload={
                    'jury_id': active.id,
                    'jury_round': jury_round,
                    'jurors': [juror_a, juror_b],
                    'review_revision': revision,
                    'total_findings': len(merged),
                    'consensus_count': len(consensus_ids),
                    'unique_by_juror': {
                        juror_a: len(unique_a_findings),
                        juror_b: len(unique_b_findings),
                    },
                    'falsification_runs': len(falsification_attestations),
                    'attestation_summary': att_summary,
                },
            )
            return {
                'ok': True,
                'jury_id': active.id,
                'task_id': task.id,
                'jurors': [juror_a, juror_b],
                'review_revision': revision,
                'verdict': verdict.value,
                'passed': verdict == ReviewVerdict.CLEAR,
                'summary': summary_text,
                'total_findings': len(merged),
                'consensus_count': len(consensus_ids),
                'consensus_finding_ids': consensus_ids,
                'unique_by_juror': {
                    juror_a: [f.id for f in unique_a_findings],
                    juror_b: [f.id for f in unique_b_findings],
                },
                'juror_errors': {
                    k: v
                    for k, v in ((juror_a, outcome_a.error), (juror_b, outcome_b.error))
                    if v
                },
                'uncovered_submodules': list(task.uncovered_submodules),
                'attestation_summary': att_summary,
                'findings': [f.model_dump() for f in final_findings],
            }
        finally:
            for wt_path in ephemeral_worktrees:
                self._remove_ephemeral_worktree(task.repo_path, wt_path)

    def _record_aborted(self, active: _ActiveJury, task_id: str) -> dict[str, Any]:
        self.mission.append_event(
            task_id=task_id,
            kind='jury.aborted',
            level=EventLevel.WARNING,
            payload={'jury_id': active.id, 'jurors': list(active.jurors)},
        )
        return {
            'ok': False,
            'aborted': True,
            'jury_id': active.id,
            'task_id': task_id,
            'jurors': list(active.jurors),
            'error': 'blind jury aborted',
        }
