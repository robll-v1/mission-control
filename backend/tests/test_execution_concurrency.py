"""Concurrency guards around starting review rounds."""
from __future__ import annotations

import sys
import threading
import time

import pytest

from agent_mission_control.core.context_compiler import ContextCompiler
from agent_mission_control.core.db import Database
from agent_mission_control.core.execution import ExecutionService
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.worktree import WorktreeManager
from agent_mission_control.services.artifact_store import ArtifactStore
from agent_mission_control.services.local_review_service import build_local_review_source


class FakeAdapter:
    """Minimal adapter: passes preflight and launches an instantly-exiting process."""

    name = 'opencode'

    def executable_name(self):
        return sys.executable

    def probe_command(self):
        return None

    def make_command(self, **_kwargs):
        return [sys.executable, '-c', '']

    def parse_stdout_line(self, _line):
        return []

    def parse_stderr_line(self, _line):
        return []


def _build(tmp_path, git_repo):
    db = Database(str(tmp_path / 'db.sqlite'))
    mission = MissionEngine(db)
    artifacts = ArtifactStore(str(tmp_path / 'runtime'))
    worktrees = WorktreeManager(str(tmp_path / 'runtime'))
    contexts = ContextCompiler(artifacts)
    execution = ExecutionService(
        db=db,
        mission=mission,
        adapters={'opencode': FakeAdapter()},
        worktrees=worktrees,
        artifacts=artifacts,
        contexts=contexts,
    )
    return db, mission, artifacts, worktrees, contexts, execution


def _make_local_task(git_repo, mission, artifacts):
    local = build_local_review_source(str(git_repo), base='main')
    task = mission.create_task(
        title=local.title,
        repo_path=str(git_repo),
        source_type='local_diff',
        backend='opencode',
        pr_base_ref=local.base_branch,
        review_paths=local.changed_files,
        local_head_sha=local.head_sha,
        local_snapshot_sha=local.snapshot_sha,
    )
    artifacts.write_text(task.id, 'context/local_diff.patch', local.diff_text)
    return task


def test_concurrent_starts_launch_exactly_one_round(git_repo, tmp_path, isolated_config, monkeypatch):
    (git_repo / 'a.txt').write_text('review me\n', encoding='utf-8')
    db, mission, artifacts, worktrees, contexts, execution = _build(tmp_path, git_repo)
    task = _make_local_task(git_repo, mission, artifacts)

    # Hold the first start inside prepare long enough for the second to arrive.
    gate = threading.Event()
    original_compile = contexts.compile_task

    def slow_compile(*args, **kwargs):
        gate.wait(timeout=10)
        return original_compile(*args, **kwargs)

    monkeypatch.setattr(contexts, 'compile_task', slow_compile)

    results: dict[str, tuple] = {}

    def starter(key):
        try:
            results[key] = ('ok', execution.start_task(task.id))
        except Exception as exc:  # noqa: BLE001 - recorded and asserted below
            results[key] = ('err', exc)

    first = threading.Thread(target=starter, args=('first',))
    first.start()
    deadline = time.time() + 10
    while not execution.is_active(task.id) and time.time() < deadline:
        time.sleep(0.01)
    assert execution.is_active(task.id), 'first start never reserved the task'

    second = threading.Thread(target=starter, args=('second',))
    second.start()
    second.join(timeout=10)
    gate.set()
    first.join(timeout=30)

    assert results['first'][0] == 'ok'
    assert results['second'][0] == 'err'
    assert 'already in progress' in str(results['second'][1])
    assert len(db.list_runs(task.id)) == 1

    deadline = time.time() + 30
    while db.list_runs(task.id)[0].status == 'running' and time.time() < deadline:
        time.sleep(0.05)
    assert db.list_runs(task.id)[0].status == 'completed'
    # The worker releases the slot in its finally block, slightly after the run
    # status flips; wait for that too before asserting the guard is down.
    deadline = time.time() + 10
    while execution.is_active(task.id) and time.time() < deadline:
        time.sleep(0.05)
    assert not execution.is_active(task.id), 'slot was not released after the round'
    worktrees.cleanup_worktree(task)
    db.close()


@pytest.mark.parametrize('model', ['gpt-x', None])
def test_round_started_records_the_model_the_agent_was_given(git_repo, tmp_path, isolated_config, model):
    """The model travels config -> adapter_factory -> payload, as in the Web app and SDK."""
    if model:
        config = isolated_config / 'amc' / 'config.yaml'
        config.parent.mkdir(parents=True)
        config.write_text(f'backend:\n  opencode:\n    model: {model}\n', encoding='utf-8')
    (git_repo / 'a.txt').write_text('review me\n', encoding='utf-8')
    db, mission, artifacts, worktrees, contexts, execution = _build(tmp_path, git_repo)

    def factory(name, *, model=None, variant=None):
        # As in app.py: the registry adapter has no model, each round builds its own.
        adapter = FakeAdapter()
        adapter.model, adapter.variant = model, variant
        return adapter

    execution.adapter_factory = factory
    task = _make_local_task(git_repo, mission, artifacts)

    execution.start_task(task.id)
    deadline = time.time() + 30
    while execution.is_active(task.id) and time.time() < deadline:
        time.sleep(0.05)

    [started] = [e for e in db.list_events(task.id) if e.kind == 'review.round_started']
    assert (started.payload['backend'], started.payload['model']) == ('opencode', model)
    worktrees.cleanup_worktree(db.get_task(task.id))
    db.close()


def test_probe_and_agent_start_with_stdin_closed(git_repo, tmp_path, isolated_config, monkeypatch):
    """Every agent CLI reads a non-TTY stdin; an inherited open pipe would block the round."""
    import subprocess

    import agent_mission_control.core.execution as execution_module

    class ProbingAdapter(FakeAdapter):
        def probe_command(self):
            return [sys.executable, '-c', '']

    (git_repo / 'a.txt').write_text('review me\n', encoding='utf-8')
    db, mission, artifacts, worktrees, contexts, execution = _build(tmp_path, git_repo)
    execution.adapters['opencode'] = ProbingAdapter()
    task = _make_local_task(git_repo, mission, artifacts)
    calls = []
    real_popen = subprocess.Popen

    def recording_popen(args, *rest, **kwargs):
        calls.append((args, kwargs.get('stdin')))
        return real_popen(args, *rest, **kwargs)

    monkeypatch.setattr(execution_module.subprocess, 'Popen', recording_popen)
    execution.start_task(task.id)
    deadline = time.time() + 30
    while execution.is_active(task.id) and time.time() < deadline:
        time.sleep(0.05)
    monkeypatch.undo()

    # git helpers spawn too; the probe and the agent are the python commands.
    stdins = [stdin for args, stdin in calls if isinstance(args, list) and args[:1] == [sys.executable]]
    assert stdins == [subprocess.DEVNULL, subprocess.DEVNULL]
    assert db.list_runs(task.id)[0].status == 'completed'
    worktrees.cleanup_worktree(db.get_task(task.id))
    db.close()


def test_prepare_failure_releases_the_slot_for_retry(git_repo, tmp_path, isolated_config, monkeypatch):
    (git_repo / 'a.txt').write_text('review me too\n', encoding='utf-8')
    db, mission, artifacts, worktrees, contexts, execution = _build(tmp_path, git_repo)
    task = _make_local_task(git_repo, mission, artifacts)

    def broken_compile(*_args, **_kwargs):
        raise RuntimeError('compile exploded')

    monkeypatch.setattr(contexts, 'compile_task', broken_compile)

    try:
        execution.start_task(task.id)
    except RuntimeError as exc:
        assert 'compile exploded' in str(exc)
    else:
        raise AssertionError('start_task should propagate the prepare failure')

    assert not execution.is_active(task.id), 'failed prepare must release the reserved slot'
    assert db.list_runs(task.id) == []
    worktrees.cleanup_worktree(task)
    db.close()


def test_run_task_missing_task_releases_slot_and_lease(git_repo, tmp_path, isolated_config):
    """If the task is deleted before the worker starts, _run_task must still free _active and its SQLite lease."""
    from agent_mission_control.core.execution import ActiveProcess

    db, _mission, _artifacts, _worktrees, _contexts, execution = _build(tmp_path, git_repo)
    try:
        missing_id = 'deleted-task-id'
        with execution._lock:
            execution._active[missing_id] = ActiveProcess(
                task_id=missing_id, run_id='missing-run', process=None, worker=None, phase='running',
            )
        assert db.acquire_task_lease(missing_id, execution._lease_owner_id, 'review') is True
        assert execution.is_active(missing_id) is True

        execution._run_task(missing_id, 'missing-run', 1, 'prompt', 60)

        assert execution.is_active(missing_id) is False
        assert db.get_task_lease(missing_id) is None
    finally:
        db.close()
