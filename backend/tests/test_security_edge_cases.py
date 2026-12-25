"""Adversarial security and edge-case regression suite across API, git, hooks, CI, config, and artifact layers."""
from __future__ import annotations

import asyncio
import os
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from agent_mission_control.api import app as app_module
from agent_mission_control.api import routes_config, routes_control, routes_stream, routes_tasks
from agent_mission_control.api.security import (
    LocalSecurityMiddleware,
    is_allowed_host,
    is_allowed_origin,
    parse_host_and_port,
)
from agent_mission_control.core import config as core_config
from agent_mission_control.core import github_ingest
from agent_mission_control.core.context_compiler import ContextCompiler
from agent_mission_control.core.db import Database
from agent_mission_control.core.event_bus import EventBus
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import (
    FindingStatus,
    ReviewResult,
    Task,
    TrackedFinding,
)
from agent_mission_control.core.path_filter import (
    filter_review_paths,
    filter_unified_diff,
    normalize_path,
)
from agent_mission_control.core.presets import load_presets
from agent_mission_control.core.validation import ValidationService
from agent_mission_control.core.worktree import WorktreeManager
from agent_mission_control.schemas.task import CreateTaskRequest
from agent_mission_control.services import ci_workflow, editor_service, local_review_service
from agent_mission_control.services.artifact_store import ArtifactStore
from agent_mission_control.services.diff_service import DiffService
from agent_mission_control.services.hook_service import (
    HOOK_BEGIN_MARKER,
    HOOK_END_MARKER,
    get_hook_status,
    install_pre_push_hook,
    uninstall_pre_push_hook,
)
from agent_mission_control.services.markdown_exporter import task_to_markdown


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ['git', '-C', str(repo), *args],
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        check=False,
    )


# ── 1. Path safety, symlink escapes, TOCTOU / FIFO & ReDoS defense ───────


def test_artifact_store_blocks_traversal_nul_windows_paths_symlinks_and_fifo(tmp_path):
    store = ArtifactStore(str(tmp_path / 'runtime'))

    # Malicious task_id values are rejected before touching disk
    for bad_id in ('', '.', '..', '../escape', 'a/b', r'a\b', 'bad\x00id', 'C:evil', 'x' * 257):
        with pytest.raises(ValueError):
            store.task_dir(bad_id)
        with pytest.raises(ValueError):
            store.write_text(bad_id, 'ok.txt', 'data')
        with pytest.raises(ValueError):
            store.list_files(bad_id)

    # list_files on missing task does NOT create directories on disk
    assert store.list_files('never-created') == []
    assert not (tmp_path / 'runtime' / 'tasks' / 'never-created').exists()

    # Malicious relative_path values are rejected
    for bad_rel in (
        '',
        '../outside.txt',
        'sub/../../outside.txt',
        '/etc/passwd',
        r'\\server\share\file.txt',
        '//server/share/file.txt',
        'C:relative.txt',
        r'C:\Windows\win.ini',
        'bad\x00name.txt',
        'line\nbreak.txt',
    ):
        with pytest.raises(ValueError):
            store.write_text('t1', bad_rel, 'nope')
        with pytest.raises(ValueError):
            store.read_text('t1', bad_rel)

    assert not (tmp_path / 'runtime' / 'tasks' / 'outside.txt').exists()

    if os.name == 'posix':
        outside_file = tmp_path / 'secret.txt'
        outside_file.write_text('secret', encoding='utf-8')
        outside_dir = tmp_path / 'outside_dir'
        outside_dir.mkdir()

        # Symlinked file inside task dir is blocked on write, read, and list
        task_root = store.task_dir('t-sym')
        (task_root / 'escape.txt').symlink_to(outside_file)
        (task_root / 'sub_escape').symlink_to(outside_dir)
        with pytest.raises(ValueError, match='symlink'):
            store.write_text('t-sym', 'escape.txt', 'overwrite')
        with pytest.raises(ValueError, match='symlink'):
            store.read_text('t-sym', 'escape.txt')
        with pytest.raises(ValueError, match='symlink'):
            store.write_text('t-sym', 'sub_escape/pwn.txt', 'overwrite')
        assert outside_file.read_text(encoding='utf-8') == 'secret'
        assert store.list_files('t-sym') == []

        # Symlinked task directory itself is refused
        sym_task = tmp_path / 'runtime' / 'tasks' / 't-linkdir'
        sym_task.symlink_to(outside_dir)
        with pytest.raises(ValueError, match='symlink'):
            store.task_dir('t-linkdir')
        with pytest.raises(ValueError, match='symlink'):
            store.list_files('t-linkdir')

        # FIFO (named pipe) inside task dir fails fast without hanging on read or write
        fifo = task_root / 'pipe.log'
        os.mkfifo(fifo)
        with pytest.raises(ValueError, match='regular file'):
            store.read_text('t-sym', 'pipe.log')
        with pytest.raises(ValueError, match='regular file'):
            store.write_text('t-sym', 'pipe.log', 'never-block')


def test_validation_check_name_cannot_escape_artifacts_and_caps_output(git_repo, tmp_path):
    (git_repo / '.amc.yaml').write_text(
        'validation:\n'
        '  checks:\n'
        '    "../../escaped":\n'
        '      command: "echo safe"\n'
        '      modes: [standard]\n',
        encoding='utf-8',
    )
    db = Database(str(tmp_path / 'val.db'))
    mission = MissionEngine(db)
    artifacts = ArtifactStore(str(tmp_path / 'rt'))
    val = ValidationService(db=db, mission=mission, artifacts=artifacts)
    try:
        task = mission.create_task(title='Val escape', repo_path=str(git_repo), source_type='local_diff')
        val._validate_task(task.id, 'standard')
        checks = db.list_check_runs(task.id)
        assert len(checks) == 1
        assert checks[0].status == 'passed'
        task_checks_dir = (artifacts.task_dir(task.id) / 'checks').resolve()
        assert Path(checks[0].stdout_path).resolve().is_relative_to(task_checks_dir)
        assert not (artifacts.task_dir(task.id).parent / 'escaped.stdout.log').exists()

        # Output capping prevents OOM on runaway check output
        stdout, _stderr, code, err = ValidationService._run_check_command(
            'python3 -c "import sys; sys.stdout.write(\'A\' * 3000000)"',
            cwd=str(git_repo),
            timeout_sec=15,
        )
        assert code == 0 and err is None
        assert '[output truncated]' in stdout
        assert len(stdout.encode('utf-8')) <= 2 * 1024 * 1024 + 64
    finally:
        db.close()


def test_editor_service_blocks_unc_drive_relative_symlink_loop_and_fifo(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    target = repo / 'ok.py'
    target.write_text('x = 1\ny = 2\n', encoding='utf-8')

    # Leading/trailing whitespace is handled consistently
    snip = editor_service.read_file_snippet(f'  {repo}  ', '  ok.py  ', line=1, context=1)
    assert snip['path'] == 'ok.py'
    assert snip['lines'][0]['text'] == 'x = 1'

    # Rejects UNC, Windows drive-relative, NUL, control chars, bool context, huge line
    for bad_path in (
        r'\\server\share\secret.txt',
        '//server/share/secret.txt',
        'C:secret.txt',
        r'C:\Windows\win.ini',
        'ok\x00.py',
        'ok\n.py',
    ):
        with pytest.raises(editor_service.PathAccessError):
            editor_service.resolve_repo_file(str(repo), bad_path)

    with pytest.raises(ValueError):
        editor_service.read_file_snippet(str(repo), 'ok.py', line=1, context=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        editor_service.read_file_snippet(str(repo), 'ok.py', line=10_000_001)

    if os.name == 'posix':
        # Symlink loop produces PathAccessError (400), never unhandled RuntimeError/500
        loop_a = repo / 'loop_a'
        loop_b = repo / 'loop_b'
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)
        with pytest.raises(editor_service.PathAccessError):
            editor_service.resolve_repo_file(str(repo), 'loop_a')

        # FIFO fails immediately without blocking
        fifo = repo / 'named_pipe.py'
        os.mkfifo(fifo)
        with pytest.raises(editor_service.PathAccessError):
            editor_service.read_file_snippet(str(repo), 'named_pipe.py', line=1)
        with pytest.raises(editor_service.PathAccessError):
            editor_service._read_repo_file_without_symlinks(repo.resolve(), 'named_pipe.py', 1024)


def test_repo_config_and_presets_block_escaping_amc_yaml_symlink_and_fifo(tmp_path, isolated_config):
    outside = tmp_path / 'secret.yaml'
    outside.write_text(
        'backend:\n'
        '  default: claude-code\n'
        '  claude-code:\n'
        '    model: leaked-model\n'
        'review:\n'
        '  presets:\n'
        '    leaked:\n'
        '      description: leaked\n'
        '      focus: leaked\n',
        encoding='utf-8',
    )
    repo = tmp_path / 'repo'
    repo.mkdir()

    if os.name == 'posix':
        (repo / '.amc.yaml').symlink_to(outside)
        assert core_config.load_project_config(str(repo)) == {}
        resolved = core_config.SettingsResolver.resolve(str(repo))
        assert resolved.model != 'leaked-model'
        assert 'leaked' not in load_presets(str(repo))

        # FIFO as .amc.yaml fails closed without hanging
        (repo / '.amc.yaml').unlink()
        os.mkfifo(repo / '.amc.yaml')
        assert core_config.load_project_config(str(repo)) == {}


def test_path_filter_normalizes_dot_segments_prevents_redos_and_handles_quotes():
    assert normalize_path('/./a.py') == 'a.py'
    assert normalize_path('safe/../secrets/key.pem') == 'secrets/key.pem'
    assert normalize_path('a\x00b.py') == ''
    assert normalize_path('../outside.py') == '../outside.py'

    kept, excluded = filter_review_paths(
        ['safe/../secrets/key.pem', '/./src/app.py', 'bad\x00file.py'],
        exclude_patterns=['secrets/**'],
    )
    assert kept == ['src/app.py']
    assert excluded == ['secrets/key.pem']

    # Catastrophic globstar pattern must run in linear time (no ReDoS)
    evil_pattern = '**/**/**/**/**/**/**/**/**/**/**/target.py'
    long_path = '/'.join(f'd{i}' for i in range(60)) + '/other.py'
    t0 = time.monotonic()
    kept_r, _ = filter_review_paths([long_path], include_patterns=[evil_pattern])
    elapsed = time.monotonic() - t0
    assert kept_r == []
    assert elapsed < 0.5

    # Apostrophe / single-quote filenames in unified diff
    diff = (
        "diff --git a/it's a file.py b/it's a file.py\n"
        "index 111..222 100644\n"
        "--- a/it's a file.py\n"
        "+++ b/it's a file.py\n"
        "@@ -1 +1 @@\n-old\n+new\n"
    )
    assert filter_unified_diff(diff, {"it's a file.py"}) == diff

    # Hunk body lines starting with --- / +++ inside an excluded file must NOT spoof file headers
    excluded_fixture_diff = (
        "diff --git a/test fixture.md b/test fixture.md\n"
        "index 111..222 100644\n"
        "--- a/test fixture.md\n"
        "+++ b/test fixture.md\n"
        "@@ -1,3 +1,3 @@\n"
        "--- a/allowed.py\n"
        "+++ b/allowed.py\n"
        " body\n"
    )
    assert filter_unified_diff(excluded_fixture_diff, {'allowed.py'}) == ''


# ── 2. Git edge cases & argument-injection safety ────────────────────────


def test_worktree_flag_injection_locked_cleanup_unborn_head_and_utf8_files(git_repo, tmp_path):
    wt_mgr = WorktreeManager(str(tmp_path / 'rt'), worktrees_root=tmp_path / 'wt')

    # Flag injection / traversal rejected in branch name, revision, and task id
    bad_branch_task = Task(title='Bad branch', repo_path=str(git_repo), branch_name='--delete', created_at=1.0, updated_at=1.0)
    with pytest.raises(ValueError):
        wt_mgr.ensure_worktree(bad_branch_task)

    bad_id_task = Task(id='../escape', title='Bad id', repo_path=str(git_repo), created_at=1.0, updated_at=1.0)
    with pytest.raises(ValueError):
        wt_mgr._resolve_worktree_path(bad_id_task)

    # Spoofed GitHub remote URLs rejected
    assert not WorktreeManager._matches_github_repo('https://evil-github.com/acme/repo.git', 'acme', 'repo')
    assert not WorktreeManager._matches_github_repo('https://attacker.com/github.com/acme/repo.git', 'acme', 'repo')
    assert WorktreeManager._matches_github_repo('https://github.com/acme/repo.git', 'acme', 'repo')
    assert WorktreeManager._matches_github_repo('git@github.com:acme/repo.git', 'acme', 'repo')

    # Unborn HEAD (empty git repo) gives clear error
    empty_repo = tmp_path / 'empty-repo'
    empty_repo.mkdir()
    _git(empty_repo, 'init', '-b', 'main')
    empty_task = Task(title='Empty', repo_path=str(empty_repo), created_at=1.0, updated_at=1.0)
    with pytest.raises(RuntimeError, match='unborn HEAD'):
        wt_mgr.ensure_worktree(empty_task)

    # Resolving HEAD returns concrete SHA so repeated ensure_worktree reuses worktree
    task = Task(title='Normal', repo_path=str(git_repo), created_at=1.0, updated_at=1.0)
    branch, wt_path, rev1 = wt_mgr.ensure_worktree(task)
    assert len(rev1) == 40
    marker = Path(wt_path) / '.reuse-marker'
    marker.write_text('kept', encoding='utf-8')
    _, wt_path2, rev2 = wt_mgr.ensure_worktree(task)
    assert wt_path2 == wt_path and rev2 == rev1
    assert marker.exists(), 'worktree was unnecessarily recreated when HEAD matched'
    marker.unlink()

    # UTF-8 + spaces in get_changed_files
    utf8_dir = Path(wt_path) / '目录'
    utf8_dir.mkdir()
    (utf8_dir / '带空格 文件.txt').write_text('hi\n', encoding='utf-8')
    _git(Path(wt_path), 'add', '目录/带空格 文件.txt')
    (utf8_dir / '带空格 文件.txt').write_text('changed\n', encoding='utf-8')
    assert '目录/带空格 文件.txt' in WorktreeManager.get_changed_files(wt_path)

    # Locked worktree is still cleaned up cleanly via double --force
    assert _git(git_repo, 'worktree', 'lock', '--', wt_path).returncode == 0
    cleanup = wt_mgr.cleanup_worktree(task)
    assert cleanup['removed'] is True
    assert cleanup['exists_after'] is False
    assert cleanup['branch_removed'] is True

    # prune_orphaned_worktrees ignores symlinked directories inside worktrees_root
    if os.name == 'posix':
        victim = tmp_path / 'victim'
        victim.mkdir()
        (victim / 'keep.txt').write_text('safe', encoding='utf-8')
        sym_wt = tmp_path / 'wt' / 'symlinked-orphan'
        sym_wt.symlink_to(victim)
        pruned = wt_mgr.prune_orphaned_worktrees(str(git_repo))
        assert pruned == []
        assert (victim / 'keep.txt').read_text(encoding='utf-8') == 'safe'


def test_local_review_service_git_edge_cases_flag_injection_and_temp_cleanup(tmp_path, monkeypatch):
    # 1. Unborn HEAD repo raises clean ValueError / RuntimeError
    empty_repo = tmp_path / 'empty'
    empty_repo.mkdir()
    _git(empty_repo, 'init', '-b', 'main')
    with pytest.raises(ValueError, match='unborn HEAD'):
        local_review_service.build_local_review_source(str(empty_repo))
    with pytest.raises(RuntimeError, match='unborn HEAD'):
        local_review_service.capture_local_snapshot(str(empty_repo))

    # 2. Repo with initial commit, detached HEAD, dash-prefixed, space, and UTF-8 files
    repo = tmp_path / 'repo'
    repo.mkdir()
    _git(repo, 'init', '-b', 'main')
    _git(repo, 'config', 'user.email', 'test@example.com')
    _git(repo, 'config', 'user.name', 'Test User')
    (repo / 'base.txt').write_text('init\n', encoding='utf-8')
    _git(repo, 'add', 'base.txt')
    _git(repo, 'commit', '-m', 'initial commit')
    first_sha = _git(repo, 'rev-parse', 'HEAD').stdout.strip()

    # Configure untrusted diff.external to prove it is NEVER executed
    pwn_marker = tmp_path / 'diff_external_ran'
    _git(repo, 'config', 'diff.external', f'touch {pwn_marker}')

    # Flag injection in base ref rejected across all helpers
    for evil_base in ('--output=/tmp/pwn', '--help', '-a', 'main\n--all', 'bad\x00ref'):
        with pytest.raises(ValueError):
            local_review_service.resolve_base_branch(str(repo), evil_base)
        with pytest.raises(ValueError):
            local_review_service.get_local_changed_files(str(repo), evil_base)
        with pytest.raises(ValueError):
            local_review_service.get_local_diff(str(repo), evil_base)
        with pytest.raises(ValueError):
            local_review_service.get_commit_messages(str(repo), evil_base)

    # Detached HEAD + special filenames (-dash.txt, spaces, UTF-8) + missing .git/index
    assert _git(repo, 'checkout', '--detach', first_sha).returncode == 0
    (repo / '-dash-file.txt').write_text('dash\n', encoding='utf-8')
    (repo / 'my space file.txt').write_text('space\n', encoding='utf-8')
    (repo / '中文 文件.txt').write_text('utf8\n', encoding='utf-8')

    # Verify get_local_changed_files & get_local_diff handle UTF-8/spaces/dash files
    changed_direct = local_review_service.get_local_changed_files(str(repo), 'HEAD')
    assert {'-dash-file.txt', 'my space file.txt', '中文 文件.txt'} <= set(changed_direct)
    diff_direct = local_review_service.get_local_diff(str(repo), 'HEAD')
    assert '+dash' in diff_direct and '+utf8' in diff_direct
    assert not pwn_marker.exists(), 'untrusted repo diff.external must never be executed'

    # Delete real .git/index to exercise the read-tree fallback cleanly
    (repo / '.git' / 'index').unlink()
    src = local_review_service.build_local_review_source(str(repo), base='HEAD')
    assert {'-dash-file.txt', 'my space file.txt', '中文 文件.txt'} <= set(src.changed_files)
    assert '+dash' in src.diff_text and '+space' in src.diff_text and '+utf8' in src.diff_text
    assert not pwn_marker.exists()

    # 3. Temp dir & .lock file cleanup guaranteed on mid-snapshot exception
    created_tmp_dirs: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def spy_mkdtemp(*args, **kwargs):
        d = real_mkdtemp(*args, **kwargs)
        created_tmp_dirs.append(d)
        return d

    real_run_git = local_review_service.run_git

    def boom_on_write_tree(path, args, **kwargs):
        if 'write-tree' in args:
            # Simulate a stale index.lock left behind by an interrupted git add
            idx = kwargs.get('env', {}).get('GIT_INDEX_FILE')
            if idx:
                Path(f'{idx}.lock').write_text('locked', encoding='utf-8')
            raise RuntimeError('simulated cancellation')
        return real_run_git(path, args, **kwargs)

    monkeypatch.setattr(local_review_service.tempfile, 'mkdtemp', spy_mkdtemp)
    monkeypatch.setattr(local_review_service, 'run_git', boom_on_write_tree)
    with pytest.raises(RuntimeError, match='simulated cancellation'):
        local_review_service.capture_local_snapshot(str(repo), base='HEAD')
    assert created_tmp_dirs
    assert not Path(created_tmp_dirs[-1]).exists(), 'temp index dir and .lock must be removed on failure'

    # 4. DiffService rejects invalid/missing worktree directories
    diffs = DiffService(ArtifactStore(str(tmp_path / 'rt')))
    with pytest.raises(ValueError):
        diffs.export_diff(task_id='t1', worktree_path=str(tmp_path / 'nonexistent-wt'))


def test_github_ingest_strict_url_validation_and_redirect_protection():
    for valid in (
        'https://github.com/o/r/pull/1',
        'https://github.com/acme/my.repo_name-1/pull/42',
        'https://github.com/acme/repo/pull/42/files?w=1#diff-1',
        'https://github.com/acme/repo/pull/42/commits',
    ):
        assert github_ingest.is_github_pr_url(valid), f'should accept {valid}'

    for invalid in (
        '',
        'http://github.com/acme/repo/pull/1',
        'https://github.com/acme/repo/pull/0',
        'https://github.com/../repo/pull/1',
        'https://github.com/acme/../pull/1',
        'https://github.com/a..b/repo/pull/1',
        'https://github.com/-evil/repo/pull/1',
        'https://github.com/acme/-evil/pull/1',
        'https://github.com/acme%2f..%2fadmin/repo/pull/1',
        'https://user:pass@github.com/acme/repo/pull/1',
        'https://github.com/acme/repo/pull/1/../../admin',
        'https://github.com/acme/repo/pull/1\nhttps://evil.com',
        'https://github.com/acme/repo/pull/1\x00',
        'https://evil.com/acme/repo/pull/1',
    ):
        assert not github_ingest.is_github_pr_url(invalid), f'should reject {invalid}'
        with pytest.raises(ValueError):
            github_ingest.fetch_pull_request(invalid)

    # Redirect handler refuses cross-host and HTTP downgrade redirects
    handler = github_ingest._SameOriginHttpsRedirectHandler()
    req = urllib.request.Request('https://api.github.com/repos/o/r/pulls/1', headers={'Authorization': 'Bearer secret'})
    with pytest.raises(urllib.error.URLError, match='cross-origin redirect'):
        handler.redirect_request(req, None, 302, 'Found', {}, 'https://evil.example/steal')
    with pytest.raises(urllib.error.URLError, match='cross-origin redirect'):
        handler.redirect_request(req, None, 302, 'Found', {}, 'http://api.github.com/repos/o/r/pulls/1')
    same = handler.redirect_request(req, None, 302, 'Found', {}, 'https://api.github.com/repositories/123/pulls/1')
    assert same is not None and same.full_url == 'https://api.github.com/repositories/123/pulls/1'

    # Bounded response reader rejects oversized payloads
    class OversizedStream:
        def read(self, n=-1):
            return b'x' * (n if n > 0 else 100)

    with pytest.raises(RuntimeError, match='maximum allowed size'):
        github_ingest._read_bounded(OversizedStream(), 16)


# ── 3. API & SSE security / hygiene ──────────────────────────────────────


def test_security_middleware_ipv6_trailing_dots_unicode_ports_and_scheme_mismatch(monkeypatch):
    monkeypatch.delenv('AMC_ALLOWED_HOSTS', raising=False)
    monkeypatch.delenv('AMC_ALLOWED_ORIGINS', raising=False)

    # IPv6 canonicalization and malformed bracketed literals
    assert parse_host_and_port('[::1]:8000') == ('::1', 8000)
    assert parse_host_and_port('[0:0:0:0:0:0:0:1]:8000') == ('::1', 8000)
    assert parse_host_and_port('[localhost]:8000') is None
    assert parse_host_and_port('[127.0.0.1]:8000') is None
    assert parse_host_and_port('[::1%lo0]:8000') is None
    assert parse_host_and_port('::1:8000') is None

    # Trailing dots, leading-zero ports, and Unicode digits (must NOT raise ValueError!)
    assert parse_host_and_port('localhost.:8000') is None
    assert parse_host_and_port('127.0.0.1.') is None
    assert parse_host_and_port('127.0.0.1:08000') is None
    assert parse_host_and_port('127.0.0.1:\u00b2') is None  # superscript 2
    assert parse_host_and_port('127.0.0.1:\u0668\u0660') is None  # Arabic-Indic digits
    assert not is_allowed_host('localhost.:8000')
    assert not is_allowed_host('[localhost]:8000')
    assert not is_allowed_host('127.0.0.1:\u00b2')
    assert is_allowed_host('[0:0:0:0:0:0:0:1]:8000')

    # Origin strictness: reject path, control chars, trailing dots, scheme mismatch
    assert not is_allowed_origin('http://127.0.0.1:8000/path', expected_host=('127.0.0.1', 8000), allow_path=False)
    assert is_allowed_origin('http://127.0.0.1:8000/path', expected_host=('127.0.0.1', 8000), allow_path=True)
    assert not is_allowed_origin('http://127.0.0.1:8000\t', expected_host=('127.0.0.1', 8000))
    assert not is_allowed_origin('http://127.0.0.1:8000\r\n', expected_host=('127.0.0.1', 8000))
    assert not is_allowed_origin('http://127.0.0.1\t:8000', expected_host=('127.0.0.1', 8000))
    assert parse_host_and_port('127.0.0.1:8000\r\n') is None
    assert not is_allowed_origin('http://localhost.:8000', expected_host=('localhost', 8000))
    assert not is_allowed_origin(
        'https://127.0.0.1',
        expected_host=('127.0.0.1', None),
        expected_scheme='http',
    )
    assert is_allowed_origin(
        'http://[::1]:8000',
        expected_host=('::1', 8000),
        expected_scheme='http',
    )

    mini = FastAPI()
    mini.add_middleware(LocalSecurityMiddleware)

    @mini.get('/ping')
    def _ping():
        return {'ok': True}

    @mini.post('/write')
    def _write():
        return {'ok': True}

    client = TestClient(mini)
    assert client.get('/ping', headers={'host': '[::1]:8000'}).status_code == 200
    assert client.get('/ping', headers={'host': '[0:0:0:0:0:0:0:1]:8000'}).status_code == 200
    assert client.get('/ping', headers={'host': 'localhost.:8000'}).status_code == 403
    assert client.get('/ping', headers={'host': '[localhost]:8000'}).status_code == 403
    assert client.get('/ping', headers={'host': '127.0.0.1:08000'}).status_code == 403
    assert client.post('/write', headers={'host': '127.0.0.1:8000', 'origin': 'http://127.0.0.1:8000/extra'}).status_code == 403
    assert client.post('/write', headers={'host': '127.0.0.1', 'origin': 'https://127.0.0.1'}).status_code == 403

    # Raw ASGI check for missing Host header and non-ASCII port (cannot send via httpx)
    async def send_raw_scope(headers):
        sent = []
        async def receive():
            return {'type': 'http.request', 'body': b'', 'more_body': False}
        async def send(msg):
            sent.append(msg)
        mw = LocalSecurityMiddleware(mini)
        await mw({'type': 'http', 'method': 'GET', 'scheme': 'http', 'path': '/ping', 'headers': headers}, receive, send)
        return sent[0]['status']

    assert asyncio.run(send_raw_scope([])) == 403
    assert asyncio.run(send_raw_scope([(b'host', '127.0.0.1:\u00b2'.encode('latin-1'))])) == 403
    assert asyncio.run(send_raw_scope([(b'host', b'127.0.0.1:8000'), (b'host', b'127.0.0.1:8000')])) == 403


def test_api_errors_never_leak_tracebacks_or_internal_details(tmp_path, monkeypatch):
    client = TestClient(app_module.app, raise_server_exceptions=False)
    hdrs = {'host': '127.0.0.1:8000'}

    # Config detect 500 must NOT echo raw exception / secret details
    def explode():
        raise RuntimeError('TOP_SECRET_API_KEY=sk-12345 /srv/private/secret')

    monkeypatch.setattr(routes_config.BackendDetector, 'detect_all', explode)
    res = client.get('/api/config/detect', headers=hdrs)
    assert res.status_code == 500
    assert 'TOP_SECRET_API_KEY' not in res.text
    assert 'Traceback' not in res.text

    # Unhandled exception handler returns clean JSON 500 without traceback
    async def run_handler():
        class DummyReq:
            method = 'GET'
            url = type('U', (), {'path': '/api/boom'})()
        resp = await app_module._unhandled_exception_handler(DummyReq(), RuntimeError('SECRET_STACK_INFO'))
        return resp.status_code, resp.body.decode('utf-8')

    status, body = asyncio.run(run_handler())
    assert status == 500
    assert 'SECRET_STACK_INFO' not in body
    assert 'Traceback' not in body
    assert 'Internal server error' in body

    # SPA fallback rejects NUL byte with 404 (not 500)
    with pytest.raises(HTTPException) as exc_info:
        app_module.spa_fallback('index\x00.html')
    assert exc_info.value.status_code == 404


def test_routes_artifacts_and_stream_validation_and_bounds(git_repo, tmp_path, monkeypatch):
    db = Database(str(tmp_path / 'api.db'))
    bus = EventBus(max_queue_size=16)
    mission = MissionEngine(db, event_bus=bus)
    artifacts = ArtifactStore(str(tmp_path / 'rt'))
    monkeypatch.setattr(app_module, 'db', db)
    monkeypatch.setattr(app_module, 'engine', mission)
    monkeypatch.setattr(app_module, 'artifacts', artifacts)

    client = TestClient(app_module.app)
    hdrs = {'host': '127.0.0.1:8000'}

    try:
        # Missing task -> 404 and does NOT create directory on disk
        assert client.get('/api/tasks/does-not-exist/artifacts', headers=hdrs).status_code == 404
        assert not (artifacts.runtime_root / 'tasks' / 'does-not-exist').exists()

        task = mission.create_task(title='Artifacts & SSE', repo_path=str(git_repo), source_type='local_diff')
        artifacts.write_text(task.id, 'notes.txt', 'ok')
        if os.name == 'posix':
            outside = tmp_path / 'outside.txt'
            outside.write_text('secret', encoding='utf-8')
            (artifacts.task_dir(task.id) / 'leak.txt').symlink_to(outside)
        r_art = client.get(f'/api/tasks/{task.id}/artifacts', headers=hdrs)
        assert r_art.status_code == 200
        rels = [item['relative_path'] for item in r_art.json()]
        assert rels == ['notes.txt']

        # export-diff returns 409 when worktree_path is missing on disk
        task.worktree_path = str(tmp_path / 'missing-wt')
        db.save_task(task)
        assert client.post(f'/api/tasks/{task.id}/export-diff', headers=hdrs).status_code == 409

        # SSE: invalid task_id rejected with 400; oversized seq header ignored safely
        assert routes_stream._parse_seq('0' * 1000 + '1') == 0
        assert routes_stream._is_valid_task_id('bad\x00id') is False
        assert routes_stream._is_valid_task_id('x' * 300) is False

        # SSE: bounded batch backlog + clean disconnect + max subscriber cap (429)
        for i in range(6):
            mission.append_event(task_id=task.id, kind='agent.text', payload={'i': i})

        monkeypatch.setattr(routes_stream, 'DB_RESYNC_BATCH_SIZE', 2)
        monkeypatch.setattr(routes_stream, 'MAX_STREAMS_PER_TASK', 1)

        async def test_sse_batch_and_limit():
            class _DisconnectingRequest:
                def __init__(self):
                    self.calls = 0

                async def is_disconnected(self):
                    self.calls += 1
                    # Disconnect after second batch
                    return self.calls >= 3

            req = _DisconnectingRequest()
            resp = await routes_stream.stream_task(
                task_id=task.id,
                request=req,
                last_event_id=None,
                since_seq=None,
                last_event_id_query=None,
                mission=mission,
            )
            received = []
            async for chunk in resp.body_iterator:
                received.append(chunk)
                # While first stream is active, a second stream hits 429
                if len(received) == 1:
                    with pytest.raises(HTTPException) as limit_exc:
                        await routes_stream.stream_task(
                            task_id=task.id,
                            request=req,
                            last_event_id=None,
                            since_seq=None,
                            last_event_id_query=None,
                            mission=mission,
                        )
                    assert limit_exc.value.status_code == 429
            assert len(received) == 4  # 2 batches of 2 events before disconnect
            assert mission.event_bus.subscriber_count(task.id) == 0

        asyncio.run(test_sse_batch_and_limit())
    finally:
        db.close()


def test_routes_tasks_config_control_input_bounds(git_repo, tmp_path, monkeypatch):
    db = Database(str(tmp_path / 'bounds.db'))
    mission = MissionEngine(db)
    artifacts = ArtifactStore(str(tmp_path / 'rt'))
    contexts = ContextCompiler(artifacts)
    monkeypatch.setattr(app_module, 'db', db)
    monkeypatch.setattr(app_module, 'engine', mission)
    monkeypatch.setattr(app_module, 'artifacts', artifacts)
    monkeypatch.setattr(app_module, 'contexts', contexts)

    client = TestClient(app_module.app)
    hdrs = {'host': '127.0.0.1:8000'}

    try:
        # Regular file as repo_path -> 400 (not accepted as repo!)
        not_a_dir = tmp_path / 'plain.txt'
        not_a_dir.write_text('hi', encoding='utf-8')
        r_file = client.post(
            '/api/tasks',
            json={'repo_path': str(not_a_dir), 'source_type': 'local_diff'},
            headers=hdrs,
        )
        assert r_file.status_code == 400

        # NUL byte in repo_path -> 400 (never 500)
        with pytest.raises(HTTPException) as exc_nul:
            routes_tasks.create_task(
                CreateTaskRequest(repo_path=f'{git_repo}\x00evil', source_type='local_diff'),
                mission=mission,
                artifact_store=artifacts,
                contexts=contexts,
            )
        assert exc_nul.value.status_code == 400

        # Oversized review_focus -> 400
        r_big = client.post(
            '/api/tasks',
            json={'repo_path': str(git_repo), 'source_type': 'local_diff', 'review_focus': 'a' * 20_000},
            headers=hdrs,
        )
        assert r_big.status_code == 400

        # RuntimeError from build_local_review_source maps cleanly to 409
        monkeypatch.setattr(
            routes_tasks,
            'build_local_review_source',
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('unresolved conflicts')),
        )
        r_conflict = client.post(
            '/api/tasks',
            json={'repo_path': str(git_repo), 'source_type': 'local_diff'},
            headers=hdrs,
        )
        assert r_conflict.status_code == 409

        # RuntimeError from upstream fetch_pull_request still maps to 502 Bad Gateway
        monkeypatch.setattr(
            routes_tasks,
            'fetch_pull_request',
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError('GitHub API request failed (503)')),
        )
        r_pr_err = client.post(
            '/api/tasks',
            json={
                'repo_path': str(git_repo),
                'source_type': 'pull_request',
                'pr_url': 'https://github.com/acme/repo/pull/42',
            },
            headers=hdrs,
        )
        assert r_pr_err.status_code == 502

        # routes_config: NUL in repo_path on /effective -> 400; on /repo-status -> safe response
        with pytest.raises(HTTPException) as eff_exc:
            routes_config.get_effective_settings(repo_path=f'{git_repo}\x00x')
        assert eff_exc.value.status_code == 400
        rs = routes_config.get_repo_status(repo_path=f'{git_repo}\x00x')
        assert rs['exists'] is False and rs['is_git_repo'] is False

        # routes_config: broken .amc.yaml symlink returns generic detail without host path leak
        if os.name == 'posix':
            (git_repo / '.amc.yaml').symlink_to(tmp_path / 'does-not-exist-secret-path.yaml')
            r_eff = client.get('/api/config/effective', params={'repo_path': str(git_repo)}, headers=hdrs)
            assert r_eff.status_code == 400
            assert 'does-not-exist-secret-path' not in r_eff.text
            (git_repo / '.amc.yaml').unlink()

        # routes_config: oversized / control-char payloads rejected with 422
        assert client.post('/api/config/save', json={'backend': 'codex', 'model': 'm' * 300}, headers=hdrs).status_code == 422
        assert client.post('/api/config/save', json={'backend': 'codex\nevil'}, headers=hdrs).status_code == 422
        assert client.post('/api/config/check-agent', json={'backend': 'codex', 'model': 'x\x00y'}, headers=hdrs).status_code == 422

        # routes_control: input bounds enforced with 422
        with pytest.raises(ValueError):
            routes_control.StartTaskRequest(prompt='x' * 70_000)
        with pytest.raises(ValueError):
            routes_control.VerifyFindingsRequest(finding_ids=[f'f{i}' for i in range(501)])
        with pytest.raises(ValueError):
            routes_control.BlindJuryRequest(backends=['codex'] * 21)
    finally:
        db.close()


# ── 4. Hook, CI workflow & Markdown injection safety ─────────────────────


def test_hook_service_worktree_custom_code_non_executable_and_injection(git_repo, tmp_path):
    # 1. Works inside a linked git worktree (resolving hooks via git rev-parse --git-path hooks)
    wt_dir = tmp_path / 'linked-wt'
    assert _git(git_repo, 'worktree', 'add', '-b', 'wt-branch', '--', str(wt_dir), 'HEAD').returncode == 0
    try:
        installed = install_pre_push_hook(wt_dir, preset='security')
        assert installed['installed'] is True
        assert Path(installed['hook_path']).parent == git_repo.resolve() / '.git' / 'hooks'
        assert get_hook_status(wt_dir)['installed'] is True
        assert uninstall_pre_push_hook(wt_dir)['installed'] is False
    finally:
        _git(git_repo, 'worktree', 'remove', '--force', '--force', '--', str(wt_dir))

    # 2. Rejects newline / marker-boundary injection and invalid timeout
    with pytest.raises(ValueError, match='newline'):
        install_pre_push_hook(git_repo, preset=f'x\n{HOOK_END_MARKER}\nid')
    with pytest.raises(ValueError, match='newline'):
        install_pre_push_hook(git_repo, base='main\r\necho pwn')
    for bad_timeout in (0, -5, True):
        with pytest.raises(ValueError, match='positive integer'):
            install_pre_push_hook(git_repo, timeout=bad_timeout)  # type: ignore[arg-type]

    # 3. Preserves custom user code added outside the managed block on reinstall AND uninstall
    install_pre_push_hook(git_repo, base='main')
    hook = git_repo / '.git' / 'hooks' / 'pre-push'
    current = hook.read_bytes()
    custom_wrapped = b'#!/bin/sh\necho before-custom\n' + current[len(b'#!/bin/sh\n'):] + b'echo after-custom\n'
    hook.write_bytes(custom_wrapped)

    install_pre_push_hook(git_repo, preset='security')
    updated = hook.read_text(encoding='utf-8')
    assert 'echo before-custom' in updated and 'echo after-custom' in updated
    assert HOOK_BEGIN_MARKER in updated and HOOK_END_MARKER in updated

    uninstalled = uninstall_pre_push_hook(git_repo)
    assert uninstalled['installed'] is False
    assert hook.exists(), 'custom user code outside managed block must NOT be deleted on uninstall'
    remaining = hook.read_text(encoding='utf-8')
    assert 'echo before-custom' in remaining and 'echo after-custom' in remaining
    assert HOOK_BEGIN_MARKER not in remaining and HOOK_END_MARKER not in remaining
    hook.unlink()

    # 4. Non-executable pre-existing custom hook is preserved, not executed while disabled, and restored on uninstall
    if os.name == 'posix':
        trace = tmp_path / 'disabled-trace'
        hook.write_text(f'#!/bin/sh\necho ran > "{trace}"\n', encoding='utf-8')
        hook.chmod(0o644)
        install_pre_push_hook(git_repo)
        assert stat.S_IMODE(hook.stat().st_mode) == 0o755
        prev = git_repo / '.git' / 'hooks' / 'pre-push.amc-prev'
        assert stat.S_IMODE(prev.stat().st_mode) == 0o644
        # Running hook with AMC_SKIP_HOOK=1 skips; with AMC_SKIP_HOOK=0 and no amc in PATH skips non-exec prev
        subprocess.run(
            [str(hook)],
            env={'PATH': '/usr/bin:/bin', 'AMC_SKIP_HOOK': '0'},
            cwd=git_repo,
            capture_output=True,
            check=True,
        )
        assert not trace.exists(), 'non-executable previous hook must not be executed'
        res = uninstall_pre_push_hook(git_repo)
        assert res['restored_previous'] is True
        assert stat.S_IMODE(hook.stat().st_mode) == 0o644
        hook.unlink()

        # 5. Symlinked intermediate directory in core.hooksPath is refused
        outside_dir = tmp_path / 'outside-hooks'
        outside_dir.mkdir()
        (git_repo / 'link_parent').symlink_to(outside_dir, target_is_directory=True)
        _git(git_repo, 'config', 'core.hooksPath', 'link_parent/nested/hooks')
        with pytest.raises(ValueError, match='symlinked'):
            install_pre_push_hook(git_repo)
        assert not (outside_dir / 'nested').exists()


def test_ci_workflow_blocks_symlinks_and_directories(tmp_path, monkeypatch):
    # Directory target refused
    dir_target = tmp_path / 'existing-dir'
    dir_target.mkdir()
    with pytest.raises(IsADirectoryError):
        ci_workflow.write_ci_workflow(dir_target, force=True)

    # NUL byte refused
    with pytest.raises(ValueError):
        ci_workflow.write_ci_workflow(Path(f'{tmp_path}/bad\x00.yml'))

    if os.name == 'posix':
        outside = tmp_path / 'outside.yml'
        outside.write_text('original\n', encoding='utf-8')
        sym_file = tmp_path / 'amc-review.yml'
        sym_file.symlink_to(outside)
        with pytest.raises(ValueError, match='symlinked'):
            ci_workflow.write_ci_workflow(sym_file, force=True)
        assert outside.read_text(encoding='utf-8') == 'original\n'

        outside_dir = tmp_path / 'outside-wf-dir'
        (outside_dir / 'workflows').mkdir(parents=True)
        repo_dir = tmp_path / 'repo'
        repo_dir.mkdir()
        (repo_dir / '.github').symlink_to(outside_dir, target_is_directory=True)
        # Absolute path with symlinked .github ancestor (as passed by `amc init`) is refused
        with pytest.raises(ValueError, match='symlinked'):
            ci_workflow.write_ci_workflow(repo_dir / '.github' / 'workflows' / 'amc-review.yml', force=True)
        assert list((outside_dir / 'workflows').iterdir()) == []
        # Relative path with symlinked .github ancestor is also refused
        monkeypatch.chdir(repo_dir)
        with pytest.raises(ValueError, match='symlinked'):
            ci_workflow.write_ci_workflow(Path('.github/workflows/amc-review.yml'), force=True)
        assert list((outside_dir / 'workflows').iterdir()) == []


def test_markdown_exporter_neutralizes_html_details_and_escaped_pipe_injection(tmp_path):
    task = Task(
        id='task-md-sec',
        title='Security Export',
        repo_path=str(tmp_path / '</details><script>alert(1)</script>'),
        backend='codex',
        created_at=0,
        updated_at=0,
        latest_review_result=ReviewResult(
            verdict='concerns',
            summary='Safe prose a < b\n</details><script>alert(1)</script><!-- comment -->',
        ),
    )
    finding = TrackedFinding(
        task_id=task.id,
        fingerprint='fp-inject',
        severity='high',
        path='src/a\\|b.py',
        line=10,
        title='Break table \\| \u0085\u2028 </details><img src=x onerror=alert(1)>',
        detail='Detail <script>x</script>',
        first_round=1,
        last_round=1,
        status=FindingStatus.NEW,
        system_status=FindingStatus.NEW,
    )
    md = task_to_markdown(task, findings=[finding])

    # Zero raw HTML / details breakout / comment injection
    assert '<script>' not in md
    assert '</details>' not in md
    assert '<img ' not in md
    assert '<!--' not in md
    assert '&lt;script&gt;' in md
    assert '&lt;/details&gt;' in md
    assert 'Safe prose a < b' in md

    # Escaped backslash before pipe becomes \\\| so Markdown table column count stays exact (5 columns = 6 unescaped pipes)
    table_rows = [ln for ln in md.splitlines() if ln.startswith('| high |')]
    assert len(table_rows) == 1
    assert r'src/a\\\|b.py:10' in table_rows[0]
    assert r'Break table \\\|' in table_rows[0]
