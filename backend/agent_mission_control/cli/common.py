"""Shared constants, console helpers, path resolution, and backend discovery for the AMC CLI."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from agent_mission_control.core.paths import get_data_dir, get_packaged_run_dir
from agent_mission_control.core.proc import run_text

RUN_DIR_NAME = '.run'
BACKEND_DEFAULT_PORT = 8000
FRONTEND_DEFAULT_PORT = 5173
HEALTH_TIMEOUT = 30
STATE_SCHEMA = 2
SERVICE_NAMES = ('backend', 'frontend')

IS_WINDOWS = sys.platform == 'win32'


def _enable_windows_vt_mode() -> bool:
    """Try to enable ANSI escape support in the current Windows console.

    Returns True if VT processing is active (or not needed). On older Windows
    builds where this fails, callers should strip ANSI / use ASCII fallbacks.
    """
    if not IS_WINDOWS:
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        STD_OUTPUT_HANDLE = -11
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        handle = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        new_mode = mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING
        return bool(kernel32.SetConsoleMode(handle, new_mode))
    except Exception:
        return False


def _try_set_utf8_codepage() -> None:
    """Best-effort: switch the active Windows console codepage to UTF-8 (65001)."""
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        pass


_USE_COLOR = (not IS_WINDOWS) or _enable_windows_vt_mode()
if IS_WINDOWS:
    _try_set_utf8_codepage()
# Honor explicit overrides for environments without TTY support.
if os.environ.get('NO_COLOR'):
    _USE_COLOR = False
if os.environ.get('AMC_FORCE_COLOR'):
    _USE_COLOR = True

_SYM_OK = '[OK]'
_SYM_WARN = '[!]'
_SYM_FAIL = '[x]'
_REVIEW_OUTPUT_PATH: Path | None = None


def _write_review_output(text: str, output_format: str) -> None:
    """Atomically write review output beside its destination."""
    path = _REVIEW_OUTPUT_PATH
    if path is None:
        sys.stdout.write(text)
        sys.stdout.flush()
        return
    temp_path = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=str(path.parent))
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
        temp_path = None
    except OSError as exc:
        _eprint(f'Could not write {output_format} report to {path}: {exc}')
        sys.exit(2)
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
    _eprint(f'Wrote {output_format} report to {path}')


def _color(code: str, msg: str) -> str:
    if not _USE_COLOR:
        return msg
    return f'\033[{code}m{msg}\033[0m'


def _root_dir() -> Path:
    """Resolve the source checkout root, or the platform data dir when installed as a package."""
    override = os.environ.get('AMC_ROOT', '').strip()
    if override:
        root = Path(override).expanduser().resolve()
        if not (root / 'pyproject.toml').exists():
            _fail(f'AMC_ROOT does not point to a Mission Control source checkout: {root}')
        return root
    here = Path(__file__).resolve().parent
    for ancestor in [here, here.parent, here.parent.parent, here.parent.parent.parent]:
        if (ancestor / 'pyproject.toml').exists():
            return ancestor
    return get_data_dir()


def _is_packaged_mode(root: Path | None = None) -> bool:
    """Return True when running from an installed package (wheel/pipx) without a source checkout."""
    target = root if root is not None else _root_dir()
    return not (target / 'pyproject.toml').exists()


def _run_dir() -> Path:
    root = _root_dir()
    if _is_packaged_mode(root):
        return get_packaged_run_dir()
    return root / RUN_DIR_NAME


def _venv_python() -> Path:
    root = _root_dir()
    if IS_WINDOWS:
        return root / '.venv' / 'Scripts' / 'python.exe'
    return root / '.venv' / 'bin' / 'python'


def _venv_bin(name: str) -> Path:
    root = _root_dir()
    if IS_WINDOWS:
        return root / '.venv' / 'Scripts' / (name + '.exe')
    return root / '.venv' / 'bin' / name


# ── helpers ───────────────────────────────────────────────────────────

def _info(msg: str) -> None:
    print(_color('0;36', msg), flush=True)


def _eprint(msg: str = '') -> None:
    print(msg, file=sys.stderr, flush=True)


def _print_json(payload: object) -> None:
    """Write machine-readable output as UTF-8 even when the console codepage differs."""
    text = json.dumps(payload, indent=2, ensure_ascii=False) + '\n'
    if _REVIEW_OUTPUT_PATH is not None:
        _write_review_output(text, 'sarif' if isinstance(payload, dict) and payload.get('version') else 'json')
        return
    stream = getattr(sys.stdout, 'buffer', None)
    if stream is not None:
        stream.write(text.encode('utf-8'))
        stream.flush()
    else:
        sys.stdout.write(text)
        sys.stdout.flush()


def _review_error(
    message: str,
    *,
    code: str,
    output_format: str,
    hints: list[str] | tuple[str, ...] = (),
    recoverable: bool = False,
) -> None:
    """Report a review failure on stderr and keep JSON stdout parseable."""
    _eprint(f'{_SYM_FAIL} {message}')
    for hint in hints:
        _eprint(f'    {hint}')
    if output_format == 'json':
        summary = ' '.join([message, *hints])
        _print_json({
            'task_id': '',
            'status': 'error',
            'verdict': 'failed',
            'passed': False,
            'finding_count': 0,
            'current_round_finding_count': 0,
            'findings': [],
            'summary': summary,
            'rounds_executed': 0,
            'duration_sec': 0.0,
            'can_continue': False,
            'error': {'code': code, 'message': summary, 'recoverable': recoverable},
        })
    elif output_format == 'sarif':
        from agent_mission_control.services.sarif_exporter import error_to_sarif

        summary = ' '.join([message, *hints])
        _print_json(error_to_sarif(message=summary, code=code, recoverable=recoverable))
    elif _REVIEW_OUTPUT_PATH is not None:
        _write_review_output(f'# Review failed\n\n{message}\n\n' + '\n'.join(f'- {hint}' for hint in hints) + '\n', 'markdown')
    sys.exit(2)


def _no_changes_payload(
    base: str | None,
    message: str,
    *,
    uncovered_submodules: list[str] | None = None,
) -> dict:
    payload = {
        'task_id': '',
        'status': 'no_changes',
        'verdict': 'inconclusive',
        'passed': True,
        'finding_count': 0,
        'current_round_finding_count': 0,
        'findings': [],
        'summary': message,
        'rounds_executed': 0,
        'duration_sec': 0.0,
        'can_continue': False,
        'base': base,
    }
    if uncovered_submodules:
        payload['uncovered_submodules'] = list(uncovered_submodules)
    return payload


def _ok(msg: str) -> None:
    print(_color('0;32', f'{_SYM_OK} {msg}'), flush=True)


def _warn(msg: str) -> None:
    print(_color('0;33', f'{_SYM_WARN} {msg}'), file=sys.stderr, flush=True)


def _fail(msg: str) -> None:
    print(_color('0;31', f'{_SYM_FAIL} {msg}'), file=sys.stderr, flush=True)
    sys.exit(1)


def _which(name: str) -> str | None:
    return shutil.which(name)


_BACKEND_DESC = {
    'opencode': 'OpenCode (sst/opencode)',
    'claude-code': 'Claude Code (Anthropic)',
    'copilot': 'GitHub Copilot CLI',
    'codex': 'OpenAI Codex CLI',
}


def _backend_executables() -> dict[str, str]:
    """Map backend key -> program name, straight from the adapter registry."""
    from agent_mission_control.adapters import AVAILABLE_BACKENDS, get_adapter
    mapping: dict[str, str] = {}
    for name in AVAILABLE_BACKENDS:
        try:
            mapping[name] = get_adapter(name).executable_name()
        except Exception:  # pragma: no cover - a broken adapter must not kill the CLI
            mapping[name] = name
    return mapping


def _detect_backends() -> list[str]:
    """Detect which agent CLIs are available on PATH."""
    return [name for name, cmd in _backend_executables().items() if shutil.which(cmd)]


__all__ = [
    'BACKEND_DEFAULT_PORT',
    'FRONTEND_DEFAULT_PORT',
    'HEALTH_TIMEOUT',
    'IS_WINDOWS',
    'RUN_DIR_NAME',
    'SERVICE_NAMES',
    'STATE_SCHEMA',
    '_BACKEND_DESC',
    '_REVIEW_OUTPUT_PATH',
    '_SYM_FAIL',
    '_SYM_OK',
    '_SYM_WARN',
    '_USE_COLOR',
    '_backend_executables',
    '_color',
    '_detect_backends',
    '_enable_windows_vt_mode',
    '_eprint',
    '_fail',
    '_info',
    '_is_packaged_mode',
    '_no_changes_payload',
    '_ok',
    '_print_json',
    '_review_error',
    '_root_dir',
    '_run_dir',
    '_try_set_utf8_codepage',
    '_venv_bin',
    '_venv_python',
    '_warn',
    '_which',
    '_write_review_output',
    'run_text',
]
