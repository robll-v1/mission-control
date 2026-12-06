# Agent Mission Control in GitHub Actions

Run `amc init --ci` from the repository root to generate
`.github/workflows/amc-review.yml` without prompts. Set the `OPENAI_API_KEY`
Actions secret and enable GitHub Code Scanning for the repository. The workflow
runs for pull requests from branches in the same repository, where GitHub can
provide the secret and write permissions to the job.

Use `--ci-output PATH` to choose another workflow path. Pass `--force` to
replace an existing file. The generated workflow uses the v0.6.0 action and
PyPI package.

## Reusable action

Use `robll-v1/mission-control@v0.6.0` after checking out the repository with
full history. The action installs AMC and installs Codex when selected and
missing from the runner. It uses `OPENAI_API_KEY` to authenticate Codex when
the key is provided. For another backend or a review jury, install and
authenticate the required agent CLIs before calling the action. Jury mode
requires two distinct supported CLIs.

```yaml
steps:
  - uses: actions/checkout@v6
    with:
      fetch-depth: 0
      persist-credentials: false
  - uses: robll-v1/mission-control@v0.6.0
    id: amc
    with:
      version: '0.6.0'
      backend: codex
      post-comment: 'true'
    env:
      OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
  - name: Upload SARIF to Code Scanning
    if: ${{ !cancelled() && steps.amc.outputs.report-path != '' }}
    uses: github/codeql-action/upload-sarif@v4
    with:
      sarif_file: ${{ steps.amc.outputs.report-path }}
```

The caller needs `contents: read` for checkout, `pull-requests: write` for the
sticky comment, and `security-events: write` for SARIF upload. For private
repositories, SARIF upload also needs `actions: read` and GitHub Code Security.
The action uses the workflow token by default. A caller can supply `GH_TOKEN`
for PR access and comment publishing. See [GitHub's SARIF upload guide](https://docs.github.com/en/code-security/how-tos/find-and-fix-code-vulnerabilities/integrate-with-existing-tools/upload-sarif-file).

| Input | Default | Use |
| --- | --- | --- |
| `version` | `latest` | AMC package release from PyPI |
| `backend` | `codex` | Review agent |
| `preset` | Empty | Built-in or repository review preset |
| `jury` | `false` | Blind review with two independent agents |
| `include-paths` | Empty | Include globs, one per line |
| `exclude-paths` | Empty | Exclude globs, one per line |
| `format` | `sarif` | `sarif`, `json`, or `markdown` |
| `output` | `amc.sarif.json` | Report path relative to the workspace or an absolute path |
| `post-comment` | `true` | Publish or update the sticky summary on pull requests |
| `dry-run` | `false` | Render the sticky summary for a pull request without publishing it |
| `exit-code` | `true` | Fail the step when the review reports concerns |
| `timeout` | `600` | Timeout per review round, in seconds |
| `repo` | `.` | Path to the repository checkout |

The `report-path` output points to the generated report for a completed
review. The `exit-code` output is the CLI exit status. A successful review
returns 0, concerns return 1 with `exit-code: 'true'`, and review errors return
2. Use the report-path condition in the example to upload SARIF even when
the review step fails with findings. Outside a pull request event, the action
reviews local changes in the checkout.

## SARIF and PR comments

AMC emits SARIF 2.1.0. The upload step sends it to GitHub Code Scanning, where
findings with a file and line can appear as inline annotations on the PR diff.
The sticky summary is a PR conversation comment with the verdict and findings.
AMC updates the existing comment from the same account on subsequent runs.
GitHub inline review comments are a separate feature from Code Scanning
annotations and conversation comments.

## Local pre-push review

```sh
amc hook install --backend codex --base main --timeout 600
amc hook status --json
amc hook uninstall
```

The hook runs `amc review --exit-code` before Git pushes. Use `--repo PATH` to
manage a different checkout and `--preset`, `--jury`, or `--verify-with` to
choose how the review runs. The hook uses Git's active hooks directory, including
a configured `core.hooksPath`. AMC saves an existing hook as
`pre-push.amc-prev`, runs it first if executable, and restores it on uninstall.
If `amc` is missing, the hook uses `uvx` when available.

For a one-off push, `AMC_SKIP_HOOK=1 git push` bypasses the entire wrapper,
including the saved hook.
