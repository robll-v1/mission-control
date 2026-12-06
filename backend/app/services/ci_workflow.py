"""Generate a ready-to-run GitHub Actions workflow for AMC reviews."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path


CI_WORKFLOW = '''name: Agent Mission Control Review

'on':
  pull_request:
    types: [opened, synchronize, reopened]

permissions:
  contents: read
  actions: read
  pull-requests: write
  security-events: write

concurrency:
  group: amc-review-${{ github.event.pull_request.number }}
  cancel-in-progress: true

jobs:
  review:
    if: github.event.pull_request.head.repo.full_name == github.repository
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6
        with:
          fetch-depth: 0
          persist-credentials: false
      - name: Run amc review and update the PR comment
        id: amc
        uses: robll-v1/mission-control@v0.6.0
        continue-on-error: true
        with:
          version: '0.6.0'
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
      - name: Enforce the review result
        if: ${{ !cancelled() && steps.amc.outcome == 'failure' }}
        run: exit 1
'''


def write_ci_workflow(path: Path, *, force: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not force and (path.exists() or path.is_symlink()):
        raise FileExistsError(f'Workflow already exists: {path}. Pass --force to overwrite it.')
    fd, temporary = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            stream.write(CI_WORKFLOW)
            stream.flush()
            os.fsync(stream.fileno())
        if force:
            os.replace(temporary, path)
        else:
            try:
                os.link(temporary, path)
            except FileExistsError:
                raise FileExistsError(f'Workflow already exists: {path}. Pass --force to overwrite it.') from None
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
