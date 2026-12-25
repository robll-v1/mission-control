"""Regression tests for Codex Audit 3 ValidationService fixes."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import yaml

from agent_mission_control.core.db import Database
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import EventLevel, TaskStatus
from agent_mission_control.core.validation import ValidationService, _VALIDATION_SHELL
from agent_mission_control.services.artifact_store import ArtifactStore


def _shell_python_cmd(script: Path) -> str:
    if _VALIDATION_SHELL:
        return f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'
    return f'"{sys.executable}" "{script}"'


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == 'win32':
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _make_service(tmp_path: Path, repo_path: Path):
    db = Database(tmp_path / 'mission.db')
    mission = MissionEngine(db)
    artifacts = ArtifactStore(tmp_path / 'artifacts')
    svc = ValidationService(db=db, mission=mission, artifacts=artifacts)
    task = mission.create_task(title='Validate me', repo_path=str(repo_path), source_type='local')
    return db, mission, svc, task


def test_invalid_timeout_does_not_leave_task_stuck_in_validating(git_repo: Path, tmp_path: Path):
    """Codex Audit 3 P2 repro: invalid timeout like 'nope' or bool must not strand task in VALIDATING."""
    (git_repo / '.amc.yaml').write_text(
        yaml.safe_dump({
            'validation': {
                'default_mode': 'standard',
                'checks': {
                    'bad_str': {'command': 'echo hi', 'timeout': 'nope', 'modes': ['standard']},
                    'bad_bool': {'command': 'echo hi', 'timeout': True, 'modes': ['standard']},
                    'bad_neg': {'command': 'echo hi', 'timeout': -1, 'modes': ['standard']},
                },
            },
        }),
        encoding='utf-8',
    )
    db, _mission, svc, task = _make_service(tmp_path, git_repo)
    svc._validate_task_guarded(task.id, 'standard', reserved=False)

    refreshed = db.get_task(task.id)
    assert refreshed is not None
    assert refreshed.status == TaskStatus.WAITING_HUMAN
    assert refreshed.current_stage == 'handoff'

    events = db.list_events(task.id)
    finished = [e for e in events if e.kind == 'validation.finished']
    assert len(finished) == 3
    assert all(e.payload['status'] == 'failed' for e in finished)
    assert all('invalid timeout' in e.payload['error'] for e in finished)


def test_unexpected_exception_in_validation_recovers_stage_and_releases_task(
    git_repo: Path,
    tmp_path: Path,
    monkeypatch,
):
    """Any unhandled exception inside validation must log validation.failed, restore stage, and release lock."""
    db, _mission, svc, task = _make_service(tmp_path, git_repo)
    released: list[tuple[str, str]] = []

    class FakeExecution:
        def release_task(self, task_id: str, owner: str) -> None:
            released.append((task_id, owner))

    svc.execution = FakeExecution()
    monkeypatch.setattr(
        'agent_mission_control.core.validation.load_repo_config',
        lambda _path: (_ for _ in ()).throw(RuntimeError('corrupt yaml')),
    )

    svc._validate_task_guarded(task.id, 'standard', reserved=True)

    refreshed = db.get_task(task.id)
    assert refreshed is not None
    assert refreshed.status == TaskStatus.WAITING_HUMAN
    assert refreshed.current_stage == 'handoff'
    assert released == [(task.id, 'validation')]

    events = db.list_events(task.id)
    failed = [e for e in events if e.kind == 'validation.failed']
    assert len(failed) == 1
    assert failed[0].level == EventLevel.ERROR
    assert 'corrupt yaml' in failed[0].payload['error']


def test_unmatched_validation_mode_emits_explicit_blocked_event(git_repo: Path, tmp_path: Path):
    """Codex Audit 3 P2 repro: requesting a mode with 0 matching checks must emit blocked event."""
    (git_repo / '.amc.yaml').write_text(
        yaml.safe_dump({
            'validation': {
                'default_mode': 'standard',
                'checks': {
                    'unit': {'command': 'echo ok', 'modes': ['standard']},
                },
            },
        }),
        encoding='utf-8',
    )
    db, _mission, svc, task = _make_service(tmp_path, git_repo)
    svc._validate_task_guarded(task.id, 'full', reserved=False)

    refreshed = db.get_task(task.id)
    assert refreshed is not None
    assert refreshed.status == TaskStatus.WAITING_HUMAN

    finished = [e for e in db.list_events(task.id) if e.kind == 'validation.finished']
    assert len(finished) == 1
    assert finished[0].payload['status'] == 'blocked'
    assert 'full' in finished[0].payload['reason']


def test_timed_out_validation_kills_entire_child_process_tree(git_repo: Path, tmp_path: Path):
    """Codex Audit 3 P2 repro: a timed-out shell check must kill spawned descendant processes too."""
    pid_file = tmp_path / 'grandchild.pid'
    spawner = tmp_path / 'spawn_tree.py'
    spawner.write_text(
        'import subprocess, sys, time\n'
        'from pathlib import Path\n'
        'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
        f'Path({str(pid_file)!r}).write_text(str(child.pid), encoding="utf-8")\n'
        'child.wait()\n',
        encoding='utf-8',
    )
    cmd = _shell_python_cmd(spawner)
    timeout_sec = 2.5 if sys.platform == 'win32' else 0.8
    (git_repo / '.amc.yaml').write_text(
        yaml.safe_dump({
            'validation': {
                'default_mode': 'standard',
                'checks': {
                    'hang_tree': {'command': cmd, 'timeout': timeout_sec, 'modes': ['standard']},
                },
            },
        }),
        encoding='utf-8',
    )
    db, _mission, svc, task = _make_service(tmp_path, git_repo)
    svc._validate_task_guarded(task.id, 'standard', reserved=False)

    refreshed = db.get_task(task.id)
    assert refreshed is not None
    assert refreshed.status == TaskStatus.WAITING_HUMAN

    finished = [e for e in db.list_events(task.id) if e.kind == 'validation.finished']
    assert len(finished) == 1
    assert finished[0].payload['status'] == 'failed'
    assert f'timeout after {timeout_sec}s' in finished[0].payload['error']

    assert pid_file.exists(), 'test helper did not write grandchild PID before timeout'
    child_pid = int(pid_file.read_text(encoding='utf-8').strip())
    # Give OS a brief moment to finalize process reaping after SIGKILL/Job termination
    deadline = time.monotonic() + 2.0
    while _pid_is_alive(child_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    still_alive = _pid_is_alive(child_pid)
    if still_alive:
        # Clean up on failure so CI runner doesn't leak
        try:
            if sys.platform == 'win32':
                subprocess.run(['taskkill', '/F', '/PID', str(child_pid)], check=False)
            else:
                os.kill(child_pid, 9)
        except OSError:
            pass
    assert not still_alive, f'grandchild PID {child_pid} leaked after validation timeout'


def test_validation_does_not_hang_if_background_child_keeps_stdout_open(git_repo: Path, tmp_path: Path):
    """Codex Round 3 self-review HIGH catch: closing stdout while reader thread is blocked must not deadlock."""
    pid_file = tmp_path / 'detached.pid'
    spawner = tmp_path / 'spawn_detached.py'
    spawner.write_text(
        'import subprocess, sys\n'
        'from pathlib import Path\n'
        'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])\n'
        f'Path({str(pid_file)!r}).write_text(str(child.pid), encoding="utf-8")\n'
        'print("shell_done", flush=True)\n',
        encoding='utf-8',
    )
    cmd = _shell_python_cmd(spawner)
    started = time.monotonic()
    stdout_text, _stderr_text, exit_code, error_reason = ValidationService._run_check_command(
        cmd,
        cwd=str(git_repo),
        timeout_sec=10.0,
    )
    elapsed = time.monotonic() - started
    try:
        assert exit_code == 0
        assert error_reason is None
        assert 'shell_done' in stdout_text
        # Must NOT wait 30s for the background child keeping stdout open
        assert elapsed < 8.0, f'_run_check_command blocked for {elapsed:.2f}s waiting on open pipe'
    finally:
        if pid_file.exists():
            try:
                child_pid = int(pid_file.read_text(encoding='utf-8').strip())
                if sys.platform == 'win32':
                    subprocess.run(['taskkill', '/F', '/PID', str(child_pid)], check=False)
                else:
                    os.kill(child_pid, 9)
            except (OSError, ValueError):
                pass


def test_validation_spawn_runtime_error_marks_check_failed_instead_of_running(
    git_repo: Path,
    tmp_path: Path,
    monkeypatch,
):
    """Codex v0.3.0 audit P2 repro: Windows Job Object RuntimeError must finalize CheckRun as failed."""
    (git_repo / '.amc.yaml').write_text(
        yaml.safe_dump({
            'validation': {
                'default_mode': 'standard',
                'checks': {
                    'unit': {'command': 'echo ok', 'modes': ['standard']},
                },
            },
        }),
        encoding='utf-8',
    )
    monkeypatch.setattr(
        'agent_mission_control.core.validation.spawn_managed_process',
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError('failed to bind Windows Job Object for process 1234')
        ),
    )
    db, _mission, svc, task = _make_service(tmp_path, git_repo)
    svc._validate_task_guarded(task.id, 'standard', reserved=False)

    refreshed = db.get_task(task.id)
    assert refreshed is not None
    assert refreshed.status == TaskStatus.WAITING_HUMAN

    checks = db.list_check_runs(task.id)
    assert len(checks) == 1
    assert checks[0].status == 'failed'
    assert checks[0].exit_code == -1
    finished = [e for e in db.list_events(task.id) if e.kind == 'validation.finished']
    assert len(finished) == 1
    assert finished[0].payload['status'] == 'failed'
    assert 'Windows Job Object' in finished[0].payload['error']
