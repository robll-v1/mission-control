from __future__ import annotations

import re
import shutil
import subprocess
import time
from pathlib import Path, PureWindowsPath
from typing import Callable

from agent_mission_control.core.models import Task
from agent_mission_control.core.proc import run_git


GITHUB_REMOTE_RE = re.compile(
    r'^(?:https?://(?:[^/@\s]+@)?|ssh://(?:[^/@\s]+@)?|git@)github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$',
    re.IGNORECASE,
)
_SAFE_GIT_FLAGS = (
    '-c', 'core.fsmonitor=false',
    '-c', 'core.hooksPath=',
    '-c', 'diff.external=',
    '--no-optional-locks',
)
_CLEANUP_RETRY_DELAYS = (0.2, 0.5)
_sleep = time.sleep


def _validate_git_arg(value: str, label: str) -> str:
    cleaned = (value or '').strip()
    if (
        not cleaned
        or len(cleaned) > 512
        or cleaned.startswith('-')
        or '\x00' in cleaned
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
    ):
        raise ValueError(f'invalid git {label}: {value!r}')
    return cleaned


def _validate_worktree_segment(segment: str) -> str:
    if (
        not isinstance(segment, str)
        or not segment
        or len(segment) > 256
        or segment in ('.', '..')
        or '/' in segment
        or '\\' in segment
        or '\x00' in segment
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in segment)
        or PureWindowsPath(segment).drive
    ):
        raise ValueError(f'invalid worktree task id: {segment!r}')
    return segment


class WorktreeManager:
    def __init__(self, runtime_root: str, *, worktrees_root: str | Path | None = None):
        self.runtime_root = Path(runtime_root)
        self.worktrees_root = (
            Path(worktrees_root) if worktrees_root is not None else (self.runtime_root / 'worktrees')
        )
        self.worktrees_root.mkdir(parents=True, exist_ok=True)

    def ensure_worktree(self, task: Task) -> tuple[str, str, str]:
        branch_name = _validate_git_arg(task.branch_name or f'review/{task.id}', 'branch name')
        worktree_path = self._resolve_worktree_path(task)
        revision = self._resolve_revision(task)
        if worktree_path.exists() or worktree_path.is_symlink():
            if worktree_path.is_symlink():
                raise RuntimeError('refusing symlinked git worktree path')
            current_revision = self._rev_parse(str(worktree_path), 'HEAD')
            if not current_revision or current_revision != revision:
                cleanup = self.cleanup_worktree(task)
                if cleanup.get('exists_after'):
                    errors = '; '.join(cleanup.get('errors') or [])
                    raise RuntimeError(errors or 'failed to refresh stale git worktree')
            else:
                return branch_name, str(worktree_path), revision
        worktree_path.parent.mkdir(parents=True, exist_ok=True)
        self._create_worktree(task.repo_path, branch_name, worktree_path, revision)
        return branch_name, str(worktree_path), revision

    def cleanup_worktree(self, task: Task) -> dict[str, object]:
        branch_name = task.branch_name or f'review/{task.id}'
        managed_branch = branch_name if self._is_managed_branch(task, branch_name) else None
        return self._cleanup_path(
            repo_path=task.repo_path,
            worktree_path=self._resolve_worktree_path(task),
            branch_name=managed_branch,
            task_id=task.id,
        )

    def prune_orphaned_worktrees(
        self,
        repo_path: str,
        *,
        known_task_ids: set[str] | None = None,
        active_task_ids: set[str] | None = None,
        acquire_lease: Callable[[str], bool] | None = None,
        release_lease: Callable[[str], None] | None = None,
        is_protected: Callable[[str, str], bool] | None = None,
    ) -> list[dict[str, object]]:
        root = self._worktrees_root_for_repo(repo_path)
        if root.is_symlink() or not root.exists():
            return []
        known = known_task_ids or set()
        active = active_task_ids or set()
        results: list[dict[str, object]] = []
        for child in sorted(root.iterdir()):
            if child.is_symlink() or not child.is_dir() or child.name in known:
                continue
            # Never prune ephemeral blind-jury (`<task_id>-jury-...`) or
            # verification (`<task_id>-verify-...`) worktrees belonging to an
            # active/leased task (e.g. an MCP/CLI blind jury or falsification).
            if any(
                child.name.startswith(f'{tid}-jury-') or child.name.startswith(f'{tid}-verify-')
                for tid in active
            ):
                continue
            base_task_id = child.name.split('-jury-', 1)[0].split('-verify-', 1)[0]
            leased = False
            if acquire_lease is not None:
                if not acquire_lease(base_task_id):
                    continue
                leased = True
            try:
                if is_protected is not None and is_protected(base_task_id, child.name):
                    continue
                results.append(
                    self._cleanup_path(
                        repo_path=repo_path,
                        worktree_path=child,
                        branch_name=f'review/{child.name}',
                        task_id=child.name,
                    )
                )
            finally:
                if leased and release_lease is not None:
                    release_lease(base_task_id)
        return [item for item in results if item['removed'] or item['branch_removed'] or item['errors']]

    def _resolve_worktree_path(self, task: Task) -> Path:
        if task.worktree_path:
            worktree_path = Path(task.worktree_path)
            if worktree_path.is_absolute():
                return worktree_path
            return (Path(task.repo_path) / worktree_path).resolve()
        safe_id = _validate_worktree_segment(task.id)
        return self._worktrees_root_for_repo(task.repo_path) / safe_id

    def _worktrees_root_for_repo(self, repo_path: str) -> Path:
        root = self.worktrees_root
        if not root.is_absolute():
            root = (Path(repo_path) / root).resolve()
        return root

    def _cleanup_path(
        self,
        *,
        repo_path: str,
        worktree_path: Path,
        branch_name: str | None,
        task_id: str,
    ) -> dict[str, object]:
        errors: list[str] = []
        removed = False
        if worktree_path.is_symlink():
            errors.append('refusing to remove symlinked worktree path')
        elif worktree_path.exists():
            # Pass double `--force` so locked worktrees are cleanly removed too.
            remove_args = ['worktree', 'remove', '--force', '--force', '--', str(worktree_path)]
            result = self._run_git(repo_path, remove_args, timeout=120)
            # Bounded backoff retry for transient file locks (notably Windows AV/handles).
            for delay in _CLEANUP_RETRY_DELAYS:
                if result.returncode == 0 or not worktree_path.exists():
                    break
                _sleep(delay)
                result = self._run_git(repo_path, remove_args, timeout=120)
            if result.returncode != 0 and worktree_path.exists():
                errors.append(result.stderr.strip() or 'failed to remove git worktree')
            removed = not worktree_path.exists()

        prune_result = self._run_git(repo_path, ['worktree', 'prune'], timeout=60)
        if prune_result.returncode != 0:
            stderr = prune_result.stderr.strip()
            if stderr:
                errors.append(stderr)

        branch_removed = False
        if branch_name:
            branch_removed = self._delete_branch(repo_path, branch_name, errors)

        return {
            'task_id': task_id,
            'worktree_path': str(worktree_path),
            'removed': removed,
            'exists_after': worktree_path.exists(),
            'branch_name': branch_name,
            'branch_removed': branch_removed,
            'errors': errors,
        }

    def _delete_branch(self, repo_path: str, branch_name: str, errors: list[str]) -> bool:
        try:
            safe_branch = _validate_git_arg(branch_name, 'branch name')
        except ValueError as exc:
            errors.append(str(exc))
            return False
        if not self._branch_exists(repo_path, safe_branch):
            return False

        deleted = self._run_git(repo_path, ['branch', '-D', '--', safe_branch], timeout=30)
        if deleted.returncode != 0:
            stderr = deleted.stderr.strip()
            if stderr:
                errors.append(stderr)
            return False
        return True

    @staticmethod
    def _is_managed_branch(task: Task, branch_name: str) -> bool:
        return branch_name == f'review/{task.id}'

    @staticmethod
    def _run_git(repo_path: str, args: list[str], *, timeout: int) -> subprocess.CompletedProcess[str]:
        return run_git(repo_path, [*_SAFE_GIT_FLAGS, *args], timeout=timeout)

    def _resolve_revision(self, task: Task) -> str:
        if task.pr_head_sha:
            pr_sha = _validate_git_arg(task.pr_head_sha, 'PR head revision')
            if self._commit_exists(task.repo_path, pr_sha):
                return self._rev_parse(task.repo_path, f'{pr_sha}^{{commit}}') or pr_sha
            if self._fetch_pull_request_head(task) and self._commit_exists(task.repo_path, pr_sha):
                return self._rev_parse(task.repo_path, f'{pr_sha}^{{commit}}') or pr_sha
            short_sha = pr_sha[:12]
            raise RuntimeError(
                f'latest PR commit is not available locally: {short_sha}. '
                'Fetch the PR into the target repository or run the review from the repo you used to push the change.'
            )
        if task.source_type == 'local_diff' and task.local_snapshot_sha:
            snap_sha = _validate_git_arg(task.local_snapshot_sha, 'snapshot revision')
            if self._commit_exists(task.repo_path, snap_sha):
                return self._rev_parse(task.repo_path, f'{snap_sha}^{{commit}}') or snap_sha
            raise RuntimeError('captured local review snapshot is no longer available')
        head_sha = self._rev_parse(task.repo_path, 'HEAD^{commit}')
        if not head_sha:
            raise RuntimeError('repository has no commits yet (unborn HEAD)')
        return head_sha

    @staticmethod
    def _commit_exists(repo_path: str, revision: str) -> bool:
        try:
            safe_rev = _validate_git_arg(revision, 'revision')
        except ValueError:
            return False
        result = WorktreeManager._run_git(repo_path, ['cat-file', '-e', f'{safe_rev}^{{commit}}'], timeout=20)
        return result.returncode == 0

    @staticmethod
    def _rev_parse(repo_path: str, revision: str) -> str:
        try:
            safe_rev = _validate_git_arg(revision, 'revision')
        except ValueError:
            return ''
        result = WorktreeManager._run_git(
            repo_path, ['rev-parse', '--verify', '--quiet', '--end-of-options', safe_rev], timeout=20,
        )
        if result.returncode != 0:
            return ''
        return result.stdout.strip()

    def _create_worktree(self, repo_path: str, branch_name: str, worktree_path: Path, revision: str) -> None:
        safe_branch = _validate_git_arg(branch_name, 'branch name')
        safe_rev = _validate_git_arg(revision, 'revision')
        branch_existed = self._branch_exists(repo_path, safe_branch)
        try:
            if branch_existed:
                update = self._run_git(repo_path, ['branch', '-f', '--', safe_branch, safe_rev], timeout=60)
                if update.returncode != 0:
                    raise RuntimeError(update.stderr.strip() or 'failed to update review branch to latest revision')
                result = self._run_git(
                    repo_path,
                    ['worktree', 'add', '--', str(worktree_path), safe_branch],
                    timeout=120,
                )
            else:
                result = self._run_git(
                    repo_path,
                    ['worktree', 'add', '-b', safe_branch, '--', str(worktree_path), safe_rev],
                    timeout=120,
                )
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or 'failed to create git worktree')
        except BaseException:
            # Best-effort cleanup of any partial worktree or newly-created branch.
            try:
                if worktree_path.exists() and not worktree_path.is_symlink():
                    rm = self._run_git(
                        repo_path,
                        ['worktree', 'remove', '--force', '--force', '--', str(worktree_path)],
                        timeout=60,
                    )
                    if rm.returncode != 0 and worktree_path.exists():
                        try:
                            worktree_path.resolve().relative_to(self._worktrees_root_for_repo(repo_path).resolve())
                            shutil.rmtree(worktree_path, ignore_errors=True)
                        except (OSError, ValueError):
                            pass
                self._run_git(repo_path, ['worktree', 'prune'], timeout=30)
                if not branch_existed and self._branch_exists(repo_path, safe_branch):
                    self._run_git(repo_path, ['branch', '-D', '--', safe_branch], timeout=30)
            except Exception:
                pass
            raise

    @staticmethod
    def _branch_exists(repo_path: str, branch_name: str) -> bool:
        try:
            safe_branch = _validate_git_arg(branch_name, 'branch name')
        except ValueError:
            return False
        result = WorktreeManager._run_git(
            repo_path, ['show-ref', '--verify', '--quiet', f'refs/heads/{safe_branch}'], timeout=20,
        )
        return result.returncode == 0

    def _fetch_pull_request_head(self, task: Task) -> bool:
        if not task.pr_number or isinstance(task.pr_number, bool) or int(task.pr_number) < 1:
            return False
        remote = self._matching_remote(task.repo_path, task.pr_owner, task.pr_repo)
        if not remote:
            return False
        try:
            safe_remote = _validate_git_arg(remote, 'remote name')
        except ValueError:
            return False
        local_ref = f'refs/amc/pr/{int(task.pr_number)}'
        result = self._run_git(
            task.repo_path,
            ['fetch', '--no-tags', '--force', '--', safe_remote, f'refs/pull/{int(task.pr_number)}/head:{local_ref}'],
            timeout=180,
        )
        return result.returncode == 0

    def _matching_remote(self, repo_path: str, owner: str | None, repo: str | None) -> str | None:
        remotes = [r for r in self._remote_names(repo_path) if r and not r.startswith('-')]
        if not remotes:
            return None
        if owner and repo:
            for remote in remotes:
                url = self._remote_url(repo_path, remote)
                if self._matches_github_repo(url, owner, repo):
                    return remote
        if 'origin' in remotes:
            return 'origin'
        return remotes[0]

    @staticmethod
    def _remote_names(repo_path: str) -> list[str]:
        result = WorktreeManager._run_git(repo_path, ['remote'], timeout=20)
        if result.returncode != 0:
            return []
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    @staticmethod
    def _remote_url(repo_path: str, remote: str) -> str:
        try:
            safe_remote = _validate_git_arg(remote, 'remote name')
        except ValueError:
            return ''
        result = WorktreeManager._run_git(repo_path, ['config', '--get', '--', f'remote.{safe_remote}.url'], timeout=20)
        if result.returncode != 0:
            return ''
        return result.stdout.strip()

    @staticmethod
    def _matches_github_repo(remote_url: str, owner: str, repo: str) -> bool:
        match = GITHUB_REMOTE_RE.match(remote_url.strip())
        if not match:
            return False
        remote_owner, remote_repo = match.groups()
        return remote_owner.lower() == owner.lower() and remote_repo.lower() == repo.lower()

    @staticmethod
    def get_diff(worktree_path: str) -> str:
        result = WorktreeManager._run_git(
            worktree_path,
            ['-c', 'core.quotepath=false', 'diff', '--no-ext-diff', '--no-textconv', '--'],
            timeout=120,
        )
        return result.stdout

    @staticmethod
    def get_changed_files(worktree_path: str) -> list[str]:
        result = WorktreeManager._run_git(
            worktree_path,
            ['-c', 'core.quotepath=false', 'diff', '--name-only', '-z', '--'],
            timeout=120,
        )
        if result.returncode != 0:
            return []
        return [path for path in result.stdout.split('\0') if path]
