# Backend (`agent_mission_control`)

Python 3.11+ package powering the Mission Control CLI (`amc`), Python SDK
(`ReviewEngine`), FastMCP stdio server (`amc mcp`), and local FastAPI Web
Workbench backend.

## Package layout (`backend/agent_mission_control/`)

- `cli/` — Modular CLI package (`amc` / `agent-mission-control` entrypoint):
  `start`, `stop`, `status`, `review`, `doctor`, `init`, `hook`, `mcp`, `stats`
- `sdk.py` — High-level Python SDK (`from agent_mission_control.sdk import ReviewEngine`)
- `mcp_server.py` — FastMCP stdio server exposing 7 orthogonal tools sharing
  SQLite with the CLI and Web Workbench
- `adapters/` — Multi-agent CLI adapters (`codex`, `claude-code`, `opencode`,
  `copilot`) plus `direct_api_adapter.py` (OpenAI-compatible Responses / Chat
  Completions HTTP streaming)
- `api/` — Loopback-only FastAPI app (`app.py`, `security.py`) serving REST
  endpoints (`routes_tasks`, `routes_control`, `routes_stream`,
  `routes_artifacts`, `routes_config`, `routes_stats`) and bundled Workbench
  assets from `static/ui/`
- `core/` — Core engine and invariants:
  - `mission_engine.py`, `execution.py`, `worktree.py`, `context_compiler.py`
  - `db.py` — Thread-safe SQLite store (schema v4: `tasks`, `runs`, `events`,
    `task_event_seq`, `check_runs`, `findings`, `finding_sync_state`,
    `finding_attestations`, `task_leases`)
  - `event_bus.py` — Bounded in-process pub/sub `EventBus` for real-time SSE
  - `finding_matcher.py` & `finding_tracker.py` — Unified cross-agent /
    cross-language finding matching and SQLite cross-round state machine
    (`new` / `persistent` / `unverified` / `likely_fixed` + human `resolved` /
    `dismissed`)
  - `gate_policy.py` — Severity gating (`--fail-on`, `--fail-on-new`) and
    persistent suppressions (`.amcignore`, `.amc.yaml`)
  - `command_guard.py` — Static-review PATH shim guardrails
  - `paths.py` — OS application data directory (`AMC_DATA_DIR`), short `wt/`
    worktrees, `DataDirLock`, and legacy DB import
  - `backend_detector.py`, `config.py`, `presets.py`, `path_filter.py`,
    `round_plan.py`, `validation.py`, `verification_protocol.py`,
    `github_ingest.py`, `proc.py`, `recovery.py`, `reviewer_selection.py`,
    `models.py`
- `services/` — Feature services:
  - `local_review_service.py` (zero-touch `GIT_INDEX_FILE` snapshots & dirty
    submodule detection)
  - `mcp_service.py` (shared-SQLite MCP orchestration)
  - `verification_service.py` (1-pass cross-model Cold Falsification)
  - `blind_jury_service.py` (parallel 2-CLI Blind Dual-Review Jury)
  - `review_result_service.py`, `review_history.py`
  - `sarif_exporter.py`, `pr_comment_service.py`, `markdown_exporter.py`,
    `summary_service.py`, `stats_service.py`
  - `hook_service.py`, `ci_workflow.py`, `diff_service.py`,
    `artifact_store.py`, `editor_service.py`
- `schemas/` — Pydantic API request/response schemas
- `static/ui/` — Synced React Workbench production bundle (via
  `python3 scripts/build_frontend.py`)

## Setup, run & test

Requires **Python 3.11+**. From the repository root:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Run the backend dev server (127.0.0.1:8000, auto-reload)
./scripts/dev-backend.sh

# Or launch the full local Workbench via CLI
amc start

# Run test suite and bytecode check
pytest -q
python -m compileall backend/agent_mission_control
```

## Key design invariants

- **OS platform storage**: SQLite (`amc.db`), runtime artifacts (`runtime/`),
  and short-path isolated worktrees (`wt/<task_id>`) live under the platform
  application data directory (`~/Library/Application Support/amc` on macOS,
  `~/.local/share/amc` on Linux, `%APPDATA%\amc` on Windows), overridable via
  `AMC_DATA_DIR`.
- **Cross-process coordination**: `DataDirLock` prevents duplicate server
  instances on one data directory, and SQLite `task_leases` prevent concurrent
  Web, MCP, CLI, and SDK runs from interrupting or pruning each other's active
  worktrees.
- **Live SSE streaming**: `core/event_bus.py` pushes committed events directly
  to `/api/tasks/{id}/stream` with `Last-Event-ID` resume, bounded O(1)
  subscriber queues with automatic SQLite catch-up on overflow, and cross-process
  SQLite tailing.
- **Loopback security**: binds to `127.0.0.1`, enforces exact `Host`/`Origin`
  checks, disables repo-configured git commands (`core.fsmonitor`, hooks) during
  probes, and restricts `Open in editor` to allowlisted native binaries inside
  the resolved repo root.
