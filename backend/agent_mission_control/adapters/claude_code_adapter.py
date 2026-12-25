"""Claude Code CLI adapter — uses `claude -p` with stream-json output."""

from __future__ import annotations

import json
from typing import Any

from agent_mission_control.adapters.base import (
    MAX_ERROR_MESSAGE_CHARS,
    AdapterEvent,
    RunnerAdapter,
    categorize_cli_error,
    redact_secrets,
    resolve_executable,
    validate_model_name,
    validate_reasoning_level,
)
from agent_mission_control.core.command_guard import BLOCKED_MARKER, forbidden_command_reason
from agent_mission_control.core.models import Task

_BASH_TOOL_NAMES = frozenset({'bash', 'shell', 'run_command', 'execute', 'terminal'})
_READONLY_TOOLS = 'Read,Grep,Glob'
_DISALLOWED_TOOLS = 'Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch'


class ClaudeCodeAdapter(RunnerAdapter):
    name = 'claude-code'
    executable = 'claude'
    supports_reasoning = True
    isolation_profile = 'readonly_isolated_config'
    supports_untrusted_pr = True
    doctor_timeout_sec = 15
    probe_timeout_sec = 30

    def __init__(self, model: str | None = None, variant: str | None = None, reasoning: str | None = None):
        self.model = validate_model_name(model)
        eff = validate_reasoning_level(reasoning if reasoning is not None else variant)
        self.reasoning = eff
        self.variant = eff

    def _selection_args(self) -> list[str]:
        args: list[str] = []
        if self.model:
            args.extend(['--model', self.model])
        if self.reasoning:
            args.extend(['--effort', self.reasoning])
        return args

    def probe_command(self) -> list[str] | None:
        return [resolve_executable('claude'), *self._selection_args(), '--version']

    def doctor_command(self) -> list[str]:
        # Fixed arguments only: avoids passing HTTP parameters into Windows
        # .cmd/.bat wrappers; model and reasoning are validated in-process.
        return [resolve_executable('claude'), '--version']

    def make_command(self, *, task: Task, prompt: str) -> list[str]:
        work_dir = task.worktree_path or task.repo_path
        # Strict read-only + project-config isolation while preserving user
        # OAuth/keychain credentials (intentionally NOT --bare, which disables
        # OAuth/keychain auth). Verified against real `claude` CLI:
        # - `--permission-mode dontAsk`: fail-closed on any unapproved tool
        # - `--setting-sources user`: blocks repo `.claude/settings*.json` and project hooks
        # - `--strict-mcp-config`: blocks repo `.mcp.json` (and unconfigured MCP servers)
        # - `--disable-slash-commands`: blocks repo skills/commands
        # - `--tools` / `--allowedTools` / `--disallowedTools`: read-only tools only
        # - `--` separates variadic flags (`--add-dir`, `--tools`, ...) from `prompt`
        cmd = [
            resolve_executable('claude'),
            '-p',
            '--output-format', 'stream-json',
            '--verbose',
            '--permission-mode', 'dontAsk',
            '--setting-sources', 'user',
            '--strict-mcp-config',
            '--disable-slash-commands',
            '--tools', _READONLY_TOOLS,
            '--allowedTools', _READONLY_TOOLS,
            '--disallowedTools', _DISALLOWED_TOOLS,
            '--add-dir', work_dir,
            *self._selection_args(),
            '--',
            prompt,
        ]
        return cmd

    def parse_stdout_line(self, line: str) -> list[AdapterEvent]:
        stripped = line.strip()
        if not stripped:
            return []
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            return [AdapterEvent(kind='agent.text', payload={'text': stripped.replace('\x00', '')})]
        if not isinstance(obj, dict):
            return []

        msg_type = obj.get('type', '')

        if msg_type == 'system' and obj.get('subtype') == 'init':
            return [AdapterEvent(kind='agent.step_start', payload={
                'type': 'init',
                'model': obj.get('model'),
                'session_id': obj.get('session_id'),
            })]

        if msg_type == 'assistant':
            message = obj.get('message') if isinstance(obj.get('message'), dict) else {}
            content_parts = message.get('content') if isinstance(message.get('content'), list) else []
            events: list[AdapterEvent] = []
            for part in content_parts:
                if not isinstance(part, dict):
                    continue
                part_type = part.get('type')
                if part_type == 'text':
                    text = str(part.get('text') or '').replace('\x00', '').strip()
                    if text:
                        events.append(AdapterEvent(kind='agent.text', payload={
                            'text': text,
                            'session_id': obj.get('session_id'),
                        }))
                elif part_type == 'tool_use':
                    events.append(self._tool_use_event(part, session_id=obj.get('session_id')))
            return events

        if msg_type == 'tool_result':
            content = obj.get('content', '')
            if isinstance(content, list):
                content = ' '.join(
                    str(p.get('text') or '')
                    for p in content
                    if isinstance(p, dict) and p.get('type') == 'text'
                )
            raw_text = str(content or '')
            payload: dict[str, Any] = {
                'tool': 'result',
                'status': 'completed',
                'output_preview': self._truncate(redact_secrets(raw_text), 360),
            }
            level = 'info'
            if BLOCKED_MARKER in raw_text:
                payload['policy_violation'] = True
                payload['warning_reason'] = 'command was blocked by static review policy'
                level = 'error'
            elif obj.get('is_error') is True:
                payload['warning_reason'] = 'tool call returned an error'
                level = 'warning'
            return [AdapterEvent(kind='agent.tool_use', level=level, payload=payload)]

        if msg_type == 'error':
            error = obj.get('error')
            err_type = error.get('type') if isinstance(error, dict) else 'stream'
            raw_msg = (
                error.get('message') if isinstance(error, dict)
                else (error if isinstance(error, str) else obj.get('message'))
            ) or 'claude stream error'
            status_code = error.get('status') if isinstance(error, dict) and isinstance(error.get('status'), int) else None
            safe_msg = self._truncate(redact_secrets(str(raw_msg)), MAX_ERROR_MESSAGE_CHARS)
            payload = {
                'error_type': str(err_type or 'stream'),
                'error_message': safe_msg,
            }
            if obj.get('session_id'):
                payload['session_id'] = obj.get('session_id')
            category = categorize_cli_error(safe_msg, error_type=str(err_type or ''), status_code=status_code)
            if category:
                payload['error_category'] = category
            return [AdapterEvent(kind='agent.error', level='error', payload=payload)]

        if msg_type == 'result':
            result_text = str(obj.get('result') or '').replace('\x00', '')
            events = []
            if obj.get('is_error') is True:
                safe_msg = self._truncate(redact_secrets(result_text or 'claude invocation failed'), MAX_ERROR_MESSAGE_CHARS)
                err_payload: dict[str, Any] = {
                    'error_type': 'result.error',
                    'error_message': safe_msg,
                }
                category = categorize_cli_error(safe_msg)
                if category:
                    err_payload['error_category'] = category
                events.append(AdapterEvent(kind='agent.error', level='error', payload=err_payload))
            elif result_text:
                events.append(AdapterEvent(kind='agent.text', payload={'text': result_text}))
            events.append(AdapterEvent(kind='agent.step_finish', payload={
                'reason': obj.get('stop_reason', 'error' if obj.get('is_error') else 'end_turn'),
                'cost': obj.get('total_cost_usd'),
                'duration_ms': obj.get('duration_ms'),
            }))
            return events

        return []

    def _tool_use_event(self, part: dict[str, Any], *, session_id: Any) -> AdapterEvent:
        name = str(part.get('name') or '')
        payload: dict[str, Any] = {
            'tool': name,
            'status': 'completed',
            'title': name,
            'session_id': session_id,
        }
        level = 'info'
        raw_input = part.get('input') if isinstance(part.get('input'), dict) else {}
        if name.lower() in _BASH_TOOL_NAMES:
            command = str(raw_input.get('command') or '').strip()
            if command:
                payload['command_preview'] = self._truncate(command, 220)
                reason = forbidden_command_reason(command)
                if reason:
                    payload['policy_violation'] = True
                    payload['warning_reason'] = reason
                    level = 'error'
        return AdapterEvent(kind='agent.tool_use', level=level, payload=payload)
