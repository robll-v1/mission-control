"""GitHub Copilot CLI adapter — uses `gh copilot -- -p` with json output."""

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

_SHELL_TOOL_NAMES = frozenset({'bash', 'shell', 'run_command', 'run_shell', 'execute', 'terminal'})


class CopilotAdapter(RunnerAdapter):
    name = 'copilot'
    executable = 'gh'
    supports_reasoning = False
    isolation_profile = 'deny_tools_only'
    supports_untrusted_pr = False
    doctor_timeout_sec = 15
    probe_timeout_sec = 30

    def __init__(self, model: str | None = None, variant: str | None = None, reasoning: str | None = None):
        self.model = validate_model_name(model)
        # Validate format consistently across all adapters before degrading.
        validate_reasoning_level(reasoning if reasoning is not None else variant)
        # Copilot CLI does not expose reasoning effort; degrade cleanly to CLI default.
        self.variant = None
        self.reasoning = None

    def probe_command(self) -> list[str] | None:
        # `gh copilot --version` would need the extension installed; checking gh
        # itself is the most we can assert cheaply and without side effects.
        return [resolve_executable('gh'), '--version']

    def doctor_command(self) -> list[str]:
        # Static check verifies the `gh copilot` extension is actually installed.
        return [resolve_executable('gh'), 'copilot', '--help']

    def make_command(self, *, task: Task, prompt: str) -> list[str]:
        work_dir = task.worktree_path or task.repo_path
        cmd = [
            resolve_executable('gh'), 'copilot', '--',
            '-p', prompt,
            '--output-format', 'json',
            '--deny-tool=shell',
            '--deny-tool=write',
            '--add-dir', work_dir,
        ]
        if self.model:
            cmd.extend(['--model', self.model])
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
        data = obj.get('data') if isinstance(obj.get('data'), dict) else {}

        if msg_type == 'assistant.turn_start':
            return [AdapterEvent(kind='agent.step_start', payload={
                'type': 'turn_start',
                'turn_id': data.get('turnId'),
            })]

        if msg_type == 'assistant.message':
            content = str(data.get('content') or '').replace('\x00', '').strip()
            tool_requests = data.get('toolRequests') if isinstance(data.get('toolRequests'), list) else []
            events: list[AdapterEvent] = []
            if content:
                events.append(AdapterEvent(kind='agent.text', payload={
                    'text': content,
                    'message_id': data.get('messageId'),
                }))
            for tool_req in tool_requests:
                if not isinstance(tool_req, dict):
                    continue
                events.append(self._tool_request_event(tool_req))
            return events

        if msg_type == 'assistant.tool_result':
            raw_result = str(data.get('result') or '')
            payload: dict[str, Any] = {
                'tool': str(data.get('toolName') or ''),
                'status': 'completed',
                'output_preview': self._truncate(redact_secrets(raw_result), 360),
            }
            level = 'info'
            if BLOCKED_MARKER in raw_result:
                payload['policy_violation'] = True
                payload['warning_reason'] = 'command was blocked by static review policy'
                level = 'error'
            return [AdapterEvent(kind='agent.tool_use', level=level, payload=payload)]

        if msg_type == 'assistant.turn_end':
            return [AdapterEvent(kind='agent.step_finish', payload={
                'reason': 'turn_end',
                'turn_id': data.get('turnId'),
            })]

        if msg_type in ('error', 'session.error', 'assistant.error'):
            raw_err = data.get('message') or obj.get('message') or data.get('error') or obj.get('error') or 'copilot error'
            if isinstance(raw_err, dict):
                raw_err = raw_err.get('message') or str(raw_err)
            safe_msg = self._truncate(redact_secrets(str(raw_err)), MAX_ERROR_MESSAGE_CHARS)
            payload = {
                'error_type': str(msg_type),
                'error_message': safe_msg,
            }
            category = categorize_cli_error(safe_msg)
            if category:
                payload['error_category'] = category
            return [AdapterEvent(kind='agent.error', level='error', payload=payload)]

        if msg_type == 'result':
            events = []
            exit_code = obj.get('exitCode')
            raw_err = obj.get('error') or data.get('error')
            if isinstance(exit_code, int) and exit_code != 0 and raw_err:
                err_msg = raw_err.get('message') if isinstance(raw_err, dict) else str(raw_err)
                safe_msg = self._truncate(redact_secrets(str(err_msg)), MAX_ERROR_MESSAGE_CHARS)
                err_payload: dict[str, Any] = {
                    'error_type': 'result.error',
                    'error_message': safe_msg,
                    'exit_code': exit_code,
                }
                category = categorize_cli_error(safe_msg, exit_code=exit_code)
                if category:
                    err_payload['error_category'] = category
                events.append(AdapterEvent(kind='agent.error', level='error', payload=err_payload))
            events.append(AdapterEvent(kind='agent.step_finish', payload={
                'reason': 'completed',
                'exit_code': exit_code,
                'session_id': obj.get('sessionId'),
            }))
            return events

        # Ignore ephemeral session events (mcp_server_status, tools_updated, etc.)
        return []

    def _tool_request_event(self, tool_req: dict[str, Any]) -> AdapterEvent:
        tool_obj = tool_req.get('tool') if isinstance(tool_req.get('tool'), dict) else {}
        tool_name = str(tool_obj.get('name') or tool_req.get('name') or '')
        payload: dict[str, Any] = {
            'tool': tool_name,
            'status': 'requested',
            'title': tool_name,
        }
        level = 'info'
        if tool_name.lower() in _SHELL_TOOL_NAMES:
            raw_args = tool_req.get('arguments') or tool_req.get('input') or tool_obj.get('arguments')
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except json.JSONDecodeError:
                    raw_args = {'command': raw_args}
            command = ''
            if isinstance(raw_args, dict):
                command = str(raw_args.get('command') or raw_args.get('cmd') or '').strip()
            if command:
                payload['command_preview'] = self._truncate(command, 220)
                reason = forbidden_command_reason(command)
                if reason:
                    payload['policy_violation'] = True
                    payload['warning_reason'] = reason
                    level = 'error'
        return AdapterEvent(kind='agent.tool_use', level=level, payload=payload)
