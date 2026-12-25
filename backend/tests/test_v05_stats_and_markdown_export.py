from __future__ import annotations

import json
import re
import sys

import pytest
from fastapi.testclient import TestClient

from agent_mission_control.api import app as app_module
from agent_mission_control.core.db import Database
from agent_mission_control.core.models import (
    FindingAttestation, FindingStatus, ReviewResult, ReviewVerdict, Run, Task,
    TaskStatus, TrackedFinding,
)
from agent_mission_control.services.markdown_exporter import task_to_markdown
from agent_mission_control.services.stats_service import compute_review_stats


def _task(db, *, task_id, repo, verdict='concerns', status='completed', source='local'):
    task = Task(
        id=task_id, title=f'Task {task_id}', repo_path=str(repo), source_type=source,
        backend='codex', status=TaskStatus(status), created_at=1, updated_at=2,
        latest_review_result=ReviewResult(verdict=ReviewVerdict(verdict), summary='Summary'),
    )
    db.save_task(task)
    return task


def _finding(task_id, finding_id, status='new', severity='high', **kwargs):
    return TrackedFinding(
        id=finding_id, task_id=task_id, fingerprint=f'fp-{finding_id}', severity=severity,
        title=kwargs.pop('title', finding_id), path=kwargs.pop('path', 'src/a.py'),
        status=FindingStatus(status), **kwargs,
    )


def test_stats_empty_database_has_stable_empty_shape(tmp_path):
    db = Database(str(tmp_path / 'empty.sqlite'))
    try:
        stats = compute_review_stats(db)
        assert stats['scope'] == {'repo_path': None, 'tasks_analyzed': 0}
        assert stats['tasks']['total'] == stats['rounds']['total'] == stats['findings']['total'] == 0
        assert stats['rounds']['avg_duration_sec'] is None
        assert stats['verification']['confirmed_rate'] is None
        assert stats['verification']['falsification_by_stance'] == {
            'confirmed': 0, 'disputed': 0, 'uncertain': 0,
        }
    finally:
        db.close()


def test_stats_filter_rounds_findings_falsification_and_jury(tmp_path):
    repo = tmp_path / 'repo'
    other = tmp_path / 'elsewhere'
    repo.mkdir()
    other.mkdir()
    db = Database(str(tmp_path / 'stats.sqlite'))
    try:
        first = _task(db, task_id='one', repo=repo)
        second = _task(db, task_id='two', repo=repo / '.')
        _task(db, task_id='three', repo=other, verdict='clear', source='pull_request')
        db.save_run(Run(task_id=first.id, backend='codex', status='completed', started_at=10, ended_at=14))
        db.save_run(Run(task_id=first.id, backend='claude-code', status='completed', started_at=15, ended_at=21))
        db.save_run(Run(task_id=first.id, backend='codex', status='failed', started_at=22, ended_at=30))
        db.save_run(Run(task_id=second.id, backend='opencode', status='completed', started_at=40, ended_at=44))

        statuses = ['new', 'persistent', 'likely_fixed', 'resolved', 'dismissed']
        findings = [_finding(first.id, f'f{i}', status=status, severity=('critical' if i == 0 else 'low'))
                    for i, status in enumerate(statuses)]
        findings.append(_finding(second.id, 'jury', status='persistent'))
        db.save_findings(findings)
        attestations = [
            FindingAttestation(task_id=first.id, finding_id='f0', stance='confirmed', backend='verifier'),
            FindingAttestation(task_id=first.id, finding_id='f1', stance='disputed', backend='verifier'),
            FindingAttestation(task_id=first.id, finding_id='f2', stance='confirmed', backend='verifier'),
            FindingAttestation(task_id=first.id, finding_id='f3', stance='uncertain', backend='verifier'),
            FindingAttestation(task_id=second.id, finding_id='jury', kind='independent_review', backend='codex'),
            FindingAttestation(task_id=second.id, finding_id='jury', kind='independent_review', backend='claude-code'),
            FindingAttestation(task_id=second.id, finding_id='jury-duplicate', kind='independent_review', backend='codex'),
            FindingAttestation(task_id=second.id, finding_id='jury-duplicate', kind='independent_review', backend='codex'),
        ]
        db.save_finding(_finding(second.id, 'jury-duplicate', status='persistent'))
        db.save_attestations(attestations)

        stats = compute_review_stats(db, repo_path=str(repo / '.'))
        assert stats['scope'] == {'repo_path': str(repo.resolve()), 'tasks_analyzed': 2}
        assert stats['tasks']['by_status'] == {'completed': 2}
        assert stats['tasks']['by_source_type'] == {'local': 2}
        assert stats['tasks']['by_verdict'] == {'concerns': 2}
        assert stats['rounds'] == {
            'total': 4, 'completed': 3, 'failed': 1, 'avg_duration_sec': 14 / 3,
            'by_backend': {'claude-code': 1, 'codex': 2, 'opencode': 1},
        }
        assert stats['findings']['total'] == 7
        assert stats['findings']['open'] == 5 and stats['findings']['closed'] == 2
        assert stats['findings']['by_status'] == {
            'dismissed': 1, 'likely_fixed': 1, 'new': 1, 'persistent': 3, 'resolved': 1,
        }
        assert stats['verification']['falsification_by_stance'] == {
            'confirmed': 2, 'disputed': 1, 'uncertain': 1,
        }
        assert stats['verification']['confirmed_rate'] == 0.5
        assert stats['verification']['disputed_rate'] == 0.25
        assert stats['verification']['blind_jury_consensus_findings'] == 1
        assert compute_review_stats(db, limit_tasks=1)['scope']['tasks_analyzed'] == 1
        assert compute_review_stats(db)['tasks']['total'] == 3
    finally:
        db.close()


def test_stats_api(monkeypatch, tmp_path):
    db = Database(str(tmp_path / 'api.sqlite'))
    mission = app_module.engine.__class__(db)
    _task(db, task_id='api-task', repo=tmp_path)
    monkeypatch.setattr(app_module, 'engine', mission)
    client = TestClient(app_module.app)
    response = client.get('/api/stats?repo_path=' + str(tmp_path), headers={'host': '127.0.0.1:8000'})
    assert response.status_code == 200
    assert response.json()['tasks']['total'] == 1
    assert response.json()['scope']['repo_path'] == str(tmp_path.resolve())
    db.close()


def test_amc_stats_text_and_json(isolated_config, monkeypatch, capsys, tmp_path):
    from agent_mission_control.cli import main
    from agent_mission_control.core.db import Database

    db_path = isolated_config / 'stats.sqlite'
    monkeypatch.setenv('AMC_DB_PATH', str(db_path))
    db = Database(str(db_path))
    inside = tmp_path / 'inside'
    outside = tmp_path / 'outside'
    inside.mkdir()
    outside.mkdir()
    _task(db, task_id='inside', repo=inside)
    _task(db, task_id='outside', repo=outside)
    db.close()
    monkeypatch.chdir(inside)
    monkeypatch.setattr(sys, 'argv', ['amc', 'stats'])
    main()
    assert 'Mission Control Review Statistics' in capsys.readouterr().out
    monkeypatch.setattr(sys, 'argv', ['amc', 'stats', '--repo', str(outside), '--json'])
    main()
    assert json.loads(capsys.readouterr().out)['scope']['tasks_analyzed'] == 1
    monkeypatch.setattr(sys, 'argv', ['amc', 'stats', '--here', '--json'])
    main()
    assert json.loads(capsys.readouterr().out)['scope']['repo_path'] == str(inside.resolve())
    monkeypatch.setattr(sys, 'argv', ['amc', 'stats', '--json'])
    main()
    output = capsys.readouterr().out
    assert json.loads(output)['tasks']['total'] == 2
    assert 'Mission Control Review Statistics' not in output
    monkeypatch.setattr(sys, 'argv', ['amc', 'stats', '--repo', str(outside), '--here'])
    with pytest.raises(SystemExit):
        main()


def test_task_to_markdown_formats_escaped_findings_attestations_and_warning(tmp_path):
    task = Task(
        id='task-1', title='Export', repo_path=str(tmp_path), backend='codex', model='model-x',
        created_at=0, updated_at=0, uncovered_submodules=['vendor/submodule'],
        latest_review_result=ReviewResult(verdict='concerns', summary='Summary line one\nline two'),
    )
    open_finding = _finding('task-1', 'f-open', title='Pipe | and newline\nsummary', detail='More | detail\nnext',
                            path='src/a|b.py', line=9, status='new')
    closed = _finding('task-1', 'f-closed', severity='critical', status='resolved', title='Closed')
    attestations = [
        FindingAttestation(task_id='task-1', finding_id='f-open', kind='independent_review', backend='codex'),
        FindingAttestation(task_id='task-1', finding_id='f-open', kind='independent_review', backend='claude-code'),
        FindingAttestation(task_id='task-1', finding_id='f-open', stance='confirmed', backend='verifier'),
    ]
    md = task_to_markdown(task, findings=[open_finding, closed], attestations=attestations,
                          runs=[
                              Run(task_id='task-1', backend='codex', model='old', round_index=1, started_at=0),
                              Run(task_id='task-1', backend='claude-code', model='m', round_index=1, started_at=0),
                          ])
    assert md.startswith('## Mission Control Review — CONCERNS')
    assert '> Warning:' in md and 'vendor/submodule' in md
    assert '| 2/2; confirmed |' in md
    assert 'Backend/Model: claude-code/m' in md
    assert r'src/a\|b.py:9' in md
    assert r'Pipe \| and newline<br>summary' in md
    assert md.index('| high |') < md.index('| critical |')
    assert '### Open Finding Details' in md and 'More \\| detail<br>next' in md
    assert '### Summary' in md and 'Summary line one\nline two' in md
    assert not re.search(r'[\U0001F000-\U0001FAFF]', md)


def test_markdown_export_route_inline_download_and_missing_task(monkeypatch, tmp_path):
    db = Database(str(tmp_path / 'export.sqlite'))
    mission = app_module.engine.__class__(db)
    task = _task(db, task_id='export-1', repo=tmp_path)
    monkeypatch.setattr(app_module, 'engine', mission)
    client = TestClient(app_module.app)
    headers = {'host': '127.0.0.1:8000'}
    inline = client.get(f'/api/tasks/{task.id}/export/markdown', headers=headers)
    assert inline.status_code == 200
    assert inline.headers['content-type'].startswith('text/markdown')
    assert inline.headers.get('content-disposition') is None
    assert '## Mission Control Review — CONCERNS' in inline.text
    download = client.get(f'/api/tasks/{task.id}/export/markdown?download=1', headers=headers)
    assert download.headers['content-disposition'] == f'attachment; filename="amc-review-{task.id}.md"'
    assert client.get('/api/tasks/missing/export/markdown', headers=headers).status_code == 404
    db.close()


def test_cross_revision_independent_reviews_are_not_counted_as_jury_consensus(tmp_path):
    db = Database(str(tmp_path / 'revs.sqlite'))
    task = _task(db, task_id='t-rev', repo=tmp_path)
    finding = _finding(task.id, 'f-rev', severity='high', status='persistent', title='Cross-round finding')
    db.save_findings([finding], task_id=task.id, synced_round=2)
    db.save_attestations([
        FindingAttestation(
            task_id=task.id, finding_id='f-rev', kind='independent_review',
            backend='codex', review_revision='sha-round-1',
        ),
        FindingAttestation(
            task_id=task.id, finding_id='f-rev', kind='independent_review',
            backend='claude-code', review_revision='sha-round-2',
        ),
    ])
    stats = compute_review_stats(db)
    assert stats['verification']['blind_jury_consensus_findings'] == 0
    md = task_to_markdown(task, findings=db.list_findings(task.id), attestations=db.list_attestations(task.id))
    assert '| 1/2 |' in md and '| 2/2 |' not in md
    db.close()
