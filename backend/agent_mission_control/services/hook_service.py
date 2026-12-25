"""Install and manage the AMC Git pre-push hook."""
from __future__ import annotations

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
_MANAGED_BLOCK = re.compile(
    rb'^' + re.escape(HOOK_BEGIN_MARKER.encode()) + rb'\r?\n.*^'
    + re.escape(HOOK_END_MARKER.encode()) + rb'(?:\r?\n|\Z)',
    re.MULTILINE | re.DOTALL,
)


def _hook_paths(repo_path: str | Path) -> tuple[Path, Path, str | None]:
    repo = Path(repo_path).expanduser()
    result = run_git(repo, ['--no-optional-locks', 'rev-parse', '--show-toplevel'])
    if result.returncode:
        raise ValueError(f'Not a Git working tree: {repo}')
    root = Path(result.stdout.removesuffix('\n'))
    result = run_git(root, ['--no-optional-locks', 'rev-parse', '--git-path', 'hooks'])
    if result.returncode:
        raise ValueError(f'Could not resolve Git hooks directory for {root}: {result.stderr.strip()}')
    # Resolve a relative hooksPath from the working tree root. Leave symlinks
    # intact so they can be rejected before reading or writing either hook.
    hooks_dir = root / result.stdout.removesuffix('\n')
    hook = hooks_dir / 'pre-push'
    previous = hook.with_name(hook.name + PREV_HOOK_SUFFIX)
    configured = run_git(root, ['--no-optional-locks', 'config', '--path', '--get', 'core.hooksPath'])
    custom = configured.stdout.removesuffix('\n') if configured.returncode == 0 else None
    _guard_paths(hook, previous)
    return hook, previous, custom


def _guard_paths(hook: Path, previous: Path) -> None:
    if hook.parent.is_symlink():
        raise ValueError(f'Refusing symlinked hooks directory: {hook.parent}')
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
        elif value is not None:
            text = str(value)
            if '\0' in text:
                raise ValueError(f'{flag} cannot contain a NUL character')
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


def _atomic_write(hook: Path, content: bytes) -> None:
    fd, name = tempfile.mkstemp(prefix=f'.{hook.name}.', dir=hook.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == 'posix':
            os.chmod(temp, 0o755)
        os.replace(temp, hook)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def _mutation_lease(hook: Path, previous: Path):
    # Serialize AMC operations across processes and linked worktrees.
    lease = hook.parent / '.amc-hook.lock'
    try:
        lease.mkdir()
    except FileExistsError:
        raise ValueError(f'Another AMC hook operation is active: {lease}') from None
    try:
        _guard_paths(hook, previous)
        yield
    finally:
        lease.rmdir()


def _read_hook(hook: Path) -> bytes | None:
    try:
        return hook.read_bytes()
    except FileNotFoundError:
        return None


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
    hook, previous, custom = _hook_paths(repo_path)
    options = {
        'backend': backend, 'preset': preset, 'jury': jury,
        'verify_with': verify_with, 'base': base, 'timeout': timeout,
    }
    managed = _managed_script(options)
    hook.parent.mkdir(parents=True, exist_ok=True)
    with _mutation_lease(hook, previous):
        original = _read_hook(hook)
        if original is None:
            _atomic_write(hook, _SHEBANG + managed)
        elif block := _MANAGED_BLOCK.search(original):
            _atomic_write(hook, original[:block.start()] + managed + original[block.end():])
        else:
            # The old hook remains active until the wrapper is atomically in
            # place. A hard link retains its bytes and mode and never clobbers.
            try:
                os.link(hook, previous)
            except FileExistsError:
                raise ValueError(f'Backup already exists, refusing to overwrite: {previous}') from None
            try:
                _atomic_write(hook, _SHEBANG + managed)
            except OSError:
                previous.unlink(missing_ok=True)
                raise
        return _status(hook, previous, custom, options)


def get_hook_status(repo_path: str | Path) -> dict:
    hook, previous, custom = _hook_paths(repo_path)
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
    hook, previous, custom = _hook_paths(repo_path)
    restored = False
    if hook.parent.is_dir():
        with _mutation_lease(hook, previous):
            content = _read_hook(hook)
            if content is not None:
                if _MANAGED_BLOCK.search(content) is None:
                    raise ValueError(f'Refusing to remove unrelated pre-push hook: {hook}')
                restored = previous.exists()
                if restored:
                    os.replace(previous, hook)
                else:
                    hook.unlink()
    return {**_status(hook, previous, custom, None), 'restored_previous': restored}
