"""Round 2 regressions for PR coverage, finding sync and cross-process SSE."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from email.message import Message
from pathlib import Path

import pytest

from agent_mission_control.api import routes_stream
from agent_mission_control.core import finding_tracker, github_ingest
from agent_mission_control.core.db import Database
from agent_mission_control.core.context_compiler import ContextCompiler
from agent_mission_control.core.event_bus import EventBus
from agent_mission_control.core.finding_tracker import DiffRevisionState, FindingTracker, _project_old_line, diff_modified_ranges
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import FindingStatus, ReviewFinding, ReviewResult, ReviewVerdict, Run, Task, TrackedFinding


def test_pull_request_file_list_paginates_101_files_and_marks_cap(monkeypatch):
    calls = []

    class Response:
        def __init__(self, data, link=''):
            self.data, self.headers = data, Message()
            if link:
                self.headers['Link'] = link
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self): return json.dumps(self.data).encode()

    def open_url(request, timeout):
        calls.append(request.full_url)
        if '/pulls/7/files' in request.full_url:
            page = int(request.full_url.split('page=')[-1])
            start = (page - 1) * 100
            return Response([{'filename': f'f{i}.py'} for i in range(start, min(start + 100, 101))],
                            '<https://api.github.com/repos/o/r/pulls/7/files?per_page=100&page=2>; rel="next"' if page == 1 else '')
        if '/pulls/7' in request.full_url:
            return Response({'changed_files': 101, 'title': 'many'})
        return Response([])

    monkeypatch.setattr(github_ingest.urllib.request, 'urlopen', open_url)
    payload = github_ingest.fetch_pull_request('https://github.com/o/r/pull/7')
    assert len(payload.files) == 101
    assert payload.total_changed_files == 101 and not payload.files_truncated
    assert payload.to_dict()['files_truncated'] is False
    assert payload.to_dict()['total_changed_files'] == 101
    assert len([url for url in calls if '/files?' in url]) == 2


def test_list_pagination_continues_after_link_page_and_reports_truncated_page(monkeypatch):
    calls = []
    class Response:
        def __init__(self, data, link=''):
            self.data, self.headers = data, Message()
            if link: self.headers['Link'] = link
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self): return json.dumps(self.data).encode()
    def open_url(request, timeout):
        calls.append(request.full_url)
        page = int(request.full_url.split('page=')[-1])
        start = (page - 1) * 100
        rows = [{'n': n} for n in range(start, start + (50 if page == 3 else 100))]
        link = "<https://api.github.com/list?per_page=100&page=2>; rel='next'" if page == 1 else ''
        return Response(rows, link)
    monkeypatch.setattr(github_ingest.urllib.request, 'urlopen', open_url)
    rows = github_ingest._get_json_list('https://api.github.com/list', limit=250)
    assert len(rows) == 250
    assert [int(url.split('page=')[-1]) for url in calls] == [1, 2, 3]
    assert all('per_page=100' in url for url in calls)
    rows, truncated = github_ingest._get_json_list('https://api.github.com/list', limit=50, return_truncated=True)
    assert len(rows) == 50 and truncated


def test_context_marks_incomplete_pull_request_file_coverage(tmp_path):
    task_dir = tmp_path / 'task'
    context_dir = task_dir / 'context'
    context_dir.mkdir(parents=True)
    (context_dir / 'pull_request.json').write_text(json.dumps({
        'files': [{'filename': 'a.py'}], 'files_truncated': True,
        'total_changed_files': 9, 'reviews': [], 'issue_comments': [], 'review_comments': [],
    }))
    class Artifacts:
        def task_dir(self, task_id): return task_dir
    compiler = ContextCompiler(Artifacts())
    review = compiler._pull_request_context('task')
    payload = {
        'task': {'title': 'PR', 'source_url': 'https://github.com/o/r/pull/1', 'backend': 'codex',
                 'description': '', 'review_focus': ''},
        'review': {**review, 'owner': 'o', 'repo': 'r', 'pr_number': 1, 'changed_files': ['a.py'],
                   'uncovered_submodules': []},
        'repo': {'path': '', 'worktree_path': None, 'git_branch': '', 'remote_url': ''},
        'candidate_files': [], 'related_snippets': [], 'artifacts': [], 'keywords': [],
    }
    rendered = ContextCompiler._render_markdown(payload)
    assert 'Coverage Warning (Pull Request Files)' in rendered
    assert 'Only 1 changed files are available in this context out of 9' in rendered


def test_project_old_line_accounts_for_insertions_and_modified_hunks():
    assert _project_old_line(150, [(10, 0, 10, 100)]) == 250
    assert _project_old_line(150, [(10, 2, 10, 4)]) == 152
    assert _project_old_line(10, [(10, 2, 10, 4)]) == 10


def test_shifted_duplicate_finding_matches_projected_location_first():
    incoming = ReviewFinding(severity='high', category='bug', path='a.py', line=250,
                             summary='same duplicate title')
    shifted = TrackedFinding(task_id='t', fingerprint='one', category='bug', severity='high', path='a.py',
                             line=150, title='same duplicate title', detail='', first_round=1, last_round=1,
                             status=FindingStatus.DISMISSED, system_status=FindingStatus.PERSISTENT,
                             user_status=FindingStatus.DISMISSED, created_at=1, updated_at=1)
    closer_raw = shifted.model_copy(update={'fingerprint': 'two', 'line': 200, 'user_status': None,
                                           'status': FindingStatus.PERSISTENT})
    state = DiffRevisionState(set(), set(), {}, {'a.py': [(1, 0, 1, 100)]}, True)
    assert FindingTracker._match_score(incoming, shifted, state) > FindingTracker._match_score(incoming, closer_raw, state)


def test_diff_body_header_looking_lines_do_not_create_phantom_file(monkeypatch, tmp_path):
    class Result:
        returncode = 0
    calls = iter([
        Result(), Result(),
    ])
    def run_text(args, **kwargs):
        result = next(calls)
        result.stdout = ('M\0real.py\0' if '--name-status' in args else
                         'diff --git a/real.py b/real.py\n--- a/real.py\n+++ b/real.py\n@@ -1,2 +1,2 @@\n-old\n-- a/phantom.py\n+@@ -50 +50 @@\n-new\n')
        return result
    monkeypatch.setattr(finding_tracker, 'run_text', run_text)
    state = diff_modified_ranges(str(tmp_path), 'old', 'new')
    assert set(state.hunks_by_path) == {'real.py'}
    assert state.hunks_by_path['real.py'] == [(1, 2, 1, 2)]


def test_two_connections_dismiss_survives_concurrent_round_sync(monkeypatch, tmp_path):
    db_path = tmp_path / 'shared.sqlite'
    web_db, sync_db = Database(str(db_path)), Database(str(db_path))
    mission = MissionEngine(web_db)
    task = mission.create_task(title='race', repo_path=str(tmp_path))
    original = TrackedFinding(task_id=task.id, fingerprint='same', category='bug', severity='high', path='a.py', line=10,
                              title='duplicate issue', detail='d', first_round=1, last_round=1,
                              status=FindingStatus.PERSISTENT, system_status=FindingStatus.PERSISTENT,
                              created_at=1, updated_at=1)
    web_db.save_findings([original], task_id=task.id, synced_round=1)
    run = Run(task_id=task.id, backend='codex', round_index=2, review_revision='rev2', status='completed',
              started_at=2, ended_at=3, review_result=ReviewResult(verdict=ReviewVerdict.CONCERNS, parse_mode='json', findings=[
                  ReviewFinding(severity='high', category='bug', path='a.py', line=10, summary='duplicate issue')]))
    task_loaded = web_db.get_task(task.id)
    entered, release = threading.Event(), threading.Event()
    def delayed_diff(*args):
        entered.set(); release.wait(5)
        return DiffRevisionState(set(), set(), {}, {}, True)
    monkeypatch.setattr(finding_tracker, 'diff_modified_ranges', delayed_diff)
    errors = []
    worker = threading.Thread(target=lambda: _sync_capture(sync_db, task_loaded, run, errors))
    worker.start()
    assert entered.wait(3)
    FindingTracker.set_user_status(db=web_db, task_id=task.id, finding_id=original.id, action='dismiss')
    release.set(); worker.join(5)
    try:
        assert not worker.is_alive() and not errors
        saved = sync_db.list_findings(task.id)[0]
        assert saved.user_status == FindingStatus.DISMISSED
        assert saved.status == FindingStatus.DISMISSED
    finally:
        web_db.close(); sync_db.close()


def test_immediate_transaction_rolls_back_nested_finding_save(tmp_path):
    db = Database(str(tmp_path / 'transaction.sqlite'))
    finding = TrackedFinding(task_id='task', fingerprint='fp', category='bug', severity='low', path='x.py', line=1,
                             title='title', detail='', first_round=1, last_round=1,
                             status=FindingStatus.NEW, system_status=FindingStatus.NEW, created_at=1, updated_at=1)
    try:
        with pytest.raises(RuntimeError):
            with db.immediate_transaction():
                db.save_findings([finding], task_id='task', synced_round=1)
                assert db.conn.in_transaction
                raise RuntimeError('force rollback')
        assert db.list_findings('task') == []
        assert db.get_synced_round('task') == 0
        with db.immediate_transaction():
            db.save_findings([finding], task_id='task', synced_round=1)
            assert db.conn.in_transaction
        assert len(db.list_findings('task')) == 1
    finally:
        db.close()


def _sync_capture(db, task, run, errors):
    try:
        FindingTracker._sync_single_round_locked(db=db, task=task, run=run, runs=[run])
    except BaseException as exc:
        errors.append(exc)


def test_sse_polls_database_for_other_engine_events(monkeypatch, tmp_path):
    db_a = Database(str(tmp_path / 'sse.sqlite'))
    db_b = Database(str(tmp_path / 'sse.sqlite'))
    engine_a, engine_b = MissionEngine(db_a), MissionEngine(db_b)
    task = engine_a.create_task(title='sse', repo_path=str(tmp_path))
    monkeypatch.setattr(routes_stream, 'CROSS_PROCESS_POLL_SEC', 0.02)
    monkeypatch.setattr(routes_stream, 'HEARTBEAT_INTERVAL_SEC', 0.1)

    class Request:
        async def is_disconnected(self):
            return False

    async def collect():
        resp = await routes_stream.stream_task(task.id, Request(), None, None, None, engine_a)
        chunks: list[str] = []
        received = asyncio.Event()

        async def publish():
            await asyncio.sleep(0.03)
            engine_b.append_event(task_id=task.id, kind='from.other.process', payload={'ok': True})
            try:
                await asyncio.wait_for(received.wait(), timeout=5.0)
            finally:
                engine_a.event_bus.close_all()

        pub = asyncio.create_task(publish())
        async for chunk in resp.body_iterator:
            text = chunk if isinstance(chunk, str) else chunk.decode()
            chunks.append(text)
            if 'from.other.process' in text:
                received.set()
        await pub
        return ''.join(chunks)

    try:
        data = asyncio.run(collect())
        assert 'from.other.process' in data
    finally:
        db_a.close()
        db_b.close()


def test_standalone_save_findings_commits_immediately_across_connections(tmp_path):
    """Independent review catch: standalone save_findings must commit when not inside immediate_transaction."""
    db_path = tmp_path / 'standalone.db'
    db_a = Database(str(db_path))
    db_b = Database(str(db_path))
    try:
        mission_a = MissionEngine(db_a)
        task = mission_a.create_task(title='commit check', repo_path=str(tmp_path), source_type='local_diff')
        finding = TrackedFinding(
            id='f-standalone',
            task_id=task.id,
            fingerprint='fp-standalone',
            category='bug',
            severity='high',
            path='a.py',
            line=1,
            title='Visible across connections',
            detail='Visible across connections',
        )
        db_a.save_findings([finding], task_id=task.id, synced_round=1)
        assert db_a.conn.in_transaction is False
        seen = db_b.list_findings(task.id)
        assert [f.id for f in seen] == ['f-standalone']
    finally:
        db_a.close()
        db_b.close()
