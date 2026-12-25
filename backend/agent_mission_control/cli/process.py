"""Service PID/state management, port probing, process verification, and termination."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path

from . import common


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(('127.0.0.1', port)) != 0


def _find_free_port(preferred: int) -> int:
    port = preferred
    while port < preferred + 20:
        if _port_is_free(port):
            return port
        port += 1
    common._fail(f'Could not find a free port near {preferred}')
    return preferred  # unreachable


def _save_pid(name: str, pid: int) -> None:
    run_dir = common._run_dir()
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / f'{name}.pid').write_text(str(pid))


def _read_pid(name: str) -> int | None:
    pidfile = common._run_dir() / f'{name}.pid'
    if pidfile.exists():
        try:
            return int(pidfile.read_text().strip())
        except (OSError, ValueError):
            return None
    return None


def _state_path(name: str) -> Path:
    return common._run_dir() / f'{name}.json'


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    try:
        temp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        os.replace(temp, path)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            common._warn(f'Could not remove {path}: {exc}')


def _read_json_file(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _process_identity(pid: int) -> dict | None:
    if pid <= 0:
        return None
    if common.IS_WINDOWS:
        return _windows_process_identity(pid)
    env = os.environ.copy()
    env['LC_ALL'] = 'C'
    try:
        result = common.run_text(
            ['ps', '-p', str(pid), '-o', 'lstart=', '-o', 'command='],
            env=env,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    match = re.match(r'^(.{24})\s+(.*)$', (result.stdout or '').rstrip('\n'))
    if not match or not match.group(2).strip():
        return None
    start_time, command = match.groups()
    try:
        session_id = os.getsid(pid)
        pgid = os.getpgid(pid)
    except (OSError, ProcessLookupError):
        return None
    return {
        'pid': pid,
        'start_time': start_time,
        'command': command,
        'session_id': session_id,
        'pgid': pgid,
        'source': 'ps',
    }


def _windows_process_identity(pid: int) -> dict | None:
    executable = shutil.which('powershell') or shutil.which('pwsh')
    if not executable:
        return None
    script = (
        '[Console]::OutputEncoding=[Text.Encoding]::UTF8; '
        f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}'; "
        'if ($p) { [pscustomobject]@{CreationDate=$p.CreationDate.ToString("o");'
        'CommandLine=$p.CommandLine;ParentProcessId=$p.ParentProcessId} | ConvertTo-Json -Compress }'
    )
    try:
        result = common.run_text([executable, '-NoProfile', '-NonInteractive', '-Command', script], timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or not (result.stdout or '').strip():
        return None
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return {
        'pid': pid,
        'start_time': str(data.get('CreationDate') or ''),
        'command': str(data.get('CommandLine') or ''),
        'session_id': None,
        'pgid': None,
        'source': 'cim',
        'parent_pid': data.get('ParentProcessId'),
    }


def _save_service_state(name: str, state: dict) -> None:
    _atomic_write_json(_state_path(name), state)
    _save_pid(name, int(state['pid']))


def _load_service_state(name: str) -> tuple[dict | None, str]:
    path = _state_path(name)
    if not path.exists():
        return None, 'missing'
    data = _read_json_file(path)
    if data is None or type(data.get('schema')) is not int or data.get('schema') != common.STATE_SCHEMA:
        return None, 'corrupt'
    pid = data.get('pid')
    signature = data.get('signature')
    if (
        not isinstance(pid, int)
        or isinstance(pid, bool)
        or pid <= 0
        or not isinstance(data.get('root'), str)
        or not data['root'].strip()
        or data.get('name') != name
        or not isinstance(data.get('start_time'), str)
        or not data['start_time']
        or not isinstance(data.get('command'), str)
        or not data['command'].strip()
        or not isinstance(data.get('port'), int)
        or isinstance(data.get('port'), bool)
        or not 1 <= data['port'] <= 65535
        or not isinstance(signature, list)
        or not signature
        or not all(isinstance(item, str) and item for item in signature)
        or (not common.IS_WINDOWS and (type(data.get('session_id')) is not int or type(data.get('pgid')) is not int))
        or (common.IS_WINDOWS and (type(data.get('parent_pid')) is not int or data['parent_pid'] <= 0))
    ):
        return None, 'corrupt'
    return data, ''


def _remove_service_artifacts(name: str) -> None:
    for path in (_state_path(name), common._run_dir() / f'{name}.pid'):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            common._warn(f'Could not remove {path}: {exc}')


def _remove_ports_file() -> None:
    try:
        (common._run_dir() / 'ports.json').unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        common._warn(f'Could not remove {common._run_dir() / "ports.json"}: {exc}')


def _ports_file_matches_services(items: list[dict]) -> bool:
    ports = _read_json_file(common._run_dir() / 'ports.json')
    if ports is None:
        return False
    by_name = {item['name']: item for item in items}
    matched = False
    for name, port in ports.items():
        if name not in common.SERVICE_NAMES:
            return False
        if port is None:
            continue
        item = by_name.get(name)
        if not item or not isinstance(item.get('state'), dict) or item['state'].get('port') != port:
            return False
        matched = True
    return matched


def _service_signature(kind: str, root: Path, port: int) -> list[str]:
    if kind == 'backend':
        if common._is_packaged_mode(root):
            return ['agent_mission_control.api.app:app', '--host', '127.0.0.1', '--port', str(port)]
        return ['agent_mission_control.api.app:app', '--app-dir', str(root / 'backend'), '--port', str(port)]
    return [str(root / 'frontend' / 'node_modules' / 'vite' / 'bin' / 'vite.js'), '--port', str(port)]


def _command_fingerprint(command: str, signature: list[str]) -> str | None:
    """Ignore a launcher prefix while keeping the service entrypoint and argv tail exact."""
    if not isinstance(command, str) or not signature:
        return None
    marker = signature[0]
    index = command.find(marker)
    return command[index:] if index >= 0 else None


def _register_process(name: str, proc: subprocess.Popen, kind: str, root: Path, port: int) -> dict:
    """Persist a verifiable process fingerprint; a PID alone is never ownership proof."""
    identity = None
    for _ in range(20):
        identity = _process_identity(proc.pid)
        if identity is not None:
            break
        if proc.poll() is not None:
            break
        time.sleep(0.05)
    if identity is None:
        raise RuntimeError(f'Cannot verify {name} process identity (PID {proc.pid}); refusing to manage it by PID alone.')
    signature = _service_signature(kind, root.resolve(), port)
    fingerprint = _command_fingerprint(identity.get('command'), signature)
    if fingerprint is None or any(token not in fingerprint for token in signature):
        raise RuntimeError(f'Cannot verify {name} command line (PID {proc.pid}); refusing to manage it by PID alone.')
    if not identity.get('start_time'):
        raise RuntimeError(f'Cannot verify {name} start time (PID {proc.pid}); refusing to manage it by PID alone.')
    if not common.IS_WINDOWS and (
        identity.get('session_id') != proc.pid or identity.get('pgid') != proc.pid
    ):
        raise RuntimeError(f'Cannot verify isolated {name} process group (PID {proc.pid}); refusing group signals.')
    if common.IS_WINDOWS and (type(identity.get('parent_pid')) is not int or identity['parent_pid'] <= 0):
        raise RuntimeError(f'Cannot verify {name} parent process (PID {proc.pid}); refusing to manage it by PID alone.')
    state = {
        'schema': common.STATE_SCHEMA,
        'name': name,
        'pid': proc.pid,
        'root': str(root.resolve()),
        'port': port,
        'signature': signature,
        'start_time': identity.get('start_time'),
        'command': identity.get('command'),
        'session_id': identity.get('session_id'),
        'pgid': identity.get('pgid'),
        'parent_pid': identity.get('parent_pid'),
    }
    if not state['start_time'] or not state['command']:
        raise RuntimeError(f'Cannot verify {name} process identity (PID {proc.pid}); refusing to manage it by PID alone.')
    _save_service_state(name, state)
    return state


def _verify_service_state(state: dict) -> tuple[bool, dict | None, str]:
    try:
        state_root = Path(str(state.get('root') or '')).resolve()
    except (OSError, RuntimeError, ValueError):
        return False, None, 'invalid root in state'
    if state_root != common._root_dir().resolve():
        return False, None, 'state root does not match this checkout'
    name = state.get('name')
    port = state.get('port')
    if name not in common.SERVICE_NAMES or not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        return False, None, 'invalid service name or port in state'
    if state.get('signature') != _service_signature(name, state_root, port):
        return False, None, 'service signature does not match this checkout and port'
    pid = state.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False, None, 'invalid pid in state'
    identity = _process_identity(pid)
    if identity is None:
        return False, None, 'process identity is unavailable'
    if state.get('start_time') != identity.get('start_time'):
        return False, identity, 'start time mismatch (PID may have been reused)'
    signature = state.get('signature')
    stored_fingerprint = _command_fingerprint(state.get('command'), signature)
    current_fingerprint = _command_fingerprint(identity.get('command'), signature)
    if stored_fingerprint is None or current_fingerprint != stored_fingerprint:
        return False, identity, 'service command changed since startup'
    if not common.IS_WINDOWS:
        if state.get('session_id') != identity.get('session_id'):
            return False, identity, 'session id mismatch'
        if state.get('pgid') != identity.get('pgid'):
            return False, identity, 'process group mismatch'
    elif state.get('parent_pid') is not None and state.get('parent_pid') != identity.get('parent_pid'):
        return False, identity, 'parent process mismatch'
    command = current_fingerprint or ''
    missing = [token for token in state.get('signature') or [] if token not in command]
    if missing:
        return False, identity, f'command does not match expected service (missing {missing[0]!r})'
    return True, identity, ''


def _inspect_services() -> list[dict]:
    run_dir = common._run_dir()
    if not run_dir.exists():
        return []
    items: list[dict] = []
    for name in common.SERVICE_NAMES:
        state, error = _load_service_state(name)
        pid_path = run_dir / f'{name}.pid'
        if state is None:
            if error == 'corrupt':
                items.append({
                    'name': name,
                    'status': 'corrupt',
                    'state': None,
                    'pid': None,
                    'identity': None,
                    'reason': 'state file is corrupt or unreadable',
                })
            elif pid_path.exists():
                pid = _read_pid(name)
                if pid is None:
                    items.append({
                        'name': name,
                        'status': 'corrupt',
                        'state': None,
                        'pid': None,
                        'identity': None,
                        'reason': 'pid file is unreadable',
                    })
                elif _pid_alive(pid):
                    items.append({
                        'name': name,
                        'status': 'legacy',
                        'state': None,
                        'pid': pid,
                        'identity': None,
                        'reason': 'pid file has no ownership state',
                    })
                else:
                    items.append({
                        'name': name,
                        'status': 'stale',
                        'state': None,
                        'pid': pid,
                        'identity': None,
                        'reason': 'recorded pid is not running',
                    })
            continue
        ok, identity, reason = _verify_service_state(state)
        pid = state['pid']
        if ok:
            items.append({
                'name': name,
                'status': 'verified',
                'state': state,
                'pid': pid,
                'identity': identity,
                'reason': '',
            })
        elif identity is None and reason == 'process identity is unavailable' and not _pid_alive(pid):
            group_alive = _process_group_alive(state['pgid']) if not common.IS_WINDOWS else False
            if group_alive is True or group_alive is None:
                items.append({
                    'name': name,
                    'status': 'unverified',
                    'state': state,
                    'pid': pid,
                    'identity': None,
                    'reason': 'recorded leader exited but process group is still present or cannot be checked',
                })
            elif _port_is_free(state['port']):
                items.append({
                    'name': name,
                    'status': 'stale',
                    'state': state,
                    'pid': pid,
                    'identity': None,
                    'reason': 'recorded process is not running and its port is free',
                })
            else:
                items.append({
                    'name': name,
                    'status': 'unverified',
                    'state': state,
                    'pid': pid,
                    'identity': None,
                    'reason': 'recorded process exited but its port still has a listener; ownership is unknown',
                })
        else:
            items.append({
                'name': name,
                'status': 'unverified',
                'state': state,
                'pid': pid,
                'identity': identity,
                'reason': reason,
            })
    return items


def _issue_text(item: dict) -> str:
    suffix = f' (PID {item["pid"]})' if item.get('pid') else ''
    return f'{item["name"]}{suffix}: {item["reason"]}'


def _pid_alive(pid: int) -> bool:
    try:
        if common.IS_WINDOWS:
            result = common.run_text(['tasklist', '/FI', f'PID eq {pid}', '/NH'])
            return str(pid) in (result.stdout or '')
        else:
            os.kill(pid, 0)
            return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, subprocess.SubprocessError):
        return True


def _service_is_still_same(state: dict) -> bool | None:
    """True means same process; False means PID is gone; None means identity changed or is unknown."""
    identity = _process_identity(state['pid'])
    if identity is not None:
        signature = state.get('signature') or []
        same = (
            identity.get('start_time') == state.get('start_time')
            and _command_fingerprint(identity.get('command'), signature)
            == _command_fingerprint(state.get('command'), signature)
            and _command_fingerprint(state.get('command'), signature) is not None
        )
        return True if same else None
    return None if _pid_alive(state['pid']) else False


def _process_group_alive(pgid: int) -> bool | None:
    if not hasattr(os, 'killpg'):
        return None
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


def _service_stopped(state: dict) -> bool:
    if _service_is_still_same(state) is not False:
        return False
    if not common.IS_WINDOWS and _process_group_alive(state.get('pgid')) is not False:
        return False
    try:
        return _port_is_free(state['port'])
    except OSError:
        return False


def _port_owner_pid(port: int) -> int | None:
    """Return the confirmed local TCP listener PID, or None when unavailable."""
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        return None
    try:
        if common.IS_WINDOWS:
            executable = shutil.which('powershell') or shutil.which('pwsh')
            if not executable:
                return None
            script = (
                f"$c=Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction Stop; "
                "if ($c) { ($c | Select-Object -First 1 -ExpandProperty OwningProcess) }"
            )
            result = common.run_text([executable, '-NoProfile', '-NonInteractive', '-Command', script], timeout=5)
            if result.returncode != 0:
                return None
            value = (result.stdout or '').strip()
            return int(value) if value.isdigit() else None
        else:
            executable = shutil.which('lsof')
            if not executable and Path('/usr/sbin/lsof').is_file():
                executable = '/usr/sbin/lsof'
            if not executable:
                return None
            result = common.run_text(
                [executable, '-nP', f'-iTCP:{port}', '-sTCP:LISTEN', '-t'], timeout=5
            )
            if result.returncode not in (0, 1):
                return None
            pids = [line.strip() for line in (result.stdout or '').splitlines() if line.strip().isdigit()]
            return int(pids[0]) if len(pids) == 1 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _terminate_service(item: dict) -> bool:
    """Signal only a service whose persisted identity still matches at each step."""
    if item.get('status') != 'verified' or not isinstance(item.get('state'), dict):
        common._warn(f'{_issue_text(item)}; refusing to signal it. Inspect the process manually.')
        return False
    state = item['state']
    pid = state['pid']
    valid, identity, reason = _verify_service_state(state)
    if not valid or identity is None:
        common._warn(f'{item["name"]} (PID {pid}): {reason}; refusing to signal it. Inspect the process manually.')
        return False
    if common.IS_WINDOWS:
        try:
            result = common.run_text(['taskkill', '/F', '/T', '/PID', str(pid)], timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            common._warn(f'Could not verify/stop {item["name"]} (PID {pid}) on Windows: {exc}; state kept.')
            return False
        if result.returncode != 0:
            common._warn(f'Windows taskkill could not stop {item["name"]} (PID {pid}); state kept. Inspect it manually.')
            return False
        return True

    session_id, pgid = state.get('session_id'), state.get('pgid')
    if session_id != pid or pgid != pid or identity.get('session_id') != pid or identity.get('pgid') != pid:
        common._warn(f'{item["name"]} (PID {pid}): process group is not an isolated AMC session; refusing to signal it.')
        return False
    group_alive = _process_group_alive(pgid)
    if group_alive is False:
        return _service_stopped(state)
    if group_alive is None:
        common._warn(f'Could not verify {item["name"]} process group (PID {pid}); state kept.')
        return False
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return _service_stopped(state)
    except OSError as exc:
        common._warn(f'Could not stop {item["name"]} (PID {pid}): {exc}')
        return False

    for _ in range(10):
        time.sleep(0.5)
        group_alive = _process_group_alive(pgid)
        if group_alive is False:
            if _port_is_free(state['port']):
                return True
            continue
        if group_alive is None:
            common._warn(f'Could not verify {item["name"]} process group after SIGTERM; state kept.')
            return False
        still_same = _service_is_still_same(state)
        if still_same is False:
            if group_alive is True:
                continue
            if not _port_is_free(state['port']):
                continue
            return True
        if still_same is None:
            # A TERM-exited child can briefly be a zombie until its parent
            # reaps it. Wait without sending another signal; escalation below
            # still requires a fresh, complete identity match.
            continue

    # Re-read the complete fingerprint immediately before the destructive signal.
    valid, current, reason = _verify_service_state(state)
    if not valid or current is None:
        common._warn(f'{item["name"]} (PID {pid}): identity no longer verified ({reason}); refusing SIGKILL.')
        return False
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return _service_stopped(state)
    except OSError as exc:
        common._warn(f'Could not force-stop {item["name"]} (PID {pid}): {exc}')
        return False
    for _ in range(10):
        time.sleep(0.5)
        group_alive = _process_group_alive(pgid)
        if group_alive is False and _port_is_free(state['port']):
            return True
        if group_alive is None:
            break
    common._warn(f'{item["name"]} process group remains or cannot be checked after SIGKILL; state kept.')
    return False


def _health_ok(port: int) -> bool:
    try:
        import urllib.request
        resp = urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health', timeout=2)
        return resp.status == 200
    except Exception:
        return False
