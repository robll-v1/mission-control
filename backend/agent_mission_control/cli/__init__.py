"""Cross-platform CLI for Mission Control.

Usage:
    amc start [--port PORT] [--ui-port PORT] [--no-ui] [--no-browser]
    amc stop
    amc status
"""
from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
import types

from . import common, init_cmd, process, review, review_format, server, tools

_SYMBOL_OWNERS: dict[str, types.ModuleType] = {
    # common.py
    'RUN_DIR_NAME': common,
    'BACKEND_DEFAULT_PORT': common,
    'FRONTEND_DEFAULT_PORT': common,
    'HEALTH_TIMEOUT': common,
    'STATE_SCHEMA': common,
    'SERVICE_NAMES': common,
    'IS_WINDOWS': common,
    '_enable_windows_vt_mode': common,
    '_try_set_utf8_codepage': common,
    '_USE_COLOR': common,
    '_SYM_OK': common,
    '_SYM_WARN': common,
    '_SYM_FAIL': common,
    '_REVIEW_OUTPUT_PATH': common,
    '_write_review_output': common,
    '_color': common,
    '_root_dir': common,
    '_is_packaged_mode': common,
    '_run_dir': common,
    '_venv_python': common,
    '_venv_bin': common,
    '_info': common,
    '_eprint': common,
    '_print_json': common,
    '_review_error': common,
    '_no_changes_payload': common,
    '_ok': common,
    '_warn': common,
    '_fail': common,
    '_which': common,
    '_BACKEND_DESC': common,
    '_backend_executables': common,
    '_detect_backends': common,
    'run_text': common,
    # process.py
    '_port_is_free': process,
    '_find_free_port': process,
    '_save_pid': process,
    '_read_pid': process,
    '_state_path': process,
    '_atomic_write_json': process,
    '_read_json_file': process,
    '_process_identity': process,
    '_windows_process_identity': process,
    '_save_service_state': process,
    '_load_service_state': process,
    '_remove_service_artifacts': process,
    '_remove_ports_file': process,
    '_ports_file_matches_services': process,
    '_service_signature': process,
    '_command_fingerprint': process,
    '_register_process': process,
    '_verify_service_state': process,
    '_inspect_services': process,
    '_issue_text': process,
    '_pid_alive': process,
    '_service_is_still_same': process,
    '_process_group_alive': process,
    '_service_stopped': process,
    '_port_owner_pid': process,
    '_terminate_service': process,
    '_health_ok': process,
    # server.py
    '_ensure_venv': server,
    '_ensure_frontend_deps': server,
    '_resolve_npm': server,
    'cmd_start': server,
    '_all_processes_exited': server,
    '_graceful_shutdown_backend': server,
    'cmd_stop': server,
    'cmd_status': server,
    # init_cmd.py
    '_prompt_choice': init_cmd,
    '_prompt_input': init_cmd,
    'cmd_init': init_cmd,
    # review_format.py
    '_print_policy_summary': review_format,
    '_report_to_json': review_format,
    '_print_review_markdown': review_format,
    # review.py
    '_cmd_review_impl': review,
    'cmd_review': review,
    # tools.py
    'cmd_doctor': tools,
    'cmd_mcp': tools,
    'cmd_stats': tools,
    'cmd_hook': tools,
}


def main() -> None:
    from agent_mission_control.core.gate_policy import VALID_FAIL_ON

    parser = argparse.ArgumentParser(
        prog='amc',
        description='Mission Control — PR Review Console',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    start_p = sub.add_parser('start', help='Start all services')
    start_p.add_argument('--port', type=int, default=common.BACKEND_DEFAULT_PORT, help='Backend port (default: 8000)')
    start_p.add_argument('--ui-port', type=int, default=common.FRONTEND_DEFAULT_PORT, help='Frontend port (default: 5173)')
    start_p.add_argument('--no-ui', action='store_true', help='Skip frontend')
    start_p.add_argument('--bundled-ui', action='store_true', help='Serve the bundled Web UI from the backend without Node/Vite')
    start_p.add_argument('--no-browser', action='store_true', help='Do not open browser')

    sub.add_parser('stop', help='Stop all services')
    sub.add_parser('status', help='Show service status')

    # init subcommand
    init_p = sub.add_parser('init', help='Set up AMC config or generate a CI workflow')
    init_mode = init_p.add_mutually_exclusive_group()
    init_mode.add_argument('--global', dest='global_config', action='store_true',
                           help='Write to the user-wide config (~/.config/amc/config.yaml or %%APPDATA%%\\amc\\config.yaml on Windows)')
    init_p.add_argument('--ci-output', default='.github/workflows/amc-review.yml', metavar='PATH',
                        help='Workflow output path (default: .github/workflows/amc-review.yml)')
    init_p.add_argument('--force', action='store_true', help='Overwrite an existing CI workflow')
    init_mode.add_argument('--ci', action='store_true', help='Generate a GitHub Actions review workflow')

    hook_p = sub.add_parser('hook', help='Manage the Git pre-push review hook')
    hook_actions = hook_p.add_subparsers(dest='hook_action', required=True)
    hook_install = hook_actions.add_parser('install', help='Install or update the pre-push review hook')
    hook_install.add_argument('--repo', default='.', metavar='PATH')
    hook_install.add_argument('--backend')
    hook_install.add_argument('--preset')
    hook_install.add_argument('--jury', action='store_true')
    hook_install.add_argument('--verify-with')
    hook_install.add_argument('--base')
    hook_install.add_argument('--timeout', type=int)
    hook_install.add_argument('--json', action='store_true')
    for action in ('uninstall', 'status'):
        hook_command = hook_actions.add_parser(action, help=f'{action.capitalize()} the pre-push review hook')
        hook_command.add_argument('--repo', default='.', metavar='PATH')
        hook_command.add_argument('--json', action='store_true')

    # review subcommand
    review_p = sub.add_parser('review', help='Run code review (no server needed)')
    review_p.add_argument('pr_url', nargs='?', default=None, help='GitHub PR URL (optional; omit for local diff)')
    review_p.add_argument('--repo', '-r', default=None, help='Repository path (default: cwd)')
    review_p.add_argument('--base', '-b', default=None, help='Base branch for local diff (default: auto-detect)')
    review_p.add_argument('--backend', default=None, help='Backend agent (opencode, claude-code, copilot, codex)')
    review_p.add_argument('--model', '-m', default=None, help='Model override (priority: --model > $AMC_MODEL > .amc.yaml)')
    review_p.add_argument('--reasoning', default=None, help='Reasoning effort override (priority: --reasoning > $AMC_REASONING > .amc.yaml)')
    review_p.add_argument('--rounds', type=int, default=1,
                          help='Positive integer, max review rounds (default: 1)')
    review_p.add_argument('--format', choices=['markdown', 'json', 'sarif'], default='markdown',
                          help='Output format (json/sarif: stdout is machine-readable JSON only; progress goes to stderr)')
    review_p.add_argument('--include', '--path', '-p', dest='include_paths', action='append', default=None,
                          help='Include paths matching this glob (repeatable)')
    review_p.add_argument('--exclude', '-x', dest='exclude_paths', action='append', default=None,
                          help='Exclude paths matching this glob (repeatable)')
    review_p.add_argument('--output', '-o', dest='output', default=None,
                          help='Write the formatted report atomically to this file')
    review_p.add_argument('--focus', '-f', default=None, help='Review focus (e.g. "security", "performance")')
    review_p.add_argument('--preset', default=None, help='Built-in or .amc.yaml review preset')
    review_p.add_argument('--list-presets', action='store_true', help='List built-in and repository review presets and exit')
    review_p.add_argument('--timeout', type=int, default=600,
                          help='Positive integer, per-round timeout in seconds (default: 600)')
    review_p.add_argument('--exit-code', action='store_true',
                          help='Exit 1 if the review gate fails; setup/runtime errors exit 2')
    review_p.add_argument('--fail-on', choices=VALID_FAIL_ON, default=None,
                          help='Fail when an unsuppressed finding meets this severity threshold')
    review_p.add_argument('--fail-on-new', action='store_true',
                          help='Apply the failure gate only to new findings')
    review_p.add_argument('--no-incremental', action='store_true', help='Review all current changes and replace prior findings')
    review_p.add_argument('--verify-with', default=None,
                          help='Run 1-pass Cold Falsification on reported findings using a second local CLI (auto, codex, claude-code, opencode, copilot)')
    review_p.add_argument('--jury', action='store_true',
                          help='Run same-snapshot Blind Dual-Review across 2 distinct local CLIs with targeted disagreement Cold Falsification')
    review_p.add_argument('--jury-backends', default=None,
                          help='Comma-separated pair of juror backends for --jury (e.g. codex,claude-code; omit to auto-pick top 2 installed CLIs)')
    review_p.add_argument('--no-falsify-disagreements', action='store_true',
                          help='With --jury, skip Cold Falsification on 1/2 unique findings')
    review_p.add_argument('--post-comment', action='store_true',
                          help='Post or update an idempotent sticky review comment on the target GitHub PR')
    review_p.add_argument('--dry-run', action='store_true',
                          help='With --post-comment, render the PR comment without posting to GitHub')
    review_p.add_argument('--allow-unsafe-pr-backend', action='store_true',
                          help='Allow reviewing an untrusted remote GitHub PR with a backend lacking strict read-only/config isolation')

    # doctor subcommand
    doctor_p = sub.add_parser('doctor', help='Run non-LLM static checks on installed agent CLIs and reasoning flags')
    doctor_p.add_argument('--backend', default=None, help='Check a specific backend (opencode, claude-code, copilot, codex)')
    doctor_p.add_argument('--model', '-m', default=None, help='Model name to validate')
    doctor_p.add_argument('--reasoning', default=None, help='Reasoning effort level to validate')
    doctor_p.add_argument('--json', action='store_true', help='Emit machine-readable JSON to stdout')

    # mcp subcommand
    sub.add_parser('mcp', help='Start MCP tool server (stdio)')

    stats_p = sub.add_parser('stats', help='Show review statistics stored in the local database')
    stats_scope = stats_p.add_mutually_exclusive_group()
    stats_scope.add_argument('--repo', default=None, metavar='PATH', help='Limit statistics to this repository')
    stats_scope.add_argument('--here', action='store_true', help='Limit statistics to the current repository')
    stats_p.add_argument('--json', action='store_true', help='Emit machine-readable JSON only')

    args = parser.parse_args()

    commands = {
        'start': server.cmd_start,
        'stop': server.cmd_stop,
        'status': server.cmd_status,
        'init': init_cmd.cmd_init,
        'hook': tools.cmd_hook,
        'review': review.cmd_review,
        'doctor': tools.cmd_doctor,
        'mcp': tools.cmd_mcp,
        'stats': tools.cmd_stats,
    }
    commands[args.command](args)


class _ForwardedAttr:
    """Data descriptor forwarding attribute access directly to an owning CLI submodule.

    Using real data descriptors on ``_CliModule`` keeps ``cli.__dict__`` free of
    stale copies while preserving ``pytest`` 9+ ``monkeypatch.setattr`` /
    ``undo()`` semantics (which check ``_is_data_descriptor`` before falling back
    to ``__dict__``).
    """

    __slots__ = ('_owner', '_name')

    def __init__(self, owner: types.ModuleType, name: str) -> None:
        self._owner = owner
        self._name = name

    def __get__(self, instance: object, owner_cls: type | None = None):
        if instance is None:
            return self
        return getattr(self._owner, self._name)

    def __set__(self, instance: object, value: object) -> None:
        setattr(self._owner, self._name, value)

    def __delete__(self, instance: object) -> None:
        delattr(self._owner, self._name)


def _build_cli_module_class() -> type[types.ModuleType]:
    def __dir__(self: types.ModuleType) -> list[str]:
        return sorted(set(types.ModuleType.__dir__(self)) | set(_SYMBOL_OWNERS))

    namespace: dict[str, object] = {
        '__doc__': 'Module facade forwarding legacy ``agent_mission_control.cli`` attributes.',
        '__module__': __name__,
        '__dir__': __dir__,
    }
    for attr_name, attr_owner in _SYMBOL_OWNERS.items():
        namespace[attr_name] = _ForwardedAttr(attr_owner, attr_name)
    return type('_CliModule', (types.ModuleType,), namespace)


_CliModule = _build_cli_module_class()
sys.modules[__name__].__class__ = _CliModule
