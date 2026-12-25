"""Install and manage the AMC Git pre-push hook."""
from __future__ import annotations

import errno
import json
import os
import re
import shlex
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from agent_mission_control.core.proc import run_git

HOOK_BEGIN_MARKER = '# >>> agent-mission-control pre-push hook >>>'
HOOK_END_MARKER = '# <<< agent-mission-control pre-push hook <<<'
PREV_HOOK_SUFFIX = '.amc-prev'
_CONFIG_PREFIX = b'# amc-hook-config: '
_SHEBANG = b'#!/bin/sh\n'
_SAFE_HOOK_GIT_FLAGS = ('-c', 'core.fsmonitor=false', '--no-optional-locks')
_MANAGED_BLOCK = re.compile(
    rb'^' + re.escape(HOOK_BEGIN_MARKER.encode()) + rb'\r?\n.*?^'
    + re.escape(HOOK_END_MARKER.encode()) + rb'(?:\r?\n|\Z)',
    re.MULTILINE | re.DOTALL,
)


def _hook_paths(repo_path: str | Path) -> tuple[Path, Path, str | None, Path]:
    raw_repo = str(repo_path)
    if not raw_repo or '\x00' in raw_repo:
        raise ValueError(f'Not a Git working tree: {repo_path}')
    repo = Path(raw_repo).expanduser()
    result = run_git(repo, [*_SAFE_HOOK_GIT_FLAGS, 'rev-parse', '--show-toplevel'])
    if result.returncode:
        raise ValueError(f'Not a Git working tree: {repo}')
    root = Path(result.stdout.rstrip('\r\n'))
    result = run_git(root, [*_SAFE_HOOK_GIT_FLAGS, 'rev-parse', '--git-path', 'hooks'])
    if result.returncode:
        raise ValueError(f'Could not resolve Git hooks directory for {root}: {result.stderr.strip()}')
    # Resolve a relative hooksPath from the working tree root. Leave symlinks
    # intact so they can be rejected before reading or writing either hook.
    raw_hooks = result.stdout.rstrip('\r\n')
    hooks_dir = Path(raw_hooks) if Path(raw_hooks).is_absolute() else (root / raw_hooks)
    hook = hooks_dir / 'pre-push'
    previous = hook.with_name(hook.name + PREV_HOOK_SUFFIX)
    configured = run_git(root, [*_SAFE_HOOK_GIT_FLAGS, 'config', '--path', '--get', 'core.hooksPath'])
    custom = configured.stdout.rstrip('\r\n') if configured.returncode == 0 else None
    _guard_paths(hook, previous, root=root)
    return hook, previous, custom, root


def _guard_paths(hook: Path, previous: Path, *, root: Path | None = None) -> None:
    if hook.parent.is_symlink():
        raise ValueError(f'Refusing symlinked hooks directory: {hook.parent}')
    # Also reject any symlinked intermediate directory between repo root and hooks_dir.
    if root is not None:
        try:
            rel_parent = hook.parent.relative_to(root)
        except ValueError:
            rel_parent = None
        if rel_parent is not None:
            current = root
            for part in rel_parent.parts:
                current = current / part
                if current.is_symlink():
                    raise ValueError(f'Refusing symlinked hooks directory: {current}')
    for path in (hook, previous):
        if path.is_symlink():
            raise ValueError(f'Refusing symlinked hook: {path}')
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            raise ValueError(f'Refusing non-regular hook: {path}')


def _managed_script(options: dict) -> bytes:
    args = ['review', '--exit-code']
    for name, value in options.items():
        flag = '--' + name.replace('_', '-')
        if name == 'jury':
            if value:
                args.append(flag)
        elif name == 'timeout' and value is not None:
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f'{flag} must be a positive integer')
            args.extend((flag, str(value)))
        elif value is not None:
            text = str(value)
            if '\0' in text or '\n' in text or '\r' in text:
                raise ValueError(f'{flag} cannot contain NUL or newline characters')
            if text.startswith('-'):
                args.append(f'{flag}={text}')
            else:
                args.extend((flag, text))
    review = ' '.join(shlex.quote(arg) for arg in args)
    config = json.dumps(options, sort_keys=True)
    return f'''{HOOK_BEGIN_MARKER}
{_CONFIG_PREFIX.decode()}{config}
if [ "${{AMC_SKIP_HOOK:-0}}" = 1 ]; then
    printf '%s\\n' 'AMC pre-push review skipped (AMC_SKIP_HOOK=1).' >&2
    exit 0
fi
case "$0" in
    */*) previous="${{0%/*}}/pre-push{PREV_HOOK_SUFFIX}" ;;
    *) previous="./pre-push{PREV_HOOK_SUFFIX}" ;;
esac
if [ -f "$previous" ] && [ -x "$previous" ]; then
    "$previous" "$@" || exit "$?"
fi
if command -v amc >/dev/null 2>&1; then
    exec amc {review}
fi
if command -v uvx >/dev/null 2>&1; then
    exec uvx --from agent-mission-control amc {review}
fi
printf '%s\\n' 'AMC pre-push review unavailable. Install agent-mission-control or uv (for uvx).' >&2
exit 0
{HOOK_END_MARKER}
'''.encode()


def _atomic_write(hook: Path, content: bytes, *, mode: int = 0o755) -> None:
    fd, name = tempfile.mkstemp(prefix=f'.{hook.name}.', dir=hook.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == 'posix':
            os.chmod(temp, mode)
        os.replace(temp, hook)
    finally:
        temp.unlink(missing_ok=True)


def _backup_hook_no_overwrite(hook: Path, previous: Path) -> None:
    """Atomically back up ``hook`` to ``previous`` without overwriting an existing backup."""
    try:
        os.link(hook, previous)
        return
    except FileExistsError:
        raise ValueError(f'Backup already exists, refusing to overwrite: {previous}') from None
    except OSError as exc:
        if exc.errno not in {
            errno.EPERM,
            errno.EXDEV,
            errno.ENOTSUP,
            getattr(errno, 'EOPNOTSUPP', errno.ENOTSUP),
            errno.EINVAL,
        }:
            raise
    # Fallback for filesystems without hard links (e.g. FAT32/exFAT): O_CREAT|O_EXCL.
    data = hook.read_bytes()
    orig_mode = stat.S_IMODE(hook.lstat().st_mode)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
    try:
        fd = os.open(str(previous), flags, orig_mode if os.name == 'posix' else 0o600)
    except FileExistsError:
        raise ValueError(f'Backup already exists, refusing to overwrite: {previous}') from None
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == 'posix':
            os.chmod(previous, orig_mode)
    except BaseException:
        previous.unlink(missing_ok=True)
        raise


@contextmanager
def _mutation_lease(hook: Path, previous: Path, *, root: Path | None = None):
    # Serialize AMC operations across processes and linked worktrees.
    lease = hook.parent / '.amc-hook.lock'
    try:
        lease.mkdir()
    except FileExistsError:
        raise ValueError(f'Another AMC hook operation is active: {lease}') from None
    try:
        _guard_paths(hook, previous, root=root)
        yield
    finally:
        lease.rmdir()


def _read_hook(hook: Path) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
    try:
        fd = os.open(str(hook), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f'Refusing symlinked hook: {hook}') from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f'Refusing non-regular hook: {hook}')
        with os.fdopen(fd, 'rb') as handle:
            fd = -1
            return handle.read()
    finally:
        if fd >= 0:
            os.close(fd)


def _status(hook: Path, previous: Path, custom: str | None, options: dict | None) -> dict:
    return {
        'installed': options is not None,
        'hook_path': str(hook),
        'chained_previous': options is not None and previous.exists(),
        'options': options if options is not None else {},
        'custom_hooks_path': custom,
    }


def install_pre_push_hook(
    repo_path: str | Path,
    *,
    backend: str | None = None,
    preset: str | None = None,
    jury: bool = False,
    verify_with: str | None = None,
    base: str | None = None,
    timeout: int | None = None,
) -> dict:
    hook, previous, custom, root = _hook_paths(repo_path)
    options = {
        'backend': backend, 'preset': preset, 'jury': jury,
        'verify_with': verify_with, 'base': base, 'timeout': timeout,
    }
    managed = _managed_script(options)
    hook.parent.mkdir(parents=True, exist_ok=True)
    with _mutation_lease(hook, previous, root=root):
        original = _read_hook(hook)
        if original is None:
            _atomic_write(hook, _SHEBANG + managed)
        elif block := _MANAGED_BLOCK.search(original):
            _atomic_write(hook, original[:block.start()] + managed + original[block.end():])
        else:
            # The old hook remains active until the wrapper is atomically in
            # place. A hard link (or O_EXCL fallback) retains bytes/mode without clobbering.
            _backup_hook_no_overwrite(hook, previous)
            try:
                _atomic_write(hook, _SHEBANG + managed)
            except OSError:
                previous.unlink(missing_ok=True)
                raise
        return _status(hook, previous, custom, options)


def get_hook_status(repo_path: str | Path) -> dict:
    hook, previous, custom, _root = _hook_paths(repo_path)
    block = _MANAGED_BLOCK.search(_read_hook(hook) or b'')
    if block is None:
        return _status(hook, previous, custom, None)
    options = {}
    for line in block.group().splitlines():
        if line.startswith(_CONFIG_PREFIX):
            try:
                config = json.loads(line[len(_CONFIG_PREFIX):])
            except (UnicodeDecodeError, json.JSONDecodeError):
                break
            if isinstance(config, dict):
                options = config
            break
    return _status(hook, previous, custom, options)


def uninstall_pre_push_hook(repo_path: str | Path) -> dict:
    hook, previous, custom, root = _hook_paths(repo_path)
    restored = False
    if hook.parent.is_dir():
        with _mutation_lease(hook, previous, root=root):
            content = _read_hook(hook)
            if content is not None:
                block = _MANAGED_BLOCK.search(content)
                if block is None:
                    raise ValueError(f'Refusing to remove unrelated pre-push hook: {hook}')
                remainder = content[:block.start()] + content[block.end():]
                stripped_rem = remainder.strip()
                has_custom_content = bool(stripped_rem) and stripped_rem not in (
                    b'#!/bin/sh',
                    b'#!/usr/bin/env sh',
                    b'#!/bin/bash',
                    b'#!/usr/bin/env bash',
                )
                if has_custom_content and not previous.exists():
                    orig_mode = stat.S_IMODE(hook.lstat().st_mode) if os.name == 'posix' else 0o755
                    _atomic_write(hook, remainder, mode=orig_mode)
                elif previous.exists():
                    os.replace(previous, hook)
                    restored = True
                else:
                    hook.unlink()
    return {**_status(hook, previous, custom, None), 'restored_previous': restored}
