# Agent Mission Control in GitHub Actions & Git Hooks

Run `amc init --ci` from the repository root to generate
`.github/workflows/amc-review.yml` without prompts. Set the `OPENAI_API_KEY`
Actions secret and enable GitHub Code Scanning for the repository. The workflow
runs for pull requests from branches in the same repository, where GitHub can
provide the secret and write permissions to the job.

Use `--ci-output PATH` to choose another workflow path. Pass `--force` to
replace an existing file. By default, the generated workflow references
`robll-v1/mission-control@main` and `version: 'latest'` so it works out of the
box today; once `v0.6.0` is tagged and published on PyPI, pin both
`uses: robll-v1/mission-control@v0.6.0` (or a full commit SHA) and
`version: '0.6.0'` for reproducible CI runs.

## Reusable action

Use `robll-v1/mission-control@main` with `version: 'latest'` after checking out
the repository with full history (`fetch-depth: 0`), and pin `@v0.6.0` /
`version: '0.6.0'` once `v0.6.0` is tagged and published on PyPI. The composite
action installs `agent-mission-control` from PyPI and installs Codex CLI when
`backend: codex` is selected and missing from the runner, authenticating Codex
via `OPENAI_API_KEY` when provided. For another backend or a blind review jury,
install and authenticate the required agent CLIs before calling the action.
Jury mode requires two distinct supported CLIs.

```yaml
steps:
  - uses: actions/checkout@v6
    with:
      fetch-depth: 0
      persist-credentials: false
  - uses: robll-v1/mission-control@main # Pin @v0.6.0 (or a commit SHA) once v0.6.0 is tagged
    id: amc
    continue-on-error: true
    with:
      version: 'latest' # Pin '0.6.0' once v0.6.0 is published on PyPI
      backend: codex
      format: sarif
      post-comment: 'true'
      exit-code: 'true'
    env:
      OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
  - name: Upload SARIF to Code Scanning
    if: ${{ !cancelled() && steps.amc.outputs.report-path != '' }}
    uses: github/codeql-action/upload-sarif@v4
    with:
      sarif_file: ${{ steps.amc.outputs.report-path }}
  - name: Enforce review gate
    if: ${{ !cancelled() && steps.amc.outcome == 'failure' }}
    run: exit 1
```

The caller needs `contents: read` for checkout, `pull-requests: write` for the
sticky comment, and `security-events: write` for SARIF upload. For private
repositories, SARIF upload also needs `actions: read` and GitHub Code Security.
The action uses `github.token` by default; callers can supply `GH_TOKEN` for PR
access and comment publishing. See [GitHub's SARIF upload guide](https://docs.github.com/en/code-security/how-tos/find-and-fix-code-vulnerabilities/integrate-with-existing-tools/upload-sarif-file).

| Input | Default | Use |
| --- | --- | --- |
| `version` | `latest` | `agent-mission-control` release from PyPI |
| `backend` | `codex` | Review agent (`codex`, `claude-code`, `opencode`, `copilot`) |
| `preset` | Empty | Built-in (`security`, `concurrency`, `api`, `performance`, `correctness`) or `.amc.yaml` review preset |
| `jury` | `false` | Blind dual review with two independent local CLIs |
| `include-paths` | Empty | Include globs, one per line |
| `exclude-paths` | Empty | Exclude globs, one per line |
| `format` | `sarif` | `sarif`, `json`, or `markdown` |
| `output` | `amc.sarif.json` | Report path relative to the workspace or an absolute path |
| `post-comment` | `true` | Publish or update the sticky summary on pull requests |
| `dry-run` | `false` | Render the sticky summary for a pull request without publishing it |
| `exit-code` | `true` | Fail the step when the review gate fails |
| `timeout` | `600` | Timeout per review round, in seconds |
| `repo` | `.` | Path to the repository checkout |

Outputs:

- `report-path`: path to the generated report for a completed review (written
  when CLI exit status is `0` or `1` and the report file exists).
- `exit-code`: CLI exit status — `0` when the review gate passes, `1` when the
  review gate fails with `exit-code: 'true'`, and `2` on setup, runtime, or
  review errors.

Outside a `pull_request` event, the action reviews local changes in the checkout.

### Untrusted PR backend safety gate

For `pull_request` reviews, AMC enforces its untrusted-PR safety gate by default:

- **Allowed by default**: `codex` (OS `--sandbox read-only`, project config disabled on untrusted repos), `claude-code` (read-only tool lockdown via `--permission-mode dontAsk`, `--tools Read,Grep,Glob`, `--allowedTools Read,Grep,Glob`, `--disallowedTools Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch` plus `--setting-sources user --strict-mcp-config --disable-slash-commands`), and `direct_api` (pure HTTP, zero local subprocess execution).
- **Blocked by default**: `opencode` (`OPENCODE_DISABLE_PROJECT_CONFIG=true`, no OS sandbox) and `copilot` (`--deny-tool=shell --deny-tool=write`, cannot guarantee disabling all project-level configs across versions) are refused on untrusted PRs unless explicitly opted in via `--allow-unsafe-pr-backend` (or `AMC_ALLOW_UNSAFE_PR_BACKEND=1`).
- Every CLI subprocess runs with a scrubbed environment that strips unrelated host cloud/DB/package tokens, cross-provider LLM keys, and loader/shell/git injection variables; PATH shims remain a secondary defense-in-depth guardrail only, not an OS sandbox. See [Supported agents](../README.md#supported-agents) for the full matrix.

## Severity gates & suppressions (`--fail-on`, `--fail-on-new`, `.amcignore`)

Policy gating is implemented in `backend/agent_mission_control/core/gate_policy.py`
and applies consistently across CLI reviews, Git pre-push hooks, and GitHub
Actions:

- **CLI flags** (local runs and custom CI steps):
  - `--fail-on <critical|high|medium|low|info|any|none>`: fail (`exit 1` with
    `--exit-code`) only when an unsuppressed finding meets or exceeds the
    threshold.
  - `--fail-on-new`: apply the failure threshold only to `new` findings rather
    than persistent/unverified baseline findings.
- **Repository configuration (`.amc.yaml`)**: automatically respected by both
  `amc review` and the reusable GitHub Action:

  ```yaml
  review:
    fail_on: high
    suppress:
      - path: 'tests/fixtures/**'
        category: sql-injection
        reason: Intentional synthetic SQLi test fixture
  ```

- **Ignore file (`.amcignore`)**: place at the repository root to suppress
  known false positives or generated paths across rounds and CI runs. Lines
  accept path globs or persisted finding fingerprints (`fp:<fingerprint>`),
  with optional `# reason` comments:

  ```text
  # Generated assets
  dist/**
  # Accepted risk tracked in ticket SEC-42
  fp:9f2c8b14a7d3e012 # Reviewed with security team
  ```

  Suppressions match against a finding's persisted fingerprint (as well as its
  computed fingerprint), keeping `.amcignore` entries stable even when you
  switch agents or review language between rounds.

## SARIF and PR comments

AMC emits SARIF 2.1.0 (`backend/agent_mission_control/services/sarif_exporter.py`).
Uploading the file to GitHub Code Scanning surfaces findings with a file and
line as inline annotations on the PR diff.

The sticky summary (`backend/agent_mission_control/services/pr_comment_service.py`)
is an idempotent PR conversation comment containing the verdict, severity
breakdown, and findings. Subsequent runs update the existing comment in place
instead of posting duplicates. Use `--dry-run` with `--post-comment` to preview
the rendered comment without publishing it.

## Local pre-push review

```sh
amc hook install --backend codex --base main --timeout 600
amc hook status --json
amc hook uninstall
```

The managed pre-push hook (`backend/agent_mission_control/services/hook_service.py`)
runs `amc review --exit-code` before Git pushes. Supported `amc hook install`
options:

- `--repo PATH`: manage a different repository checkout (default `.`)
- `--backend NAME`: pin the reviewer agent (`codex`, `claude-code`, `opencode`, `copilot`)
- `--preset NAME`: apply a built-in or `.amc.yaml` review preset
- `--jury`: run blind dual review with two independent CLIs
- `--verify-with BACKEND`: run 1-pass Cold Falsification (`auto` or explicit backend)
- `--base BRANCH`: pin the base branch for local diff snapshots
- `--timeout SECONDS`: per-round timeout in seconds
- `--json`: emit machine-readable JSON status

The hook uses Git's active hooks directory, including a configured
`core.hooksPath`, and refuses symlinked or non-regular hook paths. If an
existing `pre-push` hook is present, AMC saves it as `pre-push.amc-prev`,
chains it first when executable, and restores it on `amc hook uninstall`. If
`amc` is not on `PATH`, the wrapper automatically falls back to
`uvx --from agent-mission-control amc`.

For a one-off push, `AMC_SKIP_HOOK=1 git push` bypasses the entire wrapper,
including the chained previous hook.

---

See also: [README](../README.md) &middot; [Architecture & sequence diagrams](architecture-and-sequence-diagrams.md) &middot; [Local snapshot design](local-review-design.md)
