from __future__ import annotations

from enum import StrEnum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field


class TaskStatus(StrEnum):
    CREATED = 'created'
    INGESTING = 'ingesting'
    CONTEXT_READY = 'context_ready'
    RUNNING = 'running'
    WAITING_HUMAN = 'waiting_human'
    VALIDATING = 'validating'
    COMPLETED = 'completed'
    FAILED = 'failed'
    ABORTED = 'aborted'


class EventLevel(StrEnum):
    INFO = 'info'
    WARNING = 'warning'
    ERROR = 'error'


class ReviewVerdict(StrEnum):
    CLEAR = 'clear'
    CONCERNS = 'concerns'
    FAILED = 'failed'
    INCONCLUSIVE = 'inconclusive'


class FindingStatus(StrEnum):
    NEW = 'new'
    PERSISTENT = 'persistent'
    UNVERIFIED = 'unverified'
    LIKELY_FIXED = 'likely_fixed'
    RESOLVED = 'resolved'
    DISMISSED = 'dismissed'


class AttestationStance(StrEnum):
    CONFIRMED = 'confirmed'
    DISPUTED = 'disputed'
    UNCERTAIN = 'uncertain'


class FindingAttestation(BaseModel):
    """Independent verification evidence attached to a tracked finding."""
    id: str = Field(default_factory=lambda: uuid4().hex[:12])
    task_id: str
    finding_id: str
    kind: str = 'falsification'
    stance: AttestationStance = AttestationStance.UNCERTAIN
    backend: str
    model: str | None = None
    reasoning: str | None = None
    cross_model: bool = True
    review_revision: str | None = None
    rationale: str = ''
    evidence: str = ''
    trigger_path: str = ''
    created_at: float = 0.0


class ReviewFinding(BaseModel):
    severity: str
    summary: str
    path: str | None = None
    line: int | None = None
    detail: str = ''
    category: str = ''


class TrackedFinding(BaseModel):
    """First-class finding tracked across review rounds in SQLite."""
    id: str = Field(default_factory=lambda: uuid4().hex[:12])
    task_id: str
    fingerprint: str
    category: str = ''
    severity: str
    path: str | None = None
    line: int | None = None
    title: str
    detail: str = ''
    first_round: int = 1
    last_round: int = 1
    status: FindingStatus = FindingStatus.NEW
    system_status: FindingStatus = FindingStatus.NEW
    user_status: FindingStatus | None = None
    location_changed: bool = False
    reopened: bool = False
    mentioned_after_dismiss: bool = False
    previous_path: str | None = None
    previous_line: int | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    attestations: list[FindingAttestation] = Field(default_factory=list)


class ReviewResult(BaseModel):
    verdict: ReviewVerdict = ReviewVerdict.INCONCLUSIVE
    summary: str = ''
    findings: list[ReviewFinding] = Field(default_factory=list)
    severity_counts: dict[str, int] = Field(default_factory=dict)
    finding_count: int = 0
    parse_mode: str = 'markdown'
    source_event_seq: int | None = None
    supersedes_round_index: int | None = None


class RunSettings(BaseModel):
    """Resolved per-round execution settings and where each field came from."""
    agent: str
    model: str | None = None
    reasoning: str | None = None
    # Reserved optional speed tier (not exposed in UI in v1).
    speed: str | None = None
    language: str = 'en'
    focus: str = ''
    note: str = ''
    sources: dict[str, str] = Field(default_factory=dict)


class Task(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex[:12])
    title: str
    description: str = ''
    source_type: str = 'pull_request'
    source_url: str | None = None
    repo_path: str
    backend: str = 'opencode'
    model: str | None = None
    reasoning: str | None = None
    language: str | None = None
    review_focus: str = ''
    pr_owner: str | None = None
    pr_repo: str | None = None
    pr_number: int | None = None
    pr_head_ref: str | None = None
    pr_head_sha: str | None = None
    pr_base_ref: str | None = None
    local_head_sha: str | None = None
    local_snapshot_sha: str | None = None
    review_paths: list[str] = Field(default_factory=list)
    uncovered_submodules: list[str] = Field(default_factory=list)
    status: TaskStatus = TaskStatus.CREATED
    current_stage: str = 'created'
    branch_name: str | None = None
    worktree_path: str | None = None
    latest_review_result: ReviewResult | None = None
    created_at: float
    updated_at: float
    last_run_id: str | None = None


class Run(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex[:12])
    task_id: str
    backend: str
    model: str | None = None
    reasoning: str | None = None
    language: str = 'en'
    settings: RunSettings | None = None
    round_index: int = 1
    review_note: str = ''
    review_revision: str | None = None
    backend_session_id: str | None = None
    status: str = 'created'
    review_result: ReviewResult | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)
    started_at: float
    ended_at: float | None = None
    exit_code: int | None = None


class Event(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex[:12])
    task_id: str
    run_id: str | None = None
    seq: int
    ts: float
    kind: str
    level: EventLevel = EventLevel.INFO
    payload: dict[str, Any] = Field(default_factory=dict)


class Artifact(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex[:12])
    task_id: str
    kind: str
    path: str
    meta: dict[str, Any] = Field(default_factory=dict)


class CheckRun(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex[:12])
    task_id: str
    name: str
    command: str
    status: str
    exit_code: int | None = None
    duration_sec: float | None = None
    stdout_path: str | None = None
    stderr_path: str | None = None
