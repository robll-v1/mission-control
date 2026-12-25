"""Adversarial resilience tests for Phase 2 Track 3 (adapter-resilience).

Covers:
1. Upstream CLI & cache schema drift tolerance + structured diagnostics (`backend_detector.py`).
2. Subprocess probe caching, mtime/env/stub invalidation, `force_refresh`, and `clear_cache()`.
3. Direct API bounded retry, Retry-After cap, no-retry on 4xx or post-partial-stream,
   cancellation/timeout budgets, secret redaction, and hardened chunked SSE parsing.
4. CLI adapter error categorization, truncation safety, secret redaction, and tool guards.
5. Shell-aware `command_guard.py` positive bypass matrix & zero-false-positive read matrix.
6. Extended reviewer selection aliases.
"""
from __future__ import annotations

import asyncio
import email.utils
import json
import logging
import os
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from agent_mission_control.adapters import get_adapter
from agent_mission_control.adapters import direct_api_adapter as direct_api_module
from agent_mission_control.adapters.base import categorize_cli_error, redact_secrets
from agent_mission_control.adapters.direct_api_adapter import (
    DirectAPIAdapter,
    DirectAPIConfig,
    DirectAPIError,
)
from agent_mission_control.core.backend_detector import BackendDetector
from agent_mission_control.core.command_guard import BLOCKED_MARKER, forbidden_command_reason
from agent_mission_control.core.reviewer_selection import normalize_agent_name, select_reviewer_backend


def _isolate_home(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir(exist_ok=True)
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))
    monkeypatch.delenv('CODEX_HOME', raising=False)
    return home


def _stub_commands(monkeypatch, responses: dict[tuple[str, ...], tuple[bool, str]]):
    def fake_run(cmd, timeout=5):
        for key, value in responses.items():
            if tuple(cmd[: len(key)]) == key:
                return value
        return False, ''

    monkeypatch.setattr(BackendDetector, '_run_command', staticmethod(fake_run))


# ── 1. Upstream CLI & Cache Schema Drift Resilience ──────────────────────────


@pytest.mark.parametrize(
    'payload,expected_models,expected_diag_fragment',
    [
        (
            [{'slug': 'gpt-6-list', 'visibility': 'list'}],
            ['gpt-6-list'],
            'top-level list',
        ),
        (
            ['gpt-6-bare', 'gpt-5-bare'],
            ['gpt-6-bare', 'gpt-5-bare'],
            'bare string',
        ),
        (
            {'data': [{'id': 'gpt-6-data', 'visibility': 'public'}]},
            ['gpt-6-data'],
            'top-level data',
        ),
        (
            {'data': {'models': [{'name': 'gpt-6-nested', 'visibility': 'visible'}]}},
            ['gpt-6-nested'],
            'data.models',
        ),
        (
            {'items': [{'model': 'gpt-6-items'}]},
            ['gpt-6-items'],
            'top-level items',
        ),
        (
            {'models': {'gpt-6-map': {'visibility': 'list'}, 'hidden-one': {'hidden': True}}},
            ['gpt-6-map'],
            'dict-keyed',
        ),
    ],
)
def test_codex_cache_tolerates_evolved_container_and_id_schemas(
    tmp_path, monkeypatch, payload, expected_models, expected_diag_fragment
):
    home = _isolate_home(tmp_path, monkeypatch)
    codex_dir = home / '.codex'
    codex_dir.mkdir()
    # Include UTF-8 BOM to also verify BOM tolerance.
    (codex_dir / 'models_cache.json').write_text('\ufeff' + json.dumps(payload), encoding='utf-8')
    _stub_commands(monkeypatch, {('codex', '--version'): (True, 'codex-cli 0.200.0')})

    info = BackendDetector._detect_codex()
    assert info is not None
    assert info.models == expected_models
    assert info.models_source == 'cache'
    assert any(expected_diag_fragment in d for d in info.diagnostics)


def test_codex_cache_tolerates_unknown_reasoning_levels_and_partial_corruption(tmp_path, monkeypatch):
    home = _isolate_home(tmp_path, monkeypatch)
    codex_dir = home / '.codex'
    codex_dir.mkdir()
    (codex_dir / 'models_cache.json').write_text(
        json.dumps({
            'models': [
                {
                    'slug': 'gpt-7-next',
                    'visibility': 'list',
                    'reasoning': {
                        'default': 'turbo',
                        'levels': [
                            {'level': 'high'},
                            {'name': 'turbo'},
                            {'value': 'low'},
                            {'effort': 'bad value with spaces'},
                            123,
                        ],
                    },
                },
                {
                    'slug': 'gpt-7-caps',
                    'visibility': 'default',
                    'capabilities': {'reasoning_levels': ['medium', 'extreme']},
                },
                {'slug': 'deprecated-one', 'deprecated': True, 'reasoning_levels': ['low']},
                {'slug': 'unknown-vis', 'visibility': 'canary-secret', 'reasoning_levels': ['low']},
                None,
                42,
            ]
        }),
        encoding='utf-8',
    )
    _stub_commands(monkeypatch, {('codex', '--version'): (True, 'codex-cli 0.200.0')})

    info = BackendDetector._detect_codex()
    assert info is not None
    assert info.models == ['gpt-7-next', 'gpt-7-caps']
    assert info.reasoning_supported is True
    # Canonical levels ordered first, unknown future levels preserved afterward.
    assert info.reasoning_levels == ['low', 'medium', 'high', 'turbo', 'extreme']
    assert info.model_reasoning['gpt-7-next'] == {'levels': ['high', 'turbo', 'low'], 'default': 'turbo'}
    assert info.model_reasoning['gpt-7-caps'] == {'levels': ['medium', 'extreme'], 'default': None}
    joined_diag = ' | '.join(info.diagnostics)
    assert 'non-canonical reasoning levels' in joined_diag
    assert 'skipped' in joined_diag
    assert 'canary-secret' in joined_diag


def test_codex_corrupt_config_toml_degrades_with_diagnostic(tmp_path, monkeypatch):
    home = _isolate_home(tmp_path, monkeypatch)
    codex_dir = home / '.codex'
    codex_dir.mkdir()
    (codex_dir / 'config.toml').write_text('model = [unclosed\n', encoding='utf-8')
    _stub_commands(monkeypatch, {('codex', '--version'): (True, 'codex-cli 0.200.0')})

    info = BackendDetector._detect_codex()
    assert info is not None
    assert info.models == []
    assert info.models_source == 'unknown'
    assert any('config.toml' in d for d in info.diagnostics)


@pytest.mark.parametrize(
    'help_text,expected_supported,expected_levels,expected_source',
    [
        (
            '\x1b[1mOptions:\x1b[0m\n'
            '  --effort <low|medium|high|max>  Set reasoning effort\n'
            '  --model <model>                 Model ID\n',
            True,
            ['low', 'medium', 'high', 'max'],
            'cli_help',
        ),
        (
            'Options:\n'
            '  -e, --effort <level>  Reasoning effort\n'
            '                        [choices: "low", "medium", "high", "turbo"]\n'
            '  --verbose             Verbose output\n',
            True,
            ['low', 'medium', 'high', 'turbo'],
            'cli_help',
        ),
        (
            'Options:\n'
            '  --effort <level>  Effort level. Allowed values: low, medium, high, or ultra.\n',
            True,
            ['low', 'medium', 'high', 'ultra'],
            'cli_help',
        ),
        (
            'Options:\n'
            '  --effort <level>  Effort (default: medium) (low, medium, high)\n',
            True,
            ['low', 'medium', 'high'],
            'cli_help',
        ),
        (
            'Options:\n'
            '  --effort <level>  Control reasoning effort for the session\n',
            False,
            [],
            'unknown',
        ),
        (
            'Options:\n'
            '  --model <model>   Model name\n',
            False,
            [],
            'unsupported',
        ),
    ],
)
def test_claude_help_schema_drift_variants(
    monkeypatch, help_text, expected_supported, expected_levels, expected_source
):
    _stub_commands(
        monkeypatch,
        {
            ('claude', '--version'): (True, '\x1b[32m2.5.0 (Claude Code)\x1b[0m'),
            ('claude', '--help'): (True, help_text),
        },
    )

    info = BackendDetector._detect_claude_code()
    assert info is not None
    assert info.version == '2.5.0 (Claude Code)'
    assert info.reasoning_supported is expected_supported
    assert info.reasoning_levels == expected_levels
    assert info.reasoning_source == expected_source


def test_opencode_cli_tolerates_ansi_bullets_and_json_output(tmp_path, monkeypatch):
    import agent_mission_control.core.backend_detector as detector

    _isolate_home(tmp_path, monkeypatch)
    monkeypatch.setattr(detector.shutil, 'which', lambda name: '/bin/opencode' if name == 'opencode' else None)

    # Bulleted/annotated ANSI output
    _stub_commands(
        monkeypatch,
        {
            ('opencode', '--version'): (True, '\x1b[36mopencode 2.4.0\x1b[0m'),
            ('opencode', 'models'): (
                True,
                '\x1b[1mAvailable models:\x1b[0m\n'
                '  - openai/gpt-6 (default)\n'
                '  * anthropic/claude-sonnet-4  [active]\n'
                'error: ignored/error-line\n'
                'https://example.com/not-a-model\n'
                '/usr/local/bin/not-a-model\n'
                'foo/bar is prose not a model\n',
            ),
        },
    )
    info = BackendDetector._detect_opencode()
    assert info is not None
    assert info.version == 'opencode 2.4.0'
    assert info.models == ['openai/gpt-6', 'anthropic/claude-sonnet-4']
    assert info.models_source == 'cli'
    assert any('bulleted/annotated' in d for d in info.diagnostics)

    # JSON output schema drift
    _stub_commands(
        monkeypatch,
        {
            ('opencode', '--version'): (True, 'opencode 3.0.0'),
            ('opencode', 'models'): (
                True,
                json.dumps({
                    'data': [
                        {'provider': 'openai', 'id': 'gpt-6.2'},
                        {'id': 'openrouter/anthropic/claude-opus'},
                    ]
                }),
            ),
        },
    )
    info_json = BackendDetector._detect_opencode()
    assert info_json is not None
    assert info_json.models == ['openai/gpt-6.2', 'openrouter/anthropic/claude-opus']
    assert info_json.models_source == 'cli'
    assert any('JSON schema' in d for d in info_json.diagnostics)


def test_opencode_catalog_cache_handles_dict_body_and_list_provider_models(tmp_path, monkeypatch):
    import agent_mission_control.core.backend_detector as detector

    home = _isolate_home(tmp_path, monkeypatch)
    monkeypatch.setattr(detector.shutil, 'which', lambda name: '/bin/opencode' if name == 'opencode' else None)
    _stub_commands(
        monkeypatch,
        {
            ('opencode', '--version'): (True, 'opencode 2.4.0'),
            ('opencode', 'models'): (False, ''),
        },
    )

    db_dir = home / '.local' / 'share' / 'opencode'
    db_dir.mkdir(parents=True)
    conn = sqlite3.connect(str(db_dir / 'opencode.db'))
    conn.execute('CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT)')
    conn.execute(
        'INSERT INTO kv (key, value) VALUES (?, ?)',
        (
            'models.dev:catalog',
            json.dumps({
                'body': {
                    'openai': {
                        'models': [
                            {'id': 'gpt-6', 'status': 'active'},
                            {'id': 'gpt-old', 'deprecated': True},
                            {'bad': True},
                        ]
                    },
                    'anthropic': {'models': ['claude-opus-4']},
                }
            }),
        ),
    )
    conn.commit()
    conn.close()

    info = BackendDetector._detect_opencode()
    assert info is not None
    assert info.models == ['openai/gpt-6', 'anthropic/claude-opus-4']
    assert info.models_source == 'catalog_cache'
    joined = ' | '.join(info.diagnostics)
    assert 'inline JSON body' in joined
    assert 'list-shaped' in joined


def test_copilot_detects_standalone_cli_fallback_with_diagnostic(monkeypatch):
    import agent_mission_control.core.backend_detector as detector

    monkeypatch.setattr(
        detector.shutil,
        'which',
        lambda name: '/usr/local/bin/copilot' if name == 'copilot' else None,
    )
    _stub_commands(monkeypatch, {('copilot', '--version'): (True, 'copilot 1.4.2')})

    backends = BackendDetector.detect_all()
    assert len(backends) == 1
    info = backends[0]
    assert info.name == 'copilot'
    assert info.command == 'copilot'
    assert info.version == 'copilot 1.4.2'
    assert any('standalone' in d for d in info.diagnostics)


# ── 2. Detector Caching, Invalidation, and Cross-Test Isolation ──────────────


def test_detector_caches_subprocess_probes_and_respects_force_refresh_and_clear(tmp_path, monkeypatch):
    import agent_mission_control.core.backend_detector as detector

    BackendDetector.clear_cache()
    _isolate_home(tmp_path, monkeypatch)
    monkeypatch.setattr(detector.shutil, 'which', lambda name: '/usr/bin/claude' if name == 'claude' else None)

    calls: list[tuple[str, ...]] = []
    version_counter = [1]

    def counting_run(cmd, timeout=5):
        calls.append(tuple(cmd))
        if cmd[:2] == ['claude', '--version']:
            return True, f'2.0.{version_counter[0]} (Claude Code)'
        if cmd[:2] == ['claude', '--help']:
            return True, '  --effort <level> (low, medium, high)\n'
        return False, ''

    monkeypatch.setattr(BackendDetector, '_run_command', staticmethod(counting_run))

    # First call invokes --version and --help once each.
    info1 = BackendDetector.detect_backend('claude-code')
    assert info1 is not None
    assert info1.version == '2.0.1 (Claude Code)'
    assert len(calls) == 2

    # Mutating returned lists must never corrupt cached state.
    info1.reasoning_levels.append('mutated')

    # Second call hits cache — zero extra subprocess calls!
    version_counter[0] = 2
    info2 = BackendDetector.detect_backend('claude-code')
    assert info2 is not None
    assert info2.version == '2.0.1 (Claude Code)'
    assert info2.reasoning_levels == ['low', 'medium', 'high']
    assert len(calls) == 2

    # force_refresh=True bypasses cache and updates cached value.
    info3 = BackendDetector.detect_backend('claude-code', force_refresh=True)
    assert info3 is not None
    assert info3.version == '2.0.2 (Claude Code)'
    assert len(calls) == 4

    # Subsequent default call sees refreshed cached value without re-probing.
    version_counter[0] = 3
    info4 = BackendDetector.detect_backend('claude-code')
    assert info4 is not None
    assert info4.version == '2.0.2 (Claude Code)'
    assert len(calls) == 4

    # clear_cache() invalidates everything cleanly.
    BackendDetector.clear_cache()
    assert BackendDetector.cache_size() == 0
    info5 = BackendDetector.detect_backend('claude-code')
    assert info5 is not None
    assert info5.version == '2.0.3 (Claude Code)'
    assert len(calls) == 6


def test_detector_cache_invalidates_on_executable_mtime_change(tmp_path, monkeypatch):
    BackendDetector.clear_cache()
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    is_win = sys.platform == 'win32'
    fake_claude = bin_dir / ('claude.cmd' if is_win else 'claude')
    fake_claude.write_text(
        '@echo off\r\necho 1.0.0\r\n' if is_win else '#!/bin/sh\necho "1.0.0"\n',
        encoding='utf-8',
    )
    if not is_win:
        fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ.get("PATH", "")}')

    calls: list[tuple[str, ...]] = []
    version_tag = ['v1']

    def counting_run(cmd, timeout=5):
        calls.append(tuple(cmd))
        if cmd[:2] == ['claude', '--version']:
            return True, version_tag[0]
        return True, '  --effort (low, high)\n'

    monkeypatch.setattr(BackendDetector, '_run_command', staticmethod(counting_run))

    first = BackendDetector.detect_backend('claude-code')
    assert first is not None and first.version == 'v1'
    assert len(calls) == 2

    # Cache hit before mtime changes.
    second = BackendDetector.detect_backend('claude-code')
    assert second is not None and second.version == 'v1'
    assert len(calls) == 2

    # Simulate CLI binary upgrade: change content & bump mtime explicitly.
    version_tag[0] = 'v2'
    fake_claude.write_text(
        '@echo off\r\necho 2.0.0-upgraded\r\n' if is_win else '#!/bin/sh\necho "2.0.0-upgraded"\n',
        encoding='utf-8',
    )
    st = fake_claude.stat()
    os.utime(fake_claude, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

    third = BackendDetector.detect_backend('claude-code')
    assert third is not None and third.version == 'v2'
    assert len(calls) == 4


def test_detector_cache_never_caches_subprocess_timeouts(tmp_path, monkeypatch):
    import agent_mission_control.core.backend_detector as detector

    BackendDetector.clear_cache()
    _isolate_home(tmp_path, monkeypatch)
    monkeypatch.setattr(detector.shutil, 'which', lambda name: '/bin/codex' if name == 'codex' else None)

    attempts = [0]

    def fake_subprocess_run(*_args, **_kwargs):
        attempts[0] += 1
        if attempts[0] == 1:
            raise subprocess.TimeoutExpired(cmd=['codex', '--version'], timeout=5)
        return subprocess.CompletedProcess(args=['codex', '--version'], returncode=0, stdout='codex 1.0.0\n', stderr='')

    monkeypatch.setattr(detector.subprocess, 'run', fake_subprocess_run)

    # First attempt times out -> returns None and MUST NOT cache the timeout.
    assert BackendDetector.detect_backend('codex') is None
    assert attempts[0] == 1

    # Immediate retry succeeds!
    info = BackendDetector.detect_backend('codex')
    assert info is not None
    assert info.version == 'codex 1.0.0'
    assert attempts[0] == 2


def test_detector_cache_isolates_monkeypatched_subprocess_run_across_tests(tmp_path, monkeypatch):
    """Changing subprocess.run without calling clear_cache() must never return stale cached data."""
    import agent_mission_control.core.backend_detector as detector

    BackendDetector.clear_cache()
    _isolate_home(tmp_path, monkeypatch)
    monkeypatch.setattr(detector.shutil, 'which', lambda name: '/bin/codex' if name == 'codex' else None)

    def stub_one(*_args, **_kwargs):
        return subprocess.CompletedProcess(args=['codex', '--version'], returncode=0, stdout='codex 1.0.0\n', stderr='')

    def stub_two(*_args, **_kwargs):
        return subprocess.CompletedProcess(args=['codex', '--version'], returncode=0, stdout='codex 2.0.0\n', stderr='')

    monkeypatch.setattr(detector.subprocess, 'run', stub_one)
    info1 = BackendDetector.detect_backend('codex')
    assert info1 is not None and info1.version == 'codex 1.0.0'

    # Simulate a second test monkeypatching subprocess.run with identical PATH/HOME/which
    # and WITHOUT calling BackendDetector.clear_cache().
    monkeypatch.setattr(detector.subprocess, 'run', stub_two)
    info2 = BackendDetector.detect_backend('codex')
    assert info2 is not None and info2.version == 'codex 2.0.0'


# ── 3. Direct API Adapter Hardening ──────────────────────────────────────────


_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _patch_httpx_transport(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        direct_api_module.httpx,
        'AsyncClient',
        lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
    )


@pytest.mark.parametrize('transient_status', [429, 502, 503, 504])
def test_direct_api_retries_transient_statuses_and_succeeds(monkeypatch, transient_status):
    attempts = [0]

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts[0] += 1
        if attempts[0] < 3:
            return httpx.Response(
                transient_status,
                headers={'Retry-After': '0'},
                json={'error': {'message': 'temporarily overloaded'}},
            )
        return httpx.Response(
            200,
            content=b'data: {"type":"response.output_text.delta","delta":"OK"}\n\ndata: [DONE]\n\n',
        )

    _patch_httpx_transport(monkeypatch, handler)
    adapter = DirectAPIAdapter(DirectAPIConfig(
        base_url='https://api.example.test',
        api_key='sk-test-secret-12345',
        model='gpt-6',
        wire_api='responses',
        timeout=5.0,
        max_retries=3,
        retry_base_delay=0.005,
        retry_max_delay=0.05,
    ))
    assert adapter.call_llm('hello') == 'OK'
    assert attempts[0] == 3


@pytest.mark.parametrize('fatal_status,expected_category', [
    (400, 'bad_request'),
    (401, 'auth_expired'),
    (403, 'auth_expired'),
    (404, 'bad_request'),
    (422, 'bad_request'),
])
def test_direct_api_never_retries_non_retryable_4xx(monkeypatch, fatal_status, expected_category):
    attempts = [0]

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts[0] += 1
        return httpx.Response(fatal_status, json={'error': {'message': f'status {fatal_status}'}})

    _patch_httpx_transport(monkeypatch, handler)
    adapter = DirectAPIAdapter(DirectAPIConfig(
        base_url='https://api.example.test',
        api_key='sk-test-secret-99999',
        model='gpt-6',
        wire_api='chat',
        timeout=5.0,
        max_retries=3,
        retry_base_delay=0.005,
        retry_max_delay=0.05,
    ))
    with pytest.raises(DirectAPIError) as exc_info:
        adapter.call_llm('hello')
    assert attempts[0] == 1
    assert exc_info.value.status_code == fatal_status
    assert exc_info.value.category == expected_category
    assert exc_info.value.retryable is False


def test_direct_api_retries_pre_commit_network_error_but_never_post_partial_stream(monkeypatch):
    # Case A: Pre-commit ConnectError retries and succeeds.
    pre_attempts = [0]

    def pre_commit_handler(request: httpx.Request) -> httpx.Response:
        pre_attempts[0] += 1
        if pre_attempts[0] == 1:
            raise httpx.ConnectError('connection reset before response', request=request)
        return httpx.Response(
            200,
            content=b'data: {"choices":[{"delta":{"content":"recovered"}}]}\n\ndata: [DONE]\n\n',
        )

    _patch_httpx_transport(monkeypatch, pre_commit_handler)
    cfg = DirectAPIConfig(
        base_url='https://api.example.test',
        api_key='sk-test-secret-abc',
        model='gpt-6',
        wire_api='chat',
        timeout=5.0,
        max_retries=3,
        retry_base_delay=0.005,
        retry_max_delay=0.02,
    )
    assert DirectAPIAdapter(cfg).call_llm('hi') == 'recovered'
    assert pre_attempts[0] == 2

    # Case B: Failure AFTER partial stream bytes committed MUST NOT retry!
    class _PartialThenCrashStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
            raise httpx.ReadError('connection dropped mid-stream')

        async def aclose(self):
            pass

    post_attempts = [0]

    def post_commit_handler(_request: httpx.Request) -> httpx.Response:
        post_attempts[0] += 1
        return httpx.Response(200, stream=_PartialThenCrashStream())

    _patch_httpx_transport(monkeypatch, post_commit_handler)
    with pytest.raises(DirectAPIError) as exc_info:
        DirectAPIAdapter(cfg).call_llm('hi')
    assert post_attempts[0] == 1
    assert exc_info.value.category == 'stream_error'
    assert exc_info.value.retryable is False


def test_direct_api_retry_after_cap_and_timeout_budget(monkeypatch):
    # Verify Retry-After is capped at retry_max_delay (both numeric and HTTP-date).
    recorded_sleeps: list[float] = []

    async def fake_sleep(delay: float):
        recorded_sleeps.append(delay)

    monkeypatch.setattr(direct_api_module.asyncio, 'sleep', fake_sleep)

    attempts = [0]
    future_http_date = email.utils.format_datetime(datetime.now(timezone.utc) + timedelta(seconds=600))

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts[0] += 1
        if attempts[0] == 1:
            return httpx.Response(429, headers={'Retry-After': '9999'}, text='slow down')
        if attempts[0] == 2:
            return httpx.Response(503, headers={'Retry-After': future_http_date}, text='busy')
        return httpx.Response(
            200,
            content=b'data: {"type":"response.output_text.delta","delta":"done"}\n\ndata: [DONE]\n\n',
        )

    _patch_httpx_transport(monkeypatch, handler)
    adapter = DirectAPIAdapter(DirectAPIConfig(
        base_url='https://api.example.test',
        api_key='sk-test-secret-cap',
        model='gpt-6',
        wire_api='responses',
        timeout=30.0,
        max_retries=3,
        retry_base_delay=0.1,
        retry_max_delay=1.5,
    ))
    assert adapter.call_llm('hi') == 'done'
    assert len(recorded_sleeps) == 2
    assert all(0 < d <= 1.5 for d in recorded_sleeps)

    # Verify Retry-After exceeding remaining timeout fails promptly without sleeping.
    monkeypatch.undo()
    budget_attempts = [0]

    def budget_handler(_request: httpx.Request) -> httpx.Response:
        budget_attempts[0] += 1
        return httpx.Response(429, headers={'Retry-After': '5'}, text='rate limited')

    _patch_httpx_transport(monkeypatch, budget_handler)
    tight_adapter = DirectAPIAdapter(DirectAPIConfig(
        base_url='https://api.example.test',
        api_key='sk-test-secret-budget',
        model='gpt-6',
        wire_api='responses',
        timeout=0.3,
        max_retries=3,
        retry_base_delay=0.1,
        retry_max_delay=5.0,
    ))
    started = time.monotonic()
    with pytest.raises(DirectAPIError) as exc_info:
        tight_adapter.call_llm('hi')
    elapsed = time.monotonic() - started
    assert budget_attempts[0] == 1
    assert elapsed < 0.25
    assert exc_info.value.status_code == 429


def test_direct_api_respects_asyncio_cancellation(monkeypatch):
    attempts = [0]

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts[0] += 1
        return httpx.Response(503, headers={'Retry-After': '5'}, text='busy')

    _patch_httpx_transport(monkeypatch, handler)
    adapter = DirectAPIAdapter(DirectAPIConfig(
        base_url='https://api.example.test',
        api_key='sk-test-cancel',
        model='gpt-6',
        wire_api='chat',
        timeout=30.0,
        max_retries=3,
        retry_base_delay=2.0,
        retry_max_delay=10.0,
    ))

    async def run_and_cancel():
        task = asyncio.create_task(adapter.async_call_llm('hi'))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run_and_cancel())
    assert attempts[0] == 1


def test_direct_api_never_leaks_secrets_in_errors_repr_or_logs(monkeypatch, caplog):
    api_key = 'sk-super-secret-value-XYZ987'
    custom_key = 'custom-token-SECRET456'
    proxy_user = 'aliceproxy'
    proxy_pass = 'p4ssw0rdSecret!'
    monkeypatch.setenv('HTTPS_PROXY', f'http://{proxy_user}:{proxy_pass}@proxy.internal:8080')

    cfg = DirectAPIConfig(
        base_url=f'https://urluser:urlpass123@api.example.test/v1?api_key={api_key}',
        api_key=api_key,
        model='gpt-6',
        wire_api='chat',
        timeout=5.0,
        max_retries=1,
        retry_base_delay=0.005,
        retry_max_delay=0.01,
        headers={'X-Api-Key': custom_key, 'X-Safe-Header': 'visible'},
    )

    # 1. Config repr must mask api_key, sensitive headers, URL credentials,
    # AND custom non-sk- keys echoed inside non-sensitive header values.
    cfg_repr = repr(cfg)
    for secret in (api_key, custom_key, 'urluser', 'urlpass123'):
        assert secret not in cfg_repr
    assert 'visible' in cfg_repr

    opaque_key = 'opaque-company-key-774411'
    cfg_opaque = DirectAPIConfig(
        base_url='https://api.example.test',
        api_key=opaque_key,
        model='gpt-6',
        headers={'X-Debug-Note': f'using {opaque_key} for diagnostics'},
    )
    assert opaque_key not in repr(cfg_opaque)
    assert '[REDACTED]' in repr(cfg_opaque)

    # 2. HTTP 401 echoing auth header + api_key + custom header must redact all of them.
    def auth_error_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            text=(
                f'Authorization: Bearer {api_key} rejected; '
                f'X-Api-Key={custom_key}; proxy=http://{proxy_user}:{proxy_pass}@proxy.internal:8080'
            ),
        )

    _patch_httpx_transport(monkeypatch, auth_error_handler)
    with pytest.raises(DirectAPIError) as exc_info:
        DirectAPIAdapter(cfg).call_llm('prompt')
    err_str = str(exc_info.value)
    err_dict_str = json.dumps(exc_info.value.to_error_dict())
    for secret in (api_key, custom_key, proxy_user, proxy_pass, 'urlpass123'):
        assert secret not in err_str
        assert secret not in err_dict_str
    assert exc_info.value.__cause__ is None

    # 3. ProxyError 407 is non-retryable auth_expired and redacts credentials.
    proxy_407_attempts = [0]

    def proxy_error_handler(request: httpx.Request) -> httpx.Response:
        proxy_407_attempts[0] += 1
        raise httpx.ProxyError(
            f'407 failed via http://{proxy_user}:{proxy_pass}@proxy.internal:8080 with Bearer {api_key}',
            request=request,
        )

    _patch_httpx_transport(monkeypatch, proxy_error_handler)
    with pytest.raises(DirectAPIError) as proxy_exc:
        DirectAPIAdapter(cfg).call_llm('prompt')
    assert proxy_407_attempts[0] == 1
    assert proxy_exc.value.category == 'auth_expired'
    assert proxy_exc.value.retryable is False
    for secret in (api_key, custom_key, proxy_user, proxy_pass):
        assert secret not in str(proxy_exc.value)

    # 4. Retryable ConnectError carrying proxy credentials + stripped Bearer token
    # must redact secrets in BOTH retry warning logs and final error.
    def connect_error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            f'connect failed via http://{proxy_user}:{proxy_pass}@proxy.internal:8080 token={custom_key}',
            request=request,
        )

    _patch_httpx_transport(monkeypatch, connect_error_handler)
    with caplog.at_level(logging.WARNING, logger=direct_api_module.__name__):
        with pytest.raises(DirectAPIError) as net_exc:
            DirectAPIAdapter(cfg).call_llm('prompt')
    combined_logs = '\n'.join(rec.getMessage() for rec in caplog.records)
    assert combined_logs  # retry warning was logged
    for secret in (api_key, custom_key, proxy_user, proxy_pass):
        assert secret not in str(net_exc.value)
        assert secret not in combined_logs


def test_direct_api_sse_chunked_multibyte_utf8_comments_malformed_and_fallback(monkeypatch):
    # Split multibyte UTF-8 ("中文🚀") byte-by-byte across chunks, mix comments,
    # no-space `data:`, malformed JSON, non-dict JSON, and `\r\n` split across chunks.
    raw_stream = (
        ': ping\r\n'
        ': keepalive\n'
        'data:{"type":"response.output_text.delta","delta":"中文"}\r\n'
        'data: {corrupted json frame\n'
        'data: {"type":"response.output_text.delta","delta":"🚀"}\n'
        'data: [1, 2, 3]\n'
        'data: null\n'
        'data: {"type":"response.output_text.delta","delta":null}\n'
        'data: {"type":"response.output_text.delta",\n'
        'data:  "delta":"完成"}\n\n'
        'data: {"type":"response.output_text.done","text":"SHOULD_NOT_DUPLICATE"}\n\n'
        'data: [DONE]\n\n'
    ).encode('utf-8')

    class _ByteByByteStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for idx in range(0, len(raw_stream), 1):
                yield raw_stream[idx : idx + 1]

        async def aclose(self):
            pass

    _patch_httpx_transport(monkeypatch, lambda _req: httpx.Response(200, stream=_ByteByByteStream()))
    adapter = DirectAPIAdapter(DirectAPIConfig(
        base_url='https://api.example.test',
        api_key='sk-utf8',
        model='gpt-6',
        wire_api='responses',
        timeout=5.0,
    ))
    result = adapter.call_llm('prompt')
    assert result == '中文🚀完成'
    assert '\ufffd' not in result


def test_direct_api_sse_oversized_line_rejected_but_large_multiline_chunk_allowed(monkeypatch):
    # 1. Single oversized line > max_sse_line_bytes raises DirectAPIError.
    huge_line = b'data: {"choices":[{"delta":{"content":"' + (b'A' * 3000) + b'"}}]}\n\n'
    _patch_httpx_transport(monkeypatch, lambda _req: httpx.Response(200, content=huge_line))
    adapter = DirectAPIAdapter(DirectAPIConfig(
        base_url='https://api.example.test',
        api_key='sk-limit',
        model='gpt-6',
        wire_api='chat',
        timeout=5.0,
        max_retries=2,
        max_sse_line_bytes=1024,
    ))
    with pytest.raises(DirectAPIError, match='maximum allowed size') as exc_info:
        adapter.call_llm('prompt')
    assert exc_info.value.category == 'stream_error'
    assert exc_info.value.retryable is False

    # 2. A single 4KB chunk containing many short 60-byte valid lines MUST succeed!
    short_frame = b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n'
    many_lines = short_frame * 80 + b'data: [DONE]\n\n'
    assert len(many_lines) > 1024
    _patch_httpx_transport(monkeypatch, lambda _req: httpx.Response(200, content=many_lines))
    assert adapter.call_llm('prompt') == 'x' * 80

    # 3. Repeated malformed non-JSON `data:` lines without blank separators must be
    # bounded in memory and CPU (no O(N^2) blowup) and raise DirectAPIError.
    malformed_flood = (b'data: {not-valid-json-payload-fragment\n' * 80) + b'data: [DONE]\n\n'
    _patch_httpx_transport(monkeypatch, lambda _req: httpx.Response(200, content=malformed_flood))
    with pytest.raises(DirectAPIError, match='maximum allowed') as flood_exc:
        adapter.call_llm('prompt')
    assert flood_exc.value.category == 'stream_error'
    assert flood_exc.value.retryable is False


def test_direct_api_sse_incomplete_and_terminal_error_events(monkeypatch):
    # Responses API terminal `response.failed` raises redacted DirectAPIError.
    failed_stream = (
        'data: {"type":"response.failed","response":{"error":{"message":"Auth Bearer sk-leak-1234567890 failed"}}}\n\n'
    ).encode('utf-8')
    _patch_httpx_transport(monkeypatch, lambda _req: httpx.Response(200, content=failed_stream))
    adapter = DirectAPIAdapter(DirectAPIConfig(
        base_url='https://api.example.test',
        api_key='sk-leak-1234567890',
        model='gpt-6',
        wire_api='responses',
        timeout=5.0,
    ))
    with pytest.raises(DirectAPIError) as exc_info:
        adapter.call_llm('prompt')
    assert 'sk-leak-1234567890' not in str(exc_info.value)
    assert exc_info.value.category == 'stream_error'

    # Responses API fallback from `response.completed` when no deltas were emitted.
    completed_only = (
        'data: {"type":"response.completed","response":{"output":[{"content":[{"type":"output_text","text":"final text"}]}]}}\n\n'
    ).encode('utf-8')
    _patch_httpx_transport(monkeypatch, lambda _req: httpx.Response(200, content=completed_only))
    assert adapter.call_llm('prompt') == 'final text'

    # Truncated EOF without [DONE] still preserves valid received deltas cleanly.
    truncated_eof = (
        'data: {"type":"response.output_text.delta","delta":"partial ok"}\n'
        'data: {"type":"response.output_text.delta","delta":"trun'
    ).encode('utf-8')
    _patch_httpx_transport(monkeypatch, lambda _req: httpx.Response(200, content=truncated_eof))
    assert adapter.call_llm('prompt') == 'partial ok'


# ── 4. CLI Adapter Hardening (Categorization, Truncation, Guards) ────────────


@pytest.mark.parametrize(
    'message,kwargs,expected_category',
    [
        ('Error: Invalid API key provided (HTTP 401)', {}, 'auth_expired'),
        ('Please log in with `gh auth login` first', {}, 'auth_expired'),
        ('Rate limit exceeded: too many requests', {}, 'rate_limited'),
        ('provider.quota: Limit Exhausted', {'status_code': 429}, 'rate_limited'),
        ('zsh: command not found: codex', {'exit_code': 127}, 'binary_missing'),
        ('error: unknown option `--full-auto`', {}, 'unsupported_flag'),
        ('model gpt-99 does not exist', {}, 'model_not_found'),
        ('request timed out after 30s', {'timed_out': True}, 'timeout'),
        ('operation interrupted by SIGTERM', {'cancelled': True}, 'cancelled'),
        ('ECONNREFUSED 127.0.0.1:443', {}, 'network'),
    ],
)
def test_cli_error_categorization_matrix(message, kwargs, expected_category):
    assert categorize_cli_error(message, **kwargs) == expected_category


@pytest.mark.parametrize('backend', ['codex', 'claude-code', 'opencode', 'copilot'])
def test_all_cli_adapters_handle_non_dict_json_redact_stderr_and_classify_failures(backend):
    adapter = get_adapter(backend)

    # Non-dict JSON lines must never raise AttributeError.
    for raw in ('[]', '123', '"hello"', 'null', 'true'):
        assert adapter.parse_stdout_line(raw) == []

    # Stderr redacts secrets, categorizes errors, and bounds huge lines safely.
    huge_stderr = f'Authorization: Bearer sk-secret-abcdef123456789 failed (HTTP 401): ' + ('X' * 6000)
    events = adapter.parse_stderr_line(huge_stderr)
    assert len(events) == 1
    assert 'sk-secret-abcdef123456789' not in events[0].payload['text']
    assert len(events[0].payload['text']) <= 4100
    assert events[0].payload['error_category'] == 'auth_expired'

    # Unified failure classifier handles timeout, cancellation, auth, and missing binary.
    t_diag = adapter.classify_failure(timed_out=True, stderr='timed out')
    assert t_diag['category'] == 'timeout' and t_diag['retryable'] is True
    c_diag = adapter.classify_failure(cancelled=True, exit_code=130)
    assert c_diag['category'] == 'cancelled' and c_diag['retryable'] is False
    a_diag = adapter.classify_failure(exit_code=1, stderr='401 unauthorized with Bearer sk-secret-99999999')
    assert a_diag['category'] == 'auth_expired' and a_diag['retryable'] is False
    assert 'sk-secret-99999999' not in a_diag['message']


def test_claude_and_copilot_adapters_enforce_command_guard_and_error_events():
    claude = get_adapter('claude-code')
    # Bash tool_use invoking blocked command is flagged as policy violation.
    ev_blocked = claude.parse_stdout_line(json.dumps({
        'type': 'assistant',
        'session_id': 's1',
        'message': {
            'content': [{
                'type': 'tool_use',
                'name': 'Bash',
                'input': {'command': 'FOO=1 /usr/bin/python3 -m pytest'},
            }]
        },
    }))
    assert len(ev_blocked) == 1
    assert ev_blocked[0].level == 'error'
    assert ev_blocked[0].payload['policy_violation'] is True

    # result with is_error=True emits agent.error (not review conclusion text).
    ev_err = claude.parse_stdout_line(json.dumps({
        'type': 'result',
        'is_error': True,
        'result': 'Authentication failed: invalid api key sk-ant-secret123456789',
    }))
    assert ev_err[0].kind == 'agent.error'
    assert ev_err[0].payload['error_category'] == 'auth_expired'
    assert 'sk-ant-secret123456789' not in ev_err[0].payload['error_message']

    # Copilot handles toolRequests even with empty content and flags blocked commands.
    copilot = get_adapter('copilot')
    ev_cp = copilot.parse_stdout_line(json.dumps({
        'type': 'assistant.message',
        'data': {
            'content': '',
            'toolRequests': [{
                'tool': {'name': 'shell'},
                'arguments': {'command': 'uv run pytest -q'},
            }],
        },
    }))
    assert len(ev_cp) == 1
    assert ev_cp[0].level == 'error'
    assert ev_cp[0].payload['policy_violation'] is True

    # Copilot tool_result with BLOCKED_MARKER is flagged.
    ev_cp_res = copilot.parse_stdout_line(json.dumps({
        'type': 'assistant.tool_result',
        'data': {'toolName': 'shell', 'result': BLOCKED_MARKER},
    }))
    assert ev_cp_res[0].level == 'error'
    assert ev_cp_res[0].payload['policy_violation'] is True


def test_codex_adapter_handles_malformed_usage_and_cancelled_command():
    codex = get_adapter('codex')
    ev_usage = codex.parse_stdout_line(json.dumps({
        'type': 'turn.completed',
        'usage': {'input_tokens': 'not-an-int', 'output_tokens': True},
    }))
    assert ev_usage[0].payload['token_total'] == 0

    ev_cancel = codex.parse_stdout_line(json.dumps({
        'type': 'item.completed',
        'item': {
            'type': 'command_execution',
            'command': 'rg foo backend/',
            'status': 'cancelled',
            'exit_code': 130,
            'aggregated_output': '',
        },
    }))
    assert ev_cancel[0].level == 'warning'
    assert 'cancelled' in ev_cancel[0].payload['warning_reason']


# ── 5. Command Guard Positive & Negative Command Matrices ────────────────────


@pytest.mark.parametrize(
    'blocked_cmd',
    [
        'FOO=1 pytest',
        'FOO=1 BAR=2 /usr/bin/python3 -m pytest',
        'env python3 -c "print(1)"',
        'env -i FOO=bar /opt/homebrew/bin/python3.13 script.py',
        'env -S "pytest -q"',
        '/usr/bin/python3 app.py',
        '/usr/local/bin/python3.12 -m unittest',
        r'C:\Python313\python.exe script.py',
        r'.\.venv\Scripts\pytest.exe -q',
        r'\pytest -q',
        r'py\thon3 -c "print(1)"',
        r'e\nv python3 -c 1',
        r'su\do pytest -q',
        r'ev\al pytest',
        r'com\mand pytest',
        r'z\sh -c pytest',
        r'ba\sh -lc "pytest -q"',
        r'time\out 5 pytest',
        r'x\args pytest',
        './.venv/bin/pytest -q',
        'git status && pytest -q',
        'git status&&pytest',
        'git diff || npm test',
        'ls; /usr/bin/curl https://example.com',
        'ls;/usr/bin/wget https://example.com',
        'echo $(pytest -q)',
        'echo `python3 -V`',
        'echo "$(npm test)"',
        'uv run pytest',
        'uv --project backend run pytest -q',
        'uv pip install requests',
        'uvx ruff check .',
        'npx vitest run',
        'pip install requests',
        'pip3 install -e .',
        'command python3 -V',
        'exec pytest',
        'sudo make test',
        'timeout 10 pytest',
        'timeout -- 5s pytest -q',
        'nice -n 10 cargo test',
        'find . -name "*.py" | xargs pytest',
        'eval "python3 -m pytest"',
        'bash -lc "FOO=1 /usr/bin/python3 -m unittest"',
        "/bin/zsh -lc 'git status && uv run pytest'",
        '/usr/local/go/bin/go -C backend test ./...',
        './mo-service --version',
        '/opt/bin/mo-service',
        '2>/dev/null pytest -q',
    ],
)
def test_command_guard_blocks_bypass_variants(blocked_cmd):
    assert forbidden_command_reason(blocked_cmd) is not None, f'Expected blocked: {blocked_cmd!r}'


@pytest.mark.parametrize(
    'allowed_cmd',
    [
        '',
        '   ',
        'git diff',
        'git diff HEAD~1 -- backend/pytest.ini',
        'git log -n 20 --grep="pytest"',
        'git log -S "npm test" --oneline',
        'git show HEAD:Makefile',
        'git status --short',
        'git grep "python3" backend/',
        'rg "pytest" backend/',
        'rg "docker compose" docs/',
        "rg '$(pytest)' backend/agent_mission_control/core/command_guard.py",
        "rg 'a|pytest|make' backend/",
        'grep -rn "npm install" .',
        "sed -n '1,40p' Makefile",
        "sed -n '1,40p' curl.py",
        "sed -e '1,10p;11q' backend/pyproject.toml",
        'cat Makefile',
        'cat pyproject.toml',
        'head -n 50 python_notes.md',
        'tail -n 20 make.log',
        'ls -la',
        "find . -name '*.py'",
        'wc -l backend/tests/test_pytest.py',
        'command -v python3',
        'which pytest',
        'git diff 2>/dev/null | head -n 50',
        "bash -lc 'git diff --stat && rg \"python3\" backend/ && sed -n 1,20p app.py'",
        "FOO='$(pytest)' git status",
        'git diff --name-only | xargs rg "TODO"',
    ],
)
def test_command_guard_zero_false_positives_on_static_read_commands(allowed_cmd):
    assert forbidden_command_reason(allowed_cmd) is None, f'False positive on: {allowed_cmd!r}'


# ── 6. Reviewer Selection Aliases & Robustness ───────────────────────────────


def test_reviewer_selection_extended_aliases_and_dirty_installed_list():
    assert normalize_agent_name('open_code') == 'opencode'
    assert normalize_agent_name('gh_copilot') == 'copilot'
    assert normalize_agent_name('github_copilot') == 'copilot'
    assert normalize_agent_name('claude-cli') == 'claude-code'
    assert normalize_agent_name('openai-codex') == 'codex'

    sel = select_reviewer_backend(
        exclude='openai-codex',
        installed=['', 'CODEX', 'claude_cli', 'open_code', 'claude-code'],
    )
    assert sel.backend == 'claude-code'
    assert sel.reason == 'cross_agent_excluding_codex'


def test_redact_secrets_helper_masks_multiple_credential_types():
    raw = (
        'GET https://user:secretpass@api.example.test/v1?api_key=abc123 '
        'Authorization: Bearer my-bearer-token ghp_1234567890abcdef'
    )
    cleaned = redact_secrets(raw, secrets=['my-bearer-token'])
    for secret in ('user', 'secretpass', 'abc123', 'my-bearer-token', 'ghp_1234567890abcdef'):
        assert secret not in cleaned
