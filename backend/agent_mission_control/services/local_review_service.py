from __future__ import annotations

from dataclasses import dataclass, field
import os
import shutil
import tempfile
from pathlib import Path

from agent_mission_control.core.proc import run_git
from agent_mission_control.core.path_filter import filter_review_paths, filter_unified_diff

_SAFE_GIT_FLAGS = (
    '-c', 'core.fsmonitor=false',
    '-c', 'core.hooksPath=',
    '-c', 'diff.external=',
    '-c', 'core.sshCommand=false',
    '--no-optional-locks',
)


def _validate_git_ref(ref: str, *, label: str = 'base revision') -> str:
    cleaned = (ref or '').strip()
    if (
        not cleaned
        or len(cleaned) > 512
        or cleaned.startswith('-')
        or '\x00' in cleaned
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
    ):
        raise ValueError(f'invalid {label}: {ref!r}')
    return cleaned


@dataclass(frozen=True)
class LocalReviewSource:
    base_branch: str
    changed_files: list[str]
    diff_text: str
    commit_messages: list[str]
    title: str
    description: str
    head_sha: str = ''
    snapshot_sha: str = ''
    uncovered_submodules: list[str] = field(default_factory=list)
    excluded_files: list[str] = field(default_factory=list)


def detect_dirty_submodules(repo_path: str) -> list[str]:
    """Return sorted POSIX paths of initialized git submodules with uncommitted changes.

    Uncommitted edits and untracked files inside a submodule cannot enter the
    parent repository's ``GIT_INDEX_FILE`` snapshot tree (which only records
    each submodule's gitlink commit SHA). Detecting them lets Mission Control
    explicitly flag those paths as uncovered rather than silently omitting them.
    """
    repo = Path(repo_path).resolve()
    # Read staged index entries with NUL separators (covers both HEAD submodules
    # and newly added/staged submodules) without invoking hooks or writing locks.
    staged = run_git(repo, [*_SAFE_GIT_FLAGS, 'ls-files', '--stage', '-z'], timeout=15)
    if staged.returncode != 0 or not staged.stdout:
        return []

    submodule_paths: list[str] = []
    for entry in staged.stdout.split('\0'):
        if not entry or not entry.startswith('160000 '):
            continue
        tab_idx = entry.find('\t')
        if tab_idx < 0:
            continue
        sub_rel = entry[tab_idx + 1:]
        if sub_rel:
            submodule_paths.append(sub_rel)

    if not submodule_paths:
        return []

    dirty: list[str] = []
    for sub_rel in sorted(set(submodule_paths)):
        raw_sub = repo / sub_rel
        if raw_sub.is_symlink():
            continue
        sub_dir = raw_sub.resolve()
        try:
            sub_dir.relative_to(repo)
        except ValueError:
            continue
        if not sub_dir.is_dir():
            continue
        # Skip uninitialized submodules (empty placeholder directory without .git).
        if not (sub_dir / '.git').exists():
            continue
        status = run_git(
            sub_dir,
            [*_SAFE_GIT_FLAGS, 'status', '--porcelain=v1', '--untracked-files=normal', '--ignore-submodules=none'],
            timeout=15,
        )
        # Fail closed: if git status fails or reports changes, mark submodule uncovered.
        if status.returncode != 0 or (status.stdout or '').strip():
            dirty.append(Path(sub_rel).as_posix())
    return dirty


def resolve_base_branch(repo_path: str, requested_base: str | None = None) -> str:
    requested = (requested_base or '').strip()
    if requested:
        _validate_git_ref(requested, label='base revision')
    candidates = [requested] if requested else ['main', 'master', 'origin/main', 'origin/master']
    for candidate in candidates:
        result = run_git(
            repo_path,
            [*_SAFE_GIT_FLAGS, 'rev-parse', '--verify', '--quiet', '--end-of-options', f'{candidate}^{{commit}}'],
            timeout=10,
        )
        if result.returncode == 0:
            return candidate
    if requested:
        raise ValueError(f'base revision does not exist: {requested}')
    raise ValueError('could not detect a base branch; specify base explicitly')


def get_local_changed_files(repo_path: str, base: str) -> list[str]:
    safe_base = _validate_git_ref(base, label='base revision')
    files: set[str] = set()
    commands = [
        [*_SAFE_GIT_FLAGS, '-c', 'core.quotepath=false', 'diff', '--name-only', '-z', f'{safe_base}...HEAD', '--'],
        [*_SAFE_GIT_FLAGS, '-c', 'core.quotepath=false', 'diff', '--cached', '--name-only', '-z', '--'],
        [*_SAFE_GIT_FLAGS, '-c', 'core.quotepath=false', 'diff', '--name-only', '-z', '--'],
        [*_SAFE_GIT_FLAGS, '-c', 'core.quotepath=false', 'ls-files', '--others', '--exclude-standard', '-z'],
    ]
    for args in commands:
        result = run_git(repo_path, args, timeout=30)
        if result.returncode == 0:
            files.update(path for path in result.stdout.split('\0') if path)
    return sorted(files)


def get_local_diff(repo_path: str, base: str) -> str:
    safe_base = _validate_git_ref(base, label='base revision')
    parts: list[str] = []
    commands = [
        [*_SAFE_GIT_FLAGS, '-c', 'core.quotepath=false', 'diff', '--no-ext-diff', '--no-textconv', f'{safe_base}...HEAD', '--'],
        [*_SAFE_GIT_FLAGS, '-c', 'core.quotepath=false', 'diff', '--no-ext-diff', '--no-textconv', '--cached', '--'],
        [*_SAFE_GIT_FLAGS, '-c', 'core.quotepath=false', 'diff', '--no-ext-diff', '--no-textconv', '--'],
    ]
    for args in commands:
        result = run_git(repo_path, args, timeout=60)
        if result.returncode == 0 and result.stdout.strip():
            parts.append(result.stdout)
    untracked = run_git(
        repo_path,
        [*_SAFE_GIT_FLAGS, '-c', 'core.quotepath=false', 'ls-files', '--others', '--exclude-standard', '-z'],
        timeout=30,
    )
    if untracked.returncode == 0:
        for path in (p for p in untracked.stdout.split('\0') if p):
            result = run_git(
                repo_path,
                [*_SAFE_GIT_FLAGS, '-c', 'core.quotepath=false', 'diff', '--no-ext-diff', '--no-textconv', '--no-index', '--', '/dev/null', path],
                timeout=60,
            )
            # git diff --no-index returns 1 when it successfully finds differences.
            if result.returncode in (0, 1) and result.stdout.strip():
                parts.append(result.stdout)
    return '\n'.join(parts)


def capture_local_snapshot(
    repo_path: str,
    base: str | None = None,
    *,
    generated_paths: list[str] | None = None,
) -> tuple[str, str, str, list[str], str]:
    """Capture the current worktree in a commit without touching its real index."""
    repo = str(Path(repo_path).resolve())
    head = run_git(repo, [*_SAFE_GIT_FLAGS, 'rev-parse', '--verify', '--quiet', 'HEAD^{commit}'], timeout=10)
    if head.returncode or not head.stdout.strip():
        raise RuntimeError('repository has no commits yet (unborn HEAD)')
    head_sha = head.stdout.strip()
    tmp_dir = tempfile.mkdtemp(prefix='amc-index-')
    index_path = os.path.join(tmp_dir, 'index')
    env = os.environ.copy()
    env['GIT_INDEX_FILE'] = index_path
    try:
        unmerged = run_git(repo, [*_SAFE_GIT_FLAGS, 'ls-files', '--unmerged'], timeout=20)
        if unmerged.returncode:
            raise RuntimeError(unmerged.stderr.strip() or 'failed to inspect repository index')
        if unmerged.stdout.strip():
            raise RuntimeError('cannot capture local review snapshot while the git index has unresolved conflicts')
        real_index = run_git(repo, [*_SAFE_GIT_FLAGS, 'rev-parse', '--git-path', 'index'], timeout=10)
        if real_index.returncode:
            raise RuntimeError(real_index.stderr.strip() or 'failed to locate repository index')
        real_index_path = Path(real_index.stdout.rstrip('\r\n'))
        if not real_index_path.is_absolute():
            real_index_path = Path(repo) / real_index_path
        if real_index_path.exists():
            shutil.copyfile(real_index_path, index_path)
        else:
            read_tree = run_git(repo, [*_SAFE_GIT_FLAGS, 'read-tree', head_sha], timeout=30, env=env)
            if read_tree.returncode:
                raise RuntimeError(read_tree.stderr.strip() or 'failed to initialize temporary git index')
        pathspecs = ['.']
        excluded_paths: list[str] = []
        exclusions = ['.amc/reviews', *(generated_paths or [])]
        for generated in dict.fromkeys(path.rstrip('/') for path in exclusions if path and '\x00' not in path):
            tracked = run_git(
                repo, [*_SAFE_GIT_FLAGS, 'ls-tree', '-r', '--name-only', '-z', head_sha, '--', generated], timeout=20,
            )
            if tracked.returncode:
                raise RuntimeError(tracked.stderr.strip() or f'failed to inspect generated path {generated}')
            if tracked.stdout:
                continue
            excluded_paths.append(generated)
            pathspecs.append(f':(exclude,literal){generated}')
        if excluded_paths:
            remove_generated = run_git(
                repo, [*_SAFE_GIT_FLAGS, 'rm', '-r', '-f', '--cached', '--ignore-unmatch', '--', *excluded_paths], timeout=60, env=env,
            )
            if remove_generated.returncode:
                raise RuntimeError(remove_generated.stderr.strip() or 'failed to exclude generated files from snapshot')
        add = run_git(repo, [*_SAFE_GIT_FLAGS, 'add', '-A', '--', *pathspecs], timeout=120, env=env)
        if add.returncode:
            raise RuntimeError(add.stderr.strip() or 'failed to stage worktree snapshot')
        tree = run_git(repo, [*_SAFE_GIT_FLAGS, 'write-tree'], timeout=30, env=env)
        if tree.returncode:
            raise RuntimeError(tree.stderr.strip() or 'failed to write snapshot tree')
        tree_sha = tree.stdout.strip()
        commit_env = env | {
            'GIT_AUTHOR_NAME': 'Mission Control',
            'GIT_AUTHOR_EMAIL': 'mission-control@localhost',
            'GIT_COMMITTER_NAME': 'Mission Control',
            'GIT_COMMITTER_EMAIL': 'mission-control@localhost',
        }
        commit = run_git(
            repo,
            [*_SAFE_GIT_FLAGS, 'commit-tree', tree_sha, '-p', head_sha, '-m', 'Mission Control local review snapshot'],
            timeout=30,
            env=commit_env,
        )
        if commit.returncode:
            raise RuntimeError(commit.stderr.strip() or 'failed to create snapshot commit')
        snapshot_sha = commit.stdout.strip()
        base_branch = resolve_base_branch(repo, base)
        base_sha_result = run_git(
            repo,
            [*_SAFE_GIT_FLAGS, 'rev-parse', '--verify', '--end-of-options', f'{base_branch}^{{commit}}'],
            timeout=10,
        )
        if base_sha_result.returncode:
            raise RuntimeError(base_sha_result.stderr.strip() or f'failed to resolve base {base_branch}')
        base_sha = base_sha_result.stdout.strip()
        # If `base` is an earlier local snapshot commit, diff directly from that
        # snapshot tree even if HEAD later moved forward (e.g. the user committed
        # the already-reviewed working-tree edits) so reviewed code is not
        # re-included in the incremental diff.
        subj = run_git(repo, [*_SAFE_GIT_FLAGS, 'show', '-s', '--format=%s', base_sha, '--'], timeout=10)
        if subj.returncode == 0 and subj.stdout.strip() == 'Mission Control local review snapshot':
            from_sha = base_sha
        else:
            merge_base = run_git(repo, [*_SAFE_GIT_FLAGS, 'merge-base', base_sha, head_sha], timeout=20)
            if merge_base.returncode:
                raise RuntimeError(merge_base.stderr.strip() or 'failed to find merge base')
            from_sha = merge_base.stdout.strip()
        names = run_git(
            repo,
            [*_SAFE_GIT_FLAGS, '-c', 'core.quotepath=false', 'diff', '--name-only', '-z', from_sha, snapshot_sha, '--'],
            timeout=60,
        )
        patch = run_git(
            repo,
            [*_SAFE_GIT_FLAGS, '-c', 'core.quotepath=false', 'diff', '--binary', '--find-renames', '--no-ext-diff', '--no-textconv', from_sha, snapshot_sha, '--'],
            timeout=120,
        )
        if names.returncode or patch.returncode:
            raise RuntimeError(names.stderr.strip() or patch.stderr.strip() or 'failed to diff snapshot')
        changed = sorted({p for p in names.stdout.split('\0') if p})
        return head_sha, snapshot_sha, base_branch, changed, patch.stdout
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def get_commit_messages(repo_path: str, base: str) -> list[str]:
    safe_base = _validate_git_ref(base, label='base revision')
    result = run_git(repo_path, [*_SAFE_GIT_FLAGS, 'log', '--oneline', f'{safe_base}..HEAD', '--'], timeout=10)
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def build_local_review_source(
    repo_path: str,
    *,
    base: str | None = None,
    review_focus: str = '',
    context: dict | None = None,
    generated_paths: list[str] | None = None,
    include_paths: list[str] | None = None,
    exclude_paths: list[str] | None = None,
) -> LocalReviewSource:
    if not repo_path or '\x00' in repo_path or not Path(repo_path).is_dir():
        raise ValueError(f'repo_path is not a git repository: {repo_path}')
    inside_repo = run_git(repo_path, [*_SAFE_GIT_FLAGS, 'rev-parse', '--is-inside-work-tree'], timeout=10)
    if inside_repo.returncode != 0 or inside_repo.stdout.strip() != 'true':
        raise ValueError(f'repo_path is not a git repository: {repo_path}')
    head_check = run_git(repo_path, [*_SAFE_GIT_FLAGS, 'rev-parse', '--verify', '--quiet', 'HEAD^{commit}'], timeout=10)
    if head_check.returncode != 0 or not head_check.stdout.strip():
        raise ValueError('repository has no commits yet (unborn HEAD)')

    base_branch = resolve_base_branch(repo_path, base)
    head_sha, snapshot_sha, base_branch, changed_files, diff_text = capture_local_snapshot(
        repo_path, base_branch, generated_paths=generated_paths,
    )
    changed_files, excluded_files = filter_review_paths(
        changed_files, include_patterns=include_paths or (), exclude_patterns=exclude_paths or (),
    )
    diff_text = filter_unified_diff(diff_text, set(changed_files))
    uncovered_submodules = detect_dirty_submodules(repo_path)
    commits = get_commit_messages(repo_path, base_branch)

    intent = ''
    if context and context.get('intent'):
        intent = str(context['intent'])
    elif commits:
        intent = commits[0]

    title = f'[Local Review] {intent[:80]}' if intent else '[Local Review]'
    description_parts = [f'Local diff review against {base_branch}']
    if intent:
        description_parts.append(f'Intent: {intent}')
    if context and context.get('requirements'):
        description_parts.append('Requirements:')
        description_parts.extend(f'  - {requirement}' for requirement in context['requirements'])
    if commits:
        description_parts.append(f'Recent commits ({len(commits)}):')
        description_parts.extend(f'  - {message}' for message in commits[:5])
    if review_focus:
        description_parts.append(f'Review focus: {review_focus}')

    return LocalReviewSource(
        base_branch=base_branch,
        changed_files=changed_files,
        diff_text=diff_text,
        commit_messages=commits,
        title=title,
        description='\n'.join(description_parts),
        head_sha=head_sha,
        snapshot_sha=snapshot_sha,
        uncovered_submodules=uncovered_submodules,
        excluded_files=excluded_files,
    )
