"""Bootstrap and local service lifecycle commands (start, stop, status)."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

from agent_mission_control.core.paths import (
    get_data_dir,
    get_db_path,
    has_bundled_ui,
    maybe_import_legacy_db,
    probe_data_dir_lock,
)

from . import common, process


# ── bootstrap ─────────────────────────────────────────────────────────

def _ensure_venv() -> None:
    root = common._root_dir()
    venv_dir = root / '.venv'
    if venv_dir.exists():
        if not common._venv_bin('uvicorn').exists():
            common._fail(
                f'Existing virtual environment is incomplete (uvicorn missing): {venv_dir}. '
                'Remove it and re-run amc start, or install the project into it with pip install -e .'
            )
        common._ok('Using existing virtual environment')
        return

    common._info('First run — setting up virtual environment...')
    python = sys.executable
    try:
        subprocess.run([python, '-m', 'venv', str(venv_dir)], check=True)
        vpy = str(common._venv_python())
        subprocess.run([vpy, '-m', 'pip', 'install', '--quiet', '--upgrade', 'pip'], check=True)
        subprocess.run([vpy, '-m', 'pip', 'install', '--quiet', '-e', str(root)], check=True)
    except (subprocess.CalledProcessError, OSError) as exc:
        shutil.rmtree(venv_dir, ignore_errors=True)
        common._fail(
            f'Failed to install Python dependencies in {venv_dir}: {exc}. '
            'Check network/PyPI access, then re-run amc start.'
        )
    if not common._venv_bin('uvicorn').exists():
        shutil.rmtree(venv_dir, ignore_errors=True)
        common._fail(f'Python environment is incomplete after installation (uvicorn missing): {venv_dir}')
    common._ok('Python environment ready')


def _ensure_frontend_deps() -> None:
    root = common._root_dir()
    node_modules = root / 'frontend' / 'node_modules'
    if node_modules.exists():
        return
    npm_bin = _resolve_npm()
    if not npm_bin:
        return
    common._info('Installing frontend dependencies...')
    try:
        subprocess.run(
            [npm_bin, 'install', '--silent'],
            cwd=str(root / 'frontend'),
            check=True,
        )
    except (subprocess.CalledProcessError, OSError) as exc:
        shutil.rmtree(node_modules, ignore_errors=True)
        common._fail(
            f'Failed to install frontend dependencies in {root / "frontend"}: {exc}. '
            'Check npm/network access, or run amc start --no-ui.'
        )
    common._ok('Frontend dependencies ready')


def _resolve_npm() -> str | None:
    """Locate the npm launcher cross-platform.

    Windows installs npm as ``npm.cmd``; ``shutil.which('npm')`` resolves it
    correctly when available. Falling back to a bare name keeps macOS/Linux
    behavior unchanged when PATH lookup is denied (sandboxed runs, etc.).
    """
    resolved = shutil.which('npm')
    if resolved:
        return resolved
    if common.IS_WINDOWS:
        resolved = shutil.which('npm.cmd')
        if resolved:
            return resolved
    return None


# ── commands ──────────────────────────────────────────────────────────

def cmd_start(args: argparse.Namespace) -> None:
    root = common._root_dir()
    existing = process._inspect_services()
    blockers = [item for item in existing if item['status'] in {'verified', 'unverified', 'legacy', 'corrupt'}]
    if blockers:
        details = '; '.join(process._issue_text(item) for item in blockers)
        common._fail(f'Cannot safely start Mission Control: {details}. Run `amc status` and inspect the process/state manually.')
    ports_path = common._run_dir() / 'ports.json'
    stale = [item for item in existing if item['status'] == 'stale']
    if ports_path.exists() and stale and not process._ports_file_matches_services(existing):
        common._fail(f'Found {ports_path} that does not match the recorded stale services. It was preserved; inspect it manually before starting.')
    if ports_path.exists() and not stale:
        common._fail(f'Found pre-existing {ports_path} with no registered service. It was preserved; inspect/remove it manually before starting.')
    for item in stale:
        process._remove_service_artifacts(item['name'])
    if stale and process._ports_file_matches_services(existing):
        process._remove_ports_file()

    # Prevent a second backend (e.g. source checkout + packaged install) from
    # sharing the same AMC_DATA_DIR and clobbering active tasks/worktrees.
    locked, holder_pid = probe_data_dir_lock(get_data_dir())
    if locked:
        holder_hint = f' (PID {holder_pid})' if holder_pid else ''
        common._fail(
            f'Another Mission Control backend{holder_hint} is already using data directory {get_data_dir()}. '
            'Stop it first or set a separate AMC_DATA_DIR.'
        )

    # prerequisites
    common._info('Checking prerequisites...')

    packaged = common._is_packaged_mode(root)
    bundled_requested = bool(getattr(args, 'bundled_ui', False))
    use_bundled_ui = (not args.no_ui) and (packaged or bundled_requested)

    python_ver = f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}'
    if sys.version_info < (3, 11):
        common._fail(f'Python 3.11+ required, found {python_ver}')
    common._ok(f'Python: {python_ver}')

    node_bin = None
    has_node = False
    has_npm = False
    if not use_bundled_ui:
        node_bin = common._which('node')
        has_node = bool(node_bin)
        if has_node:
            node_ver = (common.run_text([node_bin, '--version']).stdout or '').strip()
            common._ok(f'Node.js: {node_ver}')
        else:
            common._warn('Node.js not found. Frontend will not be started.')
        has_npm = bool(_resolve_npm()) if has_node else False
        if has_node and not has_npm:
            common._warn('npm not found. Frontend will not be started.')

    detected_backends = common._detect_backends()
    if detected_backends:
        common._ok(f'Agent backends: {", ".join(detected_backends)}')
    else:
        common._warn('No supported agent CLI found on PATH. Reviews will fail until one is installed.')

    gh_token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    if not gh_token:
        common._warn('No GITHUB_TOKEN or GH_TOKEN set. GitHub API rate limits will apply.')

    # Legacy DB auto-import on first start into platform app data dir
    extra_roots = [] if packaged else [root]
    imported_legacy = maybe_import_legacy_db(extra_roots=extra_roots)
    if imported_legacy is not None:
        common._ok(f'Imported legacy database from {imported_legacy} -> {get_db_path()}')

    # bootstrap
    if packaged:
        if importlib.util.find_spec('uvicorn') is None:
            common._fail('uvicorn is not installed in the active Python environment.')
        common._ok('Using installed Python environment')
    else:
        _ensure_venv()

    skip_ui = args.no_ui or use_bundled_ui or not has_node or not has_npm
    serve_bundled_ui = (not args.no_ui) and skip_ui and has_bundled_ui()
    if use_bundled_ui and not serve_bundled_ui:
        common._warn('Bundled Web UI assets were not found in this installation; starting API server only.')
    if not skip_ui:
        _ensure_frontend_deps()

    # find ports
    backend_port = process._find_free_port(args.port)
    if backend_port != args.port:
        common._info(f'Port {args.port} in use, using {backend_port} for backend')

    frontend_port = None
    if not skip_ui:
        frontend_port = process._find_free_port(args.ui_port)
        if frontend_port != args.ui_port:
            common._info(f'Port {args.ui_port} in use, using {frontend_port} for frontend')

    started: list[dict] = []
    frontend_proc = None
    try:
        # start backend
        common._info(f'Starting backend on port {backend_port}...')
        backend_log = common._run_dir() / 'backend.log'
        common._run_dir().mkdir(parents=True, exist_ok=True)

        if packaged:
            backend_cmd = [
                sys.executable, '-P', '-m', 'uvicorn', 'agent_mission_control.api.app:app',
                '--host', '127.0.0.1',
                '--port', str(backend_port),
                '--no-proxy-headers',
            ]
        else:
            uvicorn_bin = str(common._venv_bin('uvicorn'))
            backend_cmd = [
                uvicorn_bin, 'agent_mission_control.api.app:app',
                '--app-dir', str(root / 'backend'),
                '--host', '127.0.0.1',
                '--port', str(backend_port),
                '--no-proxy-headers',
            ]
        # --reload spawns a separate reloader+worker pair, which makes process
        # cleanup unreliable (especially on Windows). Allow opt-in for dev only.
        if os.environ.get('AMC_DEV_RELOAD'):
            backend_cmd.append('--reload')
        backend_env = os.environ.copy()
        # Normalize any relative path env overrides against the caller's CWD before
        # launching the backend subprocess (whose CWD in packaged mode is data_dir),
        # so CLI and backend always open the exact same DB and data-dir lock.
        for path_var in (
            'AMC_DATA_DIR',
            'AMC_DB_PATH',
            'AMC_RUNTIME_DIR',
            'AMC_WORKTREES_DIR',
            'XDG_DATA_HOME',
            'XDG_CONFIG_HOME',
        ):
            raw_val = backend_env.get(path_var, '').strip()
            if raw_val:
                backend_env[path_var] = str(Path(raw_val).expanduser().resolve())
        if frontend_port is not None:
            vite_origins = ','.join([
                f'http://127.0.0.1:{frontend_port}',
                f'http://localhost:{frontend_port}',
                f'http://[::1]:{frontend_port}',
            ])
            existing_origins = backend_env.get('AMC_ALLOWED_ORIGINS', '').strip()
            backend_env['AMC_ALLOWED_ORIGINS'] = (
                f'{existing_origins},{vite_origins}' if existing_origins else vite_origins
            )
        backend_cwd: str | None = None
        if packaged:
            data_dir = get_data_dir()
            data_dir.mkdir(parents=True, exist_ok=True)
            backend_cwd = str(data_dir)
        try:
            with open(backend_log, 'a', encoding='utf-8', errors='replace', newline='') as log:
                backend_proc = subprocess.Popen(
                    backend_cmd,
                    cwd=backend_cwd,
                    env=backend_env,
                    stdout=log, stderr=log,
                    start_new_session=not common.IS_WINDOWS,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if common.IS_WINDOWS else 0,
                )
        except OSError as exc:
            common._fail(f'Failed to start backend: {exc}. Check {backend_log}.')
        backend_started = {'name': 'backend', 'pid': backend_proc.pid, 'proc': backend_proc, 'state': None}
        started.append(backend_started)
        try:
            backend_started['state'] = process._register_process('backend', backend_proc, 'backend', root, backend_port)
        except RuntimeError as exc:
            common._fail(f'{exc} Check {backend_log}; if it remains active, inspect PID {backend_proc.pid} manually.')

        # start frontend
        if not skip_ui and frontend_port is not None:
            common._info(f'Starting frontend on port {frontend_port}...')
            frontend_log = common._run_dir() / 'frontend.log'
            env = os.environ.copy()
            env['VITE_API_TARGET'] = f'http://127.0.0.1:{backend_port}'
            vite_entry = root / 'frontend' / 'node_modules' / 'vite' / 'bin' / 'vite.js'
            if not vite_entry.is_file():
                common._fail(f'Vite entry point is missing: {vite_entry}. Run npm install in frontend/.')
            frontend_cmd = [node_bin, str(vite_entry), '--host', '127.0.0.1', '--port', str(frontend_port), '--strictPort']
            try:
                with open(frontend_log, 'a', encoding='utf-8', errors='replace', newline='') as log:
                    frontend_proc = subprocess.Popen(
                        frontend_cmd,
                        cwd=str(root / 'frontend'),
                        stdout=log, stderr=log,
                        env=env,
                        start_new_session=not common.IS_WINDOWS,
                        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if common.IS_WINDOWS else 0,
                    )
            except OSError as exc:
                common._fail(f'Failed to start frontend: {exc}. Check {frontend_log}.')
            frontend_started = {'name': 'frontend', 'pid': frontend_proc.pid, 'proc': frontend_proc, 'state': None}
            started.append(frontend_started)
            try:
                frontend_started['state'] = process._register_process('frontend', frontend_proc, 'frontend', root, frontend_port)
            except RuntimeError as exc:
                common._fail(f'{exc} Check {frontend_log}; if it remains active, inspect PID {frontend_proc.pid} manually.')

        # health check
        common._info('Waiting for backend to be ready...')
        ready = False
        for _ in range(common.HEALTH_TIMEOUT):
            if process._health_ok(backend_port):
                ready = True
                break
            if backend_proc.poll() is not None:
                common._fail(f'Backend exited with code {backend_proc.returncode}. Check {backend_log}')
            time.sleep(1)

        if not ready:
            common._fail(f'Backend did not become healthy within {common.HEALTH_TIMEOUT}s. Check {backend_log}')

        if frontend_proc is not None and frontend_proc.poll() is not None:
            common._fail(f'Frontend exited with code {frontend_proc.returncode}. Check {frontend_log}')

        # save port info
        ports_info = {'backend': backend_port, 'frontend': frontend_port}
        process._atomic_write_json(ports_path, ports_info)
    except BaseException:
        for item in reversed(started):
            state = item.get('state')
            if isinstance(state, dict):
                process._terminate_service({**item, 'status': 'verified', 'identity': None, 'reason': ''})
                if process._service_stopped(state):
                    process._remove_service_artifacts(item['name'])
            else:
                # This Popen is the immediate child created in this start call;
                # use its handle only for this one cleanup, never as stored ownership.
                proc = item['proc']
                if proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=5)
                    except (OSError, subprocess.TimeoutExpired):
                        common._warn(f'Could not terminate unverified child PID {item["pid"]}; inspect it manually.')
        raise

    # summary
    web_url = (
        f'http://127.0.0.1:{frontend_port}'
        if frontend_port
        else (f'http://127.0.0.1:{backend_port}' if serve_bundled_ui else None)
    )
    print()
    common._ok('Mission Control is running!')
    print()
    if web_url:
        label = 'Web UI (bundled):' if serve_bundled_ui and not frontend_port else 'Web UI:          '
        print(f'   {label} {web_url}')
    print(f'   API:              http://127.0.0.1:{backend_port}')
    print(f'   Health:           http://127.0.0.1:{backend_port}/api/health')
    print(f'   Data:             {get_data_dir()}')
    print()
    print(f'   Logs:             {common._run_dir() / "backend.log"}')
    if frontend_port:
        print(f'                     {common._run_dir() / "frontend.log"}')
    print('   Stop:             amc stop')
    print()

    # open browser
    if not args.no_browser and web_url:
        try:
            webbrowser.open(web_url)
        except Exception:
            pass

    # foreground wait with Ctrl+C
    procs = [backend_proc]
    if frontend_proc:
        procs.append(frontend_proc)

    def _shutdown(signum=None, frame=None):
        print()
        common._info('Shutting down...')
        items = process._inspect_services()
        backend_item = next((item for item in items if item['name'] == 'backend'), None)
        if backend_item and backend_item['status'] == 'verified':
            if _graceful_shutdown_backend(backend_item):
                time.sleep(1)
        proc_by_pid = {proc.pid: proc for proc in procs}
        stopped = 0
        uncertain = False
        for item in reversed(items):
            if item['status'] == 'stale':
                process._remove_service_artifacts(item['name'])
                stopped += 1
                continue
            if item['status'] != 'verified':
                common._warn(f'{process._issue_text(item)}; state kept. Inspect it manually.')
                uncertain = True
                continue
            proc = proc_by_pid.get(item['pid'])
            if proc is not None:
                proc.poll()  # Reap our direct child before checking its PID again.
            same = process._service_is_still_same(item['state'])
            if same is True:
                process._terminate_service(item)
                if proc is not None:
                    proc.poll()
                same = process._service_is_still_same(item['state'])
            if process._service_stopped(item['state']):
                process._remove_service_artifacts(item['name'])
                stopped += 1
            else:
                common._warn(f'{item["name"]} (PID {item["pid"]}) could not be confirmed stopped; state kept.')
                uncertain = True
        if not uncertain and stopped and process._ports_file_matches_services(items):
            process._remove_ports_file()
        if uncertain:
            common._warn('Some service state was preserved for manual inspection.')
        elif stopped:
            common._ok('All services stopped.')
        else:
            common._info('No verified services needed stopping.')
        sys.exit(1 if uncertain else 0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        while True:
            all_dead = _all_processes_exited(procs)
            if all_dead:
                common._info('All processes have exited.')
                break
            time.sleep(1)
    except KeyboardInterrupt:
        _shutdown()


def _all_processes_exited(procs: list[subprocess.Popen]) -> bool:
    return all(code is not None for code in [proc.poll() for proc in procs])


def _graceful_shutdown_backend(item: dict | None = None) -> bool:
    """Ask only the verified AMC backend listener to shut down."""
    if item is None or item.get('status') != 'verified' or not isinstance(item.get('state'), dict):
        return False
    state = item['state']
    valid, _identity, _reason = process._verify_service_state(state)
    if not valid:
        return False
    backend_port = state.get('port')
    if process._port_owner_pid(backend_port) != state.get('pid'):
        common._warn(f'Cannot confirm backend port {backend_port} belongs to PID {state.get("pid")}; skipping HTTP shutdown.')
        return False
    ports_file = common._run_dir() / 'ports.json'
    if not ports_file.exists():
        return False
    try:
        ports = json.loads(ports_file.read_text())
        if ports.get('backend') != backend_port:
            return False
        import urllib.request
        req = urllib.request.Request(
            f'http://127.0.0.1:{backend_port}/api/admin/shutdown',
            method='POST',
            data=b'',
        )
        resp = urllib.request.urlopen(req, timeout=10)
        if resp.status == 200:
            result = json.loads(resp.read())
            aborted = result.get('aborted_tasks', [])
            if aborted:
                common._info(f'Gracefully aborted {len(aborted)} active task(s)')
            return True
    except Exception:
        pass
    return False


def cmd_stop(_args: argparse.Namespace) -> None:
    run_dir = common._run_dir()
    if not run_dir.exists():
        common._ok('No services running.')
        return

    items = process._inspect_services()
    by_name = {item['name']: item for item in items}
    backend = by_name.get('backend')
    stopped_gracefully = False
    if backend and backend['status'] == 'verified':
        common._info('Requesting graceful shutdown...')
        stopped_gracefully = _graceful_shutdown_backend(backend)
        if stopped_gracefully:
            for _ in range(8):
                if process._service_stopped(backend['state']):
                    break
                time.sleep(0.5)

    stopped = 0
    uncertain = False
    for item in items:
        name, pid, status = item['name'], item.get('pid'), item['status']
        if status == 'stale':
            process._remove_service_artifacts(name)
            common._info(f'{name} recorded process has exited; removed stale state')
            stopped += 1
            continue
        if status != 'verified':
            common._warn(f'{process._issue_text(item)}; state kept. Inspect it manually before removing files.')
            uncertain = True
            continue
        still_same = process._service_is_still_same(item['state'])
        if process._service_stopped(item['state']):
            if name == 'backend' and stopped_gracefully:
                common._info(f'{name} (PID {pid}) exited after graceful shutdown')
            else:
                common._info(f'{name} (PID {pid}) was already stopped')
            process._remove_service_artifacts(name)
            stopped += 1
            continue
        if process._terminate_service(item):
            for _ in range(8):
                still_same = process._service_is_still_same(item['state'])
                if process._service_stopped(item['state']):
                    break
                if still_same is None:
                    break
                time.sleep(0.25)
            if process._service_stopped(item['state']):
                common._info(f'Stopped {name} (PID {pid})')
                process._remove_service_artifacts(name)
                stopped += 1
            else:
                common._warn(f'{name} (PID {pid}) is still present; state kept for a safe retry.')
                uncertain = True
        else:
            uncertain = True

    if not uncertain and stopped and process._ports_file_matches_services(items):
        process._remove_ports_file()
    if uncertain:
        common._warn('Some service state was preserved for manual inspection.')
        raise SystemExit(1)
    if stopped > 0:
        common._ok('All services stopped.')
    else:
        common._warn('No services were stopped; any unverified state was preserved for manual inspection.')


def cmd_status(_args: argparse.Namespace) -> None:
    run_dir = common._run_dir()
    if not run_dir.exists():
        common._info('No services registered.')
        return

    print()
    items = process._inspect_services()
    by_name = {item['name']: item for item in items}
    for name in common.SERVICE_NAMES:
        item = by_name.get(name)
        if item is None:
            common._info(f'{name}: no registered service')
        elif item['status'] == 'verified':
            common._ok(f'{name} is running and identity verified (PID {item["pid"]})')
        elif item['status'] == 'stale':
            common._warn(f'{name} is NOT running (PID {item["pid"]} exited)')
        else:
            common._warn(f'{process._issue_text(item)}; process status is unverified')

    ports = process._read_json_file(run_dir / 'ports.json') or {}
    for name, service in (('backend', 'backend'), ('frontend', 'frontend')):
        port = ports.get(name)
        item = by_name.get(service)
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            continue
        if not item or item['status'] != 'verified' or item['state'].get('port') != port:
            common._warn(f'{name} port {port} is not linked to a verified AMC process')
            continue
        owner = process._port_owner_pid(port)
        if owner != item['pid']:
            common._warn(f'{name} port {port} listener ownership could not be confirmed')
        elif name == 'backend' and process._health_ok(port):
            common._ok(f'Backend responding at http://127.0.0.1:{port}')
        elif name == 'frontend':
            common._ok(f'Frontend listener belongs to AMC at http://127.0.0.1:{port}')
        else:
            common._warn(f'Backend not responding at http://127.0.0.1:{port}')
    print()
