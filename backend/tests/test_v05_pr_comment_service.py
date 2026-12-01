import json
from types import SimpleNamespace

import pytest

from app.sdk import ReviewReport
from app.core.models import ReviewVerdict, ReviewFinding
from app.core.finding_tracker import compute_fingerprint
from app.services.pr_comment_service import (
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
    monkeypatch.setattr('app.services.pr_comment_service.shutil.which', lambda _: None)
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
