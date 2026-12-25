<h1 align="center">Mission Control</h1>

<p align="center">
  <strong>Don't let the agent that wrote your code be its only reviewer.</strong>
</p>

<p align="center">
  Cross-review uncommitted local changes or GitHub PRs with a second coding agent CLI already on your machine (Codex, Claude Code, OpenCode, or Copilot), and track every finding across rounds until it is actually fixed.
</p>

<p align="center">
  <a href="#quick-start"><strong>Quick start</strong></a> &nbsp;&middot;&nbsp;
  <a href="#more-ways-to-integrate"><strong>Integrations</strong></a> &nbsp;&middot;&nbsp;
  <a href="#why-not-just-ask-your-agent"><strong>Why cross-review</strong></a> &nbsp;&middot;&nbsp;
  <a href="#real-catch"><strong>Real catch</strong></a> &nbsp;&middot;&nbsp;
  <a href="#workbench-preview"><strong>Workbench</strong></a> &nbsp;&middot;&nbsp;
  <a href="#honest-boundaries"><strong>Boundaries</strong></a> &nbsp;&middot;&nbsp;
  <a href="./README.zh-CN.md"><strong>简体中文</strong></a>
</p>

<p align="center">
  <a href="https://github.com/robll-v1/mission-control/actions/workflows/ci.yml"><img src="https://github.com/robll-v1/mission-control/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="https://pypi.org/project/agent-mission-control/"><img src="https://img.shields.io/pypi/v/agent-mission-control?style=flat-square&color=2F55D4" alt="PyPI" /></a>
  <a href="https://www.python.org"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square" alt="Python 3.11+" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-22663E?style=flat-square" alt="MIT License" /></a>
  <a href="#supported-agents"><img src="https://img.shields.io/badge/agents-Codex_%7C_Claude_Code_%7C_OpenCode_%7C_Copilot-2F55D4?style=flat-square" alt="Works with Codex, Claude Code, OpenCode, and Copilot" /></a>
</p>

<p align="center">
  <img src="docs/screenshots/hero-explainer.png" alt="Mission Control workflow: code in your agent, cross-review uncommitted changes with a second local CLI, and track findings across rounds as Likely fixed or Persistent" width="960" />
</p>

---

## Quick start

Run a local cross-agent review before `git push` in **30 seconds** — either right inside your coding agent via **Agent Skill** or straight from your terminal via **zero-clone CLI** (`uvx`).

### 1. From your coding agent (Agent Skill)

```bash
npx skills add robll-v1/mission-control -g
```

Then ask your coding agent before `git push`:

```text
Use mission-control to cross-review my local changes before I push, fix any confirmed issues, and re-review round 2.
```

The bundled skill ([`skills/mission-control/SKILL.md`](skills/mission-control/SKILL.md)) automatically picks a **different** installed CLI from your host agent (for example, Claude Code writes → Codex reviews), runs `amc review --format json` (falling back to `uvx` when `amc` is not installed globally), and loops cleanly until verified.

### 2. From your terminal (zero-clone CLI)

```bash
# Cross-review uncommitted local changes without cloning or installing globally
uvx agent-mission-control review --backend codex --reasoning high --format json --exit-code
```

Prefer a permanent local install?

```bash
pipx install agent-mission-control   # or: pip install agent-mission-control
amc review --exit-code               # review local uncommitted changes (or pass a GitHub PR URL)
amc doctor                           # non-LLM static check of agent flags, reasoning levels & isolation tiers
```

<details>
<summary>Try the 30-second synthetic demo repo or install from source</summary>

```bash
# 30-second demo with an intentional SQL injection in notes.py (see examples/first-review/README.md)
python3 examples/first-review/make_demo_repo.py /tmp/amc-demo-notes
amc review --repo /tmp/amc-demo-notes --format json --exit-code

# Apply the fix (stays uncommitted) and re-review on another agent/reasoning
python3 examples/first-review/make_demo_repo.py /tmp/amc-demo-notes --apply-fix
amc review --repo /tmp/amc-demo-notes --backend codex --reasoning high --format json --exit-code
```

Contributor install from source:

```bash
git clone https://github.com/robll-v1/mission-control.git
cd mission-control
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q
cd frontend && npm ci && npx tsc --noEmit && npm test && npm run build
```

</details>

---

## More ways to integrate

Every interface shares the same local SQLite database and cross-process task leases, so reviews started in CLI, MCP, or a pre-push hook are immediately visible in the Web Workbench.

| Integration | Entry / command | Best for |
|---|---|---|
| **MCP Server** | `claude mcp add mission-control -- uvx agent-mission-control mcp` | Native 7-tool review loop inside Claude Code, Cursor, Windsurf, or Claude Desktop |
| **Local Web Workbench** | `uvx agent-mission-control start` (or `amc start`) | Visual multi-round triage, unified diffs, Cold Falsification, Blind Jury, Markdown/SARIF export (no Node.js needed) |
| **Git pre-push hook** | `amc hook install --backend codex --base main` | Automatic local review gate before `git push` with safe hook chaining (`pre-push.amc-prev`) |
| **GitHub Actions &amp; policy gates** | `amc init --ci` / `--fail-on high` / `.amcignore` | Automated PR review, SARIF Code Scanning, sticky PR comments, severity gates &amp; suppressions ([guide](docs/github-actions.md)) |
| **Python SDK** | `from agent_mission_control.sdk import ReviewEngine` | Programmatic review pipelines and custom local workflows |

<details>
<summary><strong>MCP Server</strong> — 7 tools sharing local SQLite with the Workbench</summary>

```bash
# Claude Code (one-liner)
claude mcp add mission-control -- uvx agent-mission-control mcp
```

Or add to `.mcp.json` / Cursor MCP config:

```json
{
  "mcpServers": {
    "mission-control": {
      "command": "uvx",
      "args": ["agent-mission-control", "mcp"]
    }
  }
}
```

Exposes 7 tools (`check_agents`, `start_review`, `wait_review`, `verify_findings`, `run_blind_jury`, `update_finding`, `abort_review`) backed by your local CLIs and the same SQLite database as `amc start` — open the Web Workbench anytime to inspect MCP tasks, diffs, 2/2 blind-jury consensus, and cross-model falsification evidence.

</details>

<details>
<summary><strong>Local Web Workbench &amp; analytics</strong> — zero-Node bundled React UI</summary>

```bash
uvx agent-mission-control start     # launches Workbench on http://127.0.0.1:8000 (stop with `amc stop`)
uvx agent-mission-control stats --here
```

- Browse multi-round cards, inline snippets, unified diffs, and Cold Falsification / Blind Jury attestations.
- Export Markdown or SARIF 2.1.0 directly from the Workbench.
- `amc stats [--here] [--json]` summarizes rounds, findings, falsification rates, and 2/2 blind-jury consensus from SQLite.

</details>

<details>
<summary><strong>Git pre-push hook (<code>amc hook</code>) &amp; GitHub Actions (<code>amc init --ci</code>)</strong></summary>

```bash
# Local pre-push hook (chains any existing hook as pre-push.amc-prev; skip once with AMC_SKIP_HOOK=1 git push)
amc hook install --backend codex --base main --timeout 600
amc hook status --json
amc hook uninstall

# Generate .github/workflows/amc-review.yml (reusable action + SARIF Code Scanning + sticky PR comment)
amc init --ci
```

See the full setup, permissions, action inputs, and SARIF / sticky PR comment guide in [`docs/github-actions.md`](docs/github-actions.md).

</details>

<details>
<summary><strong>Policy gates (<code>--fail-on</code>, <code>--fail-on-new</code>), <code>.amcignore</code> suppressions &amp; advanced CLI</strong></summary>

```bash
# Severity gates & new-only gating
amc review --fail-on high --fail-on-new --exit-code

# Same-snapshot Blind Dual-Review Jury + built-in preset (security, concurrency, api, performance, correctness)
amc review --jury --preset security --format json --exit-code

# 1-pass Cold Falsification on a 2nd local CLI
amc review --backend codex --verify-with auto --format json --exit-code

# Atomic SARIF 2.1.0 export with glob scoping, or idempotent sticky GitHub PR comment
amc review --jury --include 'src/**' --exclude 'dist/**' --format sarif -o amc.sarif.json --exit-code
amc review https://github.com/owner/repo/pull/123 --jury --post-comment --dry-run
```

Suppress known false positives or generated files in `.amcignore` at the repository root (path globs or persisted `fp:<fingerprint>` lines with `# reason` comments), or under `review.suppress` / `review.fail_on` in `.amc.yaml`:

```text
# Generated bundles
dist/**
# Accepted risk tracked in SEC-42
fp:9f2c8b14a7d3e012 # Reviewed with security team
```

</details>

<details>
<summary><strong>Python SDK, configuration layers (<code>.amc.yaml</code>), storage paths &amp; docs</strong></summary>

```python
from agent_mission_control.sdk import ReviewEngine

engine = ReviewEngine(language="en", backend="codex", reasoning="high")
report = engine.review("/path/to/repo")
for f in report.findings:
    print(f"[{f.severity}] {f.path}:{f.line} — {f.summary}")
```

Configuration priority: `CLI flag (--model / --reasoning) > env (AMC_MODEL / AMC_REASONING) > repo .amc.yaml > global ~/.config/amc/config.yaml > agent default`.

```yaml
repo:
  base_branch: main

backend:
  default: codex
  codex:
    model: gpt-6.1-terra
    reasoning: high

review:
  fail_on: high

validation:
  default_mode: standard
  checks:
    tests:
      command: pytest -q
      modes: [standard, full]
      required: true
```

Global config lives at `~/.config/amc/config.yaml` (honoring `XDG_CONFIG_HOME`). SQLite state (`amc.db`), artifacts (`runtime/`), and short-path isolated worktrees (`wt/<task_id>`) live in your OS application data directory (`~/Library/Application Support/amc` on macOS, `~/.local/share/amc` on Linux, `%APPDATA%\amc` on Windows), overridable via `AMC_DATA_DIR`.

More reading: [architecture &amp; sequence diagrams](docs/architecture-and-sequence-diagrams.md) &middot; [local snapshot design](docs/local-review-design.md) &middot; [GitHub Actions &amp; hooks](docs/github-actions.md) &middot; [design history (archived)](docs/history/project-design-history.md)

</details>

---

## Why not just ask your agent?

| What goes wrong in chat ("review my changes") | What Mission Control does instead |
|---|---|
| **Same-model blind spots.** The agent that just wrote a patch tends to rationalize its own assumptions. | **Cross-agent per round.** Switch agent, model, and reasoning effort on any round (e.g. write in Claude Code, review on Codex `high`). |
| **Findings vanish between rounds.** When a second pass forgets to mention an earlier bug, you assume it is fixed. | **Cross-round state machine in SQLite.** Omitted findings become `Unverified`, or `Likely fixed` only when the exact diff between round snapshots modified that code — never auto-marked `Resolved`. |
| **Reviews drift from disk or mutate git state.** Reviewing only staged diffs misses untracked files and unstaged edits. | **Zero-touch local snapshots.** Copies your real index to a temporary `GIT_INDEX_FILE`, writes a snapshot commit parented at `HEAD`, and runs the reviewer in an isolated worktree. |

---

## Real catch

During development of Mission Control's own [PR #35](https://github.com/robll-v1/mission-control/pull/35) (Phase 6 workbench), cross-reviewing the patch with a second agent caught **4 P1 security and concurrency issues** before merge:

| Category | Bug caught before merge | Fix verified by tests |
|---|---|---|
| **Concurrency** | `DELETE /api/tasks/{id}` released its active check before worktree cleanup, racing with concurrent `start_task` and background `ValidationService`. | Unified per-task exclusive slot shared by start, validation, and delete + barrier-synchronized concurrency tests. |
| **Git safety** | Preflight `git status` on user-supplied paths could execute repo-configured `core.fsmonitor` commands and acquire index locks. | Enforced `--no-optional-locks` and disabled `core.fsmonitor`, `core.hooksPath`, `diff.external`, and LFS filters. |
| **Windows security** | Allowlisted editor names (`code`) resolve to `code.cmd` on Windows, allowing `cmd.exe` to parse untrusted repo filenames. | Required absolute native `.exe` binaries on Windows, `open -t` on macOS, and `shell=False`. |
| **Truthful UI** | Progress view labeled every backend as "Read-only sandbox" even when only Codex runs `--sandbox read-only`. | Scoped the sandbox badge strictly to Codex and tracked pending round specs during preflight. |

*Scope note:* This is a real self-hosted case study from Mission Control's own development — not a statistical false-positive or recall benchmark across arbitrary repositories. For reproducible offline evaluation of cross-agent, cross-language, and pure-Chinese (zero-ASCII) finding matching and Blind Jury consensus, see [`backend/tests/test_cross_agent_finding_matcher.py`](backend/tests/test_cross_agent_finding_matcher.py).

---

## Workbench preview

<p align="center">
  <img src="docs/screenshots/workbench-hero.png" alt="Full Mission Control workbench view showing multi-round review cards, findings, inline code snippet, and action controls" width="920" />
</p>

| Switch agent, model &amp; reasoning per round | Inspect exact snapshots &amp; diffs | Dynamic local capability detection |
|---|---|---|
| <img src="docs/screenshots/workbench-popover.png" alt="RunRoundPopover selecting agent, model, reasoning effort, output language, note, and focus override" /> | <img src="docs/screenshots/workbench-changes.png" alt="Unified diff viewer in the Changes tab showing parameterized SQL query fix in notes.py" /> | <img src="docs/screenshots/workbench-settings.png" alt="Model selection page showing detected local CLIs, per-model reasoning levels, and Check agent static probe" /> |
| Change agent, model, reasoning effort, output language, note, or focus for any round without creating a new review. | Review exact staged, unstaged, and untracked changes in the unified diff tab and jump straight to `file:line` in your editor. | Models and reasoning levels are read dynamically from your machine — never hardcoded — with a non-LLM `Check agent` probe. |

---

## Supported agents

| Agent | Entry / CLI | Model discovery &amp; reasoning | Isolation &amp; env hardening | Untrusted PRs (default) |
|---|---|---|---|---|
| **Codex CLI** (`codex`) | `codex` | `~/.codex/models_cache.json` / config; per-model `-c model_reasoning_effort=...` | OS read-only sandbox (`--sandbox read-only`), project config disabled on untrusted repos, scrubbed subprocess env | **Allowed** (safe) |
| **Claude Code** (`claude-code`) | `claude` | Local CLI / config; `--effort ...` from `claude --help` | Read-only tool lockdown (`--permission-mode dontAsk`, `--tools Read,Grep,Glob`, `--allowedTools Read,Grep,Glob`, `--disallowedTools Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch`), project configs/hooks/MCP/slash commands disabled (`--setting-sources user --strict-mcp-config --disable-slash-commands`), scrubbed subprocess env (no permission-bypass mode) | **Allowed** (safe) |
| **OpenCode** (`opencode`) | `opencode` | Local CLI / catalog cache; legacy `provider/model#variant` alias | `OPENCODE_DISABLE_PROJECT_CONFIG=true` + scrubbed subprocess env; no OS sandbox | **Blocked** (opt in with `--allow-unsafe-pr-backend`) |
| **Copilot CLI** (`copilot`) | `gh copilot` | Agent default / config; reasoning not exposed by CLI | `--deny-tool=shell --deny-tool=write` (no blanket all-tool auto-approval) + scrubbed subprocess env; cannot guarantee disabling all project-level configs across versions | **Blocked** (opt in with `--allow-unsafe-pr-backend`) |
| **Direct API** (`direct_api`) | Pure HTTP (`backend.direct_api`) | Configured endpoint &amp; model (`responses` or `chat` SSE) | Pure HTTP; zero local subprocess execution | **Allowed** (safe) |

Default reasoning is always **`Model default`** (`null` — no reasoning flag passed). Switching agents never leaks the previous agent's model or reasoning setting. Local uncommitted diffs (`local_diff`) work on all backends; remote GitHub PRs enforce the untrusted-PR safety gate above by default unless explicitly overridden via `--allow-unsafe-pr-backend` (or `AMC_ALLOW_UNSAFE_PR_BACKEND=1`). Run `amc doctor` to inspect each installed adapter's isolation tier and untrusted-PR status.

---

## How it compares

| | Mission Control | [CodeRabbit](https://www.coderabbit.ai) | [GitHub Copilot Review](https://docs.github.com/en/copilot) | [PR-Agent](https://github.com/The-PR-Agent/pr-agent) |
|---|---|---|---|---|
| **Where it runs** | 100% local on your machine | Hosted SaaS (PR bot + CLI) | GitHub / VS Code | Self-hosted, primarily CI |
| **Models &amp; agents** | Any local CLI agent; switchable per round | Vendor-managed | Vendor-managed | Bring your own API key |
| **Extra subscription** | None beyond your existing agent | Subscription | Copilot plan | Direct API usage |
| **Uncommitted local changes** | Yes (index + untracked snapshot) | Yes (CLI) | Yes (VS Code) | PR-focused |
| **Cross-round finding state** | `New / Persistent / Unverified / Likely fixed` + user `Resolved / Dismissed` | PR thread comments | PR thread comments | PR comments |
| **License** | MIT | Proprietary | Proprietary | Open source |

<sub>Based on public documentation; corrections welcome.</sub>

---

## Honest boundaries

- **Listed models are not call guarantees.** Model and reasoning lists come from local CLI caches, help output, or config files; only a real request proves account access and quota.
- **Adapter isolation varies by backend — and PATH shims are NOT a sandbox.** Only **Codex CLI** runs inside an OS read-only sandbox (`--sandbox read-only`, with project config disabled on untrusted repos); **Claude Code** enforces read-only tool lockdown (`--permission-mode dontAsk`, `--tools Read,Grep,Glob`, `--allowedTools Read,Grep,Glob`, `--disallowedTools Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch`) plus project config/hook/MCP/slash-command isolation (`--setting-sources user --strict-mcp-config --disable-slash-commands`, without permission-bypass mode); **Direct API** uses pure HTTP with zero local subprocess execution. **OpenCode** (`OPENCODE_DISABLE_PROJECT_CONFIG=true`, no OS sandbox) and **Copilot CLI** (`--deny-tool=shell --deny-tool=write`, cannot guarantee disabling all project-level configs across versions) are **blocked on untrusted GitHub PRs by default** across CLI, Web, MCP, Cold Falsification, and Blind Jury unless explicitly opted in (`--allow-unsafe-pr-backend` / `AMC_ALLOW_UNSAFE_PR_BACKEND=1`). PATH shims (`backend/agent_mission_control/core/command_guard.py`) are only a secondary defense-in-depth belt, NOT an OS sandbox (and the UI only displays the sandbox badge when Codex is active).
- **Subprocess environment scrubbing limits secret exposure.** Before launching any reviewer CLI subprocess, Mission Control strips unrelated host tokens and cloud/DB/package secrets (`AWS_*`, `AZURE_*`, `GOOGLE_APPLICATION_CREDENTIALS`, `NPM_TOKEN`, `PYPI_API_TOKEN`, `DATABASE_URL`, `REDIS_URL`, `STRIPE_*`, `SLACK_*`, cross-provider LLM keys, and `GITHUB_TOKEN`/`GH_TOKEN` except for Copilot) along with loader/shell/git injection variables (`LD_PRELOAD`, `LD_LIBRARY_PATH`, `DYLD_INSERT_LIBRARIES`, `NODE_OPTIONS`, `PYTHONSTARTUP`, `PYTHONPATH`, `BASH_ENV`, `ENV`, `ZDOTDIR`, `GIT_SSH_COMMAND`, `GIT_ASKPASS`, `SSH_ASKPASS`, `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_COUNT`), passing only required runtime paths, proxy/SSL cert settings, and the active backend's own authentication variables.
- **Silence never equals fixed.** Findings omitted in a later round become `Unverified` (or `Likely fixed` when code at that location changed between snapshots) — never automatically `Resolved`.
- **Uncommitted submodule edits are surfaced explicitly as uncovered.** Parent-repo snapshots capture staged, unstaged, and untracked files in the parent repository only; uncommitted edits inside git submodules are detected and surfaced as `uncovered_submodules` across CLI, JSON, SARIF, MCP, and the Web Workbench banner so you can commit inside the submodule or review it directly.
- **Cross-process SQLite leases protect shared state.** Web, MCP, CLI, and SDK processes coordinate active runs and orphan worktree cleanup through SQLite task leases so concurrent sessions never interrupt or prune each other's worktrees.
- **Loopback-only local security.** The server binds to `127.0.0.1`, enforces exact `Host`/`Origin` validation, restricts `Open in editor` to allowlisted native executables inside the resolved repository root, and disables repo-configured git commands (`core.fsmonitor`, hooks) during status probes.

## License

[MIT](LICENSE)
