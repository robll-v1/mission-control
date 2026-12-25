"""Unit and CLI tests for SARIF 2.1.0 export (--format sarif)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_mission_control import cli
from agent_mission_control.core.finding_tracker import compute_fingerprint
from agent_mission_control.core.models import (
    AttestationStance,
    FindingAttestation,
    ReviewFinding,
    ReviewVerdict,
    TrackedFinding,
)
from agent_mission_control.sdk import ReviewReport
from agent_mission_control.services.sarif_exporter import (
    SARIF_SCHEMA_URI,
    SARIF_VERSION,
    error_to_sarif,
    jury_result_to_sarif,
    no_changes_to_sarif,
    report_to_sarif,
)


def test_report_to_sarif_schema_levels_locations_and_submodules():
    findings = [
        ReviewFinding(
            severity='critical',
            category='security',
            path=r'.\backend\app\auth handler.py',
            line=42,
            summary='SQL injection via string interpolation',
            detail='Use parameterized SQL queries instead of f-strings.',
        ),
        ReviewFinding(
            severity='medium',
            category='security',
            path='/backend/app/auth.py',
            line=0,  # invalid SARIF startLine (<1): region must be omitted
            summary='Weak default token TTL',
        ),
        ReviewFinding(
            severity='low',
            category='style',
            path='',  # empty path: locations must be omitted
            line=None,
            summary='Minor naming inconsistency',
        ),
    ]
    report = ReviewReport(
        task_id='task-123',
        verdict=ReviewVerdict.CONCERNS,
        passed=False,
        findings=findings,
        finding_count=3,
        rounds_executed=1,
        uncovered_submodules=['libs/vendor-sub'],
    )

    sarif = report_to_sarif(report, tool_version='0.3.0')
    assert sarif['$schema'] == SARIF_SCHEMA_URI
    assert sarif['version'] == SARIF_VERSION
    assert len(sarif['runs']) == 1

    run = sarif['runs'][0]
    driver = run['tool']['driver']
    assert driver['name'] == 'Agent Mission Control'
    assert driver['version'] == '0.3.0'

    # Rules deduplicated by category and escalated to highest level ('error' > 'warning')
    rules_by_id = {r['id']: r for r in driver['rules']}
    assert set(rules_by_id.keys()) == {'amc/security', 'amc/style'}
    assert rules_by_id['amc/security']['defaultConfiguration']['level'] == 'error'
    assert rules_by_id['amc/style']['defaultConfiguration']['level'] == 'note'

    # Uncovered submodules surfaced in both properties and toolConfigurationNotifications
    assert run['properties']['uncoveredSubmodules'] == ['libs/vendor-sub']
    inv = run['invocations'][0]
    assert inv['executionSuccessful'] is True
    assert len(inv['toolConfigurationNotifications']) == 1
    assert 'libs/vendor-sub' in inv['toolConfigurationNotifications'][0]['message']['text']

    results = run['results']
    assert len(results) == 3

    r0 = results[0]
    assert r0['ruleId'] == 'amc/security'
    assert r0['level'] == 'error'
    assert 'SQL injection' in r0['message']['text']
    assert 'parameterized SQL' in r0['message']['text']
    loc0 = r0['locations'][0]['physicalLocation']
    assert loc0['artifactLocation']['uri'] == 'backend/app/auth%20handler.py'
    assert loc0['region'] == {'startLine': 42}
    assert r0['partialFingerprints']['amcFingerprint/v1']

    # Line 0 must omit region
    r1 = results[1]
    assert r1['level'] == 'warning'
    loc1 = r1['locations'][0]['physicalLocation']
    assert loc1['artifactLocation']['uri'] == 'backend/app/auth.py'
    assert 'region' not in loc1

    # Empty path must omit locations
    r2 = results[2]
    assert r2['level'] == 'note'
    assert 'locations' not in r2


def test_report_to_sarif_embeds_cold_falsification_provenance():
    rf = ReviewFinding(
        severity='high',
        category='correctness',
        path='backend/app/core/recovery.py',
        line=25,
        summary='Startup recovery ignores active cross-process lease',
    )
    fp = compute_fingerprint(rf.path, rf.category, rf.summary)
    tf = TrackedFinding(
        task_id='task-verify',
        fingerprint=fp,
        category=rf.category,
        severity=rf.severity,
        path=rf.path,
        line=rf.line,
        title=rf.summary,
        detail=rf.summary,
        attestations=[
            FindingAttestation(
                task_id='task-verify',
                finding_id='f-1',
                kind='falsification',
                stance=AttestationStance.CONFIRMED,
                backend='claude-code',
                model='claude-opus',
                cross_model=True,
                rationale='Verified lease check is missing in recover_stale_tasks.',
                evidence='backend/app/core/recovery.py:25',
            )
        ],
    )
    report = ReviewReport(
        task_id='task-verify',
        verdict=ReviewVerdict.CONCERNS,
        passed=False,
        findings=[rf],
        finding_count=1,
        rounds_executed=1,
    )

    sarif = report_to_sarif(
        report,
        verification={'ok': True, 'verifier_backend': 'claude-code'},
        tracked_findings=[tf],
        tool_version='0.3.0',
    )
    res = sarif['runs'][0]['results'][0]
    props = res['properties']
    assert props['falsificationStance'] == 'confirmed'
    assert props['falsificationBackend'] == 'claude-code'
    assert props['crossModelVerified'] is True
    assert 'cold falsification: confirmed by claude-code' in res['message']['text']


def test_jury_result_to_sarif_embeds_consensus_and_disagreement_falsification():
    jury_res = {
        'ok': True,
        'jury_id': 'jury-42',
        'task_id': 'task-42',
        'jurors': ['codex', 'claude-code'],
        'verdict': 'concerns',
        'passed': False,
        'total_findings': 2,
        'consensus_count': 1,
        'uncovered_submodules': [],
        'juror_errors': {},
        'findings': [
            {
                'id': 'f-consensus',
                'fingerprint': 'fp-consensus-1',
                'category': 'security',
                'severity': 'high',
                'path': 'src/api.py',
                'line': 88,
                'title': 'Missing auth check on admin endpoint',
                'detail': 'Admin route allows unauthenticated POST.',
                'attestations': [
                    {'kind': 'independent_review', 'backend': 'codex', 'stance': 'confirmed'},
                    {'kind': 'independent_review', 'backend': 'claude-code', 'stance': 'confirmed'},
                ],
            },
            {
                'id': 'f-unique',
                'fingerprint': 'fp-unique-2',
                'category': 'performance',
                'severity': 'medium',
                'path': 'src/db.py',
                'line': 14,
                'title': 'Potential N+1 query',
                'detail': 'Loop calls fetch per item.',
                'attestations': [
                    {'kind': 'independent_review', 'backend': 'codex', 'stance': 'confirmed'},
                    {
                        'kind': 'falsification',
                        'backend': 'claude-code',
                        'stance': 'disputed',
                        'cross_model': True,
                        'rationale': 'Batch prefetch occurs on line 10.',
                        'evidence': 'src/db.py:10',
                    },
                ],
            },
        ],
    }

    sarif = jury_result_to_sarif(jury_res, tool_version='0.3.0')
    run = sarif['runs'][0]
    assert run['properties']['mode'] == 'blind_jury'
    assert run['properties']['jurors'] == ['codex', 'claude-code']
    assert run['properties']['consensusCount'] == 1

    r0, r1 = run['results']
    assert r0['properties']['consensus'] == '2/2'
    assert r0['properties']['isConsensus'] is True
    assert r0['properties']['independentReporters'] == ['codex', 'claude-code']
    assert 'consensus 2/2: codex, claude-code' in r0['message']['text']

    assert r1['properties']['consensus'] == '1/2'
    assert r1['properties']['isConsensus'] is False
    assert r1['properties']['falsificationStance'] == 'disputed'
    assert r1['properties']['falsificationBackend'] == 'claude-code'
    assert 'cold falsification: disputed by claude-code' in r1['message']['text']


def test_no_changes_and_error_sarif_envelopes():
    empty = no_changes_to_sarif(base='main', message='No changes.', uncovered_submodules=['sub/a'], tool_version='0.3.0')
    assert empty['version'] == '2.1.0'
    assert empty['runs'][0]['results'] == []
    assert empty['runs'][0]['invocations'][0]['executionSuccessful'] is True
    assert empty['runs'][0]['properties']['uncoveredSubmodules'] == ['sub/a']

    err = error_to_sarif(message='Unknown backend foo.', code='unknown_backend', tool_version='0.3.0')
    assert err['version'] == '2.1.0'
    assert err['runs'][0]['results'] == []
    inv = err['runs'][0]['invocations'][0]
    assert inv['executionSuccessful'] is False
    assert inv['toolExecutionNotifications'][0]['descriptor']['id'] == 'amc/error/unknown_backend'


def test_cli_review_format_sarif_standard_no_changes_and_error(
    git_repo: Path,
    isolated_config,
    monkeypatch,
    capsys,
):
    # 1. Preflight error emits valid SARIF on stdout and exits 2
    monkeypatch.setattr(
        sys,
        'argv',
        ['amc', 'review', '--repo', str(git_repo), '--backend', 'nonexistent-cli', '--format', 'sarif'],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    captured = capsys.readouterr()
    err_doc = json.loads(captured.out)
    assert err_doc['version'] == '2.1.0'
    assert err_doc['runs'][0]['invocations'][0]['executionSuccessful'] is False

    # 2. Clean repo (no changes) emits valid empty SARIF on stdout and exits 0
    monkeypatch.setattr(
        sys,
        'argv',
        ['amc', 'review', '--repo', str(git_repo), '--base', 'main', '--backend', 'codex', '--format', 'sarif'],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    captured = capsys.readouterr()
    empty_doc = json.loads(captured.out)
    assert empty_doc['version'] == '2.1.0'
    assert empty_doc['runs'][0]['results'] == []
    assert empty_doc['runs'][0]['invocations'][0]['executionSuccessful'] is True

    # 3. Standard review with finding + --exit-code emits SARIF on stdout only and exits 1
    (git_repo / 'dirty.py').write_text('x = 1\n', encoding='utf-8')
    monkeypatch.setattr('shutil.which', lambda _cmd: '/usr/bin/fake')

    fake_report = ReviewReport(
        task_id='t-sarif',
        verdict=ReviewVerdict.CONCERNS,
        passed=False,
        findings=[
            ReviewFinding(
                severity='high',
                category='bug',
                path='dirty.py',
                line=1,
                summary='Unused variable x',
            )
        ],
        finding_count=1,
        rounds_executed=1,
    )

    class FakeEngine:
        def __init__(self, **_kwargs):
            self.model = 'gpt-6.1-terra'
            self.reasoning = 'high'

        def get_tracked_findings(self, _tid: str):
            raise RuntimeError('db busy')

        def review(self, *_args, **_kwargs):
            return fake_report

    monkeypatch.setattr('agent_mission_control.sdk.ReviewEngine', FakeEngine)
    monkeypatch.setattr(
        sys,
        'argv',
        ['amc', 'review', '--repo', str(git_repo), '--base', 'main', '--backend', 'codex', '--format', 'sarif', '--exit-code'],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc['version'] == '2.1.0'
    assert len(doc['runs'][0]['results']) == 1
    assert doc['runs'][0]['results'][0]['locations'][0]['physicalLocation']['artifactLocation']['uri'] == 'dirty.py'
    assert doc['runs'][0]['results'][0]['locations'][0]['physicalLocation']['region']['startLine'] == 1
    # Verify non-fatal tracked-findings error is warned on stderr without corrupting SARIF stdout
    assert 'Could not load tracked findings for SARIF metadata: db busy' in captured.err


def test_sarif_normalizes_absolute_unix_and_windows_paths(tmp_path: Path):
    """Blind Jury confirmed catch: relativize repo-absolute paths and emit file:/// for external Windows/Unix paths."""
    repo_root = tmp_path / 'myrepo'
    repo_root.mkdir()
    outside = tmp_path / 'external.py'
    outside.write_text('x = 1\n', encoding='utf-8')

    findings = [
        ReviewFinding(
            severity='high',
            category='bug',
            path=str(repo_root / 'backend' / 'app' / 'cli.py'),
            line=10,
            summary='Repo-absolute Unix path',
        ),
        ReviewFinding(
            severity='medium',
            category='bug',
            path=r'C:\Users\dev\repo\src\main.py',
            line=5,
            summary='Repo-absolute Windows path',
        ),
        ReviewFinding(
            severity='low',
            category='bug',
            path=r'D:\other\outside.py',
            line=2,
            summary='External Windows drive path',
        ),
        ReviewFinding(
            severity='low',
            category='bug',
            path=str(outside),
            line=1,
            summary='External Unix path',
        ),
    ]
    report = ReviewReport(
        task_id='t-abs',
        verdict=ReviewVerdict.CONCERNS,
        passed=False,
        findings=findings,
        finding_count=len(findings),
        rounds_executed=1,
    )
    sarif_unix = report_to_sarif(report, repo_root=repo_root, tool_version='0.3.0')
    uris_unix = [r['locations'][0]['physicalLocation']['artifactLocation']['uri'] for r in sarif_unix['runs'][0]['results']]
    assert uris_unix[0] == 'backend/app/cli.py'
    assert uris_unix[2] == 'file:///D:/other/outside.py'
    assert uris_unix[3].startswith('file://')

    # Relativize Windows path when repo_root is a Windows path
    sarif_win = report_to_sarif(report, repo_root=r'C:\Users\dev\repo', tool_version='0.3.0')
    uris_win = [r['locations'][0]['physicalLocation']['artifactLocation']['uri'] for r in sarif_win['runs'][0]['results']]
    assert uris_win[1] == 'src/main.py'
    assert uris_win[2] == 'file:///D:/other/outside.py'


def test_cli_review_jury_format_sarif(
    git_repo: Path,
    isolated_config,
    monkeypatch,
    capsys,
):
    (git_repo / 'jury_change.py').write_text('y = 2\n', encoding='utf-8')
    monkeypatch.setattr('shutil.which', lambda _cmd: '/usr/bin/fake')

    class FakeEngine:
        def __init__(self, **_kwargs):
            self.model = None
            self.reasoning = None
            self._db = None
            self._engine = None
            self._mission = None
            self._worktrees = None
            self._artifacts = None
            self._contexts = None
            self._execution = None

        def create_task(self, *_args, **_kwargs):
            return SimpleNamespace(id='jury-task-1')

    class FakeJuryService:
        def __init__(self, **_kwargs):
            pass

        def run_jury_sync(self, *_args, **_kwargs):
            return {
                'ok': True,
                'jury_id': 'j-1',
                'task_id': 'jury-task-1',
                'jurors': ['codex', 'claude-code'],
                'verdict': 'concerns',
                'passed': False,
                'total_findings': 1,
                'consensus_count': 1,
                'uncovered_submodules': [],
                'juror_errors': {},
                'findings': [
                    {
                        'id': 'f-1',
                        'fingerprint': 'fp-1',
                        'category': 'security',
                        'severity': 'high',
                        'path': str(git_repo / 'jury_change.py'),
                        'line': 1,
                        'title': 'Consensus issue',
                        'detail': 'Found by both jurors.',
                        'attestations': [
                            {'kind': 'independent_review', 'backend': 'codex', 'stance': 'confirmed'},
                            {'kind': 'independent_review', 'backend': 'claude-code', 'stance': 'confirmed'},
                        ],
                    }
                ],
            }

    monkeypatch.setattr('agent_mission_control.sdk.ReviewEngine', FakeEngine)
    monkeypatch.setattr('agent_mission_control.services.blind_jury_service.BlindJuryService', FakeJuryService)
    monkeypatch.setattr(
        sys,
        'argv',
        ['amc', 'review', '--repo', str(git_repo), '--base', 'main', '--jury', '--jury-backends', 'codex,claude-code', '--format', 'sarif', '--exit-code'],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc['version'] == '2.1.0'
    res = doc['runs'][0]['results'][0]
    assert res['locations'][0]['physicalLocation']['artifactLocation']['uri'] == 'jury_change.py'
    assert res['properties']['consensus'] == '2/2'


def test_report_to_sarif_matches_tracked_attestations_when_category_is_empty():
    """Codex v0.3.0 audit P2 repro: default empty category must match FindingTracker's fingerprint."""
    rf = ReviewFinding(
        severity='high',
        path='backend/app/api/app.py',
        line=42,
        summary='Missing lock guard on shared state',
        # category intentionally left as default ''
    )
    tracker_fp = compute_fingerprint(rf.path, rf.category, rf.summary)
    tf = TrackedFinding(
        task_id='task-empty-cat',
        fingerprint=tracker_fp,
        category='general',
        severity='high',
        path=rf.path,
        line=rf.line,
        title=rf.summary,
        detail=rf.summary,
        attestations=[
            FindingAttestation(
                task_id='task-empty-cat',
                finding_id='f-empty-1',
                kind='falsification',
                stance=AttestationStance.CONFIRMED,
                backend='claude-code',
                cross_model=True,
                rationale='Verified race condition in app.py:42.',
            )
        ],
    )
    report = ReviewReport(
        task_id='task-empty-cat',
        verdict=ReviewVerdict.CONCERNS,
        passed=False,
        findings=[rf],
        finding_count=1,
        rounds_executed=1,
    )
    sarif = report_to_sarif(report, tracked_findings=[tf], tool_version='0.3.0')
    res = sarif['runs'][0]['results'][0]
    assert res['partialFingerprints']['amcFingerprint/v1'] == tracker_fp
    assert res['properties']['falsificationStance'] == 'confirmed'
    assert res['properties']['falsificationBackend'] == 'claude-code'

