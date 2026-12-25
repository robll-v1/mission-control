"""Generate a ready-to-run GitHub Actions workflow for AMC reviews."""
from __future__ import annotations

import errno
import os
import stat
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


def _guard_workflow_path(path: Path) -> None:
    raw = str(path)
    if not raw or '\x00' in raw:
        raise ValueError(f'Invalid workflow path: {path}')
    if path.is_symlink():
        raise ValueError(f'Refusing symlinked workflow path: {path}')
    if path.parent.is_symlink():
        raise ValueError(f'Refusing symlinked workflow directory: {path.parent}')
    if not path.is_absolute():
        current = Path('.')
        for part in path.parent.parts:
            if part in ('', '.'):
                continue
            current = current / part
            if current.is_symlink():
                raise ValueError(f'Refusing symlinked workflow directory: {current}')
    else:
        parent_parts = path.parent.parts
        for idx, part in enumerate(parent_parts):
            if part == '.github':
                current = Path(*parent_parts[:idx + 1])
                if current.is_symlink():
                    raise ValueError(f'Refusing symlinked workflow directory: {current}')
                for sub_part in parent_parts[idx + 1:]:
                    current = current / sub_part
                    if current.is_symlink():
                        raise ValueError(f'Refusing symlinked workflow directory: {current}')
                break
    try:
        st = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        raise IsADirectoryError(f'Workflow target is a directory: {path}')
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f'Refusing non-regular workflow path: {path}')


def write_ci_workflow(path: Path, *, force: bool = False) -> None:
    _guard_workflow_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _guard_workflow_path(path)
    if not force and (path.exists() or path.is_symlink()):
        raise FileExistsError(f'Workflow already exists: {path}. Pass --force to overwrite it.')
    fd, temporary = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            stream.write(CI_WORKFLOW)
            stream.flush()
            os.fsync(stream.fileno())
        if force:
            _guard_workflow_path(path)
            os.replace(temporary, path)
        else:
            try:
                os.link(temporary, path)
            except FileExistsError:
                raise FileExistsError(f'Workflow already exists: {path}. Pass --force to overwrite it.') from None
            except OSError as exc:
                if exc.errno not in {
                    errno.EPERM,
                    errno.EXDEV,
                    errno.ENOTSUP,
                    getattr(errno, 'EOPNOTSUPP', errno.ENOTSUP),
                    errno.EINVAL,
                }:
                    raise
                excl_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
                try:
                    out_fd = os.open(str(path), excl_flags, 0o644)
                except FileExistsError:
                    raise FileExistsError(
                        f'Workflow already exists: {path}. Pass --force to overwrite it.'
                    ) from None
                with os.fdopen(out_fd, 'w', encoding='utf-8', newline='\n') as out_stream:
                    out_stream.write(CI_WORKFLOW)
                    out_stream.flush()
                    os.fsync(out_stream.fileno())
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
