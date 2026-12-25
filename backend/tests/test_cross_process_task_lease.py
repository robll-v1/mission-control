"""Tests for cross-process SQLite task leases shared across Web, MCP, and CLI."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_mission_control.core.context_compiler import ContextCompiler
from agent_mission_control.core.db import Database
from agent_mission_control.core.execution import ExecutionService
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import FindingStatus, TrackedFinding
from agent_mission_control.core.worktree import WorktreeManager
from agent_mission_control.services.artifact_store import ArtifactStore
from agent_mission_control.services.blind_jury_service import BlindJuryService
from agent_mission_control.services.verification_service import VerificationService


def _make_pair(git_repo, tmp_path):
    """Build two independent ExecutionService instances backed by the SAME SQLite file
    (simulating separate Web and MCP processes).
    """
    db_path = str(tmp_path / 'shared.db')
    db_web = Database(db_path)
    db_mcp = Database(db_path)

    mission_web = MissionEngine(db_web)
    mission_mcp = MissionEngine(db_mcp)
    artifacts = ArtifactStore(str(tmp_path / 'runtime'))
    worktrees = WorktreeManager(str(tmp_path / 'runtime' / 'wt'))
    contexts = ContextCompiler(artifacts)

    exec_web = ExecutionService(
        db=db_web, mission=mission_web, adapters={}, worktrees=worktrees, artifacts=artifacts, contexts=contexts,
    )
    exec_mcp = ExecutionService(
        db=db_mcp, mission=mission_mcp, adapters={}, worktrees=worktrees, artifacts=artifacts, contexts=contexts,
    )
    task = mission_web.create_task(
        title='Cross-process lock test',
        repo_path=str(git_repo),
        source_type='local_diff',
        backend='codex',
        pr_base_ref='main',
    )
    db_web.save_findings([
        TrackedFinding(
            task_id=task.id,
            fingerprint='fp-lease-1',
            severity='high',
            path='a.py',
            line=1,
            title='Sample finding',
            detail='Sample detail',
            first_round=1,
            last_round=1,
            status=FindingStatus.NEW,
            system_status=FindingStatus.NEW,
        )
    ])
    return db_web, db_mcp, mission_web, mission_mcp, artifacts, worktrees, contexts, exec_web, exec_mcp, task


def test_cross_instance_task_lease_blocks_concurrent_web_and_mcp_operations(
    git_repo, tmp_path, isolated_config
):
    db_web, db_mcp, mission_web, mission_mcp, artifacts, worktrees, contexts, exec_web, exec_mcp, task = _make_pair(
        git_repo, tmp_path
    )
    try:
        # Web holds the task lease
        assert exec_web.try_reserve_task(task.id, 'review') is True
        assert exec_web.is_active(task.id) is True
        # Separate MCP instance sees task as active and cannot acquire it
        assert exec_mcp.is_active(task.id) is True
        assert exec_mcp.try_reserve_task(task.id, 'blind_jury') is False

        # MCP BlindJuryService & VerificationService both reject while Web holds lease
        fake_adapters = {'codex': SimpleNamespace(name='codex'), 'claude-code': SimpleNamespace(name='claude-code')}
        jury_mcp = BlindJuryService(
            db=db_mcp,
            mission=mission_mcp,
            worktrees=worktrees,
            artifacts=artifacts,
            contexts=contexts,
            adapters=fake_adapters,
            execution=exec_mcp,
            detect_all_fn=lambda: [SimpleNamespace(name='codex'), SimpleNamespace(name='claude-code')],
        )
        with pytest.raises(RuntimeError, match='busy|already active|already in progress'):
            jury_mcp.start_jury(task.id)

        verify_mcp = VerificationService(
            db=db_mcp,
            mission=mission_mcp,
            worktrees=worktrees,
            artifacts=artifacts,
            adapters=fake_adapters,
            execution=exec_mcp,
            detect_all_fn=lambda: [SimpleNamespace(name='codex'), SimpleNamespace(name='claude-code')],
        )
        with pytest.raises(RuntimeError, match='busy|already active|already in progress'):
            verify_mcp.start_verification(task.id)

        # Releasing from MCP (wrong owner) does NOT steal Web's lease
        exec_mcp.release_task(task.id)
        assert exec_mcp.is_active(task.id) is True

        # Releasing from Web frees the lease for MCP
        exec_web.release_task(task.id, 'review')
        assert exec_mcp.is_active(task.id) is False
        assert exec_mcp.try_reserve_task(task.id, 'blind_jury') is True
        assert exec_web.is_active(task.id) is True
        exec_mcp.release_task(task.id, 'blind_jury')
        assert exec_web.is_active(task.id) is False
    finally:
        db_web.close()
        db_mcp.close()


def test_task_lease_reclaims_dead_pid_and_expired_ttl_automatically(tmp_path):
    db_path = str(tmp_path / 'lease.db')
    db = Database(db_path)
    try:
        # Spawn a tiny subprocess and wait for it to exit so we have a guaranteed dead PID.
        dead_proc = subprocess.Popen([sys.executable, '-c', 'pass'])
        dead_proc.wait(timeout=10)
        dead_pid = dead_proc.pid

        assert db.acquire_task_lease('t-dead', 'crashed-owner', 'review', owner_pid=dead_pid) is True
        # Dead PID lease is treated as stale and reclaimed immediately
        assert db.get_task_lease('t-dead') is None
        assert db.acquire_task_lease('t-dead', 'new-owner', 'blind_jury') is True
        live = db.get_task_lease('t-dead')
        assert live is not None and live['owner_id'] == 'new-owner'
        assert db.release_task_lease('t-dead', 'new-owner') is True

        # Live PID does NOT expire by default even after 2 hours, but explicit TTL still works
        assert db.acquire_task_lease('t-ttl', 'old-owner', 'review') is True
        with db.locked():
            db.conn.execute('UPDATE task_leases SET updated_at = ? WHERE task_id = ?', (time.time() - 7200.0, 't-ttl'))
            db.conn.commit()
        assert db.get_task_lease('t-ttl') is not None
        assert db.get_task_lease('t-ttl', stale_after_sec=60.0) is None
        assert db.acquire_task_lease('t-ttl', 'fresh-owner', 'verify', stale_after_sec=60.0) is True
        assert db.renew_task_lease('t-ttl', 'fresh-owner') is True
        assert db.release_task_lease('t-ttl', 'fresh-owner') is True
    finally:
        db.close()


def test_execution_cleans_lease_on_post_acquire_get_task_error_and_allows_release_retry(
    git_repo, tmp_path, isolated_config, monkeypatch
):
    """Regressions confirmed by Blind Jury (codex + claude-code) on PR #47."""
    db_web, db_mcp, mission_web, _m, _a, _w, _c, exec_web, exec_mcp, task = _make_pair(git_repo, tmp_path)
    exec_web.adapters['codex'] = SimpleNamespace(name='codex')
    try:
        # 1. If second db.get_task raises after lease acquisition, both lease & placeholder unwind.
        real_get_task = db_web.get_task
        calls = {'n': 0}

        def _flaky_get_task(tid):
            calls['n'] += 1
            if calls['n'] == 2:
                raise RuntimeError('simulated transient db read error')
            return real_get_task(tid)

        monkeypatch.setattr(db_web, 'get_task', _flaky_get_task)
        with pytest.raises(RuntimeError, match='simulated transient db read error'):
            exec_web.start_task(task.id)
        assert exec_web.is_active(task.id) is False
        assert exec_mcp.is_active(task.id) is False
        monkeypatch.setattr(db_web, 'get_task', real_get_task)

        # 2. If release_task_lease raises once, local reservation stays intact so a retry releases DB lease.
        assert exec_web.try_reserve_task(task.id, 'delete') is True
        real_release = db_web.release_task_lease
        rel_calls = {'n': 0}

        def _fail_once_release(tid, owner):
            rel_calls['n'] += 1
            if rel_calls['n'] == 1:
                raise RuntimeError('transient sqlite busy')
            return real_release(tid, owner)

        monkeypatch.setattr(db_web, 'release_task_lease', _fail_once_release)
        with pytest.raises(RuntimeError, match='transient sqlite busy'):
            exec_web.release_task(task.id, 'delete')
        # Local reservation preserved -> retry succeeds and clears DB lease too
        exec_web.release_task(task.id, 'delete')
        assert exec_web.is_active(task.id) is False
        assert exec_mcp.is_active(task.id) is False
    finally:
        db_web.close()
        db_mcp.close()


def test_real_subprocess_holds_and_releases_sqlite_task_lease(tmp_path):
    """End-to-end OS cross-process verification (works on macOS, Linux, and Windows)."""
    db_path = str(tmp_path / 'mp.db')
    db = Database(db_path)
    holder_script = (
        "import sys, time; "
        "from agent_mission_control.core.db import Database; "
        "db = Database(sys.argv[1]); "
        "ok = db.acquire_task_lease('t-mp', 'child-owner', 'review'); "
        "print('ACQUIRED' if ok else 'FAILED', flush=True); "
        "sys.stdin.readline(); "
        "db.close()"
    )
    child_env = os.environ.copy()
    backend_dir = str(Path(__file__).resolve().parents[1])
    child_env['PYTHONPATH'] = backend_dir + (os.pathsep + child_env['PYTHONPATH'] if child_env.get('PYTHONPATH') else '')
    proc = subprocess.Popen(
        [sys.executable, '-c', holder_script, db_path],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=child_env,
    )
    try:
        line = proc.stdout.readline().strip() if proc.stdout else ''
        assert line == 'ACQUIRED', f'child failed to acquire lease: {proc.stderr.read() if proc.stderr else ""}'

        # While child process is alive, parent process MUST be blocked
        assert db.acquire_task_lease('t-mp', 'parent-owner', 'blind_jury') is False
        live = db.get_task_lease('t-mp')
        assert live is not None and live['owner_pid'] == proc.pid

        # Child exits WITHOUT releasing lease (simulating abrupt crash / SIGKILL)
        if proc.stdin:
            proc.stdin.write('exit\n')
            proc.stdin.flush()
        proc.wait(timeout=10)

        # Parent automatically reclaims the dead child's lease
        assert db.get_task_lease('t-mp') is None
        assert db.acquire_task_lease('t-mp', 'parent-owner', 'blind_jury') is True
        assert db.release_task_lease('t-mp', 'parent-owner') is True
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        db.close()


def test_recovery_and_orphan_pruning_skip_tasks_held_by_live_cross_process_lease(
    git_repo, tmp_path, isolated_config
):
    """Codex Audit 1 P1 repro: Web startup must not interrupt or prune an active MCP/CLI review."""
    from agent_mission_control.core.models import Run, TaskStatus
    from agent_mission_control.core.recovery import recover_stale_tasks

    db_web, db_mcp, mission_web, mission_mcp, artifacts, worktrees, contexts, exec_web, exec_mcp, task = _make_pair(
        git_repo, tmp_path
    )
    try:
        # Simulate MCP actively running a review + blind jury worktree on `task`
        assert exec_mcp.try_reserve_task(task.id, 'blind_jury') is True
        mission_mcp.set_stage(task.id, status=TaskStatus.RUNNING, stage='review_in_progress')
        active_run = Run(
            task_id=task.id,
            backend='codex',
            round_index=1,
            status='running',
            started_at=time.time(),
        )
        db_mcp.save_run(active_run)

        # Create a second truly stale (crashed, unleased) task to ensure recovery still works for crashes
        stale_task = mission_web.create_task(
            title='Crashed task',
            repo_path=str(git_repo),
            source_type='local_diff',
            backend='codex',
            pr_base_ref='main',
        )
        mission_web.set_stage(stale_task.id, status=TaskStatus.RUNNING, stage='review_in_progress')

        # Web startup runs recover_stale_tasks -> MUST skip leased MCP task, MUST recover crashed task
        recovered_count = recover_stale_tasks(db_web, mission_web)
        assert recovered_count == 1
        assert db_web.get_task(task.id).status == TaskStatus.RUNNING
        assert db_web.list_runs(task.id)[0].status == 'running'
        assert db_web.get_task(stale_task.id).status == TaskStatus.FAILED
        assert db_web.get_task(stale_task.id).current_stage == 'interrupted'

        # Orphan worktree pruning must preserve `<active_task_id>-jury-*` (and leased tasks)
        # while pruning truly orphaned detached git worktrees.
        wt_root = worktrees._worktrees_root_for_repo(str(git_repo))
        wt_root.mkdir(parents=True, exist_ok=True)
        active_jury_dir = wt_root / f'{task.id}-jury-a-123456'
        orphan_jury_dir = wt_root / 'deadtask-jury-a-999999'
        subprocess.run(
            ['git', '-C', str(git_repo), 'worktree', 'add', '--detach', str(active_jury_dir), 'HEAD'],
            check=True, capture_output=True, text=True,
        )
        subprocess.run(
            ['git', '-C', str(git_repo), 'worktree', 'add', '--detach', str(orphan_jury_dir), 'HEAD'],
            check=True, capture_output=True, text=True,
        )

        worktrees.prune_orphaned_worktrees(
            str(git_repo),
            known_task_ids={stale_task.id},  # Intentionally omit `task.id` to test lease protection
            active_task_ids=set(),
            acquire_lease=lambda tid: db_web.acquire_task_lease(tid, 'prune-test', 'startup_orphan_prune'),
            release_lease=lambda tid: db_web.release_task_lease(tid, 'prune-test'),
        )
        assert active_jury_dir.exists(), 'active blind-jury ephemeral worktree was wrongly pruned'
        assert not orphan_jury_dir.exists(), 'truly orphaned ephemeral worktree should be pruned'

        exec_mcp.release_task(task.id, 'blind_jury')
        subprocess.run(
            ['git', '-C', str(git_repo), 'worktree', 'remove', '--force', str(active_jury_dir)],
            capture_output=True, text=True,
        )
    finally:
        db_web.close()
        db_mcp.close()
