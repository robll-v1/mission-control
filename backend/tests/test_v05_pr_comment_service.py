import json
from types import SimpleNamespace

import pytest

from agent_mission_control.sdk import ReviewReport
from agent_mission_control.core.models import ReviewVerdict, ReviewFinding
from agent_mission_control.core.finding_tracker import compute_fingerprint
from agent_mission_control.services.pr_comment_service import (
    STICKY_MARKER, parse_github_pr_url, publish_pr_comment, render_review_comment,
)


def test_render_standard_clear_and_no_emojis():
    report = ReviewReport(task_id='t', verdict=ReviewVerdict.CLEAR, passed=True, findings=[], summary='All good')
    rendered = render_review_comment(report)
    assert rendered.startswith(STICKY_MARKER)
    assert 'Mission Control Review — CLEAR' in rendered
    assert 'Mode:** Standard' in rendered
    assert 'All good' in rendered
    assert not any(ord(c) > 127 and ord(c) in range(0x1F300, 0x1FB00) for c in rendered)


def test_render_concerns_escapes_and_caps_findings():
    findings = [{'severity': 'high', 'file_path': 'x|y.py', 'line': 3,
                 'summary': 'first\n|second'} for _ in range(52)]
    rendered = render_review_comment({'verdict': 'concerns', 'findings': findings, 'summary': 'Needs work'},
                                     verification={'summary': '2 verified'})
    assert 'Verifier:** 2 verified' in rendered
    assert r'x\|y.py' in rendered and r'first<br>\|second' in rendered
    assert rendered.count('| high |') == 50
    assert '... and 2 more findings' in rendered


def test_render_uncovered_warning_and_jury():
    rendered = render_review_comment({'verdict': 'concerns', 'findings': [
        {'severity': 'high', 'summary': 'A', 'consensus': 'confirmed', 'falsification_status': 'confirmed'},
        {'severity': 'low', 'summary': 'B', 'consensus': 'disputed', 'falsification_status': 'disputed'}],
        'consensus_count': 1, 'juror_errors': {'juror-b': 'failed'}, 'uncovered_submodules': ['vendor/lib']})
    assert 'Blind Dual-Review Jury' in rendered and 'Consensus:** 1/2' in rendered
    assert '[!WARNING]' in rendered and 'vendor/lib' in rendered and 'jurors reported errors' in rendered
    assert 'confirmed' in rendered and 'disputed' in rendered


def test_parse_strict_url():
    assert parse_github_pr_url('https://github.com/acme/my.repo_name-long/pull/42') == ('acme', 'my.repo_name-long', 42)
    for url in ('http://github.com/a/b/pull/1', 'https://github.com/a/b/pull/0',
                'https://github.com/a/b/pull/1/files', 'https://evil.com/a/b/pull/1',
                'https://github.com/a..b/b/pull/1', 'https://github.com/a/b\\evil/pull/1'):
        with pytest.raises(ValueError):
            parse_github_pr_url(url)


def test_publish_dry_run_does_not_call_runner():
    def fail(*args, **kwargs):
        raise AssertionError('runner called')
    result = publish_pr_comment('https://github.com/a/b/pull/2', 'body', dry_run=True, run_cmd_fn=fail)
    assert result == {'ok': True, 'dry_run': True, 'action': 'dry_run', 'owner': 'a', 'repo': 'b', 'pr_number': 2, 'body': 'body'}


def test_publish_creates_using_stdin_json():
    calls = []
    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout='[]' if len(calls) == 1 else '{"id":7,"html_url":"https://github.com/a/b/pull/2#issuecomment-7"}', stderr='')
    result = publish_pr_comment('https://github.com/a/b/pull/2', 'untrusted --input', run_cmd_fn=runner)
    assert result['action'] == 'created' and result['comment_id'] == 7
    assert calls[1][0][-2:] == ['--input', '-']
    assert json.loads(calls[1][1]['input']) == {'body': 'untrusted --input'}


def test_publish_updates_existing_flat_array_too():
    calls = []
    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        payload = '[{"id":4,"body":"' + STICKY_MARKER + '"}]' if len(calls) == 1 else '{"id":4}'
        return SimpleNamespace(returncode=0, stdout=payload, stderr='')
    assert publish_pr_comment('https://github.com/a/b/pull/2', 'body', run_cmd_fn=runner)['action'] == 'updated'


def test_publish_updates_latest_sticky_nested_pages():
    calls = []
    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        if len(calls) == 1:
            return SimpleNamespace(returncode=0, stdout=json.dumps([[{'id': 1, 'body': STICKY_MARKER}], [{'id': 9, 'body': STICKY_MARKER, 'html_url': 'url'}]]), stderr='')
        return SimpleNamespace(returncode=0, stdout='{"id":9,"html_url":"url"}', stderr='')
    result = publish_pr_comment('https://github.com/a/b/pull/2', 'new body', run_cmd_fn=runner)
    assert result['action'] == 'updated' and result['comment_id'] == 9
    assert calls[1][0][3] == 'PATCH' and 'issues/comments/9' in calls[1][0][4]


def test_render_verification_and_jury_attestations():
    report = ReviewReport(task_id='t', verdict=ReviewVerdict.CONCERNS, passed=False,
        findings=[ReviewFinding(severity='high', path='src/a.py', line=4, category='security', summary='Issue')])
    fp = compute_fingerprint('src/a.py', 'security', 'Issue')
    tracked = [{'id': 'tracked-id', 'fingerprint': fp, 'status': 'persistent', 'attestations': [
        {'kind': 'falsification', 'stance': 'confirmed'}]}]
    comment = render_review_comment(report, tracked_findings=tracked, verification={
        'ok': True, 'attestations': [{'finding_id': 'tracked-id', 'kind': 'falsification', 'stance': 'disputed'}]})
    assert 'persistent' in comment and 'confirmed' in comment and 'Verifier:** 1 attestations' in comment
    mapped = render_review_comment(report, tracked_findings=[{**tracked[0], 'attestations': []}], verification={
        'ok': True, 'attestations': [{'finding_id': 'tracked-id', 'kind': 'falsification', 'stance': 'disputed'}]})
    assert '| persistent | disputed |' in mapped
    jury = render_review_comment({'verdict': 'concerns', 'findings': [
        {'severity': 'high', 'summary': 'A', 'attestations': [
            {'kind': 'independent_review', 'backend': 'one'}, {'kind': 'independent_review', 'backend': 'two'}]},
        {'severity': 'low', 'summary': 'B', 'attestations': [
            {'kind': 'independent_review', 'backend': 'one'}, {'kind': 'falsification', 'stance': 'confirmed'}]}],
        'consensus_count': 1, 'juror_errors': {'two': 'failed'}})
    assert '2/2' in jury and 'confirmed' in jury
    assert 'Verifier:** confirmed' in jury
    assert '**Excluded files:**' not in jury
    assert '1/2 findings · **Verifier:** confirmed\n\n> [!WARNING]' in jury


def test_publish_missing_gh_and_api_error(monkeypatch):
    monkeypatch.setattr('agent_mission_control.services.pr_comment_service.shutil.which', lambda _: None)
    with pytest.raises(RuntimeError, match='install gh'):
        publish_pr_comment('https://github.com/a/b/pull/2', 'x')
    def error_runner(argv, **kwargs):
        return SimpleNamespace(returncode=1, stdout='', stderr='bad token')
    with pytest.raises(RuntimeError, match='check gh authentication'):
        publish_pr_comment('https://github.com/a/b/pull/2', 'x', run_cmd_fn=error_runner)


def test_publish_rejects_malformed_listing():
    for malformed in ('{}', '[1]', '[{"body":"' + STICKY_MARKER + '"}]'):
        def runner(argv, **kwargs):
            return SimpleNamespace(returncode=0, stdout=malformed, stderr='')
        with pytest.raises(RuntimeError, match='malformed|unexpected'):
            publish_pr_comment('https://github.com/a/b/pull/2', 'body', run_cmd_fn=runner)


def _make_cli_args(repo, *, pr_url=None, **overrides):
    from argparse import Namespace

    values = dict(
        repo=str(repo),
        pr_url=pr_url,
        base='main' if pr_url is None else None,
        backend='opencode',
        model=None,
        reasoning=None,
        rounds=1,
        format='json',
        focus=None,
        timeout=10,
        exit_code=False,
        no_incremental=True,
        verify_with=None,
        jury=False,
        jury_backends=None,
        no_falsify_disagreements=False,
        include_paths=None,
        exclude_paths=None,
        output=None,
        post_comment=False,
        dry_run=False,
    )
    values.update(overrides)
    return Namespace(**values)


def test_cli_post_comment_validation_errors(git_repo, isolated_config, monkeypatch, capsys):
    import shutil
    from agent_mission_control import cli

    monkeypatch.setattr(cli, '_backend_executables', lambda: {'opencode': 'opencode'})
    monkeypatch.setattr(shutil, 'which', lambda _cmd: '/bin/fake')
    # Make a local change so local preflight reaches --post-comment check
    (git_repo / 'changed.py').write_text('x = 1\n', encoding='utf-8')

    with pytest.raises(SystemExit) as exc1:
        cli.cmd_review(_make_cli_args(git_repo, pr_url=None, post_comment=True))
    assert exc1.value.code == 2
    assert json.loads(capsys.readouterr().out)['error']['code'] == 'invalid_argument'

    with pytest.raises(SystemExit) as exc2:
        cli.cmd_review(_make_cli_args(git_repo, pr_url='https://github.com/o/r/pull/5', dry_run=True))
    assert exc2.value.code == 2
    assert json.loads(capsys.readouterr().out)['error']['code'] == 'conflicting_flags'

    with pytest.raises(SystemExit) as exc3:
        cli.cmd_review(_make_cli_args(git_repo, pr_url='https://example.com/not-a-pr', post_comment=True))
    assert exc3.value.code == 2
    assert json.loads(capsys.readouterr().out)['error']['code'] == 'invalid_pr_url'


def test_cli_post_comment_dry_run_standard_and_jury(tmp_path, isolated_config, monkeypatch, capsys):
    import shutil
    import agent_mission_control.sdk as sdk
    import agent_mission_control.services.blind_jury_service as jury_mod
    from agent_mission_control import cli

    monkeypatch.setattr(cli, '_backend_executables', lambda: {'opencode': 'opencode', 'codex': 'codex'})
    monkeypatch.setattr(shutil, 'which', lambda _cmd: '/bin/fake')
    monkeypatch.setattr(cli, '_is_packaged_mode', lambda _root: True)
    monkeypatch.setattr(cli, '_root_dir', lambda: '/')

    class FakeEngine:
        model = reasoning = None
        _db = _engine = _worktrees = _artifacts = _contexts = _execution = object()
        _last_excluded_files = ['dist/app.min.js']

        def __init__(self, **_kwargs):
            pass

        def review(self, *_args, **_kwargs):
            return ReviewReport(
                task_id='task-pr-1',
                verdict=ReviewVerdict.CONCERNS,
                passed=False,
                finding_count=1,
                findings=[ReviewFinding(severity='high', path='api.py', line=12, summary='Missing auth check')],
                summary='One high issue found.',
                excluded_files=['dist/app.min.js'],
            )

        def create_task(self, *_args, **_kwargs):
            return SimpleNamespace(id='task-jury-1')

    class FakeJury:
        def __init__(self, **_kwargs):
            pass

        def run_jury_sync(self, *_args, **_kwargs):
            return {
                'ok': True,
                'verdict': 'concerns',
                'passed': False,
                'jurors': ['codex', 'opencode'],
                'consensus_count': 1,
                'findings': [
                    {
                        'severity': 'high',
                        'path': 'api.py',
                        'line': 12,
                        'summary': 'Missing auth check',
                        'attestations': [
                            {'kind': 'independent_review', 'backend': 'codex'},
                            {'kind': 'independent_review', 'backend': 'opencode'},
                        ],
                    }
                ],
                'summary': 'Unanimous finding.',
            }

    monkeypatch.setattr(sdk, 'ReviewEngine', FakeEngine)
    monkeypatch.setattr(jury_mod, 'BlindJuryService', FakeJury)

    pr_url = 'https://github.com/acme/widget/pull/42'
    with pytest.raises(SystemExit) as exc_std:
        cli.cmd_review(_make_cli_args(tmp_path, pr_url=pr_url, post_comment=True, dry_run=True, format='json'))
    assert exc_std.value.code == 0
    std_out, std_err = capsys.readouterr()
    std_payload = json.loads(std_out)
    assert std_payload['pr_comment']['dry_run'] is True
    assert std_payload['pr_comment']['action'] == 'dry_run'
    assert STICKY_MARKER in std_payload['pr_comment']['body']
    assert '**Excluded files:** 1' in std_payload['pr_comment']['body']
    assert 'Dry run: rendered sticky PR comment' in std_err

    with pytest.raises(SystemExit) as exc_jury:
        cli.cmd_review(_make_cli_args(tmp_path, pr_url=pr_url, jury=True, post_comment=True, dry_run=True, format='json'))
    assert exc_jury.value.code == 0
    jury_out, jury_err = capsys.readouterr()
    jury_payload = json.loads(jury_out)
    assert jury_payload['pr_comment']['dry_run'] is True
    assert 'Blind Dual-Review Jury' in jury_payload['pr_comment']['body']
    assert '2/2' in jury_payload['pr_comment']['body']
    assert 'Dry run: rendered sticky PR comment' in jury_err

    # Markdown format with --dry-run prints the preview body cleanly
    with pytest.raises(SystemExit) as exc_md:
        cli.cmd_review(_make_cli_args(tmp_path, pr_url=pr_url, post_comment=True, dry_run=True, format='markdown'))
    assert exc_md.value.code == 0
    md_out, _ = capsys.readouterr()
    assert '--- PR Comment Preview (dry-run) ---' in md_out
    assert STICKY_MARKER in md_out


def test_publish_ignores_other_authors_sticky_comment_and_renders_unverified_findings():
    from agent_mission_control.services.review_history import StoredFinding

    report = ReviewReport(
        task_id='t-inc',
        verdict=ReviewVerdict.CONCERNS,
        passed=False,
        findings=[],
        finding_count=1,
        unverified_findings=[
            StoredFinding(
                fingerprint='fp-ret-1',
                severity='high',
                path='auth.py',
                line=15,
                summary='Missing CSRF check',
            )
        ],
        summary='Retained prior finding.',
    )
    rendered = render_review_comment(report)
    assert '**Findings:** 1' in rendered
    assert 'Missing CSRF check' in rendered
    assert '| unverified |' in rendered

    calls = []

    def fake_runner(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[2] == '--paginate':
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps([
                    [{'id': 50, 'body': f'{STICKY_MARKER}\nspoofed', 'user': {'login': 'attacker'}}],
                ]),
                stderr='',
            )
        if argv[2] == 'user':
            return SimpleNamespace(returncode=0, stdout=json.dumps({'login': 'amc-bot'}), stderr='')
        return SimpleNamespace(returncode=0, stdout=json.dumps({'id': 99, 'html_url': 'https://github.com/a/b/pull/1#issuecomment-99'}), stderr='')

    res = publish_pr_comment('https://github.com/a/b/pull/1', rendered, run_cmd_fn=fake_runner)
    assert res['action'] == 'created'
    assert calls[-1][0][3] == 'POST'
    assert 'issues/1/comments' in calls[-1][0][4]
