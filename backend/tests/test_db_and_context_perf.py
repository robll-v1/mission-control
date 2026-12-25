"""Performance, query-plan, noise-budgeting, and robustness tests for core DB, context, and execution."""
from __future__ import annotations

import asyncio
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_mission_control.core import context_compiler as cc_mod
from agent_mission_control.core import proc as proc_mod
from agent_mission_control.core.context_compiler import ContextCompiler
from agent_mission_control.core.db import SCHEMA_VERSION, Database
from agent_mission_control.core.event_bus import EventBus
from agent_mission_control.core.models import (
    AttestationStance,
    CheckRun,
    Event,
    EventLevel,
    FindingAttestation,
    FindingStatus,
    Run,
    Task,
    TrackedFinding,
)
from agent_mission_control.services.artifact_store import ArtifactStore
from agent_mission_control.services.stats_service import compute_review_stats


def _explain(db: Database, sql: str, params: tuple = ()) -> list[str]:
    with db.locked():
        rows = db.conn.execute(f'EXPLAIN QUERY PLAN {sql}', params).fetchall()
    return [str(row['detail']) for row in rows]


def _seed_large_db(db: Database, repo_path: str, *, num_tasks: int = 100) -> list[Task]:
    tasks: list[Task] = []
    with db.immediate_transaction():
        for i in range(num_tasks):
            tid = f'task_{i:03d}'
            task = Task(
                id=tid,
                title=f'Review task {i}',
                repo_path=repo_path,
                created_at=1000.0 + i,
                updated_at=1000.0 + i,
            )
            db.save_task(task)
            tasks.append(task)
            for r in range(3):
                db.save_run(
                    Run(
                        id=f'run_{i:03d}_{r}',
                        task_id=tid,
                        backend='codex' if r % 2 == 0 else 'claude-code',
                        round_index=r + 1,
                        status='completed',
                        started_at=1000.0 + r * 10,
                        ended_at=1005.0 + r * 10,
                    )
                )
            for c in range(2):
                db.save_check_run(
                    CheckRun(
                        id=f'chk_{i:03d}_{c}',
                        task_id=tid,
                        name=f'check_{c}',
                        command='true',
                        status='passed',
                    )
                )
            findings = [
                TrackedFinding(
                    id=f'f_{i:03d}_{j}',
                    task_id=tid,
                    fingerprint=f'fp_{i}_{j}',
                    severity=('critical', 'high', 'medium', 'low')[j % 4],
                    path=f'src/mod_{j}.py',
                    line=j + 1,
                    title=f'Finding {j}',
                    first_round=1,
                    last_round=2,
                    status=FindingStatus.NEW if j % 2 == 0 else FindingStatus.RESOLVED,
                    system_status=FindingStatus.NEW,
                    created_at=1000.0 + j,
                    updated_at=1000.0 + j,
                )
                for j in range(10)
            ]
            db.save_findings(findings, task_id=tid, synced_round=2)
            atts = [
                FindingAttestation(
                    id=f'a_{i:03d}_{j}',
                    task_id=tid,
                    finding_id=f'f_{i:03d}_{j}',
                    kind='falsification',
                    stance=AttestationStance.CONFIRMED if j % 2 == 0 else AttestationStance.DISPUTED,
                    backend='claude-code',
                    created_at=1000.0 + j,
                )
                for j in range(10)
            ]
            db.save_attestations(atts)

            ev_rows = []
            for s in range(1, 51):
                ev = Event(
                    id=f'ev_{i:03d}_{s}',
                    task_id=tid,
                    run_id=f'run_{i:03d}_{s % 3}',
                    seq=s,
                    ts=1000.0 + s,
                    kind='agent.text',
                    level=EventLevel.INFO,
                    payload={'n': s},
                )
                ev_rows.append((ev.id, ev.task_id, ev.run_id, ev.seq, ev.model_dump_json()))
            db.conn.executemany(
                'INSERT INTO events (id, task_id, run_id, seq, data) VALUES (?, ?, ?, ?, ?)',
                ev_rows,
            )
            db.conn.execute(
                'INSERT INTO task_event_seq (task_id, last_seq) VALUES (?, ?)',
                (tid, 50),
            )
    return tasks


# ---------------------------------------------------------------------------
# 1. SQLite query plans, pragmas, backwards-compatible index upgrades & speed
# ---------------------------------------------------------------------------


def test_sqlite_hot_queries_use_indexes_without_scans_or_temp_sorts(tmp_path):
    db = Database(str(tmp_path / 'plans.db'))
    try:
        _seed_large_db(db, str(tmp_path), num_tasks=20)

        expected_indexed = {
            'list_runs': (
                'SELECT data FROM runs WHERE task_id = ? ORDER BY rowid ASC',
                ('task_005',),
                'idx_runs_task_id',
            ),
            'count_runs': (
                'SELECT COUNT(*) FROM runs WHERE task_id = ?',
                ('task_005',),
                'idx_runs_task_id',
            ),
            'list_check_runs': (
                'SELECT data FROM check_runs WHERE task_id = ?',
                ('task_005',),
                'idx_check_runs_task_id',
            ),
            'list_findings': (
                'SELECT * FROM findings WHERE task_id = ? ORDER BY created_at ASC, id ASC',
                ('task_005',),
                'idx_findings_task_created',
            ),
            'max_finding_round': (
                'SELECT MAX(last_round) FROM findings WHERE task_id = ?',
                ('task_005',),
                'idx_findings_task_last_round',
            ),
            'list_attestations_task': (
                'SELECT * FROM finding_attestations WHERE task_id = ? ORDER BY created_at ASC, rowid ASC',
                ('task_005',),
                'idx_finding_attestations_task_created',
            ),
            'list_attestations_finding': (
                'SELECT * FROM finding_attestations WHERE task_id = ? AND finding_id = ? ORDER BY created_at ASC, rowid ASC',
                ('task_005', 'f_005_0'),
                'idx_finding_attestations_task_finding',
            ),
            'list_attestations_by_tasks': (
                'SELECT * FROM finding_attestations WHERE task_id IN (?, ?) ORDER BY task_id ASC, created_at ASC, rowid ASC',
                ('task_005', 'task_006'),
                'idx_finding_attestations_task_created',
            ),
            'list_events': (
                'SELECT data FROM events WHERE task_id = ? ORDER BY seq ASC, rowid ASC',
                ('task_005',),
                'idx_events_task_seq',
            ),
            'list_events_after': (
                'SELECT data FROM events WHERE task_id = ? AND seq > ? ORDER BY seq ASC, rowid ASC',
                ('task_005', 25),
                'idx_events_task_seq',
            ),
            'list_events_for_run': (
                'SELECT data FROM events WHERE task_id = ? AND run_id = ? ORDER BY seq ASC, rowid ASC',
                ('task_005', 'run_005_0'),
                'idx_events_task_run_seq',
            ),
            'cleanup_expired_leases': (
                'DELETE FROM task_leases WHERE updated_at < ?',
                (100.0,),
                'idx_task_leases_updated_at',
            ),
        }

        for name, (sql, params, expected_idx) in expected_indexed.items():
            plan = _explain(db, sql, params)
            joined = ' | '.join(plan)
            assert 'SCAN ' not in joined, f'{name} unexpectedly did a table SCAN: {plan}'
            assert 'TEMP B-TREE' not in joined, f'{name} unexpectedly used TEMP B-TREE: {plan}'
            assert expected_idx in joined, f'{name} did not use {expected_idx}: {plan}'

        # Verify tuned pragmas on on-disk DB
        with db.locked():
            assert str(db.conn.execute('PRAGMA journal_mode').fetchone()[0]).lower() == 'wal'
            assert int(db.conn.execute('PRAGMA foreign_keys').fetchone()[0]) == 1
            assert int(db.conn.execute('PRAGMA busy_timeout').fetchone()[0]) >= 30000
            assert int(db.conn.execute('PRAGMA temp_store').fetchone()[0]) == 2  # MEMORY
            assert int(db.conn.execute('PRAGMA cache_size').fetchone()[0]) <= -16384
    finally:
        db.close()


def test_existing_v4_db_gets_composite_indexes_idempotently_without_backup(tmp_path):
    """Opening an existing v4 DB missing the new indexes must add them safely in-place."""
    db_file = tmp_path / 'existing_v4.db'
    conn = sqlite3.connect(db_file)
    conn.executescript(
        '''
        CREATE TABLE tasks (id TEXT PRIMARY KEY, data TEXT NOT NULL);
        CREATE TABLE runs (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, data TEXT NOT NULL);
        CREATE TABLE events (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, run_id TEXT, seq INTEGER NOT NULL, data TEXT NOT NULL);
        CREATE TABLE check_runs (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, data TEXT NOT NULL);
        CREATE TABLE findings (
          id TEXT PRIMARY KEY, task_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
          category TEXT NOT NULL DEFAULT '', severity TEXT NOT NULL, path TEXT, line INTEGER,
          title TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', first_round INTEGER NOT NULL,
          last_round INTEGER NOT NULL, status TEXT NOT NULL, system_status TEXT NOT NULL,
          user_status TEXT, location_changed INTEGER NOT NULL DEFAULT 0,
          reopened INTEGER NOT NULL DEFAULT 0, mentioned_after_dismiss INTEGER NOT NULL DEFAULT 0,
          previous_path TEXT, previous_line INTEGER, created_at REAL NOT NULL, updated_at REAL NOT NULL,
          UNIQUE(task_id, fingerprint)
        );
        CREATE TABLE finding_sync_state (task_id TEXT PRIMARY KEY, last_synced_round INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE task_event_seq (task_id TEXT PRIMARY KEY, last_seq INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE finding_attestations (
          id TEXT PRIMARY KEY, task_id TEXT NOT NULL, finding_id TEXT NOT NULL,
          kind TEXT NOT NULL DEFAULT 'falsification', stance TEXT NOT NULL, backend TEXT NOT NULL,
          model TEXT, reasoning TEXT, cross_model INTEGER NOT NULL DEFAULT 1,
          review_revision TEXT, rationale TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '',
          trigger_path TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL
        );
        CREATE TABLE task_leases (
          task_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, owner_pid INTEGER NOT NULL,
          reason TEXT NOT NULL, acquired_at REAL NOT NULL, updated_at REAL NOT NULL
        );
        PRAGMA user_version = 4;
        '''
    )
    conn.close()

    db = Database(str(db_file))
    try:
        assert db.schema_version() == SCHEMA_VERSION == 4
        assert db.last_backup_path is None
        with db.locked():
            indexes = {
                row['name']
                for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
            }
        expected = {
            'idx_runs_task_id',
            'idx_check_runs_task_id',
            'idx_findings_task_created',
            'idx_findings_task_status_severity',
            'idx_findings_task_last_round',
            'idx_events_task_seq',
            'idx_events_task_run_seq',
            'idx_finding_attestations_task_finding',
            'idx_finding_attestations_task_created',
            'idx_finding_attestations_task_kind_stance',
            'idx_task_leases_updated_at',
        }
        assert expected.issubset(indexes)
        assert 'idx_finding_attestations_task_finding_created' not in indexes
    finally:
        db.close()


def test_attestation_order_breaks_timestamp_ties_by_rowid_without_temp_btree(tmp_path):
    """Identical created_at timestamps (e.g. Windows 15.6ms clock tick ties) must preserve
    SQLite insertion order even with lexicographically inverted UUIDs, with zero temp B-tree."""
    db_file = tmp_path / 'attestation_tiebreak.db'
    # Seed a legacy v4 DB carrying the old `(task_id, created_at, id)` index to
    # also prove Database upgrades the index in-place without backup clutter.
    seed = sqlite3.connect(db_file)
    seed.executescript(
        '''
        CREATE TABLE tasks (id TEXT PRIMARY KEY, data TEXT NOT NULL);
        CREATE TABLE finding_attestations (
          id TEXT PRIMARY KEY, task_id TEXT NOT NULL, finding_id TEXT NOT NULL,
          kind TEXT NOT NULL DEFAULT 'falsification', stance TEXT NOT NULL, backend TEXT NOT NULL,
          model TEXT, reasoning TEXT, cross_model INTEGER NOT NULL DEFAULT 1,
          review_revision TEXT, rationale TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '',
          trigger_path TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL
        );
        CREATE INDEX idx_finding_attestations_task_created
          ON finding_attestations(task_id, created_at, id);
        CREATE INDEX idx_finding_attestations_task_finding_created
          ON finding_attestations(task_id, finding_id, created_at, id);
        PRAGMA user_version = 4;
        '''
    )
    seed.close()

    db = Database(str(db_file))
    try:
        assert db.last_backup_path is None
        with db.locked():
            idx_cols = [
                row['name']
                for row in db.conn.execute(
                    "PRAGMA index_info('idx_finding_attestations_task_created')"
                ).fetchall()
            ]
            assert idx_cols == ['task_id', 'created_at']

        task = Task(id='t_tie', title='Clock tie test', repo_path=str(tmp_path), created_at=100.0, updated_at=100.0)
        db.save_task(task)
        finding = TrackedFinding(
            id='f_tie',
            task_id=task.id,
            fingerprint='fp_tie',
            severity='medium',
            path='exec.py',
            line=1,
            title='Delete race',
            first_round=1,
            last_round=1,
            status=FindingStatus.NEW,
            system_status=FindingStatus.NEW,
            created_at=1700000000.0,
            updated_at=1700000000.0,
        )
        db.save_finding(finding)

        same_ts = 1700000000.125
        # Deliberately insert lexicographically LARGER UUID first (`ffff...`),
        # then SMALLER UUID second (`0000...`) with the exact same created_at float.
        db.save_attestations([
            FindingAttestation(
                id='ffffffffffff',
                task_id=task.id,
                finding_id=finding.id,
                kind='independent_review',
                stance=AttestationStance.CONFIRMED,
                backend='codex',
                created_at=same_ts,
            )
        ])
        db.save_attestations([
            FindingAttestation(
                id='000000000000',
                task_id=task.id,
                finding_id=finding.id,
                kind='falsification',
                stance=AttestationStance.DISPUTED,
                backend='claude-code',
                created_at=same_ts,
            )
        ])

        expected_order = [('ffffffffffff', 'independent_review'), ('000000000000', 'falsification')]
        assert [(a.id, a.kind) for a in db.list_attestations(task.id)] == expected_order
        assert [(a.id, a.kind) for a in db.list_attestations(task.id, finding_id=finding.id)] == expected_order

        got_finding = db.get_finding(task.id, finding.id)
        assert got_finding is not None
        assert [(a.id, a.kind) for a in got_finding.attestations] == expected_order

        listed_findings = db.list_findings(task.id)
        assert [(a.id, a.kind) for a in listed_findings[0].attestations] == expected_order

        batched = db.list_findings_by_tasks([task.id])
        assert [(a.id, a.kind) for a in batched[task.id][0].attestations] == expected_order

        # Verify EXPLAIN QUERY PLAN covers ORDER BY created_at ASC, rowid ASC with zero temp B-tree.
        for sql, params, expected_idx in (
            (
                'SELECT * FROM finding_attestations WHERE task_id = ? ORDER BY created_at ASC, rowid ASC',
                (task.id,),
                'idx_finding_attestations_task_created',
            ),
            (
                'SELECT * FROM finding_attestations WHERE task_id = ? AND finding_id = ? ORDER BY created_at ASC, rowid ASC',
                (task.id, finding.id),
                'idx_finding_attestations_task_finding',
            ),
            (
                'SELECT * FROM finding_attestations WHERE task_id IN (?, ?) ORDER BY task_id ASC, created_at ASC, rowid ASC',
                (task.id, 't_other'),
                'idx_finding_attestations_task_created',
            ),
        ):
            plan = _explain(db, sql, params)
            joined = ' | '.join(plan)
            assert 'SCAN ' not in joined, f'Unexpected table SCAN for {sql}: {plan}'
            assert 'TEMP B-TREE' not in joined, f'Unexpected TEMP B-TREE for {sql}: {plan}'
            assert expected_idx in joined, f'Expected {expected_idx} for {sql}: {plan}'
    finally:
        db.close()


def test_large_scale_sqlite_performance_and_batch_helpers(tmp_path):
    """100 tasks / 300 runs / 1,000 findings / 1,000 attestations / 5,000 events stay fast."""
    db = Database(str(tmp_path / 'scale.db'))
    try:
        tasks = _seed_large_db(db, str(tmp_path), num_tasks=100)
        task_ids = [t.id for t in tasks]

        t0 = time.perf_counter()
        runs_by_task = db.list_runs_by_tasks(task_ids)
        findings_by_task = db.list_findings_by_tasks(task_ids)
        sql_stats = db.get_finding_stats(task_ids)
        full_stats = compute_review_stats(db)
        run_events = db.list_events('task_050', run_id='run_050_1')
        tail_events = db.list_events_after('task_050', after_seq=40)
        single_run = db.get_run('run_050_2', task_id='task_050')
        run_count = db.count_runs('task_050')
        elapsed_sec = time.perf_counter() - t0

        assert len(runs_by_task) == 100 and all(len(v) == 3 for v in runs_by_task.values())
        assert len(findings_by_task) == 100 and sum(len(v) for v in findings_by_task.values()) == 1000
        assert sql_stats['total'] == 1000
        assert sql_stats['open'] == 500 and sql_stats['closed'] == 500
        assert sql_stats['total_attestations'] == 1000
        assert full_stats['findings']['total'] == 1000
        assert full_stats['rounds']['total'] == 300
        assert all(ev.run_id == 'run_050_1' for ev in run_events) and len(run_events) > 0
        assert [ev.seq for ev in tail_events] == list(range(41, 51))
        assert single_run is not None and single_run.round_index == 3
        assert run_count == 3
        assert elapsed_sec < 2.0, f'large-scale SQLite query batch took {elapsed_sec:.3f}s'

        # Verify fast JSON1 touch_task preserves task fields while bumping updated_at
        before = db.get_task('task_050')
        assert before is not None
        ev = db.append_event_auto_seq(
            task_id='task_050',
            kind='agent.text',
            payload={'text': 'hi'},
            run_id='run_050_2',
            touch_task=True,
            ts=99999.5,
        )
        assert ev.seq == 51
        after = db.get_task('task_050')
        assert after is not None
        assert after.updated_at == 99999.5
        assert after.title == before.title and after.repo_path == before.repo_path
    finally:
        db.close()


def test_cleanup_expired_leases_reclaims_ttl_and_dead_pids(tmp_path):
    db = Database(str(tmp_path / 'leases.db'))
    try:
        dead_proc = subprocess.Popen([sys.executable, '-c', 'pass'])
        dead_proc.wait(timeout=10)

        assert db.acquire_task_lease('t_live', 'owner_live', 'review') is True
        assert db.acquire_task_lease('t_stale', 'owner_stale', 'review') is True
        assert db.acquire_task_lease('t_dead', 'owner_dead', 'review', owner_pid=dead_proc.pid) is True

        with db.locked():
            db.conn.execute(
                'UPDATE task_leases SET updated_at = ? WHERE task_id = ?',
                (time.time() - 3600.0, 't_stale'),
            )
            db.conn.commit()

        removed = db.cleanup_expired_leases(stale_after_sec=60.0, reclaim_dead_pids=True)
        assert removed == 2
        assert db.get_task_lease('t_live') is not None
        assert db.get_task_lease('t_stale') is None
        assert db.get_task_lease('t_dead') is None
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 2. Context compiler: lockfile/noise deprioritization & git call reduction
# ---------------------------------------------------------------------------


def _init_git_repo_with_origin(repo: Path, *, origin_url: str = 'https://github.com/org/sample.git') -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-b', 'main'], cwd=repo, check=True, capture_output=True)
    subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, check=True, capture_output=True)
    subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=repo, check=True, capture_output=True)
    subprocess.run(['git', 'remote', 'add', 'origin', origin_url], cwd=repo, check=True, capture_output=True)
    (repo / 'src').mkdir(exist_ok=True)
    (repo / 'src' / 'auth.py').write_text(
        'def authenticate(token: str) -> bool:\n    return bool(token)\n', encoding='utf-8',
    )
    (repo / 'src' / 'db.py').write_text(
        'def query_user(user_id: str) -> dict:\n    return {"id": user_id}\n', encoding='utf-8',
    )
    (repo / 'src' / 'api.py').write_text(
        'def handle(req):\n    return req\n', encoding='utf-8',
    )
    (repo / 'package-lock.json').write_text('{"lockfileVersion": 3}\n', encoding='utf-8')
    (repo / 'go.sum').write_text('example.com/mod v1.0.0 h1:abc=\n', encoding='utf-8')
    (repo / 'static').mkdir(exist_ok=True)
    (repo / 'static' / 'bundle.min.js').write_text('!function(){console.log(1)}();\n', encoding='utf-8')
    (repo / '__snapshots__').mkdir(exist_ok=True)
    (repo / '__snapshots__' / 'ui.test.tsx.snap').write_text('// Jest Snapshot v1\n', encoding='utf-8')
    subprocess.run(['git', 'add', '.'], cwd=repo, check=True, capture_output=True)
    subprocess.run(['git', 'commit', '-m', 'initial commit'], cwd=repo, check=True, capture_output=True)


def test_context_compiler_deprioritizes_noise_files_and_preserves_source_under_tight_budget(
    tmp_path, isolated_config
):
    repo = tmp_path / 'repo'
    _init_git_repo_with_origin(repo)
    # Enforce a tight total patch budget so lockfile/minified/snapshot noise WOULD starve source code
    # if not deprioritized.
    (repo / '.amc.yaml').write_text(
        'context:\n'
        '  max_total_patch_chars: 1200\n'
        '  max_noise_patch_chars: 300\n'
        '  hunk_snippet_file_limit: 2\n',
        encoding='utf-8',
    )

    lock_lines = '\n'.join(
        f'+  "dep-{i}": {{"version": "1.0.{i}", "integrity": "sha512-{"x" * 50}"}},' for i in range(160)
    )
    min_lines = '+' + ('a=1;b=2;c=3;' * 300)
    snap_lines = '\n'.join(f'+  <div data-id="{i}">Snapshot line {i}</div>' for i in range(80))
    go_sum_lines = '\n'.join(f'+github.com/pkg/m{i} v1.0.{i} h1:deadbeef{i:04d}=' for i in range(60))

    diff_text = (
        'diff --git a/package-lock.json b/package-lock.json\n'
        '--- a/package-lock.json\n'
        '+++ b/package-lock.json\n'
        '@@ -1,1 +1,161 @@\n'
        ' {"lockfileVersion": 3}\n'
        f'{lock_lines}\n'
        'diff --git a/static/bundle.min.js b/static/bundle.min.js\n'
        '--- a/static/bundle.min.js\n'
        '+++ b/static/bundle.min.js\n'
        '@@ -1,1 +1,2 @@\n'
        ' !function(){console.log(1)}();\n'
        f'{min_lines}\n'
        'diff --git a/__snapshots__/ui.test.tsx.snap b/__snapshots__/ui.test.tsx.snap\n'
        '--- a/__snapshots__/ui.test.tsx.snap\n'
        '+++ b/__snapshots__/ui.test.tsx.snap\n'
        '@@ -1,1 +1,81 @@\n'
        ' // Jest Snapshot v1\n'
        f'{snap_lines}\n'
        'diff --git a/go.sum b/go.sum\n'
        '--- a/go.sum\n'
        '+++ b/go.sum\n'
        '@@ -1,1 +1,61 @@\n'
        ' example.com/mod v1.0.0 h1:abc=\n'
        f'{go_sum_lines}\n'
        'diff --git a/src/auth.py b/src/auth.py\n'
        '--- a/src/auth.py\n'
        '+++ b/src/auth.py\n'
        '@@ -1,2 +1,5 @@\n'
        ' def authenticate(token: str) -> bool:\n'
        '+    if not token or token == "debug-bypass":\n'
        '+        return False\n'
        '     return bool(token)\n'
        'diff --git a/src/db.py b/src/db.py\n'
        '--- a/src/db.py\n'
        '+++ b/src/db.py\n'
        '@@ -1,2 +1,4 @@\n'
        ' def query_user(user_id: str) -> dict:\n'
        '+    assert user_id.isalnum()\n'
        '     return {"id": user_id}\n'
    )

    artifacts = ArtifactStore(str(tmp_path / 'runtime'))
    compiler = ContextCompiler(artifacts)
    task = Task(
        id='t_budget',
        title='Harden auth and db validation',
        description='Check token validation and user query',
        source_type='local_diff',
        repo_path=str(repo),
        review_paths=[
            'package-lock.json',
            'static/bundle.min.js',
            '__snapshots__/ui.test.tsx.snap',
            'go.sum',
            'src/auth.py',
            'src/db.py',
            'src/api.py',
        ],
        created_at=1.0,
        updated_at=1.0,
    )
    artifacts.write_text(task.id, 'context/local_diff.patch', diff_text)

    compiled = compiler.compile_task(task, worktree_path=str(repo))
    patches = compiled.payload['review']['file_patches']
    by_path = {item['path']: item for item in patches}

    # 1. Real source files are placed FIRST, before any noise/lockfile diffs
    assert [item['path'] for item in patches[:2]] == ['src/auth.py', 'src/db.py']

    # 2. Real source files survived 100% untruncated under the tight budget
    assert by_path['src/auth.py']['truncated'] is False
    assert 'debug-bypass' in by_path['src/auth.py']['patch']
    assert by_path['src/db.py']['truncated'] is False
    assert 'user_id.isalnum()' in by_path['src/db.py']['patch']

    # 3. Noise files were deprioritized and summarized instead of starving context budget
    for noise_path, expected_reason in (
        ('package-lock.json', 'lockfile'),
        ('go.sum', 'lockfile'),
        ('static/bundle.min.js', 'minified'),
        ('__snapshots__/ui.test.tsx.snap', 'snapshot'),
    ):
        entry = by_path[noise_path]
        assert entry['deprioritized'] is True
        assert entry['noise_reason'] == expected_reason
        assert entry['truncated'] is True
        assert '[deprioritized ' in entry['patch']
        assert len(entry['patch']) < 300

    # 4. Hunk snippets belong exclusively to real source files (noise never steals snippet slots)
    snippet_paths = [s['path'] for s in compiled.payload['related_snippets']]
    assert snippet_paths == ['src/auth.py', 'src/db.py']

    # 5. Telemetry records deprioritized files and substantial saved chars
    budget = compiled.payload['context_budget']
    assert budget['deprioritized_file_count'] == 4
    assert budget['saved_patch_chars'] > 10000


def test_context_compiler_reduces_git_subprocess_spawns_and_reads_worktree_metadata(
    tmp_path, isolated_config
):
    repo = tmp_path / 'repo'
    _init_git_repo_with_origin(repo, origin_url='https://github.com/acme/widget.git')

    # Also test a linked git worktree (.git is a gitfile with commondir)
    wt = tmp_path / 'wt-branch'
    subprocess.run(
        ['git', '-C', str(repo), 'worktree', 'add', '-b', 'feat/perf', str(wt), 'HEAD'],
        check=True,
        capture_output=True,
    )

    artifacts = ArtifactStore(str(tmp_path / 'runtime'))
    compiler = ContextCompiler(artifacts)
    diff_text = (
        'diff --git a/src/auth.py b/src/auth.py\n'
        '--- a/src/auth.py\n'
        '+++ b/src/auth.py\n'
        '@@ -1,2 +1,3 @@\n'
        ' def authenticate(token: str) -> bool:\n'
        '+    # checked\n'
        '     return bool(token)\n'
    )

    for label, target_repo, expected_branch in (
        ('main-repo', repo, 'main'),
        ('worktree', wt, 'feat/perf'),
    ):
        task = Task(
            id=f't_git_{label}',
            title='Check auth',
            description='Verify auth logic',
            source_type='local_diff',
            repo_path=str(target_repo),
            review_paths=['src/auth.py', 'src/db.py', 'src/api.py'],
            created_at=1.0,
            updated_at=1.0,
        )
        artifacts.write_text(task.id, 'context/local_diff.patch', diff_text)

        git_calls: list[list[str]] = []
        orig_run_git = cc_mod.run_git

        def _counting_git(repo_path, args, **kw):
            git_calls.append(list(args))
            return orig_run_git(repo_path, args, **kw)

        with patch.object(cc_mod, 'run_git', side_effect=_counting_git):
            compiled = compiler.compile_task(task, worktree_path=str(target_repo))

        # Only `git log` should spawn (branch + remote.origin.url + candidate fast path need 0 spawns!)
        assert len(git_calls) == 1, f'{label} spawned redundant git calls: {git_calls}'
        assert git_calls[0][0] == 'log'
        assert compiled.payload['repo']['git_branch'] == expected_branch
        assert compiled.payload['repo']['remote_url'] == 'https://github.com/acme/widget.git'
        assert len(compiled.payload['repo']['recent_commits']) == 1

    # Non-git directory should spawn 0 git subprocesses
    plain_dir = tmp_path / 'not_a_repo'
    plain_dir.mkdir()
    (plain_dir / 'app.py').write_text('x = 1\n', encoding='utf-8')
    plain_task = Task(
        id='t_nogit',
        title='Plain dir',
        repo_path=str(plain_dir),
        source_type='local_diff',
        review_paths=['app.py'],
        created_at=1.0,
        updated_at=1.0,
    )
    plain_calls: list[list[str]] = []
    with patch.object(cc_mod, 'run_git', side_effect=lambda rp, args, **kw: plain_calls.append(list(args))):
        compiled_plain = compiler.compile_task(plain_task, worktree_path=str(plain_dir))
    assert plain_calls == []
    assert compiled_plain.payload['repo']['git_branch'] == ''
    assert compiled_plain.payload['repo']['recent_commits'] == []

    # Clean up linked worktree
    subprocess.run(['git', '-C', str(repo), 'worktree', 'remove', '--force', str(wt)], capture_output=True)


# ---------------------------------------------------------------------------
# 3. EventBus & proc.py edge-case regressions
# ---------------------------------------------------------------------------


def test_event_bus_unsubscribe_wakes_suspended_waiter_without_hanging():
    bus = EventBus(max_queue_size=4)

    async def scenario():
        sub = bus.subscribe('t_wake')

        async def close_later():
            await asyncio.sleep(0.02)
            bus.unsubscribe(sub)

        closer = asyncio.create_task(close_later())
        kind, ev = await asyncio.wait_for(sub.wait_next(), timeout=1.0)
        await closer
        return kind, ev

    kind, ev = asyncio.run(scenario())
    assert (kind, ev) == ('shutdown', None)
    assert bus.subscriber_count('t_wake') == 0


def test_proc_terminate_cleans_windows_job_even_after_leader_exited(monkeypatch):
    """If a Windows wrapper already exited (returncode != None) while a Job Object is still bound,
    terminate_process_tree must still terminate and close the Job Object instead of leaking it."""
    job_events: list[tuple[str, int]] = []

    class ExitedProc:
        pid = 70707
        returncode = 0
        _handle = 42

    monkeypatch.setattr(proc_mod.sys, 'platform', 'win32')
    monkeypatch.setattr(proc_mod, '_create_and_assign_windows_job', lambda _p: (555, None))
    monkeypatch.setattr(
        proc_mod,
        '_terminate_windows_job',
        lambda h: (job_events.append(('terminate', h)) or True),
    )
    monkeypatch.setattr(
        proc_mod,
        '_close_windows_job',
        lambda h: job_events.append(('close', h)),
    )

    fake = ExitedProc()
    proc_mod.register_managed_process(fake)  # type: ignore[arg-type]
    assert proc_mod._state_for_proc(fake).job_handle == 555  # type: ignore[arg-type]

    proc_mod.terminate_process_tree(fake, grace_sec=0.1)  # type: ignore[arg-type]

    assert job_events == [('terminate', 555), ('close', 555)]
    assert proc_mod._state_for_proc(fake).job_handle is None  # type: ignore[arg-type]


def test_run_managed_line_process_closes_pipes_on_cancelled_spawn(tmp_path):
    spawned_procs = []

    def on_spawn(proc):
        spawned_procs.append(proc)
        return True  # report cancelled right after spawn

    out, err, _rc, timed_out = proc_mod.run_managed_line_process(
        [sys.executable, '-c', 'import time; time.sleep(5)'],
        cwd=tmp_path,
        env=None,
        timeout_sec=5.0,
        is_cancelled=lambda: True,
        on_spawn=on_spawn,
    )
    assert out == '' and err == '' and timed_out is False
    assert len(spawned_procs) == 1
    proc = spawned_procs[0]
    assert proc.stdout is not None and proc.stdout.closed
    assert proc.stderr is not None and proc.stderr.closed
