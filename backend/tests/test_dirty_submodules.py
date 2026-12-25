"""Tests for dirty git submodule detection and explicit uncovered-coverage warnings."""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

import pytest

from agent_mission_control.core.context_compiler import ContextCompiler
from agent_mission_control.core.db import Database
from agent_mission_control.core.execution import ExecutionService
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import ReviewResult, ReviewVerdict
from agent_mission_control.core.worktree import WorktreeManager
from agent_mission_control.sdk import ReviewEngine
from agent_mission_control.services.artifact_store import ArtifactStore
from agent_mission_control.services.local_review_service import build_local_review_source, detect_dirty_submodules


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ['git', '-C', str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _make_repo_with_submodule(tmp_path: Path) -> tuple[Path, Path]:
    """Create a parent git repo containing a real initialized local submodule."""
    sub_origin = tmp_path / 'sub-origin'
    sub_origin.mkdir()
    _git(sub_origin, 'init', '-b', 'main')
    _git(sub_origin, 'config', 'user.email', 'test@example.com')
    _git(sub_origin, 'config', 'user.name', 'Test User')
    (sub_origin / 'lib.py').write_text('VALUE = 1\n', encoding='utf-8')
    _git(sub_origin, 'add', 'lib.py')
    _git(sub_origin, 'commit', '-m', 'init submodule')

    parent = tmp_path / 'parent'
    parent.mkdir()
    _git(parent, 'init', '-b', 'main')
    _git(parent, 'config', 'user.email', 'test@example.com')
    _git(parent, 'config', 'user.name', 'Test User')
    (parent / 'app.py').write_text('print("ok")\n', encoding='utf-8')
    _git(parent, 'add', 'app.py')
    _git(parent, 'commit', '-m', 'init parent')

    _git(parent, '-c', 'protocol.file.allow=always', 'submodule', 'add', str(sub_origin), 'libs/submod')
    _git(parent, 'commit', '-m', 'add submodule')
    sub_dir = parent / 'libs' / 'submod'
    _git(sub_dir, 'config', 'user.email', 'test@example.com')
    _git(sub_dir, 'config', 'user.name', 'Test User')
    return parent, sub_dir


def test_detect_dirty_submodules_clean_vs_uncommitted_and_untracked(tmp_path):
    parent, sub_dir = _make_repo_with_submodule(tmp_path)

    # Clean submodule -> empty list
    assert detect_dirty_submodules(str(parent)) == []

    # Modified tracked file inside submodule -> explicitly detected
    (sub_dir / 'lib.py').write_text('VALUE = 2\n', encoding='utf-8')
    assert detect_dirty_submodules(str(parent)) == ['libs/submod']

    # Commit inside submodule -> submodule working tree is clean again (parent sees gitlink change)
    _git(sub_dir, 'add', 'lib.py')
    _git(sub_dir, 'commit', '-m', 'update lib')
    assert detect_dirty_submodules(str(parent)) == []

    # Untracked file inside submodule -> explicitly detected
    (sub_dir / 'untracked.py').write_text('SECRET = "x"\n', encoding='utf-8')
    assert detect_dirty_submodules(str(parent)) == ['libs/submod']


def test_detect_dirty_submodules_fails_closed_when_submodule_status_errors(tmp_path, monkeypatch):
    """Codex review catch: a failing `git status` inside a submodule marks it uncovered, not clean."""
    from agent_mission_control.services import local_review_service as lrs

    parent, _sub_dir = _make_repo_with_submodule(tmp_path)
    real_run_git = lrs.run_git

    def _fail_status(path, args, **kw):
        if 'status' in args:
            return subprocess.CompletedProcess(args=['git', *args], returncode=128, stdout='', stderr='fatal: dubious ownership')
        return real_run_git(path, args, **kw)

    monkeypatch.setattr(lrs, 'run_git', _fail_status)
    assert detect_dirty_submodules(str(parent)) == ['libs/submod']


def test_uncovered_submodules_surface_in_context_sdk_refresh_and_cli_json(
    tmp_path, isolated_config, monkeypatch, capsys
):
    from agent_mission_control import cli

    parent, sub_dir = _make_repo_with_submodule(tmp_path)
    # Parent has a real change AND submodule has uncommitted edits
    (parent / 'app.py').write_text('print("changed")\n', encoding='utf-8')
    (sub_dir / 'lib.py').write_text('VALUE = 999\n', encoding='utf-8')

    # 1. LocalReviewSource + ContextCompiler include explicit Coverage Warning
    source = build_local_review_source(str(parent), base='main')
    assert source.uncovered_submodules == ['libs/submod']

    db = Database(str(tmp_path / 'amc.db'))
    mission = MissionEngine(db)
    artifacts = ArtifactStore(str(tmp_path / 'runtime'))
    worktrees = WorktreeManager(str(tmp_path / 'runtime' / 'wt'))
    contexts = ContextCompiler(artifacts)
    execution = ExecutionService(
        db=db, mission=mission, adapters={}, worktrees=worktrees, artifacts=artifacts, contexts=contexts,
    )
    try:
        task = mission.create_task(
            title=source.title,
            repo_path=str(parent),
            description=source.description,
            source_type='local_diff',
            backend='codex',
            pr_base_ref=source.base_branch,
            review_paths=source.changed_files,
            uncovered_submodules=source.uncovered_submodules,
            local_head_sha=source.head_sha,
            local_snapshot_sha=source.snapshot_sha,
        )
        compiled = contexts.compile_task(task)
        assert compiled.payload['review']['uncovered_submodules'] == ['libs/submod']
        assert 'Coverage Warning (Uncovered Submodules)' in compiled.markdown
        assert '`libs/submod`' in compiled.markdown

        # Refresh emits WARNING event while dirty, and clears field once submodule is cleaned
        refreshed = execution._refresh_local_snapshot(task)
        assert refreshed.uncovered_submodules == ['libs/submod']
        assert any(e.kind == 'task.uncovered_submodules_detected' for e in db.list_events(task.id))

        (sub_dir / 'lib.py').write_text('VALUE = 1\n', encoding='utf-8')
        refreshed_clean = execution._refresh_local_snapshot(refreshed)
        assert refreshed_clean.uncovered_submodules == []
    finally:
        db.close()

    # 2. SDK ReviewReport + RoundPlan + CLI JSON expose uncovered_submodules and summary note
    (sub_dir / 'lib.py').write_text('VALUE = 777\n', encoding='utf-8')
    engine = ReviewEngine(
        db_path=str(tmp_path / 'sdk.db'),
        runtime_root=str(tmp_path / 'sdk-rt'),
        backend='codex',
    )
    monkeypatch.setattr(engine, 'start_review', lambda _tid: None)
    monkeypatch.setattr(engine, 'wait_for_completion', lambda tid, **_kw: engine._db.get_task(tid))
    monkeypatch.setattr(
        engine,
        'get_result',
        lambda _tid: ReviewResult(verdict=ReviewVerdict.CLEAR, summary='Parent looks clean.', findings=[]),
    )
    report = engine.review(str(parent), base='main', incremental=False)
    assert report.uncovered_submodules == ['libs/submod']
    assert report.round_plan is not None and report.round_plan.uncovered_submodules == ('libs/submod',)
    assert 'libs/submod' in report.summary
    json_out = cli._report_to_json(report)
    assert json_out['uncovered_submodules'] == ['libs/submod']
    assert json_out['round_plan']['uncovered_submodules'] == ['libs/submod']

    # 3. CLI early-exit when ONLY submodule is dirty still warns explicitly in JSON & stderr
    monkeypatch.setenv('AMC_DATA_DIR', str(tmp_path / 'cli-data'))
    (parent / 'app.py').write_text('print("ok")\n', encoding='utf-8')
    args = argparse.Namespace(
        pr_url=None, repo=str(parent), base='main', backend='codex', model=None, reasoning=None,
        focus='', rounds=1, timeout=60, full=False, format='json', exit_code=False,
        verify_with=None, jury=False, jury_backends=None, no_falsify_disagreements=False,
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.cmd_review(args)
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    no_changes = json.loads(captured.out)
    assert no_changes['status'] == 'no_changes'
    assert no_changes['uncovered_submodules'] == ['libs/submod']
    assert 'libs/submod' in captured.err
