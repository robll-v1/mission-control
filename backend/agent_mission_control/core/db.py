from __future__ import annotations

import ctypes
import json
import os
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable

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

SCHEMA_VERSION = 4
_SEVERITY_RANK = {'critical': 0, 'high': 1, 'medium': 2, 'low': 3}
_CLOSED_STATUSES = {FindingStatus.RESOLVED, FindingStatus.DISMISSED}
_STATUS_RANK = {
    FindingStatus.NEW: 0,
    FindingStatus.PERSISTENT: 1,
    FindingStatus.UNVERIFIED: 2,
    FindingStatus.LIKELY_FIXED: 3,
    FindingStatus.RESOLVED: 4,
    FindingStatus.DISMISSED: 5,
}


_WIN32_KERNEL32 = None


def _get_win32_kernel32():
    """Return a private kernel32 WinDLL instance with explicit 64-bit-safe HANDLE signatures."""
    global _WIN32_KERNEL32
    if _WIN32_KERNEL32 is not None:
        return _WIN32_KERNEL32
    from ctypes import wintypes

    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    _WIN32_KERNEL32 = k32
    return k32


def _is_pid_alive(pid: int) -> bool:
    """Return True if an OS process with ``pid`` currently exists (POSIX + Windows)."""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == 'win32':
        if not hasattr(ctypes, 'WinDLL'):
            return True
        from ctypes import wintypes

        k32 = _get_win32_kernel32()
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return int(ctypes.get_last_error()) == ERROR_ACCESS_DENIED
        try:
            exit_code = wintypes.DWORD(0)
            if not k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                # Indeterminate query on an opened handle: treat conservatively as alive.
                return True
            return int(exit_code.value) == STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class Database:
    """SQLite-backed store, safe to share across threads.

    One connection is shared by the FastAPI request threadpool, the SSE event
    generator, the review worker, and the validation worker.
    ``check_same_thread=False`` only disables Python's *ownership check* — it
    does not make concurrent use safe, and ``sqlite3.threadsafety == 3`` does
    not either: that covers the C library, while ``Connection.execute()`` is a
    Python-level convenience that creates a cursor and steps it as separate
    operations. Interleaving those across threads yields
    ``InterfaceError: bad parameter or other API misuse`` and rows returned with
    the wrong column count (``IndexError: tuple index out of range``).

    Every statement below therefore runs under ``_lock``, which also keeps each
    write paired with its ``commit()``. An ``RLock`` is used so a method may
    safely call another one in future without deadlocking.
    """

    def __init__(self, path: str):
        self.path = Path(path)
        self._is_memory = str(path) == ':memory:'
        if not self._is_memory:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(
            str(path) if self._is_memory else self.path,
            timeout=30.0,
            check_same_thread=False,
        )
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._sp_counter = 0
        self._has_json1 = False
        self.last_backup_path: Path | None = None
        try:
            self._configure_connection_locked()
            self._init_schema()
        except BaseException:
            try:
                self.conn.close()
            except Exception:
                pass
            raise

    def _configure_connection_locked(self) -> None:
        """Apply safe SQLite performance and integrity pragmas for this connection."""
        self.conn.execute('PRAGMA busy_timeout = 30000')
        self.conn.execute('PRAGMA foreign_keys = ON')
        self.conn.execute('PRAGMA temp_store = MEMORY')
        self.conn.execute('PRAGMA cache_size = -16384')
        try:
            row = self.conn.execute("SELECT json_set('{}', '$.a', 1)").fetchone()
            self._has_json1 = row is not None and row[0] == '{"a":1}'
        except sqlite3.Error:
            self._has_json1 = False

    def _enable_wal_locked(self) -> None:
        """Switch on-disk databases to WAL + NORMAL synchronous mode safely."""
        if self._is_memory:
            return
        try:
            mode_row = self.conn.execute('PRAGMA journal_mode = WAL').fetchone()
            if mode_row is not None and str(mode_row[0]).lower() == 'wal':
                self.conn.execute('PRAGMA synchronous = NORMAL')
        except sqlite3.OperationalError:
            # Read-only or network filesystems that reject WAL keep SQLite defaults.
            pass

    @contextmanager
    def _write_tx(self, *, immediate: bool = False):
        """Run a write unit atomically without prematurely committing outer transactions.

        Uses a unique SAVEPOINT when called inside an active outer transaction
        (e.g. ``immediate_transaction()``), and rolls back cleanly on any
        ``BaseException`` so locks and transactions are never leaked.
        """
        with self._lock:
            nested = self.conn.in_transaction
            sp_name: str | None = None
            if nested:
                self._sp_counter += 1
                sp_name = f'amc_sp_{self._sp_counter}'
                self.conn.execute(f'SAVEPOINT {sp_name}')
            elif immediate:
                self.conn.execute('BEGIN IMMEDIATE')
            try:
                yield
                if sp_name is not None:
                    self.conn.execute(f'RELEASE SAVEPOINT {sp_name}')
                else:
                    self.conn.commit()
            except BaseException:
                try:
                    if sp_name is not None:
                        self.conn.execute(f'ROLLBACK TO SAVEPOINT {sp_name}')
                        self.conn.execute(f'RELEASE SAVEPOINT {sp_name}')
                    elif self.conn.in_transaction:
                        self.conn.rollback()
                except Exception:
                    pass
                raise

    def close(self) -> None:
        """Close the underlying connection. Safe to call more than once."""
        with self._lock:
            self.conn.close()

    @contextmanager
    def locked(self):
        """Serialize a read-modify-write operation on this shared connection."""
        with self._lock:
            yield

    @contextmanager
    def immediate_transaction(self):
        """Hold a write transaction across a short read-modify-write operation."""
        with self._lock:
            outer = self.conn.in_transaction
            if not outer:
                self.conn.execute('BEGIN IMMEDIATE')
            try:
                yield
                if not outer:
                    self.conn.commit()
            except BaseException:
                if not outer:
                    self.conn.rollback()
                raise

    def schema_version(self) -> int:
        with self._lock:
            row = self.conn.execute('PRAGMA user_version').fetchone()
            return int(row[0]) if row else 0

    def generated_paths(self) -> list[Path]:
        """Return all on-disk SQLite files (main, WAL/journal/SHM, and migration backups)."""
        if self._is_memory:
            return []
        paths: list[Path] = [
            self.path,
            Path(f'{self.path}-journal'),
            Path(f'{self.path}-wal'),
            Path(f'{self.path}-shm'),
        ]
        if self.path.parent.exists():
            paths.extend(sorted(self.path.parent.glob(f'{self.path.name}.bak*')))
        if self.last_backup_path is not None and self.last_backup_path not in paths:
            paths.append(self.last_backup_path)
        return paths

    def _init_schema(self) -> None:
        with self._lock:
            self._init_schema_locked()

    def _backup_before_migration_locked(self, old_version: int) -> Path | None:
        """Create a consistent SQLite backup file before upgrading an existing DB."""
        if self._is_memory:
            return None
        if not self.path.exists() or self.path.stat().st_size == 0:
            return None
        stamp = time.strftime('%Y%m%d-%H%M%S', time.gmtime())
        candidate = self.path.with_name(f'{self.path.name}.bak.v{old_version}.{stamp}')
        suffix = 1
        while candidate.exists():
            candidate = self.path.with_name(f'{self.path.name}.bak.v{old_version}.{stamp}.{suffix}')
            suffix += 1
        dst = sqlite3.connect(candidate)
        try:
            self.conn.backup(dst)
        finally:
            dst.close()
        self.last_backup_path = candidate
        return candidate

    def _init_schema_locked(self) -> None:
        existing_tables = {
            row['name']
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        current_version = int(self.conn.execute('PRAGMA user_version').fetchone()[0])

        # Only snapshot a pre-migration backup when upgrading an existing DB
        # with prior tables (avoid creating clutter on brand-new databases).
        if existing_tables and current_version < SCHEMA_VERSION:
            self._backup_before_migration_locked(current_version)

        # Enable WAL after any pre-migration backup so the snapshot captures
        # untouched prior state and subsequent schema/index setup runs in WAL.
        self._enable_wal_locked()

        try:
            self._apply_schema_locked(current_version)
        except BaseException:
            try:
                if self.conn.in_transaction:
                    self.conn.rollback()
            except Exception:
                pass
            raise

    def _apply_schema_locked(self, current_version: int) -> None:
        # Base tables (v1) + first-class findings table (v2) are idempotent.
        # Use BEGIN IMMEDIATE so concurrent startup across processes honors busy_timeout
        # instead of failing with SQLITE_BUSY on a deferred read->write upgrade.
        self.conn.execute('BEGIN IMMEDIATE')
        self.conn.execute(
            '''
            CREATE TABLE IF NOT EXISTS tasks (
              id TEXT PRIMARY KEY,
              data TEXT NOT NULL
            )
            '''
        )
        self.conn.execute(
            '''
            CREATE TABLE IF NOT EXISTS runs (
              id TEXT PRIMARY KEY,
              task_id TEXT NOT NULL,
              data TEXT NOT NULL
            )
            '''
        )
        self.conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_runs_task_id ON runs(task_id)'
        )
        self.conn.execute(
            '''
            CREATE TABLE IF NOT EXISTS events (
              id TEXT PRIMARY KEY,
              task_id TEXT NOT NULL,
              run_id TEXT,
              seq INTEGER NOT NULL,
              data TEXT NOT NULL
            )
            '''
        )
        self.conn.execute(
            '''
            CREATE TABLE IF NOT EXISTS check_runs (
              id TEXT PRIMARY KEY,
              task_id TEXT NOT NULL,
              data TEXT NOT NULL
            )
            '''
        )
        self.conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_check_runs_task_id ON check_runs(task_id)'
        )
        self.conn.execute(
            '''
            CREATE TABLE IF NOT EXISTS findings (
              id TEXT PRIMARY KEY,
              task_id TEXT NOT NULL,
              fingerprint TEXT NOT NULL,
              category TEXT NOT NULL DEFAULT '',
              severity TEXT NOT NULL,
              path TEXT,
              line INTEGER,
              title TEXT NOT NULL,
              detail TEXT NOT NULL DEFAULT '',
              first_round INTEGER NOT NULL,
              last_round INTEGER NOT NULL,
              status TEXT NOT NULL,
              system_status TEXT NOT NULL,
              user_status TEXT,
              location_changed INTEGER NOT NULL DEFAULT 0,
              reopened INTEGER NOT NULL DEFAULT 0,
              mentioned_after_dismiss INTEGER NOT NULL DEFAULT 0,
              previous_path TEXT,
              previous_line INTEGER,
              created_at REAL NOT NULL,
              updated_at REAL NOT NULL,
              UNIQUE(task_id, fingerprint)
            )
            '''
        )
        self.conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_findings_task_id ON findings(task_id)'
        )
        self.conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_findings_task_created ON findings(task_id, created_at, id)'
        )
        self.conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_findings_task_status_severity ON findings(task_id, status, severity)'
        )
        self.conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_findings_task_last_round ON findings(task_id, last_round)'
        )
        self.conn.execute(
            '''
            CREATE TABLE IF NOT EXISTS finding_sync_state (
              task_id TEXT PRIMARY KEY,
              last_synced_round INTEGER NOT NULL DEFAULT 0
            )
            '''
        )
        self.conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_events_task_seq ON events(task_id, seq)'
        )
        self.conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_events_task_run_seq ON events(task_id, run_id, seq)'
        )
        self.conn.execute(
            '''
            CREATE TABLE IF NOT EXISTS task_event_seq (
              task_id TEXT PRIMARY KEY,
              last_seq INTEGER NOT NULL DEFAULT 0
            )
            '''
        )
        self.conn.execute(
            '''
            CREATE TABLE IF NOT EXISTS finding_attestations (
              id TEXT PRIMARY KEY,
              task_id TEXT NOT NULL,
              finding_id TEXT NOT NULL,
              kind TEXT NOT NULL DEFAULT 'falsification',
              stance TEXT NOT NULL,
              backend TEXT NOT NULL,
              model TEXT,
              reasoning TEXT,
              cross_model INTEGER NOT NULL DEFAULT 1,
              review_revision TEXT,
              rationale TEXT NOT NULL DEFAULT '',
              evidence TEXT NOT NULL DEFAULT '',
              trigger_path TEXT NOT NULL DEFAULT '',
              created_at REAL NOT NULL
            )
            '''
        )
        self.conn.execute(
            '''
            CREATE INDEX IF NOT EXISTS idx_finding_attestations_task_finding
              ON finding_attestations(task_id, finding_id, created_at)
            '''
        )
        # Ensure idx_finding_attestations_task_created covers
        # `WHERE task_id = ? ORDER BY created_at ASC, rowid ASC` via SQLite's
        # implicit trailing rowid (rebuilding in-place if an older v4 DB has
        # the legacy `(task_id, created_at, id)` definition).
        task_created_cols = [
            row['name']
            for row in self.conn.execute(
                "PRAGMA index_info('idx_finding_attestations_task_created')"
            ).fetchall()
        ]
        if task_created_cols and task_created_cols != ['task_id', 'created_at']:
            self.conn.execute('DROP INDEX idx_finding_attestations_task_created')
        self.conn.execute(
            '''
            CREATE INDEX IF NOT EXISTS idx_finding_attestations_task_created
              ON finding_attestations(task_id, created_at)
            '''
        )
        # Drop the superseded `(task_id, finding_id, created_at, id)` index now
        # that `idx_finding_attestations_task_finding` covers `(created_at, rowid)`.
        self.conn.execute('DROP INDEX IF EXISTS idx_finding_attestations_task_finding_created')
        self.conn.execute(
            '''
            CREATE INDEX IF NOT EXISTS idx_finding_attestations_task_kind_stance
              ON finding_attestations(task_id, kind, stance)
            '''
        )
        self.conn.execute(
            '''
            CREATE TABLE IF NOT EXISTS task_leases (
              task_id TEXT PRIMARY KEY,
              owner_id TEXT NOT NULL,
              owner_pid INTEGER NOT NULL,
              reason TEXT NOT NULL,
              acquired_at REAL NOT NULL,
              updated_at REAL NOT NULL
            )
            '''
        )
        self.conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_task_leases_updated_at ON task_leases(updated_at)'
        )
        if current_version < SCHEMA_VERSION:
            self.conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
        self.conn.commit()

    def save_task(self, task: Task) -> None:
        with self._write_tx():
            self.conn.execute(
                'INSERT OR REPLACE INTO tasks (id, data) VALUES (?, ?)',
                (task.id, task.model_dump_json()),
            )

    def get_task(self, task_id: str) -> Task | None:
        with self._lock:
            row = self.conn.execute('SELECT data FROM tasks WHERE id = ?', (task_id,)).fetchone()
        return Task.model_validate_json(row['data']) if row else None

    def list_tasks(self) -> list[Task]:
        with self._lock:
            rows = self.conn.execute('SELECT data FROM tasks').fetchall()
        return [Task.model_validate_json(row['data']) for row in rows]

    def save_run(self, run: Run) -> None:
        with self._write_tx():
            self.conn.execute(
                'INSERT OR REPLACE INTO runs (id, task_id, data) VALUES (?, ?, ?)',
                (run.id, run.task_id, run.model_dump_json()),
            )

    def get_run(self, run_id: str, *, task_id: str | None = None) -> Run | None:
        """Fetch a single run by primary key ``id`` (optionally verifying ``task_id``)."""
        with self._lock:
            if task_id is not None:
                row = self.conn.execute(
                    'SELECT data FROM runs WHERE id = ? AND task_id = ?',
                    (run_id, task_id),
                ).fetchone()
            else:
                row = self.conn.execute(
                    'SELECT data FROM runs WHERE id = ?',
                    (run_id,),
                ).fetchone()
        return Run.model_validate_json(row['data']) if row else None

    def count_runs(self, task_id: str) -> int:
        """Return total run count for ``task_id`` using covering index ``idx_runs_task_id``."""
        with self._lock:
            row = self.conn.execute(
                'SELECT COUNT(*) AS cnt FROM runs WHERE task_id = ?',
                (task_id,),
            ).fetchone()
        return int(row['cnt']) if row else 0

    def list_runs(self, task_id: str) -> list[Run]:
        """Return this task's runs oldest-first.

        Callers treat ``runs[-1]`` as the latest round, so the order must be
        explicit — a bare SELECT returns rows in unspecified order and only
        happens to come back in insert order today. Sort by ``round_index`` so
        the ordering is semantic, with insertion order as the tiebreak.
        """
        with self._lock:
            rows = self.conn.execute(
                'SELECT data FROM runs WHERE task_id = ? ORDER BY rowid ASC', (task_id,)
            ).fetchall()
        runs = [Run.model_validate_json(row['data']) for row in rows]
        # Stable sort: equal round_index keeps insertion order.
        runs.sort(key=lambda run: run.round_index)
        return runs

    @staticmethod
    def _chunk_ids(ids: Iterable[str], chunk_size: int = 500) -> list[list[str]]:
        unique = list(dict.fromkeys(ids))
        return [unique[i:i + chunk_size] for i in range(0, len(unique), chunk_size)]

    def list_runs_by_tasks(self, task_ids: Iterable[str]) -> dict[str, list[Run]]:
        """Batch-load runs grouped by ``task_id`` to eliminate N+1 queries."""
        chunks = self._chunk_ids(task_ids)
        if not chunks:
            return {}
        grouped: dict[str, list[Run]] = {tid: [] for chunk in chunks for tid in chunk}
        with self._lock:
            for chunk in chunks:
                placeholders = ','.join('?' for _ in chunk)
                rows = self.conn.execute(
                    f'SELECT task_id, data FROM runs WHERE task_id IN ({placeholders}) ORDER BY rowid ASC',
                    chunk,
                ).fetchall()
                for row in rows:
                    grouped[row['task_id']].append(Run.model_validate_json(row['data']))
        for runs in grouped.values():
            runs.sort(key=lambda run: run.round_index)
        return grouped

    def _current_max_event_seq_locked(self, task_id: str) -> int:
        # Always query SQLite directly (indexed O(log N) lookup via task_event_seq
        # PK and idx_events_task_seq) so multiple connections / processes opening
        # the same DB file never read a stale in-memory sequence cache.
        row = self.conn.execute(
            '''
            SELECT MAX(
              COALESCE((SELECT last_seq FROM task_event_seq WHERE task_id = ?), 0),
              COALESCE((SELECT MAX(seq) FROM events WHERE task_id = ?), 0)
            ) AS m
            ''',
            (task_id, task_id),
        ).fetchone()
        return int(row['m']) if (row is not None and row['m'] is not None) else 0

    def max_event_seq(self, task_id: str) -> int:
        with self._lock:
            return self._current_max_event_seq_locked(task_id)

    def append_event(self, event: Event) -> None:
        with self._write_tx(immediate=True):
            self.conn.execute(
                'INSERT OR REPLACE INTO events (id, task_id, run_id, seq, data) VALUES (?, ?, ?, ?, ?)',
                (event.id, event.task_id, event.run_id, event.seq, event.model_dump_json()),
            )
            self.conn.execute(
                '''
                INSERT INTO task_event_seq (task_id, last_seq) VALUES (?, ?)
                ON CONFLICT(task_id) DO UPDATE SET last_seq = MAX(last_seq, excluded.last_seq)
                ''',
                (event.task_id, int(event.seq)),
            )

    def _touch_task_updated_at_locked(self, task_id: str, ts: float) -> None:
        if self._has_json1:
            try:
                self.conn.execute(
                    "UPDATE tasks SET data = json_set(data, '$.updated_at', ?) WHERE id = ?",
                    (ts, task_id),
                )
                return
            except sqlite3.OperationalError:
                pass
        row = self.conn.execute('SELECT data FROM tasks WHERE id = ?', (task_id,)).fetchone()
        if row is not None:
            task = Task.model_validate_json(row['data'])
            task.updated_at = ts
            self.conn.execute(
                'INSERT OR REPLACE INTO tasks (id, data) VALUES (?, ?)',
                (task.id, task.model_dump_json()),
            )

    def append_event_auto_seq(
        self,
        *,
        task_id: str,
        kind: str,
        payload: dict,
        level: EventLevel = EventLevel.INFO,
        run_id: str | None = None,
        touch_task: bool = True,
        ts: float | None = None,
    ) -> Event:
        """Atomically allocate the next monotonic ``seq`` for ``task_id``, persist
        the event (and optionally bump ``task.updated_at``) in one ``BEGIN IMMEDIATE``
        transaction so even separate connections/processes sharing the same SQLite
        file can never allocate duplicate sequence numbers.
        """
        with self._write_tx(immediate=True):
            next_seq = self._current_max_event_seq_locked(task_id) + 1
            event_ts = time.time() if ts is None else float(ts)
            event = Event(
                task_id=task_id,
                run_id=run_id,
                seq=next_seq,
                ts=event_ts,
                kind=kind,
                level=level,
                payload=payload,
            )
            self.conn.execute(
                'INSERT INTO events (id, task_id, run_id, seq, data) VALUES (?, ?, ?, ?, ?)',
                (event.id, event.task_id, event.run_id, event.seq, event.model_dump_json()),
            )
            self.conn.execute(
                '''
                INSERT INTO task_event_seq (task_id, last_seq) VALUES (?, ?)
                ON CONFLICT(task_id) DO UPDATE SET last_seq = MAX(last_seq, excluded.last_seq)
                ''',
                (task_id, next_seq),
            )
            if touch_task:
                self._touch_task_updated_at_locked(task_id, event.ts)
            return event

    def list_events(self, task_id: str, *, run_id: str | None = None) -> list[Event]:
        with self._lock:
            if run_id is not None:
                rows = self.conn.execute(
                    'SELECT data FROM events WHERE task_id = ? AND run_id = ? ORDER BY seq ASC, rowid ASC',
                    (task_id, run_id),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    'SELECT data FROM events WHERE task_id = ? ORDER BY seq ASC, rowid ASC',
                    (task_id,),
                ).fetchall()
        return [Event.model_validate_json(row['data']) for row in rows]

    def list_events_after(
        self,
        task_id: str,
        *,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> list[Event]:
        """Return events for ``task_id`` with ``seq > after_seq`` in ascending seq order."""
        with self._lock:
            if limit is not None and limit > 0:
                rows = self.conn.execute(
                    'SELECT data FROM events WHERE task_id = ? AND seq > ? ORDER BY seq ASC, rowid ASC LIMIT ?',
                    (task_id, int(after_seq), int(limit)),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    'SELECT data FROM events WHERE task_id = ? AND seq > ? ORDER BY seq ASC, rowid ASC',
                    (task_id, int(after_seq)),
                ).fetchall()
        return [Event.model_validate_json(row['data']) for row in rows]

    def save_check_run(self, check_run: CheckRun) -> None:
        with self._write_tx():
            self.conn.execute(
                'INSERT OR REPLACE INTO check_runs (id, task_id, data) VALUES (?, ?, ?)',
                (check_run.id, check_run.task_id, check_run.model_dump_json()),
            )

    def list_check_runs(self, task_id: str) -> list[CheckRun]:
        with self._lock:
            rows = self.conn.execute('SELECT data FROM check_runs WHERE task_id = ?', (task_id,)).fetchall()
        return [CheckRun.model_validate_json(row['data']) for row in rows]

    @staticmethod
    def _row_to_finding(row: sqlite3.Row) -> TrackedFinding:
        user_status = row['user_status']
        return TrackedFinding(
            id=row['id'],
            task_id=row['task_id'],
            fingerprint=row['fingerprint'],
            category=row['category'] or '',
            severity=row['severity'],
            path=row['path'],
            line=row['line'],
            title=row['title'],
            detail=row['detail'] or '',
            first_round=int(row['first_round']),
            last_round=int(row['last_round']),
            status=FindingStatus(row['status']),
            system_status=FindingStatus(row['system_status']),
            user_status=FindingStatus(user_status) if user_status else None,
            location_changed=bool(row['location_changed']),
            reopened=bool(row['reopened']),
            mentioned_after_dismiss=bool(row['mentioned_after_dismiss']),
            previous_path=row['previous_path'],
            previous_line=row['previous_line'],
            created_at=float(row['created_at']),
            updated_at=float(row['updated_at']),
        )

    @staticmethod
    def _finding_params(finding: TrackedFinding) -> tuple:
        return (
            finding.id,
            finding.task_id,
            finding.fingerprint,
            finding.category,
            finding.severity,
            finding.path,
            finding.line,
            finding.title,
            finding.detail,
            int(finding.first_round),
            int(finding.last_round),
            str(finding.status.value if isinstance(finding.status, FindingStatus) else finding.status),
            str(finding.system_status.value if isinstance(finding.system_status, FindingStatus) else finding.system_status),
            str(finding.user_status.value if isinstance(finding.user_status, FindingStatus) else finding.user_status)
            if finding.user_status is not None
            else None,
            1 if finding.location_changed else 0,
            1 if finding.reopened else 0,
            1 if finding.mentioned_after_dismiss else 0,
            finding.previous_path,
            finding.previous_line,
            float(finding.created_at),
            float(finding.updated_at),
        )

    def save_finding(self, finding: TrackedFinding) -> None:
        self.save_findings([finding])

    def get_synced_round(self, task_id: str) -> int:
        with self._lock:
            row = self.conn.execute(
                'SELECT last_synced_round FROM finding_sync_state WHERE task_id = ?',
                (task_id,),
            ).fetchone()
            if row is not None:
                return int(row['last_synced_round'])
            # Upgrade compatibility: if findings already exist for this task from
            # a pre-finding_sync_state schema, treat their MAX(last_round) as
            # already synced so re-reads never replay and overwrite user states.
            max_row = self.conn.execute(
                'SELECT MAX(last_round) AS m FROM findings WHERE task_id = ?',
                (task_id,),
            ).fetchone()
        return int(max_row['m']) if (max_row is not None and max_row['m'] is not None) else 0

    def set_synced_round(self, task_id: str, round_index: int) -> None:
        with self._write_tx():
            self.conn.execute(
                '''
                INSERT INTO finding_sync_state (task_id, last_synced_round) VALUES (?, ?)
                ON CONFLICT(task_id) DO UPDATE SET last_synced_round = MAX(last_synced_round, excluded.last_synced_round)
                ''',
                (task_id, int(round_index)),
            )

    def save_findings(
        self,
        findings: Iterable[TrackedFinding],
        *,
        task_id: str | None = None,
        synced_round: int | None = None,
    ) -> None:
        items = list(findings)
        if not items and synced_round is None:
            return
        sql = '''
            INSERT INTO findings (
              id, task_id, fingerprint, category, severity, path, line,
              title, detail, first_round, last_round, status, system_status,
              user_status, location_changed, reopened, mentioned_after_dismiss,
              previous_path, previous_line, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              fingerprint = excluded.fingerprint,
              category = excluded.category,
              severity = excluded.severity,
              path = excluded.path,
              line = excluded.line,
              title = excluded.title,
              detail = excluded.detail,
              first_round = excluded.first_round,
              last_round = excluded.last_round,
              status = excluded.status,
              system_status = excluded.system_status,
              user_status = excluded.user_status,
              location_changed = excluded.location_changed,
              reopened = excluded.reopened,
              mentioned_after_dismiss = excluded.mentioned_after_dismiss,
              previous_path = excluded.previous_path,
              previous_line = excluded.previous_line,
              updated_at = excluded.updated_at
        '''
        with self._write_tx():
            if items:
                self.conn.executemany(sql, (self._finding_params(item) for item in items))
            if synced_round is not None:
                target_task = task_id or (items[0].task_id if items else None)
                if target_task is not None:
                    self.conn.execute(
                        '''
                        INSERT INTO finding_sync_state (task_id, last_synced_round) VALUES (?, ?)
                        ON CONFLICT(task_id) DO UPDATE SET
                          last_synced_round = MAX(last_synced_round, excluded.last_synced_round)
                        ''',
                        (target_task, int(synced_round)),
                    )

    @staticmethod
    def _row_to_attestation(row: sqlite3.Row) -> FindingAttestation:
        try:
            stance = AttestationStance(row['stance'])
        except ValueError:
            stance = AttestationStance.UNCERTAIN
        return FindingAttestation(
            id=row['id'],
            task_id=row['task_id'],
            finding_id=row['finding_id'],
            kind=row['kind'] or 'falsification',
            stance=stance,
            backend=row['backend'],
            model=row['model'],
            reasoning=row['reasoning'],
            cross_model=bool(row['cross_model']),
            review_revision=row['review_revision'],
            rationale=row['rationale'] or '',
            evidence=row['evidence'] or '',
            trigger_path=row['trigger_path'] or '',
            created_at=float(row['created_at'] or 0.0),
        )

    def save_attestations(self, attestations: Iterable[FindingAttestation]) -> None:
        items = list(attestations)
        if not items:
            return
        sql = '''
            INSERT INTO finding_attestations (
              id, task_id, finding_id, kind, stance, backend, model, reasoning,
              cross_model, review_revision, rationale, evidence, trigger_path, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              stance = excluded.stance,
              backend = excluded.backend,
              model = excluded.model,
              reasoning = excluded.reasoning,
              cross_model = excluded.cross_model,
              review_revision = excluded.review_revision,
              rationale = excluded.rationale,
              evidence = excluded.evidence,
              trigger_path = excluded.trigger_path,
              created_at = excluded.created_at
        '''
        params = (
            (
                att.id,
                att.task_id,
                att.finding_id,
                att.kind,
                att.stance.value,
                att.backend,
                att.model,
                att.reasoning,
                1 if att.cross_model else 0,
                att.review_revision,
                att.rationale,
                att.evidence,
                att.trigger_path,
                float(att.created_at),
            )
            for att in items
        )
        with self._write_tx():
            self.conn.executemany(sql, params)

    def list_attestations(
        self,
        task_id: str,
        finding_id: str | None = None,
    ) -> list[FindingAttestation]:
        with self._lock:
            if finding_id is not None:
                rows = self.conn.execute(
                    '''
                    SELECT * FROM finding_attestations
                    WHERE task_id = ? AND finding_id = ?
                    ORDER BY created_at ASC, rowid ASC
                    ''',
                    (task_id, finding_id),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    '''
                    SELECT * FROM finding_attestations
                    WHERE task_id = ?
                    ORDER BY created_at ASC, rowid ASC
                    ''',
                    (task_id,),
                ).fetchall()
        return [self._row_to_attestation(row) for row in rows]

    def get_finding(self, task_id: str, finding_id: str) -> TrackedFinding | None:
        with self._lock:
            row = self.conn.execute(
                'SELECT * FROM findings WHERE task_id = ? AND id = ?',
                (task_id, finding_id),
            ).fetchone()
            if row is None:
                return None
            att_rows = self.conn.execute(
                '''
                SELECT * FROM finding_attestations
                WHERE task_id = ? AND finding_id = ?
                ORDER BY created_at ASC, rowid ASC
                ''',
                (task_id, finding_id),
            ).fetchall()
        finding = self._row_to_finding(row)
        finding.attestations = [self._row_to_attestation(r) for r in att_rows]
        return finding

    @staticmethod
    def _sort_findings(findings: list[TrackedFinding]) -> list[TrackedFinding]:
        findings.sort(
            key=lambda f: (
                1 if f.status in _CLOSED_STATUSES else 0,
                _SEVERITY_RANK.get(f.severity.lower(), 9),
                _STATUS_RANK.get(f.status, 9),
                f.first_round,
                f.created_at,
                f.id,
            )
        )
        return findings

    def list_findings(self, task_id: str) -> list[TrackedFinding]:
        with self._lock:
            rows = self.conn.execute(
                'SELECT * FROM findings WHERE task_id = ? ORDER BY created_at ASC, id ASC',
                (task_id,),
            ).fetchall()
            att_rows = self.conn.execute(
                '''
                SELECT * FROM finding_attestations
                WHERE task_id = ?
                ORDER BY created_at ASC, rowid ASC
                ''',
                (task_id,),
            ).fetchall()
        by_finding: dict[str, list[FindingAttestation]] = {}
        for att_row in att_rows:
            att = self._row_to_attestation(att_row)
            by_finding.setdefault(att.finding_id, []).append(att)
        findings = []
        for row in rows:
            finding = self._row_to_finding(row)
            finding.attestations = by_finding.get(finding.id, [])
            findings.append(finding)
        return self._sort_findings(findings)

    def list_findings_by_tasks(self, task_ids: Iterable[str]) -> dict[str, list[TrackedFinding]]:
        """Batch-load findings + attestations grouped by ``task_id`` (eliminates N+1)."""
        chunks = self._chunk_ids(task_ids)
        if not chunks:
            return {}
        grouped: dict[str, list[TrackedFinding]] = {tid: [] for chunk in chunks for tid in chunk}
        by_finding: dict[tuple[str, str], list[FindingAttestation]] = {}
        finding_rows: list[sqlite3.Row] = []
        with self._lock:
            for chunk in chunks:
                placeholders = ','.join('?' for _ in chunk)
                finding_rows.extend(
                    self.conn.execute(
                        f'SELECT * FROM findings WHERE task_id IN ({placeholders}) ORDER BY created_at ASC, id ASC',
                        chunk,
                    ).fetchall()
                )
                att_rows = self.conn.execute(
                    f'''
                    SELECT * FROM finding_attestations
                    WHERE task_id IN ({placeholders})
                    ORDER BY task_id ASC, created_at ASC, rowid ASC
                    ''',
                    chunk,
                ).fetchall()
                for att_row in att_rows:
                    att = self._row_to_attestation(att_row)
                    by_finding.setdefault((att.task_id, att.finding_id), []).append(att)
        for row in finding_rows:
            finding = self._row_to_finding(row)
            finding.attestations = by_finding.get((finding.task_id, finding.id), [])
            grouped[finding.task_id].append(finding)
        for items in grouped.values():
            self._sort_findings(items)
        return grouped

    def get_finding_stats(self, task_ids: Iterable[str] | None = None) -> dict[str, object]:
        """Compute finding and attestation counts directly via indexed SQL aggregation."""
        by_severity: dict[str, int] = {}
        by_status: dict[str, int] = {}
        falsification_by_stance: dict[str, int] = {'confirmed': 0, 'disputed': 0, 'uncertain': 0}
        total_attestations = 0
        with self._lock:
            if task_ids is None:
                finding_aggs = self.conn.execute(
                    'SELECT LOWER(severity) AS sev, status, COUNT(*) AS cnt FROM findings GROUP BY LOWER(severity), status'
                ).fetchall()
                att_aggs = self.conn.execute(
                    'SELECT kind, stance, COUNT(*) AS cnt FROM finding_attestations GROUP BY kind, stance'
                ).fetchall()
            else:
                chunks = self._chunk_ids(task_ids)
                finding_aggs = []
                att_aggs = []
                for chunk in chunks:
                    placeholders = ','.join('?' for _ in chunk)
                    finding_aggs.extend(
                        self.conn.execute(
                            f'SELECT LOWER(severity) AS sev, status, COUNT(*) AS cnt '
                            f'FROM findings WHERE task_id IN ({placeholders}) '
                            f'GROUP BY LOWER(severity), status',
                            chunk,
                        ).fetchall()
                    )
                    att_aggs.extend(
                        self.conn.execute(
                            f'SELECT kind, stance, COUNT(*) AS cnt '
                            f'FROM finding_attestations WHERE task_id IN ({placeholders}) '
                            f'GROUP BY kind, stance',
                            chunk,
                        ).fetchall()
                    )
        total = 0
        closed = 0
        closed_values = {s.value for s in _CLOSED_STATUSES}
        for row in finding_aggs:
            cnt = int(row['cnt'])
            sev = str(row['sev'] or '')
            status = str(row['status'] or '')
            total += cnt
            if status in closed_values:
                closed += cnt
            by_severity[sev] = by_severity.get(sev, 0) + cnt
            by_status[status] = by_status.get(status, 0) + cnt
        for row in att_aggs:
            cnt = int(row['cnt'])
            total_attestations += cnt
            if row['kind'] == 'falsification' and row['stance'] in falsification_by_stance:
                falsification_by_stance[row['stance']] += cnt
        return {
            'total': total,
            'open': total - closed,
            'closed': closed,
            'by_severity': dict(sorted(by_severity.items())),
            'by_status': dict(sorted(by_status.items())),
            'total_attestations': total_attestations,
            'falsification_by_stance': falsification_by_stance,
        }

    def delete_findings(self, task_id: str) -> None:
        with self._write_tx():
            self.conn.execute('DELETE FROM finding_attestations WHERE task_id = ?', (task_id,))
            self.conn.execute('DELETE FROM findings WHERE task_id = ?', (task_id,))
            self.conn.execute('DELETE FROM finding_sync_state WHERE task_id = ?', (task_id,))

    def delete_task(self, task_id: str) -> bool:
        """Atomically delete a task and all of its runs, events, checks, and findings."""
        with self._write_tx():
            cur = self.conn.execute('DELETE FROM tasks WHERE id = ?', (task_id,))
            if cur.rowcount == 0:
                return False
            self.conn.execute('DELETE FROM runs WHERE task_id = ?', (task_id,))
            self.conn.execute('DELETE FROM events WHERE task_id = ?', (task_id,))
            self.conn.execute('DELETE FROM check_runs WHERE task_id = ?', (task_id,))
            self.conn.execute('DELETE FROM finding_attestations WHERE task_id = ?', (task_id,))
            self.conn.execute('DELETE FROM findings WHERE task_id = ?', (task_id,))
            self.conn.execute('DELETE FROM finding_sync_state WHERE task_id = ?', (task_id,))
            self.conn.execute('DELETE FROM task_event_seq WHERE task_id = ?', (task_id,))
            self.conn.execute('DELETE FROM task_leases WHERE task_id = ?', (task_id,))
            return True

    # ── Cross-process task leases (shared across Web, MCP, and CLI) ──

    def acquire_task_lease(
        self,
        task_id: str,
        owner_id: str,
        reason: str,
        *,
        owner_pid: int | None = None,
        stale_after_sec: float | None = None,
    ) -> bool:
        """Atomically acquire a cross-process exclusive lease for ``task_id``.

        Uses SQLite ``BEGIN IMMEDIATE`` to serialize writers across processes.
        Automatically reclaims leases held by dead PIDs (and, when ``stale_after_sec``
        is explicitly given, leases older than that TTL).
        """
        pid = int(owner_pid) if owner_pid is not None else os.getpid()
        now = time.time()
        with self._lock:
            nested = self.conn.in_transaction
            sp_name: str | None = None
            if nested:
                self._sp_counter += 1
                sp_name = f'amc_lease_{self._sp_counter}'
                self.conn.execute(f'SAVEPOINT {sp_name}')
            else:
                self.conn.execute('BEGIN IMMEDIATE')
            try:
                row = self.conn.execute(
                    'SELECT owner_id, owner_pid, reason, acquired_at, updated_at FROM task_leases WHERE task_id = ?',
                    (task_id,),
                ).fetchone()
                if row is not None:
                    existing_pid = int(row['owner_pid'])
                    existing_updated = float(row['updated_at'])
                    not_expired = (
                        stale_after_sec is None or (now - existing_updated) <= stale_after_sec
                    )
                    is_live = _is_pid_alive(existing_pid) and not_expired
                    if is_live:
                        if sp_name is not None:
                            self.conn.execute(f'RELEASE SAVEPOINT {sp_name}')
                        else:
                            self.conn.rollback()
                        return False
                self.conn.execute(
                    '''
                    INSERT OR REPLACE INTO task_leases
                      (task_id, owner_id, owner_pid, reason, acquired_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ''',
                    (task_id, owner_id, pid, reason, now, now),
                )
                if sp_name is not None:
                    self.conn.execute(f'RELEASE SAVEPOINT {sp_name}')
                else:
                    self.conn.commit()
                return True
            except BaseException:
                try:
                    if sp_name is not None:
                        self.conn.execute(f'ROLLBACK TO SAVEPOINT {sp_name}')
                        self.conn.execute(f'RELEASE SAVEPOINT {sp_name}')
                    elif self.conn.in_transaction:
                        self.conn.rollback()
                except Exception:
                    pass
                raise

    def renew_task_lease(self, task_id: str, owner_id: str) -> bool:
        """Refresh ``updated_at`` for an active lease owned by ``owner_id``."""
        try:
            with self._write_tx(immediate=True):
                cur = self.conn.execute(
                    'UPDATE task_leases SET updated_at = ? WHERE task_id = ? AND owner_id = ?',
                    (time.time(), task_id, owner_id),
                )
                return cur.rowcount > 0
        except sqlite3.ProgrammingError:
            return False

    def release_task_lease(self, task_id: str, owner_id: str) -> bool:
        """Release a cross-process task lease owned by ``owner_id``."""
        try:
            with self._write_tx(immediate=True):
                cur = self.conn.execute(
                    'DELETE FROM task_leases WHERE task_id = ? AND owner_id = ?',
                    (task_id, owner_id),
                )
                return cur.rowcount > 0
        except sqlite3.ProgrammingError:
            return False

    def cleanup_expired_leases(
        self,
        *,
        stale_after_sec: float | None = None,
        reclaim_dead_pids: bool = True,
    ) -> int:
        """Remove stale leases (older than ``stale_after_sec`` and/or owned by dead PIDs).

        Uses ``idx_task_leases_updated_at`` for TTL-based deletion and runs atomically
        inside a write transaction so concurrent acquirers never observe partial cleanup.
        """
        now = time.time()
        removed = 0
        try:
            with self._write_tx(immediate=True):
                if stale_after_sec is not None:
                    cutoff = now - float(stale_after_sec)
                    cur = self.conn.execute(
                        'DELETE FROM task_leases WHERE updated_at < ?',
                        (cutoff,),
                    )
                    removed += max(0, int(cur.rowcount))
                if reclaim_dead_pids:
                    rows = self.conn.execute(
                        'SELECT task_id, owner_pid FROM task_leases'
                    ).fetchall()
                    dead_ids = [
                        row['task_id']
                        for row in rows
                        if not _is_pid_alive(int(row['owner_pid']))
                    ]
                    if dead_ids:
                        for chunk in self._chunk_ids(dead_ids):
                            placeholders = ','.join('?' for _ in chunk)
                            cur = self.conn.execute(
                                f'DELETE FROM task_leases WHERE task_id IN ({placeholders})',
                                chunk,
                            )
                            removed += max(0, int(cur.rowcount))
                return removed
        except sqlite3.ProgrammingError:
            return removed

    def get_task_lease(self, task_id: str, *, stale_after_sec: float | None = None) -> dict | None:
        """Return the live cross-process lease for ``task_id``, or ``None`` if unheld/stale."""
        with self._lock:
            try:
                row = self.conn.execute(
                    'SELECT task_id, owner_id, owner_pid, reason, acquired_at, updated_at FROM task_leases WHERE task_id = ?',
                    (task_id,),
                ).fetchone()
            except sqlite3.ProgrammingError:
                return None
        if row is None:
            return None
        pid = int(row['owner_pid'])
        updated_at = float(row['updated_at'])
        expired = stale_after_sec is not None and (time.time() - updated_at) > stale_after_sec
        if not _is_pid_alive(pid) or expired:
            return None
        return {
            'task_id': row['task_id'],
            'owner_id': row['owner_id'],
            'owner_pid': pid,
            'reason': row['reason'],
            'acquired_at': float(row['acquired_at']),
            'updated_at': updated_at,
        }
