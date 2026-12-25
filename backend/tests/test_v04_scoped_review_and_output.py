from __future__ import annotations

import json
import subprocess
from argparse import Namespace
from types import SimpleNamespace

import pytest

from agent_mission_control.core.path_filter import filter_review_paths, filter_unified_diff
from agent_mission_control.services.local_review_service import build_local_review_source


def test_path_filter_globs_and_precedence():
    paths = [
        './foo.py', 'a/b/foo.py', 'x.min.js', 'assets/x.min.js', 'dir/file.txt',
        'dir/sub/file.txt', 'backend/app/static/ui/app.js', 'package-lock.json',
        'src/package-lock.json', r'windows\\path\\file.py',
    ]
    kept, excluded = filter_review_paths(
        paths,
        include_patterns=['**/*.min.js', 'dir/', 'backend/app/static/ui/**', '*.py', '**/package-lock.json'],
        exclude_patterns=['assets/**', 'backend\\app\\static\\ui/'],
    )
    assert kept == ['foo.py', 'a/b/foo.py', 'x.min.js', 'dir/file.txt', 'dir/sub/file.txt', 'package-lock.json', 'src/package-lock.json', 'windows/path/file.py']
    assert excluded == ['assets/x.min.js', 'backend/app/static/ui/app.js']


def test_path_filter_exact_and_directory_forms():
    kept, excluded = filter_review_paths(
        ['one/a.txt', 'one/deep/b.txt', 'two/a.txt', 'x.lock'],
        include_patterns=['one', '*.txt'], exclude_patterns=['one/deep/b.txt'],
    )
    assert kept == ['one/a.txt', 'two/a.txt']
    assert excluded == ['one/deep/b.txt', 'x.lock']


def test_unified_diff_filter_handles_quoted_spaces_and_renames():
    diff = (
        'diff --git a/keep.py b/keep.py\nindex 1..2\n--- a/keep.py\n+++ b/keep.py\n@@ -1 +1 @@\n-a\n+b\n'
        'diff --git "a/old name.py" "b/new name.py"\nsimilarity index 90%\nrename from old name.py\nrename to new name.py\n'
        'diff --git a/drop.py b/drop.py\nindex 1..2\n'
    )
    assert filter_unified_diff(diff, {'keep.py', 'new name.py'}) == diff.split('diff --git a/drop.py')[0]


def test_unified_diff_filter_handles_git_quoted_utf8():
    diff = 'diff --git "a/\303\251.txt" "b/\303\251.txt"\nindex 1..2\n'
    assert filter_unified_diff(diff, {'é.txt'}) == diff


def test_unified_diff_filter_handles_unquoted_spaces():
    diff = 'diff --git a/old name.py b/new name.py\nrename from old name.py\nrename to new name.py\n'
    assert filter_unified_diff(diff, {'new name.py'}) == diff


def test_build_local_review_source_filters_diff_but_keeps_snapshot(git_repo):
    (git_repo / 'review.py').write_text('reviewed\n', encoding='utf-8')
    (git_repo / 'ignored.lock').write_text('lock data\n', encoding='utf-8')
    local = build_local_review_source(
        str(git_repo), base='main', include_paths=['**'], exclude_paths=['*.lock'],
    )
    assert local.changed_files == ['review.py']
    assert local.excluded_files == ['ignored.lock']
    assert 'ignored.lock' not in local.diff_text
    assert __import__('subprocess').run(
        ['git', '-C', str(git_repo), 'show', f'{local.snapshot_sha}:ignored.lock'],
        capture_output=True, text=True, check=True,
    ).stdout == 'lock data\n'


def test_output_helper_writes_utf8_atomically(tmp_path, monkeypatch, capsys):
    from agent_mission_control import cli

    target = tmp_path / 'reports' / 'sub' / 'review.json'
    monkeypatch.setattr(cli, '_REVIEW_OUTPUT_PATH', target)
    cli._write_review_output('{"summary": "目录"}\n', 'json')
    assert target.read_text(encoding='utf-8') == '{"summary": "目录"}\n'
    assert capsys.readouterr().err == f'Wrote json report to {target}\n'


def test_output_helper_reports_write_errors_with_exit_two(tmp_path, monkeypatch, capsys):
    from agent_mission_control import cli
    import pytest

    target = tmp_path / 'not-a-directory' / 'report.json'
    target.parent.write_text('occupied', encoding='utf-8')
    monkeypatch.setattr(cli, '_REVIEW_OUTPUT_PATH', target)
    with pytest.raises(SystemExit) as exc:
        cli._write_review_output('{}\n', 'json')
    assert exc.value.code == 2
    assert 'Could not write json report' in capsys.readouterr().err


def test_directory_prefix_without_trailing_slash():
    kept, excluded = filter_review_paths(
        ['backend/app/static/ui/index.html', 'backend/app/api/routes.py'],
        exclude_patterns=['backend/app/static/ui'],
    )
    assert kept == ['backend/app/api/routes.py']
    assert excluded == ['backend/app/static/ui/index.html']


def test_sdk_merges_repo_excludes_and_explicit_scope(tmp_path, git_repo, isolated_config):
    from agent_mission_control.sdk import ReviewEngine

    (git_repo / '.amc.yaml').write_text(
        "review:\n  exclude_paths:\n    - '*.lock'\n", encoding='utf-8',
    )
    (git_repo / 'keep.py').write_text('keep\n', encoding='utf-8')
    (git_repo / 'explicit.py').write_text('excluded explicitly\n', encoding='utf-8')
    (git_repo / 'deps.lock').write_text('excluded by config\n', encoding='utf-8')
    engine = ReviewEngine(
        db_path=str(tmp_path / 'amc.db'), runtime_root=str(tmp_path / 'runtime'), backend='opencode',
    )
    task = engine.create_task(
        str(git_repo), base='main', include_paths=['*.py'], exclude_paths=['explicit.py'],
    )
    assert task.review_paths == ['keep.py']
    assert engine._last_excluded_files == ['.amc.yaml', 'deps.lock', 'explicit.py']
    scope = json.loads(engine._artifacts.read_text(task.id, 'context/review_scope.json'))
    assert scope == {
        'include_paths': ['*.py'],
        'exclude_paths': ['*.lock', 'explicit.py'],
        'excluded_files': ['.amc.yaml', 'deps.lock', 'explicit.py'],
    }
    patch = engine._artifacts.read_text(task.id, 'context/local_diff.patch')
    assert 'keep.py' in patch
    assert 'explicit.py' not in patch and 'deps.lock' not in patch
    assert subprocess.run(
        ['git', '-C', str(git_repo), 'show', f'{task.local_snapshot_sha}:deps.lock'],
        capture_output=True, text=True, check=True,
    ).stdout == 'excluded by config\n'

    (git_repo / 'keep.py').write_text('refreshed keep\n', encoding='utf-8')
    (git_repo / 'new.lock').write_text('new filtered lock\n', encoding='utf-8')
    refreshed = engine._execution._refresh_local_snapshot(task)
    refreshed_patch = engine._artifacts.read_text(task.id, 'context/local_diff.patch')
    assert refreshed.review_paths == ['keep.py']
    assert 'new.lock' not in refreshed_patch
    assert subprocess.run(
        ['git', '-C', str(git_repo), 'show', f'{refreshed.local_snapshot_sha}:new.lock'],
        capture_output=True, text=True, check=True,
    ).stdout == 'new filtered lock\n'


def test_sdk_filters_pr_description_comments_and_json_artifact(tmp_path, git_repo, isolated_config, monkeypatch):
    import agent_mission_control.sdk as sdk
    from agent_mission_control.core.github_ingest import GitHubPullRequestPayload
    from agent_mission_control.sdk import ReviewEngine

    payload = GitHubPullRequestPayload(
        owner='owner', repo='repo', pr_number=4, pr_url='https://github.com/owner/repo/pull/4',
        raw_pr={'title': 'Scoped PR', 'body': 'body', 'state': 'open'},
        issue_comments=[], reviews=[],
        review_comments=[
            {'path': 'keep.py', 'line': 2, 'body': 'keep comment'},
            {'path': 'bundle.min.js', 'line': 2, 'body': 'excluded comment'},
        ],
        files=[
            {'filename': 'keep.py', 'status': 'modified', 'additions': 1, 'deletions': 0,
             'patch': '@@ -1 +1 @@\n-old\n+new'},
            {'filename': 'bundle.min.js', 'status': 'modified', 'additions': 1, 'deletions': 0,
             'patch': '@@ -1 +1 @@\n-old\n+new'},
        ],
    )
    monkeypatch.setattr(sdk, 'fetch_pull_request', lambda _url: payload)
    engine = ReviewEngine(
        db_path=str(tmp_path / 'amc.db'), runtime_root=str(tmp_path / 'runtime'), backend='opencode',
    )
    task = engine.create_task(
        str(git_repo), pr_url=payload.pr_url, include_paths=['*.py'], exclude_paths=['bundle.min.js'],
    )
    description = engine._artifacts.read_text(task.id, 'context/pull_request.md')
    artifact = json.loads(engine._artifacts.read_text(task.id, 'context/pull_request.json'))
    assert task.review_paths == ['keep.py']
    assert 'bundle.min.js' not in description
    assert 'keep.py' in description
    assert [item['filename'] for item in artifact['files']] == ['keep.py']
    assert [item['path'] for item in artifact['review_comments']] == ['keep.py']
    assert engine._last_excluded_files == ['bundle.min.js']

    import agent_mission_control.core.execution as execution
    refreshed_payload = GitHubPullRequestPayload(
        **{**payload.__dict__, 'files': payload.files + [
            {'filename': 'another.min.js', 'status': 'modified', 'additions': 1, 'deletions': 0,
             'patch': '@@ -1 +1 @@\n-old\n+new'},
        ]},
    )
    monkeypatch.setattr(execution, 'fetch_pull_request', lambda _url: refreshed_payload)
    refreshed = engine._execution._refresh_pull_request_snapshot(task)
    refreshed_json = json.loads(engine._artifacts.read_text(task.id, 'context/pull_request.json'))
    assert refreshed.review_paths == ['keep.py']
    assert [item['filename'] for item in refreshed_json['files']] == ['keep.py']
    assert 'another.min.js' not in refreshed.description


def _cli_args(repo, *, output, output_format, pr_url='https://github.com/owner/repo/pull/1', **overrides):
    values = dict(
        repo=str(repo), pr_url=pr_url, base='main' if pr_url is None else None,
        backend='opencode', model=None, reasoning=None, rounds=1, format=output_format,
        focus=None, timeout=10, exit_code=False, no_incremental=True, verify_with=None,
        jury=False, jury_backends=None, no_falsify_disagreements=False,
        include_paths=['src/**'], exclude_paths=['src/generated/**'], output=str(output),
    )
    values.update(overrides)
    return Namespace(**values)


def _prepare_cli(monkeypatch, *, jury=False):
    import shutil
    from agent_mission_control import cli

    monkeypatch.setattr(cli, '_backend_executables', lambda: (
        {'opencode': 'opencode', 'codex': 'codex'} if jury else {'opencode': 'opencode'}
    ))
    monkeypatch.setattr(shutil, 'which', lambda _cmd: '/bin/fake-agent')
    monkeypatch.setattr(cli, '_is_packaged_mode', lambda _root: True)
    monkeypatch.setattr(cli, '_root_dir', lambda: '/')
    return cli


@pytest.mark.parametrize('output_format', ['json', 'sarif', 'markdown'])
def test_cli_standard_review_writes_only_to_output(tmp_path, isolated_config, monkeypatch, capsys, output_format):
    import agent_mission_control.sdk as sdk
    from agent_mission_control import cli
    from agent_mission_control.core.models import ReviewVerdict
    from agent_mission_control.sdk import ReviewReport

    _prepare_cli(monkeypatch)
    seen = {}

    class FakeEngine:
        model = reasoning = None

        def __init__(self, **_kwargs):
            pass

        def review(self, repo_path, **kwargs):
            seen.update(repo_path=repo_path, **kwargs)
            return ReviewReport(
                task_id='task-1', verdict=ReviewVerdict.CLEAR, passed=True,
                summary='All clear', excluded_files=['src/generated/huge.js'],
            )

    monkeypatch.setattr(sdk, 'ReviewEngine', FakeEngine)
    target = tmp_path / 'relative-output' / 'report'
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_review(_cli_args(tmp_path, output='relative-output/report', output_format=output_format))
    assert exc.value.code == 0
    assert target.exists()
    stdout, stderr = capsys.readouterr()
    assert stdout == ''
    assert f'Wrote {output_format} report to {target}' in stderr
    if output_format == 'markdown':
        content = target.read_text(encoding='utf-8')
        assert 'Verdict:' in content and 'Excluded 1 file(s) by scope filter' in content
    elif output_format == 'json':
        data = json.loads(target.read_text(encoding='utf-8'))
        assert data['excluded_files'] == ['src/generated/huge.js']
    else:
        data = json.loads(target.read_text(encoding='utf-8'))
        assert data['version'] == '2.1.0'
        assert data['runs'][0]['properties']['excluded_files'] == ['src/generated/huge.js']
    assert seen['include_paths'] == ['src/**']
    assert seen['exclude_paths'] == ['src/generated/**']
    assert cli._REVIEW_OUTPUT_PATH is None


def test_cli_repeatable_include_path_and_exclude_aliases(tmp_path, isolated_config, monkeypatch, capsys):
    import sys
    import agent_mission_control.sdk as sdk
    from agent_mission_control import cli
    from agent_mission_control.core.models import ReviewVerdict
    from agent_mission_control.sdk import ReviewReport

    _prepare_cli(monkeypatch)
    seen = {}

    class FakeEngine:
        model = reasoning = None

        def __init__(self, **_kwargs):
            pass

        def review(self, _repo, **kwargs):
            seen.update(kwargs)
            return ReviewReport(task_id='parser-task', verdict=ReviewVerdict.CLEAR, passed=True)

    monkeypatch.setattr(sdk, 'ReviewEngine', FakeEngine)
    target = tmp_path / 'parser.md'
    monkeypatch.setattr(sys, 'argv', [
        'amc', 'review', 'https://github.com/owner/repo/pull/3', '--repo', str(tmp_path),
        '--backend', 'opencode', '--format', 'markdown', '--output', str(target),
        '--include', 'src/**', '--path', 'tests/**', '-p', 'README.md',
        '--exclude', 'src/generated/**', '-x', '*.lock',
    ])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert seen['include_paths'] == ['src/**', 'tests/**', 'README.md']
    assert seen['exclude_paths'] == ['src/generated/**', '*.lock']
    assert target.exists()
    assert capsys.readouterr().out == ''


@pytest.mark.parametrize('output_format', ['json', 'sarif', 'markdown'])
def test_cli_no_changes_writes_requested_format(tmp_path, git_repo, isolated_config, monkeypatch, capsys, output_format):
    from agent_mission_control import cli

    _prepare_cli(monkeypatch)
    target = tmp_path / f'no-changes.{output_format}'
    with pytest.raises(SystemExit) as exc:
        cli.cmd_review(_cli_args(git_repo, output=target, output_format=output_format, pr_url=None))
    assert exc.value.code == 0
    stdout, stderr = capsys.readouterr()
    assert stdout == ''
    assert f'Wrote {output_format} report to {target}' in stderr
    if output_format == 'markdown':
        assert '# No changes' in target.read_text(encoding='utf-8')
    else:
        data = json.loads(target.read_text(encoding='utf-8'))
        if output_format == 'json':
            assert data['status'] == 'no_changes'
        else:
            assert data['runs'][0]['properties']['mode'] == 'no_changes'


def test_cli_jury_markdown_output_includes_excluded_count(tmp_path, isolated_config, monkeypatch, capsys):
    import agent_mission_control.adapters as adapters
    import agent_mission_control.sdk as sdk
    import agent_mission_control.services.blind_jury_service as jury_module
    from agent_mission_control import cli

    _prepare_cli(monkeypatch, jury=True)
    monkeypatch.setattr(adapters, 'get_adapter', lambda *_args, **_kwargs: object())

    class FakeEngine:
        model = reasoning = None
        _engine = _db = _worktrees = _artifacts = _contexts = _execution = object()
        _last_excluded_files = ['bundle.min.js']

        def __init__(self, **_kwargs):
            pass

        def create_task(self, *_args, **_kwargs):
            return SimpleNamespace(id='task-jury')

    class FakeJury:
        def __init__(self, **_kwargs):
            pass

        def run_jury_sync(self, *_args, **_kwargs):
            return {'ok': True, 'passed': True, 'verdict': 'clear', 'jurors': ['opencode', 'codex'], 'summary': 'clear'}

    monkeypatch.setattr(sdk, 'ReviewEngine', FakeEngine)
    monkeypatch.setattr(jury_module, 'BlindJuryService', FakeJury)
    target = tmp_path / 'jury.md'
    with pytest.raises(SystemExit) as exc:
        cli.cmd_review(_cli_args(tmp_path, output=target, output_format='markdown', jury=True,
                                  jury_backends='opencode,codex'))
    assert exc.value.code == 0
    stdout, stderr = capsys.readouterr()
    assert stdout == ''
    assert 'Excluded 1 file(s) by scope filter' in target.read_text(encoding='utf-8')
    assert f'Wrote markdown report to {target}' in stderr


def test_cli_verify_with_writes_json_report(tmp_path, isolated_config, monkeypatch, capsys):
    import agent_mission_control.sdk as sdk
    import agent_mission_control.services.verification_service as verification_module
    from agent_mission_control import cli
    from agent_mission_control.core.models import ReviewVerdict
    from agent_mission_control.sdk import ReviewReport

    _prepare_cli(monkeypatch)

    class FakeEngine:
        model = reasoning = None
        _engine = _db = _worktrees = _artifacts = _contexts = _execution = object()

        def __init__(self, **_kwargs):
            pass

        def review(self, *_args, **_kwargs):
            return ReviewReport(
                task_id='task-verify', verdict=ReviewVerdict.CONCERNS, passed=False,
                finding_count=1, summary='One concern',
            )

    class FakeVerification:
        def __init__(self, **_kwargs):
            pass

        def run_verification_sync(self, *_args, **_kwargs):
            return {'ok': True, 'verifier_backend': 'codex', 'summary': {'confirmed': 1}}

    monkeypatch.setattr(sdk, 'ReviewEngine', FakeEngine)
    monkeypatch.setattr(verification_module, 'VerificationService', FakeVerification)
    target = tmp_path / 'verified.json'
    with pytest.raises(SystemExit) as exc:
        cli.cmd_review(_cli_args(tmp_path, output=target, output_format='json', verify_with='codex'))
    assert exc.value.code == 0
    stdout, stderr = capsys.readouterr()
    assert stdout == ''
    data = json.loads(target.read_text(encoding='utf-8'))
    assert data['task_id'] == 'task-verify'
    assert f'Wrote json report to {target}' in stderr


def test_cli_review_output_write_error_exits_two(tmp_path, isolated_config, monkeypatch, capsys):
    import agent_mission_control.sdk as sdk
    from agent_mission_control import cli
    from agent_mission_control.core.models import ReviewVerdict
    from agent_mission_control.sdk import ReviewReport

    _prepare_cli(monkeypatch)

    class FakeEngine:
        model = reasoning = None

        def __init__(self, **_kwargs):
            pass

        def review(self, *_args, **_kwargs):
            return ReviewReport(task_id='task', verdict=ReviewVerdict.CLEAR, passed=True)

    monkeypatch.setattr(sdk, 'ReviewEngine', FakeEngine)
    bad_parent = tmp_path / 'occupied'
    bad_parent.write_text('file, not directory', encoding='utf-8')
    with pytest.raises(SystemExit) as exc:
        cli.cmd_review(_cli_args(tmp_path, output=bad_parent / 'report.json', output_format='json'))
    assert exc.value.code == 2
    assert 'Could not write json report' in capsys.readouterr().err


def test_path_filter_supports_glob_character_classes():
    kept, excluded = filter_review_paths(
        ['src/a.py', 'src/b.py', 'src/c.py', 'src/d/a.py', 'src/1.py'],
        include_patterns=['src/[ab].py', 'src/[!a-z].py'],
    )
    assert kept == ['src/a.py', 'src/b.py', 'src/1.py']
    assert excluded == ['src/c.py', 'src/d/a.py']


def test_scoped_review_does_not_advance_incremental_baseline_or_clear_excluded_findings(
    tmp_path, git_repo, isolated_config, monkeypatch,
):
    import time
    from agent_mission_control.core.models import ReviewFinding, ReviewResult, ReviewVerdict, TrackedFinding
    from agent_mission_control.sdk import ReviewEngine

    (git_repo / 'a.py').write_text('a = 1\n', encoding='utf-8')
    (git_repo / 'b.py').write_text('b = eval("1")\n', encoding='utf-8')

    engine = ReviewEngine(
        db_path=str(tmp_path / 'amc.db'), runtime_root=str(tmp_path / 'runtime'), backend='opencode',
    )

    def _fake_start(task_id: str, **_kwargs):
        task = engine._db.get_task(task_id)
        assert task is not None
        if 'b.py' in task.review_paths:
            res = ReviewResult(
                verdict=ReviewVerdict.CONCERNS,
                summary='Unsafe eval in b.py',
                finding_count=1,
                findings=[ReviewFinding(
                    severity='high',
                    path='b.py',
                    line=1,
                    summary='Unsafe eval',
                    detail='eval executes arbitrary code',
                )],
            )
            now = time.time()
            engine._db.save_findings([
                TrackedFinding(
                    id=f'f_{task_id[:6]}',
                    task_id=task_id,
                    fingerprint='fp-eval-b',
                    severity='high',
                    path='b.py',
                    line=1,
                    title='Unsafe eval',
                    detail='eval executes arbitrary code',
                    created_at=now,
                    updated_at=now,
                )
            ], task_id=task_id, synced_round=1)
        else:
            res = ReviewResult(verdict=ReviewVerdict.CLEAR, summary='a.py looks clean', findings=[])
        engine._engine.update_task(task_id, latest_review_result=res)

    monkeypatch.setattr(engine, 'start_review', _fake_start)
    monkeypatch.setattr(engine, 'wait_for_completion', lambda task_id, **_kwargs: engine._db.get_task(task_id))

    # 1. Full baseline review finds the issue in b.py
    r1 = engine.review(str(git_repo), base='main', max_rounds=1, incremental=True)
    assert r1.finding_count == 1
    assert r1.findings[0].path == 'b.py'
    t1 = engine._db.get_task(r1.task_id)
    assert t1 is not None and t1.local_snapshot_sha

    # 2. Scoped review (--include a.py) must NOT reconcile b.py as likely_fixed
    #    and must NOT advance the incremental baseline for subsequent full reviews.
    (git_repo / 'a.py').write_text('a = 2\n', encoding='utf-8')
    r2 = engine.review(str(git_repo), base='main', max_rounds=1, incremental=True, include_paths=['a.py'])
    assert r2.passed is True
    assert r2.excluded_files == ['b.py']
    assert r2.round_plan is not None and r2.round_plan.incremental_active is False
    assert not any(f.path == 'b.py' for f in r2.likely_fixed_findings)

    # 3. Repo-config exclude (.amc.yaml exclude_paths: ['b.py']) must also skip reconciliation
    #    and must NOT advance the full-repo incremental baseline.
    (git_repo / '.amc.yaml').write_text("review:\n  exclude_paths:\n    - 'b.py'\n", encoding='utf-8')
    (git_repo / 'b.py').write_text('b = eval("2")\n', encoding='utf-8')
    r3 = engine.review(str(git_repo), base='main', max_rounds=1, incremental=True)
    assert 'b.py' in r3.excluded_files
    assert r3.round_plan is not None and r3.round_plan.incremental_active is False
    assert not any(f.path == 'b.py' for f in r3.likely_fixed_findings)

    # 4. Prior local state for full review must still point at t1 (not scoped t2 or t3)
    prior_sha, prior_findings = engine._load_prior_local_state(git_repo)
    assert prior_sha == t1.local_snapshot_sha
    assert len(prior_findings) == 1
    assert prior_findings[0].path == 'b.py'
