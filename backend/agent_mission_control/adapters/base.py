from __future__ import annotations

import json
import re
import shutil
import sys
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from agent_mission_control.core.command_guard import BLOCKED_MARKER, forbidden_command_reason
from agent_mission_control.core.models import Task

# Strictly reject whitespace, control chars, and shell metacharacters
# (especially Windows cmd.exe `& | < > ^ % ! " ' ; ( )` for .cmd/.bat shims).
_SAFE_MODEL_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_./:@#+-]{0,127}$')
_SAFE_REASONING_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$')

MAX_STDERR_LINE_CHARS = 4096
MAX_ERROR_MESSAGE_CHARS = 1000

# Secret-redaction patterns shared across CLI adapters and Direct API transport.
_AUTH_HEADER_RE = re.compile(
    r'(?i)\b((?:proxy-)?authorization\s*[:=]\s*)(?:(?:bearer|basic|token|apikey)\s+)?[^\s,;,"\']+'
)
_BEARER_RE = re.compile(r'(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{4,}')
_BASIC_RE = re.compile(r'(?i)\b(basic\s+)[A-Za-z0-9+/=]{6,}')
_URL_USERINFO_RE = re.compile(
    r'((?:https?|socks5h?|socks4a?)://)([^/\s:@]+)(?::([^/\s@]*))?@',
    re.IGNORECASE,
)
_SENSITIVE_QUERY_RE = re.compile(
    r'([?&](?:api[_-]?key|access[_-]?token|auth[_-]?token|token|key|secret|password|sig)=)([^&#\s"\']+)',
    re.IGNORECASE,
)
_KNOWN_TOKEN_RE = re.compile(
    r'\b(?:sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|AIza[0-9A-Za-z_-]{16,})\b'
)

# Canonical CLI error classification rules (ordered by specificity).
_ERROR_CATEGORY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        'auth_expired',
        re.compile(
            r'(?:invalid[_ ]api[_ ]key|authentication[_ ]error|authentication failed|'
            r'unauthorized|unauthenticated|token expired|api key (?:expired|invalid|missing)|'
            r'not logged in|please log in|login required|gh auth login|'
            r'invalid credentials|expired credentials|permission denied.*auth|'
            r'http\s*(?:401|403)\b)',
            re.IGNORECASE,
        ),
    ),
    (
        'rate_limited',
        re.compile(
            r'(?:rate[_ -]?limit|too many requests|quota exceeded|limit exhausted|'
            r'provider\.quota|usage limit|insufficient_quota|overloaded|http\s*429\b)',
            re.IGNORECASE,
        ),
    ),
    (
        'binary_missing',
        re.compile(
            r'(?:command not found|not recognized as an internal or external command|'
            r'executable not found|is not installed|enoent|no such file or directory.*(?:exec|spawn|bin))',
            re.IGNORECASE,
        ),
    ),
    (
        'unsupported_flag',
        re.compile(
            r'(?:unknown (?:option|flag|command)|unrecognized (?:option|arguments?)|'
            r'unexpected argument|flag provided but not defined|invalid option|'
            r'no such option|unsupported flag)',
            re.IGNORECASE,
        ),
    ),
    (
        'model_not_found',
        re.compile(
            r'(?:model[_ ]not[_ ]found|model\s+\S+\s+does not exist|'
            r'unknown model|invalid model|unsupported model|does not exist.*model)',
            re.IGNORECASE,
        ),
    ),
    (
        'cancelled',
        re.compile(
            r'(?:\bcancell?ed\b|\baborted\b|\binterrupted\b|\bsigint\b|\bsigterm\b|keyboardinterrupt)',
            re.IGNORECASE,
        ),
    ),
    (
        'timeout',
        re.compile(
            r'(?:timed?\s*out|deadline exceeded|\betimedout\b|request timeout|http\s*(?:408|504)\b)',
            re.IGNORECASE,
        ),
    ),
    (
        'network',
        re.compile(
            r'(?:connection refused|connection reset|econnrefused|econnreset|'
            r'name or service not known|nodename nor servname|'
            r'temporary failure in name resolution|network is unreachable|'
            r'certificate verify failed|ssl error|tls handshake)',
            re.IGNORECASE,
        ),
    ),
)

_RETRYABLE_ERROR_CATEGORIES = frozenset({'rate_limited', 'timeout', 'network'})


def redact_secrets(text: str, *, secrets: Iterable[str] = ()) -> str:
    """Mask API keys, auth headers, proxy userinfo, and known secret values in text."""
    if not isinstance(text, str) or not text:
        return ''
    cleaned = text.replace('\x00', '')

    # Replace explicit caller-provided secrets longest-first (including URL-encoded forms).
    explicit_tokens: list[str] = []
    for raw in secrets:
        if not isinstance(raw, str):
            continue
        val = raw.strip()
        if len(val) < 3:
            continue
        explicit_tokens.append(val)
        encoded = quote(val, safe='')
        if encoded != val and len(encoded) >= 3:
            explicit_tokens.append(encoded)
    for token in sorted(set(explicit_tokens), key=len, reverse=True):
        if token in cleaned:
            cleaned = cleaned.replace(token, '[REDACTED]')

    cleaned = _URL_USERINFO_RE.sub(
        lambda m: f'{m.group(1)}[REDACTED]:[REDACTED]@' if m.group(3) is not None else f'{m.group(1)}[REDACTED]@',
        cleaned,
    )
    cleaned = _AUTH_HEADER_RE.sub(r'\1[REDACTED]', cleaned)
    cleaned = _BEARER_RE.sub(r'\1[REDACTED]', cleaned)
    cleaned = _BASIC_RE.sub(r'\1[REDACTED]', cleaned)
    cleaned = _SENSITIVE_QUERY_RE.sub(r'\1[REDACTED]', cleaned)
    cleaned = _KNOWN_TOKEN_RE.sub('[REDACTED]', cleaned)
    return cleaned


def categorize_cli_error(
    message: str,
    *,
    error_type: str | None = None,
    status_code: int | None = None,
    exit_code: int | None = None,
    timed_out: bool = False,
    cancelled: bool = False,
) -> str | None:
    """Map CLI error text/status/exit codes into a canonical error category."""
    if cancelled:
        return 'cancelled'
    if timed_out:
        return 'timeout'
    if isinstance(status_code, int):
        if status_code in (401, 403):
            return 'auth_expired'
        if status_code == 429:
            return 'rate_limited'
        if status_code in (408, 504):
            return 'timeout'
    if isinstance(exit_code, int):
        if exit_code == 127:
            return 'binary_missing'
        if exit_code == 124:
            return 'timeout'
        if exit_code in (130, 143, -2, -15):
            return 'cancelled'

    combined = ' '.join(part for part in (error_type or '', message or '') if part).strip()
    if not combined:
        return None
    for category, pattern in _ERROR_CATEGORY_RULES:
        if pattern.search(combined):
            return category
    return None


def validate_model_name(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if not _SAFE_MODEL_RE.fullmatch(cleaned):
        raise ValueError(f'invalid model name: {value!r}')
    return cleaned


def validate_reasoning_level(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if not _SAFE_REASONING_RE.fullmatch(cleaned):
        raise ValueError(f'invalid reasoning effort value: {value!r}')
    return cleaned


def resolve_executable(name: str) -> str:
    """Return a launchable path for ``name``, falling back to the bare name.

    On Windows ``shutil.which`` honours PATHEXT, so npm/codex/gh installed as
    ``.cmd`` or ``.bat`` shims resolve correctly. Falling back to the bare name
    preserves macOS/Linux behaviour and keeps preflight error messages familiar
    when the binary is genuinely missing.
    """
    resolved = shutil.which(name)
    if resolved:
        return resolved
    if sys.platform == 'win32':
        for ext in ('.cmd', '.exe', '.bat'):
            resolved = shutil.which(name + ext)
            if resolved:
                return resolved
    return name


@dataclass
class AdapterEvent:
    kind: str
    level: str = 'info'
    payload: dict[str, Any] = field(default_factory=dict)


class RunnerAdapter(ABC):
    #: Backend key used in config and on ``Task.backend`` (e.g. ``claude-code``).
    name: str
    #: Name of the program to launch. Often differs from :attr:`name` —
    #: ``claude-code`` runs ``claude``, ``copilot`` runs ``gh``. Preflight must
    #: probe *this*, not :attr:`name`.
    executable: str = ''
    #: Whether this adapter forwards a reasoning effort level to its CLI.
    supports_reasoning: bool = False
    #: Honest isolation tier advertised by this adapter (e.g.
    #: ``sandbox_read_only``, ``readonly_isolated_config``, ``no_subprocess``,
    #: ``deny_tools_only``, ``project_config_disabled``, ``unisolated``).
    isolation_profile: str = 'unisolated'
    #: Whether this adapter enforces strict read-only and project-config
    #: isolation safe for untrusted remote pull requests by default.
    #: Defaults to ``False`` (fail-closed).
    supports_untrusted_pr: bool = False
    #: Default timeout budgets for non-LLM doctor probes and preflight probes.
    doctor_timeout_sec: int = 15
    probe_timeout_sec: int = 30

    @abstractmethod
    def make_command(self, *, task: Task, prompt: str) -> list[str]:
        raise NotImplementedError

    def extra_env(self, *, task: Task | None = None) -> dict[str, str]:
        """Adapter-specific environment variables injected into the review subprocess."""
        return {}

    @classmethod
    def executable_name(cls) -> str:
        """Program this adapter launches; falls back to the backend key."""
        return cls.executable or cls.name

    def probe_command(self) -> list[str] | None:
        """A cheap invocation proving the CLI is usable, or ``None`` to skip.

        Returning ``None`` means "existence on PATH is the only check we can
        make". That is preferable to running an invocation the CLI does not
        understand, which produces a confusing failure that looks like a
        credentials problem.
        """
        return None

    def doctor_command(self) -> list[str]:
        """Strictly non-LLM static command for `Check agent` / `amc doctor`.

        Validates executable and CLI flag parsing (including selected model and
        reasoning flags when supported) without making any model/network call.
        """
        return [resolve_executable(self.executable_name()), '--version']

    def classify_failure(
        self,
        *,
        exit_code: int | None = None,
        stderr: str = '',
        stdout: str = '',
        timed_out: bool = False,
        cancelled: bool = False,
    ) -> dict[str, Any]:
        """Return a redacted, structured diagnosis for a failed CLI invocation."""
        raw_text = '\n'.join(part for part in (stderr.strip(), stdout.strip()) if part)
        redacted = redact_secrets(raw_text)
        category = categorize_cli_error(
            redacted,
            exit_code=exit_code,
            timed_out=timed_out,
            cancelled=cancelled,
        ) or 'unknown'
        if cancelled:
            default_msg = f'{self.name} invocation was cancelled.'
        elif timed_out:
            default_msg = f'{self.name} invocation timed out.'
        elif exit_code is not None:
            default_msg = f'{self.name} exited with code {exit_code}.'
        else:
            default_msg = f'{self.name} invocation failed.'
        message = self._truncate(redacted, MAX_ERROR_MESSAGE_CHARS) if redacted else default_msg
        return {
            'backend': self.name,
            'executable': self.executable_name(),
            'category': category,
            'exit_code': exit_code,
            'retryable': category in _RETRYABLE_ERROR_CATEGORIES,
            'message': message,
        }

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
        event_type = str(obj.get('type') or 'event')
        session_id = str(obj.get('sessionID') or '').strip() or None
        if event_type == 'text':
            text = self._part_text(obj)
            if not text:
                return []
            payload = {'text': text}
            if session_id:
                payload['session_id'] = session_id
            return [AdapterEvent(kind='agent.text', payload=payload)]
        if event_type == 'tool_use':
            return [self._tool_event(obj, session_id=session_id)]
        if event_type == 'step_start':
            payload: dict[str, Any] = {'type': 'step_start'}
            part = obj.get('part', {}) if isinstance(obj.get('part'), dict) else {}
            if session_id:
                payload['session_id'] = session_id
            if part.get('messageID'):
                payload['message_id'] = part.get('messageID')
            if part.get('snapshot'):
                payload['snapshot'] = part.get('snapshot')
            return [AdapterEvent(kind='agent.step_start', payload=payload)]
        if event_type == 'step_finish':
            return [self._step_finish_event(obj, session_id=session_id)]
        payload = {'type': event_type}
        if session_id:
            payload['session_id'] = session_id
        # OpenCode emits stream errors (provider.quota, etc.) as
        # {"type":"error","error":{...}}; without the nested message a quota
        # exhaustion looks like a content-less failure.
        error = obj.get('error')
        if isinstance(error, dict):
            level = 'error'
            raw_err_type = error.get('type')
            raw_err_msg = error.get('message')
            raw_err_status = error.get('status')
            if raw_err_type is not None:
                payload['error_type'] = raw_err_type
            if raw_err_msg is not None:
                payload['error_message'] = self._truncate(redact_secrets(str(raw_err_msg)), MAX_ERROR_MESSAGE_CHARS)
            if raw_err_status is not None:
                payload['error_status'] = raw_err_status
            category = categorize_cli_error(
                str(payload.get('error_message') or ''),
                error_type=str(raw_err_type) if raw_err_type is not None else None,
                status_code=raw_err_status if isinstance(raw_err_status, int) else None,
            )
            if category:
                payload['error_category'] = category
            return [AdapterEvent(kind=f'agent.{event_type}', level=level, payload=payload)]
        return [AdapterEvent(kind=f'agent.{event_type}', payload=payload)]

    def parse_stderr_line(self, line: str) -> list[AdapterEvent]:
        stripped = line.rstrip()
        if not stripped:
            return []
        safe_text = self._truncate(redact_secrets(stripped), MAX_STDERR_LINE_CHARS)
        payload: dict[str, Any] = {'text': safe_text}
        category = categorize_cli_error(safe_text)
        if category:
            payload['error_category'] = category
        return [AdapterEvent(kind='agent.stderr', level='warning', payload=payload)]

    @staticmethod
    def _part_text(obj: dict[str, Any]) -> str:
        part = obj.get('part')
        if isinstance(part, dict) and isinstance(part.get('text'), str):
            return str(part.get('text')).replace('\x00', '').strip()
        return ''

    def _tool_event(self, obj: dict[str, Any], *, session_id: str | None) -> AdapterEvent:
        part = obj.get('part', {}) if isinstance(obj.get('part'), dict) else {}
        state = part.get('state', {}) if isinstance(part.get('state'), dict) else {}
        tool = str(part.get('tool') or '')
        metadata = state.get('metadata', {}) if isinstance(state.get('metadata'), dict) else {}
        raw_input = state.get('input', {}) if isinstance(state.get('input'), dict) else {}
        payload: dict[str, Any] = {
            'tool': tool,
            'status': state.get('status'),
            'title': state.get('title') or metadata.get('description') or '',
        }
        if session_id:
            payload['session_id'] = session_id

        level = 'info'
        if tool == 'bash':
            command = str(raw_input.get('command') or '').strip()
            payload['command_preview'] = self._truncate(command, 220)
            exit_code = metadata.get('exit')
            payload['exit_code'] = exit_code
            output = str(metadata.get('output') or state.get('output') or '').strip()
            if output:
                payload['output_preview'] = self._truncate(redact_secrets(output), 360)
            reason = forbidden_command_reason(command)
            if reason:
                payload['policy_violation'] = True
                payload['warning_reason'] = reason
                level = 'error'
            elif BLOCKED_MARKER in output:
                payload['policy_violation'] = True
                payload['warning_reason'] = 'command was blocked by static review policy'
                level = 'error'
            elif str(state.get('status') or '').lower() in ('cancelled', 'canceled') or exit_code in (130, 143, -2, -15):
                payload['warning_reason'] = 'command was cancelled'
                level = 'warning'
            elif exit_code == 124 or 'timeout' in output.lower() or 'timed out' in output.lower():
                payload['warning_reason'] = 'command timed out'
                level = 'warning'
            elif isinstance(exit_code, int) and exit_code != 0:
                payload['warning_reason'] = 'command exited non-zero'
                level = 'warning'
        elif tool == 'read':
            payload['file_path'] = raw_input.get('filePath')
        elif tool == 'grep':
            payload['pattern'] = raw_input.get('pattern')
            payload['path'] = raw_input.get('path')
            matches = metadata.get('matches')
            if matches is not None:
                payload['matches'] = matches
            output = str(state.get('output') or '').strip()
            if output and output != 'No files found':
                payload['output_preview'] = self._truncate(redact_secrets(output), 260)
        else:
            output = str(state.get('output') or '').strip()
            if output:
                payload['output_preview'] = self._truncate(redact_secrets(output), 260)

        return AdapterEvent(kind='agent.tool_use', level=level, payload=payload)

    def _step_finish_event(self, obj: dict[str, Any], *, session_id: str | None) -> AdapterEvent:
        part = obj.get('part', {}) if isinstance(obj.get('part'), dict) else {}
        tokens = part.get('tokens', {}) if isinstance(part.get('tokens'), dict) else {}
        payload: dict[str, Any] = {
            'reason': part.get('reason'),
            'cost': part.get('cost'),
            'token_total': tokens.get('total'),
            'token_output': tokens.get('output'),
            'token_reasoning': tokens.get('reasoning'),
        }
        if session_id:
            payload['session_id'] = session_id
        return AdapterEvent(kind='agent.step_finish', payload=payload)

    @staticmethod
    def _truncate(value: Any, limit: int) -> str:
        if value is None or limit <= 0:
            return ''
        text = str(value).replace('\x00', '').strip()
        if len(text) <= limit:
            return text
        return text[:limit].rstrip() + '...'
