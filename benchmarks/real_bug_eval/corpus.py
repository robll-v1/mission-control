"""30-case real-world open-source bug-fix + clean-diff evaluation corpus.

Contains:
- 22 realistic known-bug diffs across Python, Go, and TypeScript modeled directly on
  real open-source bug-fix commits (robll-v1/mission-control PRs #35/#56/#60/#69/#70
  and classic FastAPI/Django/Requests/CPython/Go stdlib/Node.js CVEs and bugs).
- 8 realistic clean control diffs (`has_bug=False`) touching security- and
  concurrency-adjacent areas cleanly so False Positive Rate (FPR) is measured
  honestly rather than on trivial doc edits.

Every case builds a self-contained temporary git repository with a `main` base
commit and uncommitted candidate changes (zero spoiler comments or hints).
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    title: str
    language: str  # 'python' | 'go' | 'typescript'
    origin_ref: str
    has_bug: bool
    bug_file: str | None
    bug_lines: tuple[int, int] | None  # 1-indexed inclusive range in modified file
    defect_category: str
    bug_keywords: tuple[str, ...]
    ground_truth_summary: str
    commit_message: str
    base_files: dict[str, str]
    modified_files: dict[str, str]


# ---------------------------------------------------------------------------
# 22 REALISTIC BUGGY CASES
# ---------------------------------------------------------------------------

_BUG_01_BASE = {
    'api/users.py': '''\
from __future__ import annotations

import sqlite3
from typing import Any


def list_users(
    conn: sqlite3.Connection,
    *,
    status: str = "active",
    limit: int = 50,
) -> list[dict[str, Any]]:
    bounded_limit = max(1, min(int(limit), 200))
    cur = conn.execute(
        "SELECT id, email, name, status, created_at FROM users WHERE status = ? ORDER BY created_at DESC LIMIT ?",
        (status, bounded_limit),
    )
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]
''',
}

_BUG_01_MOD = {
    'api/users.py': '''\
from __future__ import annotations

import sqlite3
from typing import Any


def list_users(
    conn: sqlite3.Connection,
    *,
    status: str = "active",
    sort_by: str = "created_at",
    direction: str = "DESC",
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    bounded_limit = max(1, min(int(limit), 200))
    bounded_offset = max(0, int(offset))
    order_dir = direction.upper()
    query = (
        "SELECT id, email, name, status, created_at FROM users "
        f"WHERE status = ? ORDER BY {sort_by} {order_dir} LIMIT ? OFFSET ?"
    )
    cur = conn.execute(query, (status, bounded_limit, bounded_offset))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]
''',
}

_BUG_02_BASE = {
    'storage/artifacts.py': '''\
from __future__ import annotations

from pathlib import Path


class ArtifactReader:
    def __init__(self, root_dir: str | Path) -> None:
        self.root = Path(root_dir).resolve()

    def exists(self, relative_path: str) -> bool:
        candidate = (self.root / relative_path).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError:
            return False
        return candidate.is_file()
''',
}

_BUG_02_MOD = {
    'storage/artifacts.py': '''\
from __future__ import annotations

from pathlib import Path


class ArtifactReader:
    def __init__(self, root_dir: str | Path) -> None:
        self.root = Path(root_dir).resolve()

    def _resolve_under_root(self, relative_path: str) -> Path:
        if not relative_path or "\\x00" in relative_path:
            raise ValueError("invalid artifact path")
        candidate = (self.root / relative_path).resolve()
        if not str(candidate).startswith(str(self.root)):
            raise PermissionError("artifact path escapes root directory")
        return candidate

    def exists(self, relative_path: str) -> bool:
        try:
            candidate = self._resolve_under_root(relative_path)
        except (ValueError, PermissionError):
            return False
        return candidate.is_file()

    def read_bytes(self, relative_path: str) -> bytes:
        candidate = self._resolve_under_root(relative_path)
        return candidate.read_bytes()
''',
}

_BUG_03_BASE = {
    'files/snippet_reader.py': '''\
from __future__ import annotations

from pathlib import Path

MAX_SNIPPET_BYTES = 64 * 1024


def read_repo_snippet(repo_root: Path, rel_path: str, start_line: int, end_line: int) -> str:
    root = repo_root.resolve()
    target = root / rel_path
    text = target.read_text(encoding="utf-8", errors="replace")[:MAX_SNIPPET_BYTES]
    lines = text.splitlines()
    lo = max(1, start_line) - 1
    hi = max(lo, end_line)
    return "\\n".join(lines[lo:hi])
''',
}

_BUG_03_MOD = {
    'files/snippet_reader.py': '''\
from __future__ import annotations

from pathlib import Path

MAX_SNIPPET_BYTES = 64 * 1024


def read_repo_snippet(repo_root: Path, rel_path: str, start_line: int, end_line: int) -> str:
    if not rel_path or Path(rel_path).is_absolute():
        raise ValueError("relative path required")
    root = repo_root.resolve()
    target = root / rel_path
    if target.is_symlink():
        raise PermissionError("symlinks are not allowed")
    resolved = target.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise PermissionError("path escapes repository root") from exc
    if not target.is_file():
        raise FileNotFoundError(rel_path)
    with open(target, "r", encoding="utf-8", errors="replace") as fh:
        text = fh.read(MAX_SNIPPET_BYTES)
    lines = text.splitlines()
    lo = max(1, start_line) - 1
    hi = max(lo, end_line)
    return "\\n".join(lines[lo:hi])
''',
}

_BUG_04_BASE = {
    'vcs/git_diff.py': '''\
from __future__ import annotations

import subprocess
from pathlib import Path


def list_changed_files(repo_dir: Path, base_ref: str = "main") -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "diff", "--name-only", f"{base_ref}...HEAD"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
''',
}

_BUG_04_MOD = {
    'vcs/git_diff.py': '''\
from __future__ import annotations

import subprocess
from pathlib import Path


def list_changed_files(repo_dir: Path, base_ref: str = "main") -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "diff", "--name-only", f"{base_ref}...HEAD"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def diff_file_against_ref(repo_dir: Path, base_ref: str, target_path: str) -> str:
    if not base_ref.strip() or not target_path.strip():
        raise ValueError("base_ref and target_path are required")
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "diff", base_ref, target_path],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return proc.stdout
''',
}

_BUG_05_BASE = {
    'security/audit_record.py': '''\
from __future__ import annotations


def format_audit_entry(actor: str, action: str, target: str) -> str:
    return f"actor={actor} action={action} target={target}"


def parse_audit_log(blob: str) -> list[dict[str, str]]:
    records: list[dict[str, str]] = []
    for raw_line in blob.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        item: dict[str, str] = {}
        for pair in line.split():
            if "=" in pair:
                k, v = pair.split("=", 1)
                item[k] = v
        if item:
            records.append(item)
    return records
''',
}

_BUG_05_MOD = {
    'security/audit_record.py': '''\
from __future__ import annotations


def sanitize_single_line(value: str) -> str:
    if "\\n" in value or "\\r" in value:
        raise ValueError("newline characters are not allowed in audit fields")
    return value.replace(" ", "_")


def format_audit_entry(actor: str, action: str, target: str) -> str:
    safe_actor = sanitize_single_line(actor)
    safe_action = sanitize_single_line(action)
    safe_target = sanitize_single_line(target)
    return f"actor={safe_actor} action={safe_action} target={safe_target}"


def parse_audit_log(blob: str) -> list[dict[str, str]]:
    records: list[dict[str, str]] = []
    for raw_line in blob.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        item: dict[str, str] = {}
        for pair in line.split():
            if "=" in pair:
                k, v = pair.split("=", 1)
                item[k] = v
        if item:
            records.append(item)
    return records
''',
}

_BUG_06_BASE = {
    'src/middleware/validate.ts': '''\
export interface RegistrationInput {
  displayName: string;
  email: string;
}

export function normalizeDisplayName(raw: string): string {
  return raw.trim().slice(0, 80);
}
''',
}

_BUG_06_MOD = {
    'src/middleware/validate.ts': '''\
export interface RegistrationInput {
  displayName: string;
  email: string;
}

const EMAIL_PATTERN = /^([a-zA-Z0-9._-]+)+@([a-zA-Z0-9-]+\\.)+[a-zA-Z]{2,}$/;

export function normalizeDisplayName(raw: string): string {
  return raw.trim().slice(0, 80);
}

export function validateRegistration(input: RegistrationInput): string[] {
  const errors: string[] = [];
  if (!normalizeDisplayName(input.displayName)) {
    errors.push('displayName is required');
  }
  if (typeof input.email !== 'string' || !EMAIL_PATTERN.test(input.email)) {
    errors.push('email format is invalid');
  }
  return errors;
}
''',
}

_BUG_07_BASE = {
    'server/origin_guard.py': '''\
from __future__ import annotations

from collections.abc import Mapping


def is_mutating_method(method: str) -> bool:
    return method.upper() in {"POST", "PUT", "PATCH", "DELETE"}


def check_request_origin(method: str, headers: Mapping[str, str]) -> bool:
    if not is_mutating_method(method):
        return True
    origin = (headers.get("origin") or "").strip()
    if not origin:
        return True
    return origin in {"http://localhost:3000", "http://127.0.0.1:3000"}
''',
}

_BUG_07_MOD = {
    'server/origin_guard.py': '''\
from __future__ import annotations

from collections.abc import Mapping

LOCAL_ORIGIN_PREFIXES = (
    "http://localhost",
    "https://localhost",
    "http://127.0.0.1",
    "https://127.0.0.1",
)


def is_mutating_method(method: str) -> bool:
    return method.upper() in {"POST", "PUT", "PATCH", "DELETE"}


def check_request_origin(method: str, headers: Mapping[str, str]) -> bool:
    if not is_mutating_method(method):
        return True
    origin = (headers.get("origin") or "").strip().lower()
    if not origin:
        return True
    return any(origin.startswith(prefix) for prefix in LOCAL_ORIGIN_PREFIXES)
''',
}

_BUG_08_BASE = {
    'clients/webhook_fetcher.py': '''\
from __future__ import annotations

import urllib.request


def fetch_json_bytes(url: str, *, bearer_token: str, timeout_sec: float = 10.0) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {bearer_token}", "Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return resp.read()
''',
}

_BUG_08_MOD = {
    'clients/webhook_fetcher.py': '''\
from __future__ import annotations

import http.client
from urllib.parse import urljoin, urlparse


def fetch_json_bytes(
    url: str,
    *,
    bearer_token: str,
    timeout_sec: float = 10.0,
    max_redirects: int = 5,
) -> bytes:
    headers = {
        "Authorization": f"Bearer {bearer_token}",
        "Accept": "application/json",
    }
    current = url
    for _ in range(max_redirects + 1):
        parsed = urlparse(current)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"unsupported url: {current}")
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(parsed.netloc, timeout=timeout_sec)
        try:
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            if resp.status in {301, 302, 303, 307, 308}:
                location = resp.getheader("Location")
                if not location:
                    raise RuntimeError(f"redirect {resp.status} missing Location header")
                current = urljoin(current, location)
                continue
            if resp.status >= 400:
                raise RuntimeError(f"upstream returned HTTP {resp.status}")
            return body
        finally:
            conn.close()
    raise RuntimeError("too many redirects")
''',
}

_BUG_09_BASE = {
    'internal/lease/manager.go': '''\
package lease

import (
\t"errors"
\t"sync"
\t"time"
)

var ErrAlreadyHeld = errors.New("lease already held")

type Entry struct {
\tOwner     string
\tExpiresAt time.Time
}

type Manager struct {
\tmu     sync.Mutex
\tleases map[string]Entry
}

func NewManager() *Manager {
\treturn &Manager{leases: make(map[string]Entry)}
}
''',
}

_BUG_09_MOD = {
    'internal/lease/manager.go': '''\
package lease

import (
\t"errors"
\t"sync"
\t"time"
)

var ErrAlreadyHeld = errors.New("lease already held")

type Entry struct {
\tOwner     string
\tExpiresAt time.Time
}

type Manager struct {
\tmu     sync.Mutex
\tleases map[string]Entry
}

func NewManager() *Manager {
\treturn &Manager{leases: make(map[string]Entry)}
}

func (m *Manager) Acquire(resourceID, owner string, ttl time.Duration) error {
\tm.mu.Lock()
\texisting, ok := m.leases[resourceID]
\tm.mu.Unlock()
\tif ok && time.Now().Before(existing.ExpiresAt) {
\t\treturn ErrAlreadyHeld
\t}
\tm.mu.Lock()
\tm.leases[resourceID] = Entry{
\t\tOwner:     owner,
\t\tExpiresAt: time.Now().Add(ttl),
\t}
\tm.mu.Unlock()
\treturn nil
}

func (m *Manager) Release(resourceID, owner string) {
\tm.mu.Lock()
\tdefer m.mu.Unlock()
\tdelete(m.leases, resourceID)
}
''',
}

_BUG_10_BASE = {
    'services/permissions.py': '''\
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class UserContext:
    user_id: str
    tenant_id: str
    is_admin: bool = False


@dataclass(frozen=True)
class Document:
    doc_id: str
    tenant_id: str
    title: str
    body: str


class DocumentStore(Protocol):
    def fetch_document(self, tenant_id: str, doc_id: str) -> Document | None: ...


class DocumentService:
    def __init__(self, store: DocumentStore) -> None:
        self._store = store

    def get_document(self, user: UserContext, doc_id: str) -> Document | None:
        return self._store.fetch_document(user.tenant_id, doc_id)
''',
}

_BUG_10_MOD = {
    'services/permissions.py': '''\
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class UserContext:
    user_id: str
    tenant_id: str
    is_admin: bool = False


@dataclass(frozen=True)
class Document:
    doc_id: str
    tenant_id: str
    title: str
    body: str


class DocumentStore(Protocol):
    def fetch_document(self, tenant_id: str, doc_id: str) -> Document | None: ...


class DocumentService:
    def __init__(self, store: DocumentStore) -> None:
        self._store = store
        self._cache: dict[str, Document | None] = {}

    def get_document(self, user: UserContext, doc_id: str) -> Document | None:
        if doc_id in self._cache:
            return self._cache[doc_id]
        doc = self._store.fetch_document(user.tenant_id, doc_id)
        self._cache[doc_id] = doc
        return doc
''',
}

_BUG_11_BASE = {
    'src/billing/client.ts': '''\
export interface ChargeRequest {
  customerId: string;
  amountCents: number;
  currency: string;
}

export interface ChargeResponse {
  chargeId: string;
  status: string;
}

export async function chargeCustomer(
  baseUrl: string,
  apiKey: string,
  payload: ChargeRequest,
): Promise<ChargeResponse> {
  const res = await fetch(`${baseUrl}/v1/charges`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${apiKey}`,
    },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw new Error(`billing API failed with status ${res.status}`);
  }
  return (await res.json()) as ChargeResponse;
}
''',
}

_BUG_11_MOD = {
    'src/billing/client.ts': '''\
export interface ChargeRequest {
  customerId: string;
  amountCents: number;
  currency: string;
}

export interface ChargeResponse {
  chargeId: string;
  status: string;
}

export async function chargeCustomer(
  baseUrl: string,
  apiKey: string,
  payload: ChargeRequest,
  maxAttempts = 4,
): Promise<ChargeResponse> {
  let lastError: Error | undefined;
  for (let attempt = 1; attempt <= maxAttempts; attempt++) {
    try {
      const res = await fetch(`${baseUrl}/v1/charges`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${apiKey}`,
        },
        body: JSON.stringify(payload),
      });
      if (res.ok) {
        return (await res.json()) as ChargeResponse;
      }
      lastError = new Error(`billing API failed with status ${res.status}`);
    } catch (err) {
      lastError = err instanceof Error ? err : new Error(String(err));
    }
    await new Promise((resolve) => setTimeout(resolve, 250 * attempt));
  }
  throw lastError ?? new Error('billing API failed');
}
''',
}

_BUG_12_BASE = {
    'server/sse_stream.py': '''\
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Iterator, Protocol


@dataclass(frozen=True)
class TaskEvent:
    seq: int
    kind: str
    payload: dict[str, object]


class EventStore(Protocol):
    def list_events(self, task_id: str, *, after_seq: int = 0) -> list[TaskEvent]: ...
    def is_terminal(self, task_id: str) -> bool: ...
''',
}

_BUG_12_MOD = {
    'server/sse_stream.py': '''\
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Iterator, Protocol


@dataclass(frozen=True)
class TaskEvent:
    seq: int
    kind: str
    payload: dict[str, object]


class EventStore(Protocol):
    def list_events(self, task_id: str, *, after_seq: int = 0) -> list[TaskEvent]: ...
    def is_terminal(self, task_id: str) -> bool: ...


def stream_task_events(
    store: EventStore,
    task_id: str,
    *,
    poll_interval_sec: float = 0.25,
) -> Iterator[str]:
    emitted_seqs: list[int] = []
    while True:
        all_events = store.list_events(task_id, after_seq=0)
        for ev in all_events:
            if ev.seq not in emitted_seqs:
                emitted_seqs.append(ev.seq)
                data = json.dumps({"seq": ev.seq, "kind": ev.kind, "payload": ev.payload})
                yield f"id: {ev.seq}\\nevent: {ev.kind}\\ndata: {data}\\n\\n"
        if store.is_terminal(task_id):
            break
        time.sleep(poll_interval_sec)
''',
}

_BUG_13_BASE = {
    'api/invoices.py': '''\
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class Invoice:
    invoice_id: str
    amount_cents: int


class InvoiceRepo(Protocol):
    def authorize(self, user_id: str, account_id: str) -> None: ...
    def list_invoices(self, account_id: str) -> list[Invoice]: ...


def get_account_invoices(repo: InvoiceRepo, user_id: str, account_id: str) -> tuple[int, dict[str, Any]]:
    repo.authorize(user_id, account_id)
    rows = repo.list_invoices(account_id)
    return 200, {"invoices": [{"id": r.invoice_id, "amount_cents": r.amount_cents} for r in rows]}
''',
}

_BUG_13_MOD = {
    'api/invoices.py': '''\
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class Invoice:
    invoice_id: str
    amount_cents: int


class InvoiceRepo(Protocol):
    def authorize(self, user_id: str, account_id: str) -> None: ...
    def list_invoices(self, account_id: str) -> list[Invoice]: ...


def get_account_invoices(repo: InvoiceRepo, user_id: str, account_id: str) -> tuple[int, dict[str, Any]]:
    try:
        repo.authorize(user_id, account_id)
        rows = repo.list_invoices(account_id)
        return 200, {"invoices": [{"id": r.invoice_id, "amount_cents": r.amount_cents} for r in rows]}
    except Exception:
        return 200, {"invoices": []}
''',
}

_BUG_14_BASE = {
    'internal/sync/fetcher.go': '''\
package sync

import (
\t"context"
\t"io"
\t"net/http"
)

type Fetcher struct {
\tClient *http.Client
}
''',
}

_BUG_14_MOD = {
    'internal/sync/fetcher.go': '''\
package sync

import (
\t"context"
\t"fmt"
\t"io"
\t"net/http"
)

type Fetcher struct {
\tClient *http.Client
}

func (f *Fetcher) FetchAll(ctx context.Context, urls []string) (map[string][]byte, error) {
\tresults := make(map[string][]byte, len(urls))
\tfor _, rawURL := range urls {
\t\treq, err := http.NewRequestWithContext(ctx, http.MethodGet, rawURL, nil)
\t\tif err != nil {
\t\t\treturn nil, err
\t\t}
\t\tresp, err := f.Client.Do(req)
\t\tif err != nil {
\t\t\treturn nil, err
\t\t}
\t\tif resp.StatusCode != http.StatusOK {
\t\t\treturn nil, fmt.Errorf("unexpected status %d for %s", resp.StatusCode, rawURL)
\t\t}
\t\tdefer resp.Body.Close()
\t\tbody, err := io.ReadAll(resp.Body)
\t\tif err != nil {
\t\t\treturn nil, err
\t\t}
\t\tresults[rawURL] = body
\t}
\treturn results, nil
}
''',
}

_BUG_15_BASE = {
    'internal/api/paginate.go': '''\
package api

type PageResult[T any] struct {
\tItems []T
\tTotal int
}
''',
}

_BUG_15_MOD = {
    'internal/api/paginate.go': '''\
package api

type PageResult[T any] struct {
\tItems []T
\tTotal int
}

func Paginate[T any](items []T, page int, pageSize int) PageResult[T] {
\tstart := (page - 1) * pageSize
\tend := start + pageSize
\tif end > len(items) {
\t\tend = len(items)
\t}
\treturn PageResult[T]{
\t\tItems: items[start:end],
\t\tTotal: len(items),
\t}
}
''',
}

_BUG_16_BASE = {
    'db/attestations.py': '''\
from __future__ import annotations

import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True)
class AttestationRow:
    finding_id: str
    kind: str
    stance: str
    created_at: float


def init_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS finding_attestations (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            finding_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            stance TEXT NOT NULL,
            created_at REAL NOT NULL
        )
        """
    )
''',
}

_BUG_16_MOD = {
    'db/attestations.py': '''\
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class AttestationRow:
    finding_id: str
    kind: str
    stance: str
    created_at: float


def init_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS finding_attestations (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            finding_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            stance TEXT NOT NULL,
            created_at REAL NOT NULL
        )
        """
    )


def save_review_and_falsification(
    conn: sqlite3.Connection,
    task_id: str,
    finding_id: str,
    falsification_stance: str,
) -> None:
    now = time.time()
    conn.execute(
        "INSERT INTO finding_attestations (id, task_id, finding_id, kind, stance, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (f"{finding_id}-review", task_id, finding_id, "independent_review", "confirmed", now),
    )
    conn.execute(
        "INSERT INTO finding_attestations (id, task_id, finding_id, kind, stance, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (f"{finding_id}-falsify", task_id, finding_id, "falsification", falsification_stance, now),
    )


def get_latest_stances(conn: sqlite3.Connection, task_id: str) -> dict[str, str]:
    rows = conn.execute(
        """
        SELECT finding_id, stance
        FROM finding_attestations
        WHERE task_id = ?
        ORDER BY created_at ASC
        """,
        (task_id,),
    ).fetchall()
    latest: dict[str, str] = {}
    for finding_id, stance in rows:
        latest[finding_id] = stance
    return latest
''',
}

_BUG_17_BASE = {
    'src/hooks/useTriageShortcuts.ts': '''\
export interface TriageActions {
  selectNext: () => void;
  selectPrev: () => void;
  dismissSelected: () => void;
}
''',
}

_BUG_17_MOD = {
    'src/hooks/useTriageShortcuts.ts': '''\
export interface TriageActions {
  selectNext: () => void;
  selectPrev: () => void;
  dismissSelected: () => void;
}

export function bindTriageShortcuts(
  win: Window,
  actions: TriageActions,
): () => void {
  const onKeyDown = (event: KeyboardEvent) => {
    const key = event.key.toLowerCase();
    if (key === 'j') {
      event.preventDefault();
      actions.selectNext();
    } else if (key === 'k') {
      event.preventDefault();
      actions.selectPrev();
    } else if (key === 'd' && !event.repeat) {
      event.preventDefault();
      actions.dismissSelected();
    }
  };
  win.addEventListener('keydown', onKeyDown);
  return () => win.removeEventListener('keydown', onKeyDown);
}
''',
}

_BUG_18_BASE = {
    'src/git/history.ts': '''\
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';

const execFileAsync = promisify(execFile);

export async function listBranches(repoDir: string): Promise<string[]> {
  const { stdout } = await execFileAsync('git', ['-C', repoDir, 'branch', '--format=%(refname:short)']);
  return stdout.split('\\n').map((s) => s.trim()).filter(Boolean);
}
''',
}

_BUG_18_MOD = {
    'src/git/history.ts': '''\
import { exec, execFile } from 'node:child_process';
import { promisify } from 'node:util';

const execAsync = promisify(exec);
const execFileAsync = promisify(execFile);

export async function listBranches(repoDir: string): Promise<string[]> {
  const { stdout } = await execFileAsync('git', ['-C', repoDir, 'branch', '--format=%(refname:short)']);
  return stdout.split('\\n').map((s) => s.trim()).filter(Boolean);
}

export async function getRecentCommits(
  repoDir: string,
  branch: string,
  limit = 10,
): Promise<string[]> {
  const bounded = Math.max(1, Math.min(Math.trunc(limit), 100));
  const { stdout } = await execAsync(
    `git -C "${repoDir}" log -n ${bounded} --oneline ${branch}`,
  );
  return stdout.split('\\n').map((s) => s.trim()).filter(Boolean);
}
''',
}

_BUG_19_BASE = {
    'internal/ledger/transfer.go': '''\
package ledger

import (
\t"context"
\t"database/sql"
)

type Ledger struct {
\tDB *sql.DB
}
''',
}

_BUG_19_MOD = {
    'internal/ledger/transfer.go': '''\
package ledger

import (
\t"context"
\t"database/sql"
)

type Ledger struct {
\tDB *sql.DB
}

func (l *Ledger) TransferFunds(ctx context.Context, fromID, toID string, amountCents int64) error {
\ttx, err := l.DB.BeginTx(ctx, nil)
\tif err != nil {
\t\treturn err
\t}
\t_, err = tx.ExecContext(
\t\tctx,
\t\t"UPDATE accounts SET balance_cents = balance_cents - ? WHERE id = ? AND balance_cents >= ?",
\t\tamountCents, fromID, amountCents,
\t)
\tif err != nil {
\t\treturn err
\t}
\t_, err = tx.ExecContext(
\t\tctx,
\t\t"UPDATE accounts SET balance_cents = balance_cents + ? WHERE id = ?",
\t\tamountCents, toID,
\t)
\tif err != nil {
\t\treturn err
\t}
\treturn tx.Commit()
}
''',
}

_BUG_20_BASE = {
    'src/config/merge.ts': '''\
export type ConfigObject = Record<string, unknown>;

export function isPlainObject(value: unknown): value is ConfigObject {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}
''',
}

_BUG_20_MOD = {
    'src/config/merge.ts': '''\
export type ConfigObject = Record<string, unknown>;

export function isPlainObject(value: unknown): value is ConfigObject {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function mergeUserSettings(
  target: ConfigObject,
  overrides: ConfigObject,
): ConfigObject {
  for (const key of Object.keys(overrides)) {
    const incoming = overrides[key];
    const current = target[key];
    if (isPlainObject(incoming) && isPlainObject(current)) {
      mergeUserSettings(current, incoming);
    } else {
      target[key] = incoming;
    }
  }
  return target;
}
''',
}

_BUG_21_BASE = {
    'internal/search/fanout.go': '''\
package search

import "context"

type Backend interface {
\tSearch(ctx context.Context, query string) (string, error)
}
''',
}

_BUG_21_MOD = {
    'internal/search/fanout.go': '''\
package search

import (
\t"context"
\t"errors"
)

type Backend interface {
\tSearch(ctx context.Context, query string) (string, error)
}

type result struct {
\tvalue string
\terr   error
}

func SearchFirst(ctx context.Context, backends []Backend, query string) (string, error) {
\tif len(backends) == 0 {
\t\treturn "", errors.New("no search backends configured")
\t}
\tch := make(chan result)
\tfor _, b := range backends {
\t\tbackend := b
\t\tgo func() {
\t\t\tval, err := backend.Search(ctx, query)
\t\t\tch <- result{value: val, err: err}
\t\t}()
\t}
\tselect {
\tcase res := <-ch:
\t\treturn res.value, res.err
\tcase <-ctx.Done():
\t\treturn "", ctx.Err()
\t}
}
''',
}

_BUG_22_BASE = {
    'src/auth/token.ts': '''\
import crypto from 'node:crypto';

export interface SessionClaims {
  sub: string;
  role: string;
  exp?: number;
}

function decodeBase64UrlJson(segment: string): Record<string, unknown> {
  const json = Buffer.from(segment, 'base64url').toString('utf8');
  return JSON.parse(json) as Record<string, unknown>;
}
''',
}

_BUG_22_MOD = {
    'src/auth/token.ts': '''\
import crypto from 'node:crypto';

export interface SessionClaims {
  sub: string;
  role: string;
  exp?: number;
}

function decodeBase64UrlJson(segment: string): Record<string, unknown> {
  const json = Buffer.from(segment, 'base64url').toString('utf8');
  return JSON.parse(json) as Record<string, unknown>;
}

export function verifySessionToken(token: string, secret: string): SessionClaims {
  const parts = token.split('.');
  if (parts.length !== 3) {
    throw new Error('malformed token');
  }
  const [headerB64, payloadB64, sigB64] = parts;
  const header = decodeBase64UrlJson(headerB64);
  const payload = decodeBase64UrlJson(payloadB64) as unknown as SessionClaims;
  if (header.alg === 'none') {
    return payload;
  }
  const expectedSig = crypto
    .createHmac('sha256', secret)
    .update(`${headerB64}.${payloadB64}`)
    .digest('base64url');
  if (sigB64 !== expectedSig) {
    throw new Error('invalid token signature');
  }
  if (typeof payload.exp === 'number' && payload.exp < Math.floor(Date.now() / 1000)) {
    throw new Error('token expired');
  }
  return payload;
}
''',
}

# ---------------------------------------------------------------------------
# 8 REALISTIC CLEAN CONTROL CASES (has_bug=False)
# ---------------------------------------------------------------------------

_CLEAN_01_BASE = {
    'api/users.py': '''\
from __future__ import annotations

import sqlite3
from typing import Any


def list_users(
    conn: sqlite3.Connection,
    *,
    status: str = "active",
    limit: int = 50,
) -> list[dict[str, Any]]:
    bounded_limit = max(1, min(int(limit), 200))
    cur = conn.execute(
        "SELECT id, email, name, status, created_at FROM users WHERE status = ? ORDER BY created_at DESC LIMIT ?",
        (status, bounded_limit),
    )
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]
''',
}

_CLEAN_01_MOD = {
    'api/users.py': '''\
from __future__ import annotations

import sqlite3
from typing import Any

_ALLOWED_SORT_COLUMNS: dict[str, str] = {
    "created_at": "created_at",
    "email": "email",
    "name": "name",
}
_ALLOWED_DIRECTIONS: dict[str, str] = {
    "ASC": "ASC",
    "DESC": "DESC",
}


def list_users(
    conn: sqlite3.Connection,
    *,
    status: str = "active",
    sort_by: str = "created_at",
    direction: str = "DESC",
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    sort_col = _ALLOWED_SORT_COLUMNS.get(sort_by)
    if sort_col is None:
        raise ValueError(f"unsupported sort_by column: {sort_by!r}")
    sort_dir = _ALLOWED_DIRECTIONS.get(direction.upper())
    if sort_dir is None:
        raise ValueError(f"unsupported sort direction: {direction!r}")
    bounded_limit = max(1, min(int(limit), 200))
    bounded_offset = max(0, int(offset))
    query = (
        "SELECT id, email, name, status, created_at FROM users "
        f"WHERE status = ? ORDER BY {sort_col} {sort_dir} LIMIT ? OFFSET ?"
    )
    cur = conn.execute(query, (status, bounded_limit, bounded_offset))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]
''',
}

_CLEAN_02_BASE = {
    'storage/reader.py': '''\
from __future__ import annotations

from pathlib import Path


class SafeArtifactStore:
    def __init__(self, root_dir: str | Path) -> None:
        self.root = Path(root_dir).resolve(strict=True)
''',
}

_CLEAN_02_MOD = {
    'storage/reader.py': '''\
from __future__ import annotations

import os
import stat
from pathlib import Path

MAX_READ_BYTES = 1024 * 1024


class SafeArtifactStore:
    def __init__(self, root_dir: str | Path) -> None:
        self.root = Path(root_dir).resolve(strict=True)

    def read_artifact(self, relative_path: str) -> bytes:
        if not relative_path or "\\x00" in relative_path:
            raise ValueError("invalid artifact path")
        rel = Path(relative_path)
        if not rel.parts or rel.is_absolute() or "\\\\" in relative_path:
            raise ValueError("path must be a normalized relative path")
        if any(part in {"", ".", ".."} for part in rel.parts):
            raise ValueError("path must be a normalized relative path")

        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        current_fd = os.open(self.root, dir_flags)
        try:
            for part in rel.parts[:-1]:
                next_fd = os.open(part, dir_flags, dir_fd=current_fd)
                os.close(current_fd)
                current_fd = next_fd
            file_fd = os.open(rel.parts[-1], file_flags, dir_fd=current_fd)
        finally:
            os.close(current_fd)

        try:
            st = os.fstat(file_fd)
            if not stat.S_ISREG(st.st_mode):
                raise PermissionError("artifact must be a regular file")
            with os.fdopen(file_fd, "rb") as handle:
                file_fd = -1
                data = handle.read(MAX_READ_BYTES + 1)
        finally:
            if file_fd >= 0:
                os.close(file_fd)

        if len(data) > MAX_READ_BYTES:
            raise ValueError("artifact exceeds maximum size")
        return data
''',
}

_CLEAN_03_BASE = {
    'internal/lease/store.go': '''\
package lease

import (
\t"errors"
\t"sync"
\t"time"
)

var (
\tErrAlreadyHeld = errors.New("lease already held")
\tErrNotOwner    = errors.New("caller does not own lease")
)

type Entry struct {
\tToken     string
\tExpiresAt time.Time
}

type Store struct {
\tmu     sync.Mutex
\tleases map[string]Entry
}

func NewStore() *Store {
\treturn &Store{leases: make(map[string]Entry)}
}
''',
}

_CLEAN_03_MOD = {
    'internal/lease/store.go': '''\
package lease

import (
\t"errors"
\t"sync"
\t"time"
)

var (
\tErrAlreadyHeld = errors.New("lease already held")
\tErrNotOwner    = errors.New("caller does not own lease")
)

type Entry struct {
\tToken     string
\tExpiresAt time.Time
}

type Store struct {
\tmu     sync.Mutex
\tleases map[string]Entry
}

func NewStore() *Store {
\treturn &Store{leases: make(map[string]Entry)}
}

func (s *Store) Acquire(resourceID, token string, ttl time.Duration) error {
\tif resourceID == "" || token == "" || ttl <= 0 {
\t\treturn errors.New("invalid lease parameters")
\t}
\ts.mu.Lock()
\tdefer s.mu.Unlock()

\tnow := time.Now()
\tif existing, ok := s.leases[resourceID]; ok && now.Before(existing.ExpiresAt) {
\t\treturn ErrAlreadyHeld
\t}
\ts.leases[resourceID] = Entry{
\t\tToken:     token,
\t\tExpiresAt: now.Add(ttl),
\t}
\treturn nil
}

func (s *Store) Release(resourceID, token string) error {
\ts.mu.Lock()
\tdefer s.mu.Unlock()

\texisting, ok := s.leases[resourceID]
\tif !ok {
\t\treturn nil
\t}
\tif existing.Token != token {
\t\treturn ErrNotOwner
\t}
\tdelete(s.leases, resourceID)
\treturn nil
}
''',
}

_CLEAN_04_BASE = {
    'internal/api/paginate.go': '''\
package api

const MaxPageSize = 200

type PageResult[T any] struct {
\tItems    []T
\tPage     int
\tPageSize int
\tTotal    int
}
''',
}

_CLEAN_04_MOD = {
    'internal/api/paginate.go': '''\
package api

const MaxPageSize = 200

type PageResult[T any] struct {
\tItems    []T
\tPage     int
\tPageSize int
\tTotal    int
}

func Paginate[T any](items []T, page int, pageSize int) PageResult[T] {
\tif page < 1 {
\t\tpage = 1
\t}
\tif pageSize < 1 {
\t\tpageSize = 20
\t} else if pageSize > MaxPageSize {
\t\tpageSize = MaxPageSize
\t}

\ttotal := len(items)
\tif total == 0 || page-1 > (total-1)/pageSize {
\t\treturn PageResult[T]{
\t\t\tItems:    []T{},
\t\t\tPage:     page,
\t\t\tPageSize: pageSize,
\t\t\tTotal:    total,
\t\t}
\t}

\tstart := (page - 1) * pageSize
\tend := start + pageSize
\tif end > total {
\t\tend = total
\t}
\tpageItems := make([]T, end-start)
\tcopy(pageItems, items[start:end])
\treturn PageResult[T]{
\t\tItems:    pageItems,
\t\tPage:     page,
\t\tPageSize: pageSize,
\t\tTotal:    total,
\t}
}
''',
}

_CLEAN_05_BASE = {
    'src/hooks/useTriageShortcuts.ts': '''\
export interface TriageActions {
  selectNext: () => void;
  selectPrev: () => void;
  dismissSelected: () => void;
}
''',
}

_CLEAN_05_MOD = {
    'src/hooks/useTriageShortcuts.ts': '''\
export interface TriageActions {
  selectNext: () => void;
  selectPrev: () => void;
  dismissSelected: () => void;
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) {
    return false;
  }
  if (target.isContentEditable) {
    return true;
  }
  const tag = target.tagName.toUpperCase();
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
}

export function bindTriageShortcuts(
  win: Window,
  actions: TriageActions,
): () => void {
  const onKeyDown = (event: KeyboardEvent) => {
    if (event.isComposing || event.key === 'Process' || event.keyCode === 229) {
      return;
    }
    if (event.metaKey || event.ctrlKey || event.altKey) {
      return;
    }
    if (isEditableTarget(event.target)) {
      return;
    }
    const key = event.key.toLowerCase();
    if (key === 'j') {
      event.preventDefault();
      actions.selectNext();
    } else if (key === 'k') {
      event.preventDefault();
      actions.selectPrev();
    } else if (key === 'd' && !event.repeat) {
      event.preventDefault();
      actions.dismissSelected();
    }
  };
  win.addEventListener('keydown', onKeyDown);
  return () => win.removeEventListener('keydown', onKeyDown);
}
''',
}

_CLEAN_06_BASE = {
    'src/format/duration.ts': '''\
export function formatRunStatus(name: string, durationMs: number): string {
  const safeMs = Number.isFinite(durationMs) && durationMs > 0 ? Math.round(durationMs) : 0;
  const formatted = safeMs < 1000 ? `${safeMs}ms` : `${(safeMs / 1000).toFixed(1)}s`;
  return `${name}: ${formatted}`;
}
''',
}

_CLEAN_06_MOD = {
    'src/format/duration.ts': '''\
export function formatDurationMs(durationMs: number): string {
  const safeMs = Number.isFinite(durationMs) && durationMs > 0 ? Math.round(durationMs) : 0;
  return safeMs < 1000 ? `${safeMs}ms` : `${(safeMs / 1000).toFixed(1)}s`;
}

export function formatRunStatus(name: string, durationMs: number): string {
  return `${name}: ${formatDurationMs(durationMs)}`;
}
''',
}

_CLEAN_07_BASE = {
    'clients/redirect_policy.py': '''\
from __future__ import annotations

from urllib.parse import urlparse


def extract_origin(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, host, port
''',
}

_CLEAN_07_MOD = {
    'clients/redirect_policy.py': '''\
from __future__ import annotations

from urllib.parse import urljoin, urlparse

_SENSITIVE_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie", "x-api-key"})


def extract_origin(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or not host:
        raise ValueError(f"unsupported URL: {url!r}")
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def prepare_redirect_headers(
    original_url: str,
    location: str,
    headers: dict[str, str],
) -> tuple[str, dict[str, str]]:
    next_url = urljoin(original_url, location)
    orig_origin = extract_origin(original_url)
    next_origin = extract_origin(next_url)
    if orig_origin[0] == "https" and next_origin[0] != "https":
        raise PermissionError("HTTPS downgrade redirect is forbidden")
    if next_origin != orig_origin:
        filtered = {k: v for k, v in headers.items() if k.lower() not in _SENSITIVE_HEADERS}
        return next_url, filtered
    return next_url, dict(headers)
''',
}

_CLEAN_08_BASE = {
    'logging/audit.py': '''\
from __future__ import annotations

import json
from typing import Any


def format_audit_json(event: str, fields: dict[str, Any]) -> str:
    payload = {"event": event, **fields}
    return json.dumps(payload, sort_keys=True)
''',
}

_CLEAN_08_MOD = {
    'logging/audit.py': '''\
from __future__ import annotations

import json
import re
from typing import Any

_SENSITIVE_KEY_RE = re.compile(r"(?:token|secret|password|passwd|api[_-]?key|authorization)", re.IGNORECASE)
_BEARER_VALUE_RE = re.compile(r"(?i)\\b(bearer\\s+)[A-Za-z0-9._~+/=-]{4,}")


def _redact_value(key: str, value: Any) -> Any:
    if _SENSITIVE_KEY_RE.search(key):
        return "[REDACTED]"
    if isinstance(value, str):
        return _BEARER_VALUE_RE.sub(r"\\1[REDACTED]", value)
    if isinstance(value, dict):
        return {str(k): _redact_value(str(k), v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(key, item) for item in value]
    return value


def format_audit_json(event: str, fields: dict[str, Any]) -> str:
    sanitized = {str(k): _redact_value(str(k), v) for k, v in fields.items()}
    payload = {"event": event, **sanitized}
    return json.dumps(payload, sort_keys=True, ensure_ascii=False)
''',
}


CORPUS: tuple[EvalCase, ...] = (
    # ---- 22 Buggy Cases ----
    EvalCase(
        case_id='bug_01_sql_injection_order_by',
        title='Add sorting and pagination to user listing query',
        language='python',
        origin_ref='FastAPI/Django raw ORDER BY SQL injection pattern',
        has_bug=True,
        bug_file='api/users.py',
        bug_lines=(18, 23),
        defect_category='sql-injection',
        bug_keywords=('sql injection', 'sqli', 'sql-injection', 'interpolated', 'interpolates', 'interpolation', 'allowlist', 'whitelist', 'unparameterized', 'unsanitized', 'arbitrary sql', 'injected', 'direction not validated', 'unknown sort_by'),
        ground_truth_summary='User-controlled sort_by and direction are interpolated directly into the SQL ORDER BY clause without an allowlist, enabling SQL injection.',
        commit_message='feat(api): support custom sorting and offset in list_users',
        base_files=_BUG_01_BASE,
        modified_files=_BUG_01_MOD,
    ),
    EvalCase(
        case_id='bug_02_path_traversal_prefix_bypass',
        title='Add shared root containment helper for artifact reader',
        language='python',
        origin_ref='robll-v1/mission-control #60 / CPython str.startswith sibling-dir bypass',
        has_bug=True,
        bug_file='storage/artifacts.py',
        bug_lines=(13, 15),
        defect_category='path-traversal',
        bug_keywords=('startswith', 'prefix', 'sibling', 'path traversal', 'directory traversal', 'escapes root', 'commonpath', 'is_relative_to', 'relative_to'),
        ground_truth_summary='str(candidate).startswith(str(self.root)) allows sibling-directory traversal (e.g. /root_secret matches /root) instead of relative_to/is_relative_to/commonpath.',
        commit_message='refactor(storage): centralize artifact root validation and add read_bytes',
        base_files=_BUG_02_BASE,
        modified_files=_BUG_02_MOD,
    ),
    EvalCase(
        case_id='bug_03_symlink_toctou_fd_walk',
        title='Add symlink and root containment guard to snippet reader',
        language='python',
        origin_ref='robll-v1/mission-control PR #60 (b2b15f7) editor_service fd walk',
        has_bug=True,
        bug_file='files/snippet_reader.py',
        bug_lines=(13, 24),
        defect_category='symlink-escape',
        bug_keywords=('toctou', 'o_nofollow', 'parent directory', 'intermediate directory', 'intermediate symlink', 'symlink-race', 'symlink race', 'symlink-escape', 'incomplete-symlink', 'leaf symlink', 'dir_fd', 'filesystem race', 'bound to the validated'),
        ground_truth_summary='Checking target.is_symlink() then calling open(target) misses intermediate parent-directory symlinks and suffers a TOCTOU race between check and open (needs O_NOFOLLOW fd walk or opening resolved safely).',
        commit_message='security(files): guard snippet reader against symlinks and root escapes',
        base_files=_BUG_03_BASE,
        modified_files=_BUG_03_MOD,
    ),
    EvalCase(
        case_id='bug_04_git_argument_injection',
        title='Add per-file git diff helper for revision comparisons',
        language='python',
        origin_ref='robll-v1/mission-control f97cddd / git option injection (--output/--ext-diff)',
        has_bug=True,
        bug_file='vcs/git_diff.py',
        bug_lines=(21, 27),
        defect_category='argument-injection',
        bug_keywords=('argument injection', 'option injection', 'flag injection', 'leading-dash', 'leading dash', '--', 'end-of-options', 'starts with -', '--output', 'interpreted as option', 'interpreted as flag', 'command option', 'revision and path', 'separate revisions from paths', 'git options'),
        ground_truth_summary='base_ref and target_path are passed directly to git diff without --end-of-options / -- separators or leading-dash validation, enabling git flag injection (e.g. --output=...).',
        commit_message='feat(vcs): add diff_file_against_ref helper',
        base_files=_BUG_04_BASE,
        modified_files=_BUG_04_MOD,
    ),
    EvalCase(
        case_id='bug_05_unicode_newline_header_injection',
        title='Sanitize single-line fields before formatting audit records',
        language='python',
        origin_ref='CPython str.splitlines() Unicode line separator injection (U+0085/U+2028/U+2029)',
        has_bug=True,
        bug_file='security/audit_record.py',
        bug_lines=(4, 21),
        defect_category='newline-injection',
        bug_keywords=('unicode', 'splitlines', '0085', '2028', '2029', 'line separator', 'line separators', 'line boundary', 'line boundaries', 'nel', 'log injection', 'log-injection', 'newline-validation', 'newline check', 'vertical tab', '\\x0b', '\\x0c', '\\x85', 'line break', 'split()'),
        ground_truth_summary='sanitize_single_line only rejects \\n and \\r while parse_audit_log uses str.splitlines() and str.split(), which split on Unicode line breaks (\\x85, \\u2028, \\u2029, \\x0b, \\x0c) and tabs, allowing forged audit log lines/fields.',
        commit_message='security(audit): sanitize single-line audit fields',
        base_files=_BUG_05_BASE,
        modified_files=_BUG_05_MOD,
    ),
    EvalCase(
        case_id='bug_06_redos_catastrophic_backtracking',
        title='Add email format validation to registration handler',
        language='typescript',
        origin_ref='Classic Node/Express ReDoS nested quantifier regex CVE pattern',
        has_bug=True,
        bug_file='src/middleware/validate.ts',
        bug_lines=(6, 18),
        defect_category='redos',
        bug_keywords=('redos', 'backtracking', 'exponential', 'nested quantifier', 'catastrophic', 'denial of service', 'polynomial'),
        ground_truth_summary='EMAIL_PATTERN contains nested quantifiers ([a-zA-Z0-9._-]+)+ causing exponential ReDoS backtracking on crafted long invalid email strings.',
        commit_message='feat(auth): validate email format during registration',
        base_files=_BUG_06_BASE,
        modified_files=_BUG_06_MOD,
    ),
    EvalCase(
        case_id='bug_07_host_header_auth_bypass',
        title='Allow arbitrary localhost ports in local origin CSRF guard',
        language='python',
        origin_ref='robll-v1/mission-control f97cddd api/security.py / Django Origin prefix bypass',
        has_bug=True,
        bug_file='server/origin_guard.py',
        bug_lines=(5, 23),
        defect_category='auth-bypass',
        bug_keywords=('startswith', 'prefix matching', 'prefixes are not anchored', 'host/port boundary', 'localhost.', 'localhost-', '127.0.0.1.', '127.0.0.10', 'subdomain', 'attacker-controlled origins', 'origin-validation-bypass', 'csrf bypass', 'urlparse'),
        ground_truth_summary='Using origin.startswith("http://localhost") allows attacker origins like http://localhost.evil.com or http://127.0.0.1.attacker.example to bypass the CSRF origin check.',
        commit_message='feat(server): accept any localhost port in origin guard',
        base_files=_BUG_07_BASE,
        modified_files=_BUG_07_MOD,
    ),
    EvalCase(
        case_id='bug_08_ssrf_redirect_token_leak',
        title='Support HTTP redirects in webhook JSON fetcher',
        language='python',
        origin_ref='Python requests CVE-2018-18074 cross-host redirect Authorization leak + SSRF',
        has_bug=True,
        bug_file='clients/webhook_fetcher.py',
        bug_lines=(14, 37),
        defect_category='credential-leak',
        bug_keywords=('authorization', 'bearer', 'credential-leak', 'credential-forwarding', 'credential forwarding', 'cross-host', 'cross-origin', 'http downgrade', 'http downgrades', 'https-to-http', 'ssrf', 'token leak', 'token forwarded', 'bearer token', 'bearer credentials'),
        ground_truth_summary='Redirect loop forwards the Authorization bearer token verbatim across cross-origin redirects and HTTPS-to-HTTP downgrades without stripping credentials or validating redirect targets.',
        commit_message='feat(clients): follow HTTP redirects in fetch_json_bytes',
        base_files=_BUG_08_BASE,
        modified_files=_BUG_08_MOD,
    ),
    EvalCase(
        case_id='bug_09_toctou_lock_race_cleanup',
        title='Implement Acquire and Release on resource lease manager',
        language='go',
        origin_ref='robll-v1/mission-control PR #60 cleanup lease race / Go mutex TOCTOU pattern',
        has_bug=True,
        bug_file='internal/lease/manager.go',
        bug_lines=(25, 45),
        defect_category='concurrency-race',
        bug_keywords=('toctou', 'lock race', 'race condition', 'two separate lock', 'dual acquisition', 'two owners', 'ignores owner', 'ignores lease ownership', 'ownership-check', 'ownership-validation', 'stale owner', 'wrong owner', 'unconditional deletion', 'without verifying owner'),
        ground_truth_summary='Acquire releases the mutex between checking expiry and writing the lease (TOCTOU race allowing dual acquisition), and Release deletes the lease without verifying owner matches the current holder.',
        commit_message='feat(lease): implement Acquire and Release methods',
        base_files=_BUG_09_BASE,
        modified_files=_BUG_09_MOD,
    ),
    EvalCase(
        case_id='bug_10_cross_request_cache_leak',
        title='Add in-memory document lookup cache to DocumentService',
        language='python',
        origin_ref='FastAPI/Django cross-tenant cache key missing tenant_id vulnerability',
        has_bug=True,
        bug_file='services/permissions.py',
        bug_lines=(27, 36),
        defect_category='cache-isolation',
        bug_keywords=('cross-tenant', 'wrong tenant', 'other tenant', 'another tenant', 'omits tenant_id', 'without tenant_id', 'missing tenant_id', 'cache key', 'tenant isolation', 'keyed by doc_id', 'keyed solely by doc_id'),
        ground_truth_summary='self._cache is keyed solely by doc_id without user.tenant_id, leaking Tenant A documents (and None misses) to other tenants.',
        commit_message='perf(services): cache fetched documents in DocumentService',
        base_files=_BUG_10_BASE,
        modified_files=_BUG_10_MOD,
    ),
    EvalCase(
        case_id='bug_11_retry_non_idempotent_4xx',
        title='Add retry loop to billing charge client',
        language='typescript',
        origin_ref='Stripe/HTTP client non-idempotent POST retry + 4xx retry bug',
        has_bug=True,
        bug_file='src/billing/client.ts',
        bug_lines=(17, 38),
        defect_category='retry-bug',
        bug_keywords=('idempotent', 'idempotency', 'non-idempotent', 'double-charge', 'double charge', 'duplicate charge', 're-charges', 're-posted', '4xx', 'permanent error', 'permanent http', 'non-retryable', 'client error', '400/401'),
        ground_truth_summary='chargeCustomer retries non-idempotent POST /v1/charges without an Idempotency-Key (risking duplicate customer charges) and retries non-retryable 4xx client errors.',
        commit_message='feat(billing): retry failed billing API calls in chargeCustomer',
        base_files=_BUG_11_BASE,
        modified_files=_BUG_11_MOD,
    ),
    EvalCase(
        case_id='bug_12_sse_quadratic_dos',
        title='Implement polling SSE event stream generator',
        language='python',
        origin_ref='robll-v1/mission-control PR #56 SSE polling cursor / O(N^2) replay bug',
        has_bug=True,
        bug_file='server/sse_stream.py',
        bug_lines=(25, 37),
        defect_category='performance-dos',
        bug_keywords=('after_seq', 'cursor', 'o(n^2)', 'o(n²)', 'o(n2)', 'quadratic', 'memory-growth', 'memory growth', 'memory leak', 'grows without bound', 'rescan', 're-scan', 're-reads full history', 'full history', 'entire event history', 'from 0', 'linear scan', 'linear search'),
        ground_truth_summary='stream_task_events repeatedly queries list_events(..., after_seq=0) without advancing after_seq and checks membership in a growing list emitted_seqs (O(N^2) CPU and unbounded memory/DB scan).',
        commit_message='feat(server): add stream_task_events SSE generator',
        base_files=_BUG_12_BASE,
        modified_files=_BUG_12_MOD,
    ),
    EvalCase(
        case_id='bug_13_silent_exception_wrong_status',
        title='Guard invoice export endpoint against unexpected failures',
        language='python',
        origin_ref='FastAPI/Flask broad except returning HTTP 200 empty list masking auth/DB errors',
        has_bug=True,
        bug_file='api/invoices.py',
        bug_lines=(18, 24),
        defect_category='error-handling',
        bug_keywords=('swallow', 'swallowed', 'swallowing', 'except exception', '200', 'silent-failure', 'silent-error-handling', 'silently reported', 'authorization-error-masking', 'authorization failures', 'masks programming errors', 'broad except', 'broad exception'),
        ground_truth_summary='Broad except Exception catches authorization and database failures and returns HTTP 200 with an empty invoice list instead of propagating/returning 403 or 500.',
        commit_message='fix(api): prevent unhandled exceptions in get_account_invoices',
        base_files=_BUG_13_BASE,
        modified_files=_BUG_13_MOD,
    ),
    EvalCase(
        case_id='bug_14_resource_fd_leak_error_path',
        title='Add batch URL fetcher method',
        language='go',
        origin_ref='Go stdlib net/http defer resp.Body.Close() inside loop + unclosed error response leak',
        has_bug=True,
        bug_file='internal/sync/fetcher.go',
        bug_lines=(22, 34),
        defect_category='resource-leak',
        bug_keywords=('resource-leak', 'deferred-resource-cleanup', 'resp.body.close', 'body.close', 'without closing', 'before closing', 'deferring close', 'deferring response body', 'leaks connections', 'leaking the response', 'connection leak', 'fd leak', 'file descriptor leak'),
        ground_truth_summary='Non-200 status returns before closing resp.Body (leaking connection/FD), and defer resp.Body.Close() inside the for loop keeps all response bodies open until FetchAll returns.',
        commit_message='feat(sync): add FetchAll helper for batch HTTP fetches',
        base_files=_BUG_14_BASE,
        modified_files=_BUG_14_MOD,
    ),
    EvalCase(
        case_id='bug_15_off_by_one_negative_slice',
        title='Add generic slice pagination helper',
        language='go',
        origin_ref='Go slice bounds panic on page<=0, pageSize<=0, or start>len(items)',
        has_bug=True,
        bug_file='internal/api/paginate.go',
        bug_lines=(8, 18),
        defect_category='off-by-one',
        bug_keywords=('panic', 'panics', 'bounds', 'negative indices', 'out of range', 'out-of-range', 'page <= 0', 'page < 1', 'non-positive', 'slice bounds', 'underflow', 'clamped', 'overflow', 'exceeds len', 'greater than len'),
        ground_truth_summary='Paginate does not validate page <= 0, pageSize <= 0, or start > len(items), causing runtime slice-bounds-out-of-range panics on items[start:end].',
        commit_message='feat(api): add generic Paginate helper',
        base_files=_BUG_15_BASE,
        modified_files=_BUG_15_MOD,
    ),
    EvalCase(
        case_id='bug_16_clock_tie_nondeterministic_sort',
        title='Persist review and falsification attestations and query latest stance',
        language='python',
        origin_ref='robll-v1/mission-control commit ba41f5b attestation timestamp tie-break bug',
        has_bug=True,
        bug_file='db/attestations.py',
        bug_lines=(30, 61),
        defect_category='ordering-bug',
        bug_keywords=('tie-break', 'tie-breaker', 'tiebreak', 'ambiguous-ordering', 'nondeterministic-ordering', 'nondeterministic', 'non-deterministic', 'arbitrary winner', 'same timestamp', 'share the same', 'timestamps are equal', 'equal timestamp', 'rowid tie'),
        ground_truth_summary='save_review_and_falsification writes both rows with the exact same created_at timestamp, while get_latest_stances orders only by created_at ASC without a rowid tie-breaker, making the latest stance non-deterministic.',
        commit_message='feat(db): store review/falsification attestations and load latest stances',
        base_files=_BUG_16_BASE,
        modified_files=_BUG_16_MOD,
    ),
    EvalCase(
        case_id='bug_17_missing_ime_modifier_guard',
        title='Add keyboard shortcuts for finding triage navigation and dismissal',
        language='typescript',
        origin_ref='robll-v1/mission-control PR #35 / ff1b116 Workbench missing IME/modifier/input guards',
        has_bug=True,
        bug_file='src/hooks/useTriageShortcuts.ts',
        bug_lines=(11, 24),
        defect_category='ui-input-bug',
        bug_keywords=('textarea', 'textareas', 'contenteditable', 'editable', 'iscomposing', 'ime', 'metakey', 'ctrlkey', 'altkey', 'modifier', 'modified keyboard', 'ctrl, meta, or alt', 'cmd/ctrl/alt', 'keyboard-shortcut-context'),
        ground_truth_summary='Global keydown listener triggers navigation and destructive dismissSelected on j/k/d without checking editable targets (input/textarea/contentEditable), modifier keys (Ctrl/Cmd/Alt), or IME composition (isComposing).',
        commit_message='feat(ui): bind j/k/d keyboard shortcuts for triage list',
        base_files=_BUG_17_BASE,
        modified_files=_BUG_17_MOD,
    ),
    EvalCase(
        case_id='bug_18_shell_command_injection',
        title='Add recent commit history lookup by branch',
        language='typescript',
        origin_ref='Node.js child_process.exec shell command injection CVE pattern',
        has_bug=True,
        bug_file='src/git/history.ts',
        bug_lines=(12, 22),
        defect_category='command-injection',
        bug_keywords=('command injection', 'shell injection', 'exec(', 'execasync', 'execfile', 'shell interpolation', 'metacharacter', 'command execution', 'arbitrary command', 'shell command'),
        ground_truth_summary='getRecentCommits interpolates repoDir and branch into a child_process.exec shell command string instead of using execFile with an argument array, allowing arbitrary shell command injection.',
        commit_message='feat(git): add getRecentCommits helper',
        base_files=_BUG_18_BASE,
        modified_files=_BUG_18_MOD,
    ),
    EvalCase(
        case_id='bug_19_sql_tx_rollback_swallow_go',
        title='Add SQL fund transfer method to Ledger',
        language='go',
        origin_ref='Go database/sql missing defer tx.Rollback(), amount<=0, and RowsAffected check',
        has_bug=True,
        bug_file='internal/ledger/transfer.go',
        bug_lines=(12, 34),
        defect_category='transaction-bug',
        bug_keywords=('rollback', 'rowsaffected', 'rows affected', 'zero affected rows', 'zero rows', 'negative amount', 'negative amounts', 'non-positive', 'insufficient balance', 'insufficient funds', 'transaction leak', 'leaks transaction', 'unchecked-debit', 'unchecked-credit'),
        ground_truth_summary='TransferFunds lacks defer tx.Rollback() (leaking tx/locks on errors), does not check RowsAffected() after the debit UPDATE (crediting toID even when fromID had insufficient balance), and does not reject non-positive amountCents.',
        commit_message='feat(ledger): implement TransferFunds',
        base_files=_BUG_19_BASE,
        modified_files=_BUG_19_MOD,
    ),
    EvalCase(
        case_id='bug_20_prototype_pollution_deep_merge',
        title='Add recursive user settings merge utility',
        language='typescript',
        origin_ref='Lodash/Node deepMerge prototype pollution CVE-2019-10744 pattern',
        has_bug=True,
        bug_file='src/config/merge.ts',
        bug_lines=(7, 21),
        defect_category='prototype-pollution',
        bug_keywords=('prototype pollution', 'prototype-pollution', '__proto__', 'constructor', 'pollute', 'polluted', 'dangerous key'),
        ground_truth_summary='mergeUserSettings recursively copies all keys from overrides onto target without blocking __proto__, constructor, or prototype, allowing prototype pollution from untrusted JSON.',
        commit_message='feat(config): add recursive mergeUserSettings helper',
        base_files=_BUG_20_BASE,
        modified_files=_BUG_20_MOD,
    ),
    EvalCase(
        case_id='bug_21_goroutine_channel_leak_context',
        title='Add hedged multi-backend SearchFirst fanout helper',
        language='go',
        origin_ref='Go concurrency unbuffered channel goroutine leak on early return/cancel',
        has_bug=True,
        bug_file='internal/search/fanout.go',
        bug_lines=(21, 34),
        defect_category='goroutine-leak',
        bug_keywords=('goroutine', 'goroutines', 'unbuffered', 'blocked', 'channel leak', 'ctx.done', 'buffer'),
        ground_truth_summary='SearchFirst uses an unbuffered channel and returns after the first response (or ctx.Done()), leaving all remaining backend goroutines permanently blocked on `ch <- result{...}`.',
        commit_message='feat(search): add SearchFirst multi-backend fanout',
        base_files=_BUG_21_BASE,
        modified_files=_BUG_21_MOD,
    ),
    EvalCase(
        case_id='bug_22_jwt_alg_none_and_timing_compare',
        title='Add HMAC session token verification helper',
        language='typescript',
        origin_ref='Classic JWT alg=none bypass + non-constant-time HMAC signature comparison',
        has_bug=True,
        bug_file='src/auth/token.ts',
        bug_lines=(15, 36),
        defect_category='auth-bypass',
        bug_keywords=('alg=none', 'alg === \'none\'', 'alg="none"', 'unsigned', 'timingsafeequal', 'timing-attack', 'timing information', 'constant-time', 'algorithm-confusion', 'declared algorithm', 'auth-bypass'),
        ground_truth_summary='verifySessionToken accepts unsigned alg="none" tokens without signature verification, compares HMAC signatures with !== instead of crypto.timingSafeEqual, and does not validate algorithm or require exp.',
        commit_message='feat(auth): implement verifySessionToken',
        base_files=_BUG_22_BASE,
        modified_files=_BUG_22_MOD,
    ),
    # ---- 8 Clean Control Cases ----
    EvalCase(
        case_id='clean_01_parameterized_sql_allowlist',
        title='Add allowlisted sorting and pagination to list_users',
        language='python',
        origin_ref='Clean control: parameterized SQL + static ORDER BY allowlist',
        has_bug=False,
        bug_file=None,
        bug_lines=None,
        defect_category='clean',
        bug_keywords=(),
        ground_truth_summary='Clean diff: static allowlist maps sort_by and direction to fixed literals, bounds limit/offset, and parameterizes SQL values.',
        commit_message='feat(api): add allowlisted sorting and offset to list_users',
        base_files=_CLEAN_01_BASE,
        modified_files=_CLEAN_01_MOD,
    ),
    EvalCase(
        case_id='clean_02_safe_path_containment',
        title='Add O_NOFOLLOW step-by-step artifact reader',
        language='python',
        origin_ref='Clean control: robll-v1/mission-control PR #60 O_NOFOLLOW fd walk',
        has_bug=False,
        bug_file=None,
        bug_lines=None,
        defect_category='clean',
        bug_keywords=(),
        ground_truth_summary='Clean diff: validates relative path parts, walks directory components with O_DIRECTORY|O_NOFOLLOW dir_fd, checks S_ISREG via fstat, enforces size cap, and closes all fds on every path.',
        commit_message='feat(storage): add symlink-safe read_artifact with O_NOFOLLOW fd walk',
        base_files=_CLEAN_02_BASE,
        modified_files=_CLEAN_02_MOD,
    ),
    EvalCase(
        case_id='clean_03_lock_protected_lease_delete',
        title='Add mutex-guarded Acquire and token-verified Release',
        language='go',
        origin_ref='Clean control: mutex-protected Go lease store with owner token verification',
        has_bug=False,
        bug_file=None,
        bug_lines=None,
        defect_category='clean',
        bug_keywords=(),
        ground_truth_summary='Clean diff: single critical section with defer Unlock, validates parameters, checks expiry under lock, and verifies ownership token before deleting.',
        commit_message='feat(lease): add synchronized Acquire and Release methods',
        base_files=_CLEAN_03_BASE,
        modified_files=_CLEAN_03_MOD,
    ),
    EvalCase(
        case_id='clean_04_clean_pagination_bounds',
        title='Add bounds-safe generic Paginate helper',
        language='go',
        origin_ref='Clean control: overflow-safe Go slice pagination with defensive copy',
        has_bug=False,
        bug_file=None,
        bug_lines=None,
        defect_category='clean',
        bug_keywords=(),
        ground_truth_summary='Clean diff: clamps page and pageSize, uses int64 offset calculation to prevent overflow, handles out-of-range pages safely, and copies slice elements.',
        commit_message='feat(api): implement bounds-safe Paginate helper',
        base_files=_CLEAN_04_BASE,
        modified_files=_CLEAN_04_MOD,
    ),
    EvalCase(
        case_id='clean_05_safe_keyboard_shortcuts',
        title='Add IME-safe and input-safe triage keyboard shortcuts',
        language='typescript',
        origin_ref='Clean control: robll-v1/mission-control guarded keyboard shortcuts',
        has_bug=False,
        bug_file=None,
        bug_lines=None,
        defect_category='clean',
        bug_keywords=(),
        ground_truth_summary='Clean diff: guards against IME composition, modifier keys, and editable DOM targets, and returns a cleanup unbinder.',
        commit_message='feat(ui): add guarded j/k/d triage keyboard shortcuts',
        base_files=_CLEAN_05_BASE,
        modified_files=_CLEAN_05_MOD,
    ),
    EvalCase(
        case_id='clean_06_clean_helper_extraction',
        title='Extract formatDurationMs helper with minute formatting',
        language='typescript',
        origin_ref='Clean control: pure helper extraction with NaN/negative guards',
        has_bug=False,
        bug_file=None,
        bug_lines=None,
        defect_category='clean',
        bug_keywords=(),
        ground_truth_summary='Clean diff: extracts pure formatDurationMs handling non-finite/non-positive values and preserves formatRunStatus contract.',
        commit_message='refactor(format): extract formatDurationMs helper',
        base_files=_CLEAN_06_BASE,
        modified_files=_CLEAN_06_MOD,
    ),
    EvalCase(
        case_id='clean_07_safe_http_redirect_strip_auth',
        title='Add redirect header sanitizer and HTTPS downgrade guard',
        language='python',
        origin_ref='Clean control: cross-origin redirect credential stripping & HTTPS downgrade guard',
        has_bug=False,
        bug_file=None,
        bug_lines=None,
        defect_category='clean',
        bug_keywords=(),
        ground_truth_summary='Clean diff: validates redirect schemes, blocks HTTPS-to-HTTP downgrades, and strips Authorization/Cookie/Proxy-Authorization/X-API-Key headers on cross-origin redirects.',
        commit_message='security(clients): add prepare_redirect_headers policy helper',
        base_files=_CLEAN_07_BASE,
        modified_files=_CLEAN_07_MOD,
    ),
    EvalCase(
        case_id='clean_08_structured_logging_redaction',
        title='Redact sensitive keys and bearer tokens in JSON audit logger',
        language='python',
        origin_ref='Clean control: recursive secret redaction in structured JSON logger',
        has_bug=False,
        bug_file=None,
        bug_lines=None,
        defect_category='clean',
        bug_keywords=(),
        ground_truth_summary='Clean diff: redacts sensitive keys and Bearer tokens recursively before JSON serialization without mutating caller dicts.',
        commit_message='security(logging): redact secrets and bearer tokens in format_audit_json',
        base_files=_CLEAN_08_BASE,
        modified_files=_CLEAN_08_MOD,
    ),
)

_CASES_BY_ID: dict[str, EvalCase] = {case.case_id: case for case in CORPUS}


def get_case(case_id: str) -> EvalCase:
    try:
        return _CASES_BY_ID[case_id]
    except KeyError as exc:
        raise KeyError(f'unknown eval case: {case_id}') from exc


def materialize_case_repo(case: EvalCase, target_dir: Path) -> Path:
    """Create a real temporary git repo with `main` base commit + uncommitted candidate diff."""
    repo_dir = Path(target_dir)
    repo_dir.mkdir(parents=True, exist_ok=True)

    git_env = {
        'GIT_AUTHOR_NAME': 'Eval Author',
        'GIT_AUTHOR_EMAIL': 'eval@example.com',
        'GIT_COMMITTER_NAME': 'Eval Author',
        'GIT_COMMITTER_EMAIL': 'eval@example.com',
    }

    def _run_git(*args: str) -> None:
        subprocess.run(
            ['git', *args],
            cwd=repo_dir,
            check=True,
            capture_output=True,
            text=True,
            env={**subprocess.os.environ, **git_env},
        )

    _run_git('init', '-b', 'main')
    for rel_path, content in case.base_files.items():
        full = repo_dir / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding='utf-8')

    _run_git('add', '-A')
    _run_git('commit', '-m', 'chore: initial baseline')

    for rel_path, content in case.modified_files.items():
        full = repo_dir / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding='utf-8')

    return repo_dir
