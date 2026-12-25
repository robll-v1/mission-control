from __future__ import annotations

import codecs
import hashlib
import math
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

from agent_mission_control.core.config import load_repo_config
from agent_mission_control.core.db import Database
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import CheckRun, EventLevel, TaskStatus
from agent_mission_control.core.proc import (
    mark_termination_requested,
    spawn_managed_process,
    terminate_process_tree,
    wait_for_process_exit,
)
from agent_mission_control.services.artifact_store import ArtifactStore


def _resolve_validation_shell() -> str | None:
    """Pick a shell capable of running typical .amc.yaml commands.

    On Windows ``cmd.exe`` cannot run bash-style commands (``make && npm
    test``) that most repos write; if a bash is available (e.g. shipped with
    Git for Windows) we prefer it. Returning ``None`` keeps the platform
    default shell.
    """
    if sys.platform == 'win32':
        for candidate in ('bash.exe', 'bash'):
            resolved = shutil.which(candidate)
            if resolved:
                return resolved
    return None


_VALIDATION_SHELL = _resolve_validation_shell()
_MAX_CHECK_OUTPUT_BYTES = 2 * 1024 * 1024  # 2 MiB per stream guard against runaway output
_SAFE_CHECK_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')


def _safe_check_filename(name: Any) -> str:
    raw = str(name)
    if _SAFE_CHECK_NAME_RE.match(raw) and raw not in ('.', '..') and '..' not in raw:
        return raw
    slug = re.sub(r'[^A-Za-z0-9._-]+', '_', raw).strip('._-')[:32] or 'check'
    digest = hashlib.sha256(raw.encode('utf-8', errors='replace')).hexdigest()[:12]
    return f'{slug}_{digest}'


class ValidationService:
    def __init__(self, *, db: Database, mission: MissionEngine, artifacts: ArtifactStore, execution=None):
        self.db = db
        self.mission = mission
        self.artifacts = artifacts
        self.execution = execution

    def start_validation(self, task_id: str, mode: str | None = None) -> None:
        reserved = False
        if self.execution is not None and hasattr(self.execution, 'try_reserve_task'):
            if not self.execution.try_reserve_task(task_id, 'validation'):
                raise RuntimeError('task is currently busy; wait for the active operation to finish')
            reserved = True
        try:
            if self.db.get_task(task_id) is None:
                raise KeyError(f'task not found: {task_id}')
            worker = threading.Thread(target=self._validate_task_guarded, args=(task_id, mode, reserved), daemon=True)
            worker.start()
        except BaseException:
            if reserved and self.execution is not None:
                self.execution.release_task(task_id, 'validation')
            raise

    def _validate_task_guarded(self, task_id: str, mode: str | None, reserved: bool) -> None:
        try:
            self._validate_task(task_id, mode)
        except Exception as exc:
            try:
                self.mission.append_event(
                    task_id=task_id,
                    kind='validation.failed',
                    level=EventLevel.ERROR,
                    payload={'error': str(exc)},
                )
            except Exception:
                pass
            try:
                current = self.db.get_task(task_id)
                if current is not None and current.status == TaskStatus.VALIDATING:
                    self.mission.set_stage(task_id, status=TaskStatus.WAITING_HUMAN, stage='handoff')
            except Exception:
                pass
        finally:
            if reserved and self.execution is not None:
                self.execution.release_task(task_id, 'validation')

    @staticmethod
    def _run_check_command(
        command: str,
        *,
        cwd: str,
        timeout_sec: float,
    ) -> tuple[str, str, int | None, str | None]:
        """Run a shell check command in a managed process group/Job Object.

        On timeout, terminates the entire process tree (including background
        descendants spawned by the shell) before returning.
        """
        popen_kwargs: dict[str, Any] = dict(
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if _VALIDATION_SHELL:
            # On Windows, passing shell=True with executable=bash.exe makes
            # CPython prepend "cmd.exe /c" to bash's argv (exit 127). Invoke
            # the resolved POSIX shell directly with "-c" instead.
            spawn_cmd: list[str] | str = [_VALIDATION_SHELL, '-c', command]
            popen_kwargs['shell'] = False
        else:
            spawn_cmd = command
            popen_kwargs['shell'] = True
        try:
            proc = spawn_managed_process(spawn_cmd, **popen_kwargs)
        except (OSError, RuntimeError) as exc:
            return '', '', None, f'failed to spawn shell: {exc}'

        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []

        def _drain(stream: Any, sink: list[str]) -> None:
            if stream is None:
                return
            decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
            read_fn = getattr(stream, 'read1', stream.read)
            total_bytes = 0
            truncated = False
            try:
                while True:
                    raw = read_fn(4096)
                    if not raw:
                        if not truncated:
                            tail = decoder.decode(b'', final=True)
                            if tail:
                                sink.append(tail)
                        break
                    if truncated:
                        continue
                    remaining = _MAX_CHECK_OUTPUT_BYTES - total_bytes
                    if len(raw) > remaining:
                        chunk = raw[:remaining]
                        total_bytes = _MAX_CHECK_OUTPUT_BYTES
                        truncated = True
                        text = decoder.decode(chunk, final=True)
                        if text:
                            sink.append(text)
                        sink.append('\n[output truncated]\n')
                    else:
                        total_bytes += len(raw)
                        text = decoder.decode(raw, final=False)
                        if text:
                            sink.append(text)
            except Exception:
                pass

        t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
        t_out.start()
        t_err.start()

        exit_code: int | None = None
        error_reason: str | None = None
        try:
            exit_code = wait_for_process_exit(proc, timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            mark_termination_requested(proc)
            terminate_process_tree(proc, grace_sec=min(1.0, max(0.2, timeout_sec)))
            error_reason = f'timeout after {timeout_sec}s'
        except BaseException:
            mark_termination_requested(proc)
            terminate_process_tree(proc, grace_sec=0.5)
            raise
        finally:
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            # Only close streams whose reader thread has exited: calling
            # TextIOWrapper.close() while a daemon reader is blocked inside
            # read() blocks on CPython's internal BufferedReader lock if a
            # detached descendant kept the pipe open.
            for thread, stream in ((t_out, proc.stdout), (t_err, proc.stderr)):
                if stream is not None and not thread.is_alive():
                    try:
                        stream.close()
                    except Exception:
                        pass

        stdout_text = ''.join(stdout_chunks).replace('\r\n', '\n')
        stderr_text = ''.join(stderr_chunks).replace('\r\n', '\n')
        return stdout_text, stderr_text, exit_code, error_reason

    def _validate_task(self, task_id: str, mode: str | None) -> None:
        task = self.db.get_task(task_id)
        if task is None:
            return
        self.mission.set_stage(task.id, status=TaskStatus.VALIDATING, stage='validate')
        repo_config = load_repo_config(task.repo_path)
        validation_config = repo_config.get('validation', {})
        if not isinstance(validation_config, dict):
            validation_config = {}
        default_mode = str(validation_config.get('default_mode', 'standard') or 'standard')
        selected_mode = str(mode or default_mode)
        checks = validation_config.get('checks', {})
        if not isinstance(checks, dict) or not checks:
            self.mission.append_event(
                task_id=task.id,
                kind='validation.finished',
                payload={'status': 'blocked', 'reason': 'no checks configured', 'mode': selected_mode},
            )
            self.mission.set_stage(task.id, status=TaskStatus.WAITING_HUMAN, stage='handoff')
            return

        matched_checks = 0
        for name, config in checks.items():
            safe_name = _safe_check_filename(name)
            if not isinstance(config, dict):
                matched_checks += 1
                err = f'invalid check config for "{name}": expected mapping'
                check = CheckRun(task_id=task.id, name=str(name), command='', status='failed', exit_code=-1)
                check.stderr_path = self.artifacts.write_text(task.id, f'checks/{safe_name}.stderr.log', err)
                self.db.save_check_run(check)
                self.mission.append_event(
                    task_id=task.id,
                    kind='validation.finished',
                    level=EventLevel.ERROR,
                    payload={'check': str(name), 'status': 'failed', 'exit_code': -1, 'required': False, 'error': err},
                )
                continue

            raw_modes = config.get('modes', ['standard'])
            if isinstance(raw_modes, str):
                modes = [raw_modes]
            elif isinstance(raw_modes, (list, tuple, set)):
                modes = [str(m) for m in raw_modes]
            else:
                modes = ['standard']
            if selected_mode not in modes:
                continue

            matched_checks += 1
            command = str(config.get('command', '') or '').strip()
            required = bool(config.get('required', False))
            raw_timeout = config.get('timeout', 600)
            timeout_error: str | None = None
            timeout_sec = 600.0
            try:
                if isinstance(raw_timeout, bool):
                    raise ValueError('boolean timeout')
                timeout_sec = float(raw_timeout)
                if not math.isfinite(timeout_sec) or timeout_sec <= 0:
                    timeout_error = f'invalid timeout for check "{name}": {raw_timeout!r} (must be a positive number)'
            except (TypeError, ValueError):
                timeout_error = f'invalid timeout for check "{name}": {raw_timeout!r}'

            if timeout_error is not None:
                check = CheckRun(task_id=task.id, name=str(name), command=command, status='failed', exit_code=-1)
                check.stdout_path = self.artifacts.write_text(task.id, f'checks/{safe_name}.stdout.log', '')
                check.stderr_path = self.artifacts.write_text(task.id, f'checks/{safe_name}.stderr.log', timeout_error)
                self.db.save_check_run(check)
                self.mission.append_event(
                    task_id=task.id,
                    kind='validation.finished',
                    level=EventLevel.ERROR,
                    payload={
                        'check': str(name),
                        'status': 'failed',
                        'exit_code': -1,
                        'required': required,
                        'error': timeout_error,
                    },
                )
                continue

            check = CheckRun(task_id=task.id, name=name, command=command, status='blocked' if not command else 'running')
            self.db.save_check_run(check)
            if not command:
                self.mission.append_event(
                    task_id=task.id,
                    kind='validation.finished',
                    payload={'check': name, 'status': 'blocked', 'reason': 'empty command'},
                )
                continue
            self.mission.append_event(
                task_id=task.id,
                kind='validation.started',
                payload={'check': name, 'command': command, 'required': required},
            )
            start = time.time()
            stdout_text, stderr_text, exit_code, error_reason = self._run_check_command(
                command,
                cwd=task.worktree_path or task.repo_path,
                timeout_sec=timeout_sec,
            )

            if error_reason and exit_code is None:
                exit_code = -1
                stderr_text = (stderr_text + ('\n' if stderr_text else '') + error_reason).strip()
            check.status = 'passed' if exit_code == 0 else 'failed'
            check.exit_code = exit_code
            check.duration_sec = time.time() - start
            check.stdout_path = self.artifacts.write_text(task.id, f'checks/{safe_name}.stdout.log', stdout_text)
            check.stderr_path = self.artifacts.write_text(task.id, f'checks/{safe_name}.stderr.log', stderr_text)
            self.db.save_check_run(check)
            payload = {
                'check': name,
                'status': check.status,
                'exit_code': check.exit_code,
                'required': required,
            }
            if error_reason:
                payload['error'] = error_reason
            self.mission.append_event(
                task_id=task.id,
                kind='validation.finished',
                payload=payload,
            )

        if matched_checks == 0:
            self.mission.append_event(
                task_id=task.id,
                kind='validation.finished',
                payload={
                    'status': 'blocked',
                    'reason': f'no checks configured for mode "{selected_mode}"',
                    'mode': selected_mode,
                },
            )
        self.mission.set_stage(task.id, status=TaskStatus.WAITING_HUMAN, stage='handoff')
