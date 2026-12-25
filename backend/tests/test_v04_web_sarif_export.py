from fastapi.testclient import TestClient

from agent_mission_control.api import app as app_module
from agent_mission_control.core.db import Database
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import FindingAttestation, FindingStatus, ReviewResult, ReviewVerdict, Task, TrackedFinding
from agent_mission_control.services.sarif_exporter import SARIF_VERSION, task_to_sarif


def test_task_to_sarif_preserves_findings_attestations_and_locations(tmp_path):
    root = tmp_path / 'repo'
    root.mkdir()
    task = Task(id='t1', title='Review', repo_path=str(root), created_at=0, updated_at=0,
                uncovered_submodules=['vendor/sub'],
                latest_review_result=ReviewResult(verdict=ReviewVerdict.CONCERNS, summary='Needs fixes'))
    common = dict(task_id='t1', severity='high', category='Raw Category', path=str(root / 'src/a.py'), line=8)
    finding = TrackedFinding(**common, fingerprint='raw-fingerprint', title='Bug', status=FindingStatus.PERSISTENT,
        attestations=[
            FindingAttestation(task_id='t1', finding_id='f1', kind='independent_review', backend='codex'),
            FindingAttestation(task_id='t1', finding_id='f1', kind='independent_review', backend='claude'),
            FindingAttestation(task_id='t1', finding_id='f1', kind='falsification', backend='verify', stance='confirmed'),
        ])
    dismissed = TrackedFinding(**{**common, 'fingerprint': 'dismissed-fp'}, title='Dismissed', user_status=FindingStatus.DISMISSED)
    doc = task_to_sarif(task, [finding, dismissed])
    run = doc['runs'][0]
    assert doc['version'] == SARIF_VERSION
    result = run['results'][0]
    assert result['properties']['status'] == 'persistent'
    assert result['properties']['category'] == 'Raw Category'
    assert result['partialFingerprints']['amcFingerprint/v1'] == 'raw-fingerprint'
    assert result['properties']['consensus'] == '2/2'
    assert result['properties']['falsificationStance'] == 'confirmed'
    assert result['locations'][0]['physicalLocation']['artifactLocation']['uri'] == 'src/a.py'
    assert run['results'][1]['suppressions'] == [{'kind': 'external', 'status': 'accepted', 'justification': 'Dismissed by reviewer in Mission Control'}]
    assert run['invocations'][0]['toolConfigurationNotifications'][0]['properties']['uncoveredSubmodules'] == ['vendor/sub']
    assert run['properties']['verdict'] == 'concerns' and run['properties']['summary'] == 'Needs fixes'


def test_task_sarif_export_route(monkeypatch, tmp_path):
    db = Database(str(tmp_path / 'db.sqlite'))
    mission = MissionEngine(db)
    task = mission.create_task(title='Export', repo_path=str(tmp_path))
    monkeypatch.setattr(app_module, 'engine', mission)
    client = TestClient(app_module.app)
    headers = {'host': '127.0.0.1:8000'}
    response = client.get(f'/api/tasks/{task.id}/export/sarif', headers=headers)
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('application/sarif+json')
    assert response.json()['version'] == SARIF_VERSION
    download = client.get(f'/api/tasks/{task.id}/export/sarif?download=1', headers=headers)
    assert download.headers['content-disposition'] == f'attachment; filename="amc-{task.id}.sarif.json"'
    assert client.get('/api/tasks/missing/export/sarif', headers=headers).status_code == 404
    db.close()
