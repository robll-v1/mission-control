"""
Direct LLM API Adapter — calls OpenAI-compatible endpoints via HTTP.

Bypasses agent CLI subprocess entirely. Used by MCP server to avoid
nested subprocess issues (e.g., opencode-inside-opencode).

Supports two wire formats:
- "responses": OpenAI Responses API (streaming SSE) — used by Codex CLI
- "chat": OpenAI Chat Completions API (streaming SSE)
"""
from __future__ import annotations

import asyncio
import email.utils
import json
import logging
import os
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx

from agent_mission_control.adapters.base import redact_secrets

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
_SENSITIVE_HEADER_KEYWORDS = (
    'authorization',
    'api-key',
    'apikey',
    'token',
    'secret',
    'cookie',
    'password',
    'credential',
)
_PROXY_ENV_VARS = (
    'HTTP_PROXY',
    'HTTPS_PROXY',
    'ALL_PROXY',
    'http_proxy',
    'https_proxy',
    'all_proxy',
)
_MAX_ERROR_BODY_BYTES = 4096
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BASE_DELAY = 0.5
DEFAULT_RETRY_MAX_DELAY = 10.0
DEFAULT_MAX_SSE_LINE_BYTES = 1_048_576  # 1 MiB


class DirectAPIError(RuntimeError):
    """Sanitized Direct API failure with structured category and retryability."""

    def __init__(
        self,
        message: str,
        *,
        category: str = 'api_error',
        status_code: int | None = None,
        retryable: bool = False,
    ):
        super().__init__(message)
        self.category = category
        self.status_code = status_code
        self.retryable = retryable

    def to_error_dict(self) -> dict[str, Any]:
        return {
            'code': self.category,
            'message': str(self),
            'status_code': self.status_code,
            'recoverable': self.retryable,
        }


def _is_sensitive_header(name: str) -> bool:
    low = name.strip().lower()
    return any(keyword in low for keyword in _SENSITIVE_HEADER_KEYWORDS)


def _extract_url_secrets(url: str) -> list[str]:
    if not isinstance(url, str) or not url:
        return []
    secrets: list[str] = []
    try:
        parsed = urlsplit(url)
        if parsed.username:
            secrets.append(parsed.username)
        if parsed.password:
            secrets.append(parsed.password)
        for key, value in parse_qsl(parsed.query, keep_blank_values=False):
            if value and _is_sensitive_header(key.replace('_', '-')):
                secrets.append(value)
    except ValueError:
        pass
    return secrets


def _parse_retry_after(header_value: str | None, *, max_delay: float) -> float | None:
    """Parse HTTP `Retry-After` (delta-seconds or HTTP-date), capped at `max_delay`."""
    if not header_value or not isinstance(header_value, str):
        return None
    raw = header_value.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
        if seconds < 0 or seconds != seconds:  # reject negative or NaN
            return None
        return min(seconds, max_delay)
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        if delta < 0:
            return 0.0
        return min(delta, max_delay)
    except (TypeError, ValueError, OverflowError):
        return None


def _categorize_status(status_code: int) -> str:
    if status_code in (401, 403, 407):
        return 'auth_expired'
    if status_code == 429:
        return 'rate_limited'
    if status_code in (408, 504):
        return 'timeout'
    if 400 <= status_code < 500:
        return 'bad_request'
    if 500 <= status_code < 600:
        return 'server_error'
    return 'http_error'


def _clamp_int(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _clamp_float(value: Any, default: float, *, minimum: float, maximum: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed != parsed:  # NaN
        return default
    return max(minimum, min(maximum, parsed))


@dataclass
class DirectAPIConfig:
    """Configuration for direct LLM API access."""
    base_url: str
    api_key: str
    model: str
    wire_api: str = 'responses'  # 'responses' or 'chat'
    timeout: float = 300.0  # 5 minutes per request
    max_tokens: int = 16384
    temperature: float = 0.1
    headers: dict[str, str] = field(default_factory=dict)
    max_retries: int = DEFAULT_MAX_RETRIES
    retry_base_delay: float = DEFAULT_RETRY_BASE_DELAY
    retry_max_delay: float = DEFAULT_RETRY_MAX_DELAY
    max_sse_line_bytes: int = DEFAULT_MAX_SSE_LINE_BYTES

    def __repr__(self) -> str:
        config_secrets: list[str] = []
        if self.api_key:
            config_secrets.append(self.api_key)
        config_secrets.extend(_extract_url_secrets(self.base_url))
        for k, v in (self.headers or {}).items():
            if isinstance(v, str) and v and _is_sensitive_header(str(k)):
                config_secrets.append(v)
                parts = v.strip().split(None, 1)
                if len(parts) == 2 and parts[0].lower() in ('bearer', 'basic', 'token', 'apikey'):
                    config_secrets.append(parts[1])
        safe_url = redact_secrets(self.base_url, secrets=config_secrets)
        safe_key = '[REDACTED]' if self.api_key else ''
        safe_headers = {
            k: (
                '[REDACTED]'
                if _is_sensitive_header(str(k))
                else redact_secrets(str(v), secrets=config_secrets)
            )
            for k, v in (self.headers or {}).items()
        }
        return (
            f'DirectAPIConfig(base_url={safe_url!r}, api_key={safe_key!r}, '
            f'model={self.model!r}, wire_api={self.wire_api!r}, '
            f'timeout={self.timeout!r}, max_tokens={self.max_tokens!r}, '
            f'temperature={self.temperature!r}, headers={safe_headers!r}, '
            f'max_retries={self.max_retries!r})'
        )

    @classmethod
    def from_amc_config(cls, cfg: dict) -> 'DirectAPIConfig':
        """Load from amc config dict (backend.direct_api section)."""
        backend = cfg.get('backend', {}) if isinstance(cfg, dict) else {}
        direct = backend.get('direct_api', {}) if isinstance(backend, dict) else {}
        if not isinstance(direct, dict):
            direct = {}
        key_env = direct.get('api_key_env', '')
        return cls(
            base_url=str(direct.get('base_url', '') or ''),
            # api_key_env is resolved only from trusted config by the caller.
            api_key=(os.environ.get(key_env, '') if isinstance(key_env, str) and key_env else '') or str(direct.get('api_key', '') or ''),
            model=str(direct.get('model', '') or ''),
            wire_api=str(direct.get('wire_api', 'responses') or 'responses'),
            timeout=_clamp_float(direct.get('timeout', 300), 300.0, minimum=0.05, maximum=3600.0),
            max_tokens=_clamp_int(direct.get('max_tokens', 16384), 16384, minimum=1, maximum=1_000_000),
            temperature=_clamp_float(direct.get('temperature', 0.1), 0.1, minimum=0.0, maximum=2.0),
            headers=dict(direct.get('headers', {})) if isinstance(direct.get('headers', {}), dict) else {},
            max_retries=_clamp_int(direct.get('max_retries', DEFAULT_MAX_RETRIES), DEFAULT_MAX_RETRIES, minimum=0, maximum=10),
            retry_base_delay=_clamp_float(direct.get('retry_base_delay', DEFAULT_RETRY_BASE_DELAY), DEFAULT_RETRY_BASE_DELAY, minimum=0.0, maximum=60.0),
            retry_max_delay=_clamp_float(direct.get('retry_max_delay', DEFAULT_RETRY_MAX_DELAY), DEFAULT_RETRY_MAX_DELAY, minimum=0.0, maximum=120.0),
            max_sse_line_bytes=_clamp_int(direct.get('max_sse_line_bytes', DEFAULT_MAX_SSE_LINE_BYTES), DEFAULT_MAX_SSE_LINE_BYTES, minimum=1024, maximum=32_000_000),
        )

    @classmethod
    def from_codex_config(cls, path: str | None = None) -> 'DirectAPIConfig | None':
        """Auto-detect API settings from user's Codex config.toml."""
        if path is None:
            path = os.path.expanduser('~/.codex/config.toml')
        if not os.path.exists(path):
            return None
        try:
            import tomllib
        except ImportError:
            try:
                import tomli as tomllib
            except ImportError:
                return None
        try:
            with open(path, 'r', encoding='utf-8-sig') as f:
                cfg = tomllib.loads(f.read())
            if not isinstance(cfg, dict):
                return None
            provider_name = cfg.get('model_provider', 'OpenAI')
            providers = cfg.get('model_providers', {})
            provider_cfg = providers.get(provider_name, {}) if isinstance(providers, dict) else {}
            if not isinstance(provider_cfg, dict):
                provider_cfg = {}
            base_url = str(provider_cfg.get('base_url', '') or '')
            wire_api = str(provider_cfg.get('wire_api', 'responses') or 'responses')
            model = str(cfg.get('model', '') or '')
            api_key = ''
            auth_path = os.path.expanduser('~/.codex/auth.json')
            if os.path.exists(auth_path):
                with open(auth_path, 'r', encoding='utf-8-sig') as f:
                    auth = json.load(f)
                if isinstance(auth, dict):
                    api_key = str(auth.get('OPENAI_API_KEY', '') or '')
            if base_url and api_key:
                return cls(
                    base_url=base_url,
                    api_key=api_key,
                    model=model,
                    wire_api=wire_api,
                )
        except (OSError, ValueError, KeyError, TypeError, UnicodeError):
            pass
        return None

    @classmethod
    def from_opencode_config(cls, path: str | None = None) -> 'DirectAPIConfig | None':
        """Auto-detect API settings from user's opencode.json."""
        if path is None:
            path = os.path.expanduser('~/.config/opencode/opencode.json')
        if not os.path.exists(path):
            return None
        try:
            with open(path, 'r', encoding='utf-8-sig') as f:
                oc = json.load(f)
            if not isinstance(oc, dict):
                return None
            providers = oc.get('provider', {})
            openai_entry = providers.get('openai', {}) if isinstance(providers, dict) else {}
            openai_cfg = openai_entry.get('options', {}) if isinstance(openai_entry, dict) else {}
            if isinstance(openai_cfg, dict) and openai_cfg.get('baseURL') and openai_cfg.get('apiKey'):
                return cls(
                    base_url=str(openai_cfg['baseURL']),
                    api_key=str(openai_cfg['apiKey']),
                    model='',
                    wire_api='chat',
                )
        except (json.JSONDecodeError, OSError, TypeError, UnicodeError):
            pass
        return None

    def is_valid(self) -> bool:
        return bool(self.base_url and self.api_key and self.model)


class _SSEEventFramer:
    """Incremental SSE event framer tolerant of comments, missing spaces, and EOF.

    Enforces bounded event buffer size/line count and caps JSON probe attempts
    so repeated malformed `data:` lines stay strictly O(N) CPU and bounded RAM.
    """

    def __init__(
        self,
        *,
        max_event_bytes: int = DEFAULT_MAX_SSE_LINE_BYTES,
        max_event_lines: int = 512,
    ) -> None:
        self._data_lines: list[str] = []
        self._buffered_bytes: int = 0
        self._max_event_bytes: int = max(1024, int(max_event_bytes))
        self._max_event_lines: int = max(16, int(max_event_lines))
        self._failed_prev_parses: int = 0
        self.done: bool = False

    @staticmethod
    def _looks_like_json_container(first_line: str, last_line: str) -> bool:
        start = first_line.lstrip()
        end = last_line.rstrip()
        if not start or not end:
            return False
        return (start[0] == '{' and end[-1] == '}') or (start[0] == '[' and end[-1] == ']')

    def _clear(self) -> None:
        self._data_lines.clear()
        self._buffered_bytes = 0
        self._failed_prev_parses = 0

    def _append_data(self, value: str) -> None:
        added_bytes = len(value.encode('utf-8')) + (1 if self._data_lines else 0)
        if self._buffered_bytes + added_bytes > self._max_event_bytes:
            self._clear()
            raise DirectAPIError(
                f'SSE event exceeded maximum allowed size ({self._max_event_bytes} bytes)',
                category='stream_error',
                retryable=False,
            )
        if len(self._data_lines) >= self._max_event_lines:
            self._clear()
            raise DirectAPIError(
                f'SSE event exceeded maximum allowed line count ({self._max_event_lines} lines)',
                category='stream_error',
                retryable=False,
            )
        self._data_lines.append(value)
        self._buffered_bytes += added_bytes

    def feed_line(self, line: str) -> list[str]:
        """Consume one decoded SSE line; return 0+ complete data payloads."""
        if self.done:
            return []

        # Blank line flushes any buffered multi-line `data:` event.
        if not line or not line.strip():
            return self._flush()

        # SSE comment / keepalive (`: ping`, `: keepalive`, `:`).
        if line.startswith(':'):
            return []

        if line.startswith('data:'):
            # Per WHATWG SSE spec, strip at most one leading space after `data:`.
            value = line[5:]
            if value.startswith(' '):
                value = value[1:]
            if value.strip() == '[DONE]':
                emitted = self._flush()
                self.done = True
                return emitted

            emitted: list[str] = []
            # Some OpenAI-compatible proxies omit blank lines between single-line
            # JSON `data:` events. Flush a previous complete JSON frame (or discard
            # a corrupted partial frame when the incoming line is itself complete JSON)
            # while bounding parse retries to avoid O(N^2) work on malformed streams.
            if self._data_lines:
                flushed = False
                if (
                    self._failed_prev_parses < 3
                    and self._looks_like_json_container(self._data_lines[0], self._data_lines[-1])
                ):
                    prev = '\n'.join(self._data_lines)
                    try:
                        json.loads(prev)
                    except json.JSONDecodeError:
                        self._failed_prev_parses += 1
                    else:
                        emitted.append(prev)
                        self._clear()
                        flushed = True

                if not flushed and self._looks_like_json_container(value, value):
                    try:
                        json.loads(value)
                    except json.JSONDecodeError:
                        pass
                    else:
                        prev = '\n'.join(self._data_lines)
                        try:
                            json.loads(f'{prev}\n{value}')
                        except json.JSONDecodeError:
                            emitted.append(prev)
                            self._clear()

            self._append_data(value)
            return emitted

        # Ignore other SSE control fields (`event:`, `id:`, `retry:`) cleanly.
        return []

    def finish(self) -> list[str]:
        if self.done:
            return []
        return self._flush()

    def _flush(self) -> list[str]:
        if not self._data_lines:
            return []
        payload = '\n'.join(self._data_lines)
        self._clear()
        return [payload]


def _extract_responses_output_text(response_obj: dict[str, Any]) -> str:
    """Fallback text extraction from `response.completed` / `response.incomplete` payload."""
    parts: list[str] = []
    output_text = response_obj.get('output_text')
    if isinstance(output_text, str) and output_text:
        return output_text
    outputs = response_obj.get('output')
    if isinstance(outputs, list):
        for item in outputs:
            if not isinstance(item, dict):
                continue
            content = item.get('content')
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and isinstance(block.get('text'), str):
                        parts.append(block['text'])
            elif isinstance(item.get('text'), str):
                parts.append(item['text'])
    return ''.join(parts)


class _ResponsesStreamCollector:
    """Stateful collector for OpenAI Responses API SSE payloads."""

    def __init__(
        self,
        *,
        redact_fn: Callable[[str], str],
        max_event_bytes: int = DEFAULT_MAX_SSE_LINE_BYTES,
    ) -> None:
        self._framer = _SSEEventFramer(max_event_bytes=max_event_bytes)
        self._deltas: list[str] = []
        self._fallback_text: str = ''
        self._redact = redact_fn

    def feed_line(self, line: str) -> bool:
        for payload in self._framer.feed_line(line):
            self._handle_payload(payload)
        return self._framer.done

    def finish(self) -> str:
        for payload in self._framer.finish():
            self._handle_payload(payload)
        return ''.join(self._deltas) if self._deltas else self._fallback_text

    def _handle_payload(self, data_str: str) -> None:
        try:
            evt = json.loads(data_str)
        except json.JSONDecodeError:
            return
        if not isinstance(evt, dict):
            return

        evt_type = evt.get('type')
        if evt_type == 'response.output_text.delta':
            delta = evt.get('delta')
            if isinstance(delta, str) and delta:
                self._deltas.append(delta)
            return

        if evt_type == 'response.output_text.done':
            text = evt.get('text')
            if not self._deltas and isinstance(text, str) and text:
                self._fallback_text = text
            return

        if evt_type == 'response.completed':
            response_obj = evt.get('response')
            if not self._deltas and isinstance(response_obj, dict):
                fallback = _extract_responses_output_text(response_obj)
                if fallback:
                    self._fallback_text = fallback
            return

        if evt_type == 'response.incomplete':
            response_obj = evt.get('response') if isinstance(evt.get('response'), dict) else {}
            if not self._deltas and not self._fallback_text:
                fallback = _extract_responses_output_text(response_obj)
                if fallback:
                    self._fallback_text = fallback
            if not self._deltas and not self._fallback_text:
                details = response_obj.get('incomplete_details') if isinstance(response_obj.get('incomplete_details'), dict) else {}
                reason = self._redact(str(details.get('reason') or 'unknown'))
                raise DirectAPIError(
                    f'Direct API stream ended incomplete ({reason})',
                    category='stream_error',
                    retryable=False,
                )
            return

        if evt_type in ('response.failed', 'error'):
            err_obj = evt.get('error')
            if not isinstance(err_obj, dict) and isinstance(evt.get('response'), dict):
                err_obj = evt['response'].get('error')
            raw_msg = (
                err_obj.get('message') if isinstance(err_obj, dict)
                else (err_obj if isinstance(err_obj, str) else evt.get('message'))
            ) or 'Responses API stream failed'
            raise DirectAPIError(
                f'Direct API stream error: {self._redact(str(raw_msg))}',
                category='stream_error',
                retryable=False,
            )


class _ChatStreamCollector:
    """Stateful collector for OpenAI Chat Completions API SSE payloads."""

    def __init__(
        self,
        *,
        redact_fn: Callable[[str], str],
        max_event_bytes: int = DEFAULT_MAX_SSE_LINE_BYTES,
    ) -> None:
        self._framer = _SSEEventFramer(max_event_bytes=max_event_bytes)
        self._deltas: list[str] = []
        self._fallback_text: str = ''
        self._redact = redact_fn

    def feed_line(self, line: str) -> bool:
        for payload in self._framer.feed_line(line):
            self._handle_payload(payload)
        return self._framer.done

    def finish(self) -> str:
        for payload in self._framer.finish():
            self._handle_payload(payload)
        return ''.join(self._deltas) if self._deltas else self._fallback_text

    def _handle_payload(self, data_str: str) -> None:
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            return
        if not isinstance(chunk, dict):
            return

        err_obj = chunk.get('error')
        if err_obj:
            raw_msg = err_obj.get('message') if isinstance(err_obj, dict) else str(err_obj)
            raise DirectAPIError(
                f'Direct API stream error: {self._redact(str(raw_msg))}',
                category='stream_error',
                retryable=False,
            )

        choices = chunk.get('choices')
        if not isinstance(choices, list) or not choices:
            return
        first = choices[0]
        if not isinstance(first, dict):
            return
        delta = first.get('delta')
        if isinstance(delta, dict):
            content = delta.get('content')
            if isinstance(content, str) and content:
                self._deltas.append(content)
                return
        # Fallback if proxy emitted a non-streaming message payload in SSE
        message = first.get('message')
        if not self._deltas and isinstance(message, dict):
            content = message.get('content')
            if isinstance(content, str) and content:
                self._fallback_text = content


class DirectAPIAdapter:
    """Calls LLM API directly via HTTP. Supports Responses API and Chat Completions."""

    name = 'direct_api'
    isolation_profile = 'no_subprocess'
    supports_untrusted_pr = True

    def __init__(self, config: DirectAPIConfig):
        self.config = config

    def call_llm(self, prompt: str, *, system: str = '') -> str:
        """Synchronous LLM API call. Returns the assistant's response text."""
        if self.config.wire_api == 'responses':
            return self._call_responses_api(prompt, system=system)
        else:
            return self._call_chat_api(prompt, system=system)

    async def async_call_llm(self, prompt: str, *, system: str = '') -> str:
        """Async LLM API call. Returns the assistant's response text."""
        if self.config.wire_api == 'responses':
            return await self._async_call_responses_api(prompt, system=system)
        else:
            return await self._async_call_chat_api(prompt, system=system)

    # ── Responses API (streaming SSE) ─────────────────────────────────

    def _call_responses_api(self, prompt: str, *, system: str = '') -> str:
        """Call OpenAI Responses API with streaming."""
        return self._run_async(self._async_call_responses_api(prompt, system=system))

    async def _async_call_responses_api(self, prompt: str, *, system: str = '') -> str:
        """Async call to OpenAI Responses API with streaming."""
        url = f"{self.config.base_url.rstrip('/')}/responses"
        payload = self._build_responses_payload(prompt, system=system)
        return await self._async_stream_with_retries(
            url=url,
            payload=payload,
            collector_factory=lambda: _ResponsesStreamCollector(
                redact_fn=self._redact,
                max_event_bytes=max(1024, int(self.config.max_sse_line_bytes)),
            ),
        )

    def _build_responses_payload(self, prompt: str, *, system: str = '') -> dict:
        input_msgs = []
        if system:
            input_msgs.append({'role': 'developer', 'content': system})
        input_msgs.append({'role': 'user', 'content': prompt})
        return {
            'model': self.config.model,
            'input': input_msgs,
            'stream': True,
            'max_output_tokens': self.config.max_tokens,
            'temperature': self.config.temperature,
        }

    @staticmethod
    def _collect_responses_stream(lines) -> str:
        """Collect text from Responses API SSE stream."""
        collector = _ResponsesStreamCollector(redact_fn=redact_secrets)
        for line in lines:
            if collector.feed_line(line):
                break
        return collector.finish()

    @staticmethod
    async def _async_collect_responses_stream(lines, *, redact_fn: Callable[[str], str] = redact_secrets) -> str:
        """Async collect text from Responses API SSE stream."""
        collector = _ResponsesStreamCollector(redact_fn=redact_fn)
        async for line in lines:
            if collector.feed_line(line):
                break
        return collector.finish()

    # ── Chat Completions API (streaming SSE) ──────────────────────────

    def _call_chat_api(self, prompt: str, *, system: str = '') -> str:
        """Call OpenAI Chat Completions API with streaming."""
        return self._run_async(self._async_call_chat_api(prompt, system=system))

    async def _async_call_chat_api(self, prompt: str, *, system: str = '') -> str:
        """Async call to Chat Completions API with streaming."""
        url = f"{self.config.base_url.rstrip('/')}/v1/chat/completions"
        payload = self._build_chat_payload(prompt, system=system)
        return await self._async_stream_with_retries(
            url=url,
            payload=payload,
            collector_factory=lambda: _ChatStreamCollector(
                redact_fn=self._redact,
                max_event_bytes=max(1024, int(self.config.max_sse_line_bytes)),
            ),
        )

    def _build_chat_payload(self, prompt: str, *, system: str = '') -> dict:
        messages = []
        if system:
            messages.append({'role': 'system', 'content': system})
        messages.append({'role': 'user', 'content': prompt})
        return {
            'model': self.config.model,
            'messages': messages,
            'stream': True,
            'max_tokens': self.config.max_tokens,
            'temperature': self.config.temperature,
        }

    @staticmethod
    def _collect_chat_stream(lines) -> str:
        """Collect text from Chat Completions SSE stream."""
        collector = _ChatStreamCollector(redact_fn=redact_secrets)
        for line in lines:
            if collector.feed_line(line):
                break
        return collector.finish()

    @staticmethod
    async def _async_collect_chat_stream(lines, *, redact_fn: Callable[[str], str] = redact_secrets) -> str:
        """Async collect text from Chat Completions SSE stream."""
        collector = _ChatStreamCollector(redact_fn=redact_fn)
        async for line in lines:
            if collector.feed_line(line):
                break
        return collector.finish()

    # ── Resilient Transport & Retry Engine ────────────────────────────

    async def _async_stream_with_retries(
        self,
        *,
        url: str,
        payload: dict[str, Any],
        collector_factory: Callable[[], _ResponsesStreamCollector | _ChatStreamCollector],
    ) -> str:
        """Execute a streaming POST with bounded pre-commit retries and secret redaction."""
        headers = self._build_headers()
        max_retries = max(0, int(self.config.max_retries))
        deadline = time.monotonic() + float(self.config.timeout)
        max_line_bytes = max(1024, int(self.config.max_sse_line_bytes))

        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                async with httpx.AsyncClient(timeout=self._bounded_http_timeout(deadline)) as client:
                    for attempt in range(max_retries + 1):
                        stream_committed = False

                        def _mark_committed() -> None:
                            nonlocal stream_committed
                            stream_committed = True

                        retry_delay: float | None = None
                        last_error: DirectAPIError | None = None

                        try:
                            async with client.stream(
                                'POST',
                                url,
                                json=payload,
                                headers=headers,
                                timeout=self._bounded_http_timeout(deadline),
                            ) as resp:
                                status = resp.status_code
                                if status >= 400:
                                    err_snippet = await self._read_bounded_error_body(resp)
                                    category = _categorize_status(status)
                                    is_retryable = status in _RETRYABLE_STATUS_CODES
                                    detail = f'Direct API HTTP {status}'
                                    if err_snippet:
                                        detail = f'{detail}: {err_snippet}'
                                    last_error = DirectAPIError(
                                        detail,
                                        category=category,
                                        status_code=status,
                                        retryable=is_retryable,
                                    )
                                    if not is_retryable or attempt >= max_retries:
                                        raise last_error
                                    retry_delay = self._compute_retry_delay(
                                        attempt,
                                        retry_after=resp.headers.get('retry-after'),
                                    )
                                else:
                                    collector = collector_factory()
                                    async for line in self._async_iter_sse_lines(
                                        resp.aiter_bytes(),
                                        deadline,
                                        max_line_bytes=max_line_bytes,
                                        on_first_bytes=_mark_committed,
                                    ):
                                        if collector.feed_line(line):
                                            break
                                    return collector.finish()

                        except asyncio.CancelledError:
                            raise
                        except DirectAPIError:
                            raise
                        except TimeoutError:
                            raise
                        except httpx.TimeoutException as exc:
                            if stream_committed or attempt >= max_retries:
                                raise TimeoutError('Direct API request timed out') from None
                            last_error = DirectAPIError(
                                f'Direct API transport timeout: {self._redact(str(exc))}',
                                category='timeout',
                                retryable=True,
                            )
                            retry_delay = self._compute_retry_delay(attempt)
                        except (httpx.LocalProtocolError, httpx.UnsupportedProtocol) as exc:
                            sanitized = self._redact(str(exc)) or exc.__class__.__name__
                            raise DirectAPIError(
                                f'Direct API client/protocol error: {sanitized}',
                                category='bad_request',
                                retryable=False,
                            ) from None
                        except httpx.TransportError as exc:
                            sanitized = self._redact(str(exc)) or exc.__class__.__name__
                            if isinstance(exc, httpx.ProxyError) and '407' in str(exc):
                                raise DirectAPIError(
                                    f'Direct API proxy authentication error: {sanitized}',
                                    category='auth_expired',
                                    status_code=407,
                                    retryable=False,
                                ) from None
                            if stream_committed:
                                raise DirectAPIError(
                                    f'Direct API stream interrupted after partial output: {sanitized}',
                                    category='stream_error',
                                    retryable=False,
                                ) from None
                            last_error = DirectAPIError(
                                f'Direct API network error: {sanitized}',
                                category='network',
                                retryable=True,
                            )
                            if attempt >= max_retries:
                                raise last_error from None
                            retry_delay = self._compute_retry_delay(attempt)
                        except httpx.HTTPError as exc:
                            sanitized = self._redact(str(exc)) or exc.__class__.__name__
                            raise DirectAPIError(
                                f'Direct API HTTP error: {sanitized}',
                                category='http_error',
                                retryable=False,
                            ) from None

                        # Pre-commit retry path
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError('Direct API request timed out') from None
                        delay = retry_delay if retry_delay is not None else 0.0
                        if delay >= remaining:
                            if last_error is not None and last_error.category == 'timeout':
                                raise TimeoutError('Direct API request timed out') from None
                            if last_error is not None:
                                raise last_error from None
                            raise TimeoutError('Direct API request timed out') from None

                        logger.warning(
                            'DirectAPIAdapter retrying attempt %d/%d after %.2fs (%s)',
                            attempt + 1,
                            max_retries,
                            delay,
                            self._redact(str(last_error)) if last_error is not None else 'transient error',
                        )
                        if delay > 0:
                            await asyncio.sleep(delay)

                    raise DirectAPIError('Direct API retries exhausted', category='api_error', retryable=True)
        except TimeoutError as exc:
            raise TimeoutError('Direct API request timed out') from exc

    async def _read_bounded_error_body(self, resp: httpx.Response) -> str:
        """Read up to `_MAX_ERROR_BODY_BYTES` from an error response and redact secrets."""
        buf = bytearray()
        try:
            async for chunk in resp.aiter_bytes():
                if not chunk:
                    continue
                remaining = _MAX_ERROR_BODY_BYTES - len(buf)
                if remaining <= 0:
                    break
                buf.extend(chunk[:remaining])
                if len(buf) >= _MAX_ERROR_BODY_BYTES:
                    break
        except Exception:
            return ''
        text = buf.decode('utf-8', errors='replace').strip()
        if not text:
            return ''
        # Prefer structured JSON error message when available.
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                err = obj.get('error')
                if isinstance(err, dict) and err.get('message'):
                    text = str(err['message'])
                elif isinstance(err, str) and err:
                    text = err
                elif isinstance(obj.get('message'), str) and obj['message']:
                    text = obj['message']
        except json.JSONDecodeError:
            pass
        redacted = self._redact(text)
        if len(redacted) > 400:
            redacted = redacted[:400].rstrip() + '...'
        return redacted

    def _compute_retry_delay(self, attempt: int, *, retry_after: str | None = None) -> float:
        max_delay = max(0.0, float(self.config.retry_max_delay))
        parsed_ra = _parse_retry_after(retry_after, max_delay=max_delay)
        if parsed_ra is not None:
            return parsed_ra
        base_delay = max(0.0, float(self.config.retry_base_delay))
        if base_delay == 0.0 or max_delay == 0.0:
            return 0.0
        capped = min(max_delay, base_delay * (2 ** min(attempt, 30)))
        # Equal jitter in [0.5 * capped, capped] keeps retries bounded and decorrelated.
        return random.uniform(capped * 0.5, capped)

    # ── Shared helpers ────────────────────────────────────────────────

    def _collect_secrets(self) -> list[str]:
        secrets: list[str] = []
        if self.config.api_key:
            secrets.append(self.config.api_key)
        secrets.extend(_extract_url_secrets(self.config.base_url))
        for k, v in (self.config.headers or {}).items():
            if isinstance(v, str) and v and _is_sensitive_header(str(k)):
                secrets.append(v)
                parts = v.strip().split(None, 1)
                if len(parts) == 2 and parts[0].lower() in ('bearer', 'basic', 'token', 'apikey'):
                    secrets.append(parts[1])
        for env_name in _PROXY_ENV_VARS:
            proxy_val = os.environ.get(env_name, '')
            if proxy_val:
                secrets.extend(_extract_url_secrets(proxy_val))
        return secrets

    def _redact(self, text: str) -> str:
        return redact_secrets(text, secrets=self._collect_secrets())

    def _build_headers(self) -> dict:
        headers = {
            'Content-Type': 'application/json',
            'Authorization': f'Bearer {self.config.api_key}',
        }
        headers.update(self.config.headers)
        return headers

    @staticmethod
    def _bounded_http_timeout(deadline: float) -> httpx.Timeout:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Direct API request timed out')
        return httpx.Timeout(remaining)

    @staticmethod
    def _run_async(coro) -> str:
        """Run the async transport from sync callers, including callers on an active event loop."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)

        result: list[str] = []
        errors: list[BaseException] = []

        def run() -> None:
            try:
                result.append(asyncio.run(coro))
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=run, name='direct-api-sync-bridge')
        thread.start()
        thread.join()
        if errors:
            raise errors[0]
        return result[0]

    @staticmethod
    async def _async_iter_sse_lines(
        chunks,
        deadline: float,
        *,
        max_line_bytes: int = DEFAULT_MAX_SSE_LINE_BYTES,
        on_first_bytes: Callable[[], None] | None = None,
    ):
        """Yield UTF-8 decoded SSE lines from arbitrary byte chunks.

        Buffers raw bytes until line terminators (``\\r\\n``, ``\\n``, or
        non-trailing ``\\r``) so multibyte UTF-8 characters split across chunks
        decode cleanly without replacement corruption, while enforcing both
        per-line byte caps and overall request deadlines.
        """
        pending = bytearray()
        committed = False

        async for chunk in chunks:
            if time.monotonic() >= deadline:
                raise TimeoutError('Direct API request timed out')
            if not chunk:
                continue
            if not committed:
                committed = True
                if on_first_bytes is not None:
                    on_first_bytes()
            pending.extend(chunk)

            while True:
                lf_idx = pending.find(b'\n')
                cr_idx = pending.find(b'\r')
                # A trailing `\r` at the very end of `pending` could be the
                # first half of a `\r\n` split across chunks — keep it buffered.
                if cr_idx == len(pending) - 1:
                    cr_idx = -1

                if lf_idx == -1 and cr_idx == -1:
                    break

                if cr_idx != -1 and (lf_idx == -1 or cr_idx < lf_idx):
                    line_bytes = bytes(pending[:cr_idx])
                    consume = cr_idx + (2 if cr_idx + 1 < len(pending) and pending[cr_idx + 1] == 10 else 1)
                else:
                    line_bytes = bytes(pending[:lf_idx])
                    if line_bytes.endswith(b'\r'):
                        line_bytes = line_bytes[:-1]
                    consume = lf_idx + 1

                del pending[:consume]
                if len(line_bytes) > max_line_bytes:
                    raise DirectAPIError(
                        f'SSE line exceeded maximum allowed size ({max_line_bytes} bytes)',
                        category='stream_error',
                        retryable=False,
                    )
                if time.monotonic() >= deadline:
                    raise TimeoutError('Direct API request timed out')
                yield line_bytes.decode('utf-8', errors='replace')

            if len(pending) > max_line_bytes:
                raise DirectAPIError(
                    f'SSE line exceeded maximum allowed size ({max_line_bytes} bytes)',
                    category='stream_error',
                    retryable=False,
                )

        if time.monotonic() >= deadline:
            raise TimeoutError('Direct API request timed out')
        if pending:
            line_bytes = bytes(pending)
            if line_bytes.endswith(b'\r'):
                line_bytes = line_bytes[:-1]
            if len(line_bytes) > max_line_bytes:
                raise DirectAPIError(
                    f'SSE line exceeded maximum allowed size ({max_line_bytes} bytes)',
                    category='stream_error',
                    retryable=False,
                )
            yield line_bytes.decode('utf-8', errors='replace')


def resolve_direct_api_config(
    amc_cfg: dict,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    api_key_env: str | None = None,
    headers: dict[str, str] | None = None,
) -> DirectAPIConfig:
    """Resolve settings with explicit > environment > global AMC config.

    Callers pass the layered AMC config, whose repository layer has already
    had transport/auth fields removed. Codex and OpenCode files are legacy
    fallbacks only, and never override an explicit/environment/global value.
    """
    backend_cfg = amc_cfg.get('backend', {}) if isinstance(amc_cfg, dict) else {}
    if not isinstance(backend_cfg, dict):
        backend_cfg = {}
    direct = backend_cfg.get('direct_api', {})
    if not isinstance(direct, dict):
        direct = {}
    codex_cfg = DirectAPIConfig.from_codex_config()
    oc_cfg = DirectAPIConfig.from_opencode_config()
    default_backend = backend_cfg.get('default', 'opencode')
    fallback_agent = backend_cfg.get(default_backend, {}) if isinstance(default_backend, str) else {}
    model_value = (
        model
        or os.environ.get('AMC_MODEL', '')
        or direct.get('model')
        or backend_cfg.get('model', '')
        or (fallback_agent.get('model', '') if isinstance(fallback_agent, dict) else '')
        or (codex_cfg.model if codex_cfg else '')
    )
    base_value = (
        base_url
        or os.environ.get('AMC_API_BASE_URL', '')
        or direct.get('base_url', '')
        or (codex_cfg.base_url if codex_cfg else '')
        or (oc_cfg.base_url if oc_cfg else '')
    )
    key_env = api_key_env or direct.get('api_key_env', '')
    key_from_env = os.environ.get(key_env, '') if isinstance(key_env, str) and key_env else ''
    key_value = (
        api_key
        or os.environ.get('AMC_API_KEY', '')
        or key_from_env
        or direct.get('api_key', '')
        or (codex_cfg.api_key if codex_cfg else '')
        or (oc_cfg.api_key if oc_cfg else '')
    )
    wire_api = direct.get('wire_api') or (codex_cfg.wire_api if codex_cfg else 'responses')

    return DirectAPIConfig(
        base_url=str(base_value or ''),
        api_key=str(key_value or ''),
        model=str(model_value or ''),
        wire_api=str(wire_api or 'responses'),
        timeout=_clamp_float(direct.get('timeout', 300), 300.0, minimum=0.05, maximum=3600.0),
        max_tokens=_clamp_int(direct.get('max_tokens', 16384), 16384, minimum=1, maximum=1_000_000),
        temperature=_clamp_float(direct.get('temperature', 0.1), 0.1, minimum=0.0, maximum=2.0),
        headers=headers if headers is not None else (dict(direct.get('headers', {})) if isinstance(direct.get('headers', {}), dict) else {}),
        max_retries=_clamp_int(direct.get('max_retries', DEFAULT_MAX_RETRIES), DEFAULT_MAX_RETRIES, minimum=0, maximum=10),
        retry_base_delay=_clamp_float(direct.get('retry_base_delay', DEFAULT_RETRY_BASE_DELAY), DEFAULT_RETRY_BASE_DELAY, minimum=0.0, maximum=60.0),
        retry_max_delay=_clamp_float(direct.get('retry_max_delay', DEFAULT_RETRY_MAX_DELAY), DEFAULT_RETRY_MAX_DELAY, minimum=0.0, maximum=120.0),
        max_sse_line_bytes=_clamp_int(direct.get('max_sse_line_bytes', DEFAULT_MAX_SSE_LINE_BYTES), DEFAULT_MAX_SSE_LINE_BYTES, minimum=1024, maximum=32_000_000),
    )
