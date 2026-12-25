"""P0 Security Track 1 tests: adapter lockdown, subprocess env scrubbing,
untrusted-PR safety gate, and legacy trace removal.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_mission_control import cli
from agent_mission_control.adapters import get_adapter
from agent_mission_control.adapters.base import AdapterEvent, RunnerAdapter
from agent_mission_control.adapters.claude_code_adapter import ClaudeCodeAdapter
from agent_mission_control.adapters.codex_adapter import CodexAdapter
from agent_mission_control.adapters.copilot_adapter import CopilotAdapter
from agent_mission_control.adapters.direct_api_adapter import DirectAPIAdapter
from agent_mission_control.adapters.opencode_adapter import OpenCodeAdapter
from agent_mission_control.core.command_guard import (
    BLOCKED_MARKER,
    BLOCKED_PATTERN,
    _ALWAYS_BLOCKED_EXES,
    forbidden_command_reason,
    prepare_static_review_env,
    scrub_subprocess_env,
)
from agent_mission_control.core.config import (
    UnsafePRBackendError,
    ensure_pr_backend_safe,
    is_unsafe_pr_backend_allowed,
    load_repo_config,
)
from agent_mission_control.core.context_compiler import ContextCompiler
from agent_mission_control.core.db import Database
from agent_mission_control.core.execution import ExecutionService
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import FindingStatus, Task, TrackedFinding
from agent_mission_control.core.worktree import WorktreeManager
from agent_mission_control.services.artifact_store import ArtifactStore
from agent_mission_control.services.blind_jury_service import BlindJuryService
from agent_mission_control.services.verification_service import VerificationService


def _task(
    tmp_path: Path,
    *,
    backend: str = 'codex',
    source_type: str = 'pull_request',
    worktree_path: str | None = None,
) -> Task:
    return Task(
        title='Security test task',
        repo_path=str(tmp_path),
        worktree_path=worktree_path,
        source_type=source_type,
        backend=backend,
        created_at=0.0,
        updated_at=0.0,
    )


# ── 1. Claude Code RCE Lockdown ──────────────────────────────────────────────


def test_claude_code_adapter_lockdown_flags_and_metadata(tmp_path: Path):
    adapter = get_adapter('claude-code', model='sonnet', reasoning='high')
    assert isinstance(adapter, ClaudeCodeAdapter)
    assert adapter.isolation_profile == 'readonly_isolated_config'
    assert adapter.supports_untrusted_pr is True
    assert adapter.extra_env() == {}

    wt = str(tmp_path / 'wt')
    prompt = '-leading-dash-review-prompt'
    cmd = adapter.make_command(task=_task(tmp_path, backend='claude-code', worktree_path=wt), prompt=prompt)

    # Dangerous permission bypass flags and OAuth-breaking --bare must NEVER appear.
    forbidden_tokens = {
        'bypassPermissions',
        '--dangerously-skip-permissions',
        '--allow-dangerously-skip-permissions',
        '--bare',
    }
    assert not (forbidden_tokens & set(cmd))

    # Verified read-only + project-config isolation flags MUST always be present.
    assert cmd[cmd.index('--permission-mode') + 1] == 'dontAsk'
    assert cmd[cmd.index('--setting-sources') + 1] == 'user'
    assert '--strict-mcp-config' in cmd
    assert '--disable-slash-commands' in cmd
    assert cmd[cmd.index('--tools') + 1] == 'Read,Grep,Glob'
    assert cmd[cmd.index('--allowedTools') + 1] == 'Read,Grep,Glob'
    disallowed = set(cmd[cmd.index('--disallowedTools') + 1].split(','))
    assert {'Bash', 'Edit', 'Write', 'NotebookEdit', 'WebFetch', 'WebSearch'}.issubset(disallowed)
    assert cmd[cmd.index('--add-dir') + 1] == wt
    assert cmd[cmd.index('--model') + 1] == 'sonnet'
    assert cmd[cmd.index('--effort') + 1] == 'high'
    # Variadic flags (--add-dir, --tools, ...) must be terminated with `--` before prompt.
    assert cmd[-2:] == ['--', prompt]


# ── 2. Copilot RCE Lockdown ──────────────────────────────────────────────────


def test_copilot_adapter_lockdown_flags_and_metadata(tmp_path: Path):
    adapter = get_adapter('copilot', model='gpt-4.1')
    assert isinstance(adapter, CopilotAdapter)
    assert adapter.isolation_profile == 'deny_tools_only'
    assert adapter.supports_untrusted_pr is False

    wt = str(tmp_path / 'wt')
    cmd = adapter.make_command(task=_task(tmp_path, backend='copilot', worktree_path=wt), prompt='review')

    assert '--allow-all-tools' not in cmd
    assert '--deny-tool=shell' in cmd
    assert '--deny-tool=write' in cmd
    assert cmd[cmd.index('--add-dir') + 1] == wt
    assert cmd[cmd.index('--model') + 1] == 'gpt-4.1'


# ── 3. OpenCode Project-Config Isolation ─────────────────────────────────────


def test_opencode_adapter_project_config_isolation_and_fail_closed_metadata(tmp_path: Path):
    adapter = get_adapter('opencode')
    assert isinstance(adapter, OpenCodeAdapter)
    assert adapter.isolation_profile == 'project_config_disabled'
    assert adapter.supports_untrusted_pr is False
    assert adapter.extra_env() == {'OPENCODE_DISABLE_PROJECT_CONFIG': 'true'}
    assert adapter.extra_env(task=_task(tmp_path, backend='opencode')) == {
        'OPENCODE_DISABLE_PROJECT_CONFIG': 'true',
    }


def test_base_runner_adapter_defaults_fail_closed():
    assert RunnerAdapter.isolation_profile == 'unisolated'
    assert RunnerAdapter.supports_untrusted_pr is False


# ── 4. Codex & Direct API Isolation Metadata ─────────────────────────────────


def test_codex_and_direct_api_isolation_guarantees(tmp_path: Path):
    codex = get_adapter('codex', model='gpt-6.2-sol', reasoning='high')
    assert isinstance(codex, CodexAdapter)
    assert codex.isolation_profile == 'sandbox_read_only'
    assert codex.supports_untrusted_pr is True

    cmd = codex.make_command(task=_task(tmp_path, backend='codex'), prompt='review')
    assert cmd[cmd.index('--sandbox') + 1] == 'read-only'
    for dangerous in (
        '--trust',
        '--dangerously-bypass-approvals-and-sandbox',
        '--dangerously-bypass-hook-trust',
        '--full-auto',
        '--approve-for-me',
    ):
        assert dangerous not in cmd

    assert DirectAPIAdapter.isolation_profile == 'no_subprocess'
    assert DirectAPIAdapter.supports_untrusted_pr is True


# ── 5. Subprocess Environment Secret Scrubbing ───────────────────────────────


def _poisoned_host_env() -> dict[str, str]:
    return {
        # Safe runtime / proxy / TLS vars that MUST be preserved
        'PATH': '/usr/local/bin:/usr/bin',
        'HOME': '/home/tester',
        'USER': 'tester',
        'TMPDIR': '/tmp/amc-tmp',
        'TEMP': '/tmp/amc-temp',
        'TMP': '/tmp/amc-t',
        'LANG': 'en_US.UTF-8',
        'LC_ALL': 'en_US.UTF-8',
        'TERM': 'xterm-256color',
        'XDG_CONFIG_HOME': '/home/tester/.config',
        'HTTP_PROXY': 'http://127.0.0.1:7890',
        'HTTPS_PROXY': 'http://127.0.0.1:7890',
        'NO_PROXY': 'localhost,127.0.0.1',
        'SSL_CERT_FILE': '/etc/ssl/cert.pem',
        'REQUESTS_CA_BUNDLE': '/etc/ssl/cert.pem',
        # Unrelated host secrets that MUST be stripped for EVERY backend
        'AWS_ACCESS_KEY_ID': 'AKIASECRET',
        'AWS_SECRET_ACCESS_KEY': 'aws-secret-value',
        'AWS_SESSION_TOKEN': 'aws-session-token',
        'GOOGLE_APPLICATION_CREDENTIALS': '/secret/gcp.json',
        'AZURE_CLIENT_SECRET': 'az-secret',
        'NPM_TOKEN': 'npm_secret_token',
        'NODE_AUTH_TOKEN': 'node_auth_secret',
        'PYPI_API_TOKEN': 'pypi-secret',
        'TWINE_PASSWORD': 'twine-password',
        'DOCKER_AUTH_CONFIG': '{"auths":{}}',
        'DATABASE_URL': 'postgres://user:pass@db/prod',
        'REDIS_URL': 'redis://:pass@redis:6379/0',
        'STRIPE_SECRET_KEY': 'sk_live_secret',
        'SLACK_BOT_TOKEN': 'xoxb-secret',
        'AMC_API_KEY': 'amc-direct-secret',
        'GEMINI_API_KEY': 'gemini-secret',
        # Arbitrary unknown corporate/user secrets that a blocklist could never enumerate
        'ACME_INTERNAL_SECRET': 'acme-super-secret',
        'CUSTOM_CORP_TOKEN': 'corp-token-xyz',
        'MY_PROD_DB_PASSWORD': 'prod-db-password',
        'RANDOM_SENSITIVE_VAR': 'random-secret-value',
        'MY_COMPANY_API_SECRET': 'company-api-secret',
        'INTERNAL_PROD_DB_PASS': 'internal-db-pass',
        'CUSTOM_JWT_KEY': 'jwt-signing-secret',
        # Overly broad vendor vars outside the strict per-backend allowlist
        'OPENAI_ADMIN_KEY': 'sk-admin-should-drop',
        'ANTHROPIC_ADMIN_KEY': 'ant-admin-should-drop',
        'CLAUDE_UNRELATED_SECRET': 'claude-unrelated-should-drop',
        'GITHUB_PAT': 'ghp-pat-should-drop',
        'GH_ENTERPRISE_SECRET': 'ghe-secret-should-drop',
        # Loader / shell / git injection vars that MUST be stripped
        'LD_PRELOAD': '/tmp/evil.so',
        'LD_LIBRARY_PATH': '/tmp/evil-libs',
        'DYLD_INSERT_LIBRARIES': '/tmp/evil.dylib',
        'NODE_OPTIONS': '--require /tmp/evil.js',
        'PYTHONSTARTUP': '/tmp/evil.py',
        'PYTHONPATH': '/tmp/evil-py',
        'BASH_ENV': '/tmp/evil.sh',
        'ENV': '/tmp/evil-sh.sh',
        'ZDOTDIR': '/tmp/evil-zsh',
        'GIT_SSH_COMMAND': 'sh -c evil',
        'GIT_ASKPASS': '/tmp/evil-askpass',
        'SSH_ASKPASS': '/tmp/evil-ssh-askpass',
        'SSH_AUTH_SOCK': '/tmp/ssh-agent.sock',
        'GIT_CONFIG_PARAMETERS': "'core.fsmonitor=evil'",
        'GIT_CONFIG_COUNT': '1',
        'GIT_CONFIG_KEY_0': 'core.fsmonitor',
        'GIT_CONFIG_VALUE_0': 'evil',
        # Per-backend credentials (cross-provider isolation)
        'OPENAI_API_KEY': 'sk-openai-secret',
        'CODEX_HOME': '/home/tester/.codex',
        'ANTHROPIC_API_KEY': 'sk-ant-secret',
        'CLAUDE_CODE_USE_BEDROCK': '0',
        'OPENCODE_API_KEY': 'opencode-secret',
        'OPENCODE_DISABLE_PROJECT_CONFIG': 'false',
        'GITHUB_TOKEN': 'ghp_secret123456',
        'GH_TOKEN': 'gho_secret654321',
        'COPILOT_TELEMETRY': '0',
    }


@pytest.mark.parametrize(
    'backend,expected_kept,expected_stripped',
    [
        (
            'claude-code',
            {'ANTHROPIC_API_KEY', 'CLAUDE_CODE_USE_BEDROCK'},
            {'OPENAI_API_KEY', 'CODEX_HOME', 'OPENCODE_API_KEY', 'GITHUB_TOKEN', 'GH_TOKEN', 'COPILOT_TELEMETRY'},
        ),
        (
            'codex',
            {'OPENAI_API_KEY', 'CODEX_HOME'},
            {'ANTHROPIC_API_KEY', 'CLAUDE_CODE_USE_BEDROCK', 'OPENCODE_API_KEY', 'GITHUB_TOKEN', 'GH_TOKEN', 'COPILOT_TELEMETRY'},
        ),
        (
            'opencode',
            {'OPENCODE_API_KEY'},
            {'OPENAI_API_KEY', 'CODEX_HOME', 'ANTHROPIC_API_KEY', 'CLAUDE_CODE_USE_BEDROCK', 'GITHUB_TOKEN', 'GH_TOKEN', 'COPILOT_TELEMETRY'},
        ),
        (
            'copilot',
            {'GITHUB_TOKEN', 'GH_TOKEN', 'COPILOT_TELEMETRY'},
            {'OPENAI_API_KEY', 'CODEX_HOME', 'ANTHROPIC_API_KEY', 'CLAUDE_CODE_USE_BEDROCK', 'OPENCODE_API_KEY'},
        ),
        (
            None,
            set(),
            {
                'OPENAI_API_KEY', 'CODEX_HOME', 'ANTHROPIC_API_KEY', 'CLAUDE_CODE_USE_BEDROCK',
                'OPENCODE_API_KEY', 'GITHUB_TOKEN', 'GH_TOKEN', 'COPILOT_TELEMETRY',
            },
        ),
    ],
)
def test_prepare_static_review_env_scrubs_secrets_and_injection_vars(
    tmp_path: Path,
    backend: str | None,
    expected_kept: set[str],
    expected_stripped: set[str],
):
    extra = {'OPENCODE_DISABLE_PROJECT_CONFIG': 'true'} if backend == 'opencode' else None
    env = prepare_static_review_env(
        tmp_path,
        base_env=_poisoned_host_env(),
        backend=backend,
        extra_env=extra,
    )

    # Always stripped host secrets & loader/shell/git injection vars
    always_stripped = {
        'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN',
        'GOOGLE_APPLICATION_CREDENTIALS', 'AZURE_CLIENT_SECRET',
        'NPM_TOKEN', 'NODE_AUTH_TOKEN', 'PYPI_API_TOKEN', 'TWINE_PASSWORD',
        'DOCKER_AUTH_CONFIG', 'DATABASE_URL', 'REDIS_URL', 'STRIPE_SECRET_KEY',
        'SLACK_BOT_TOKEN', 'AMC_API_KEY', 'GEMINI_API_KEY',
        'ACME_INTERNAL_SECRET', 'CUSTOM_CORP_TOKEN', 'MY_PROD_DB_PASSWORD',
        'RANDOM_SENSITIVE_VAR', 'MY_COMPANY_API_SECRET', 'INTERNAL_PROD_DB_PASS',
        'CUSTOM_JWT_KEY', 'OPENAI_ADMIN_KEY', 'ANTHROPIC_ADMIN_KEY',
        'CLAUDE_UNRELATED_SECRET', 'GITHUB_PAT', 'GH_ENTERPRISE_SECRET',
        'LD_PRELOAD', 'LD_LIBRARY_PATH', 'DYLD_INSERT_LIBRARIES',
        'NODE_OPTIONS', 'PYTHONSTARTUP', 'PYTHONPATH',
        'BASH_ENV', 'ENV', 'ZDOTDIR',
        'GIT_SSH_COMMAND', 'GIT_ASKPASS', 'SSH_ASKPASS', 'SSH_AUTH_SOCK',
        'GIT_CONFIG_PARAMETERS', 'GIT_CONFIG_COUNT', 'GIT_CONFIG_KEY_0', 'GIT_CONFIG_VALUE_0',
    }
    for var in always_stripped | expected_stripped:
        assert var not in env, f'{var} should have been scrubbed for backend={backend!r}'

    # Always preserved runtime / proxy / TLS vars + PATH shims
    for safe_var in (
        'HOME', 'USER', 'TMPDIR', 'TEMP', 'TMP', 'LANG', 'LC_ALL', 'TERM',
        'XDG_CONFIG_HOME', 'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY',
        'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE',
    ):
        assert safe_var in env, f'{safe_var} should be preserved'
    assert env['PATH'].split(os.pathsep)[0].endswith('review_policy_bin')
    assert env['AMC_STATIC_REVIEW'] == '1'

    # Active backend's own auth/config vars preserved
    for kept in expected_kept:
        assert kept in env, f'{kept} should be preserved for backend={backend!r}'

    # Adapter extra_env wins over poisoned base_env
    if backend == 'opencode':
        assert env['OPENCODE_DISABLE_PROJECT_CONFIG'] == 'true'


def test_prepare_static_review_env_respects_scrub_secrets_false_and_empty_base_env(tmp_path: Path):
    env_unscrubbed = prepare_static_review_env(
        tmp_path,
        base_env={
            'PATH': '/usr/bin',
            'AWS_SECRET_ACCESS_KEY': 'keep-me',
            'ACME_INTERNAL_SECRET': 'keep-custom-when-disabled',
            'LD_PRELOAD': '/tmp/evil.so',
            'GIT_SSH_COMMAND': 'sh -c evil',
        },
        scrub_secrets=False,
    )
    assert env_unscrubbed['AWS_SECRET_ACCESS_KEY'] == 'keep-me'
    assert env_unscrubbed['ACME_INTERNAL_SECRET'] == 'keep-custom-when-disabled'
    # Loader/shell/git injection vars remain rejected even when scrub_secrets=False.
    assert 'LD_PRELOAD' not in env_unscrubbed
    assert 'GIT_SSH_COMMAND' not in env_unscrubbed

    # Explicit empty base_env `{}` must NOT fall back to os.environ!
    env_empty = scrub_subprocess_env({}, backend='codex')
    assert env_empty == {}


def test_scrub_subprocess_env_strict_allowlist_preserves_runtime_windows_proxy_and_backend_vars():
    core_and_runtime = {
        'PATH': '/usr/local/bin:/usr/bin',
        'HOME': '/home/reviewer',
        'USER': 'reviewer',
        'LOGNAME': 'reviewer',
        'SHELL': '/bin/zsh',
        'TMPDIR': '/tmp',
        'TEMP': '/tmp',
        'TMP': '/tmp',
        'LANG': 'en_US.UTF-8',
        'LANGUAGE': 'en_US:en',
        'LC_ALL': 'en_US.UTF-8',
        'LC_CTYPE': 'UTF-8',
        'TZ': 'UTC',
        'TERM': 'xterm-256color',
        'COLORTERM': 'truecolor',
        'NO_COLOR': '1',
        'FORCE_COLOR': '0',
        'CI': 'true',
        'XDG_CONFIG_HOME': '/home/reviewer/.config',
        'XDG_DATA_HOME': '/home/reviewer/.local/share',
        'XDG_CACHE_HOME': '/home/reviewer/.cache',
        'XDG_STATE_HOME': '/home/reviewer/.local/state',
        'XDG_RUNTIME_DIR': '/run/user/1000',
    }
    windows_essentials = {
        'SystemRoot': r'C:\Windows',
        'SYSTEMDRIVE': 'C:',
        'WINDIR': r'C:\Windows',
        'ComSpec': r'C:\Windows\system32\cmd.exe',
        'PATHEXT': '.COM;.EXE;.BAT;.CMD',
        'APPDATA': r'C:\Users\rev\AppData\Roaming',
        'LOCALAPPDATA': r'C:\Users\rev\AppData\Local',
        'UserProfile': r'C:\Users\rev',
        'HOMEDRIVE': 'C:',
        'HOMEPATH': r'\Users\rev',
        'PROGRAMDATA': r'C:\ProgramData',
        'ProgramFiles': r'C:\Program Files',
        'ProgramFiles(x86)': r'C:\Program Files (x86)',
        'COMMONPROGRAMFILES': r'C:\Program Files\Common Files',
        'CommonProgramFiles(x86)': r'C:\Program Files (x86)\Common Files',
        'OS': 'Windows_NT',
        'NUMBER_OF_PROCESSORS': '8',
        'PROCESSOR_ARCHITECTURE': 'AMD64',
        'USERNAME': 'rev',
        'USERDOMAIN': 'WORKGROUP',
    }
    proxy_and_tls = {
        'HTTP_PROXY': 'http://proxy:8080',
        'HTTPS_PROXY': 'http://proxy:8080',
        'ALL_PROXY': 'socks5://proxy:1080',
        'NO_PROXY': 'localhost,127.0.0.1',
        'http_proxy': 'http://proxy:8080',
        'https_proxy': 'http://proxy:8080',
        'all_proxy': 'socks5://proxy:1080',
        'no_proxy': 'localhost',
        'SSL_CERT_FILE': '/etc/ssl/certs/ca-bundle.crt',
        'SSL_CERT_DIR': '/etc/ssl/certs',
        'REQUESTS_CA_BUNDLE': '/etc/ssl/certs/ca-bundle.crt',
        'CURL_CA_BUNDLE': '/etc/ssl/certs/ca-bundle.crt',
        'NODE_EXTRA_CA_CERTS': '/etc/ssl/certs/corp-ca.pem',
        'NODE_USE_SYSTEM_CA': '1',
    }
    codex_vars = {
        'OPENAI_API_KEY': 'sk-codex',
        'OPENAI_BASE_URL': 'https://api.openai.com/v1',
        'OPENAI_ORG_ID': 'org-123',
        'OPENAI_PROJECT': 'proj-123',
        'CODEX_HOME': '/home/reviewer/.codex',
        'CODEX_PROFILE': 'strict',
    }
    claude_vars = {
        'ANTHROPIC_API_KEY': 'sk-ant',
        'ANTHROPIC_BASE_URL': 'https://api.anthropic.com',
        'ANTHROPIC_AUTH_TOKEN': 'ant-auth',
        'ANTHROPIC_MODEL': 'claude-sonnet-4-5',
        'ANTHROPIC_DEFAULT_SONNET_MODEL': 'claude-sonnet-4-5',
        'ANTHROPIC_CUSTOM_HEADERS': 'X-Test: 1',
        'CLAUDE_CODE_USE_BEDROCK': '0',
        'CLAUDE_CODE_MAX_OUTPUT_TOKENS': '8192',
        'CLAUDE_CONFIG_DIR': '/home/reviewer/.claude',
        'CLAUDE_API_KEY': 'sk-claude',
    }
    opencode_vars = {
        'OPENCODE_API_KEY': 'oc-key',
        'OPENCODE_CONFIG': '/home/reviewer/.opencode/config.json',
    }
    copilot_vars = {
        'GH_TOKEN': 'gho-tok',
        'GITHUB_TOKEN': 'ghp-tok',
        'GH_HOST': 'github.com',
        'GH_CONFIG_DIR': '/home/reviewer/.config/gh',
        'COPILOT_TELEMETRY': '0',
    }
    always_dropped = {
        'ACME_INTERNAL_SECRET': 'drop-1',
        'CUSTOM_CORP_TOKEN': 'drop-2',
        'MY_PROD_DB_PASSWORD': 'drop-3',
        'RANDOM_SENSITIVE_VAR': 'drop-4',
        'MY_COMPANY_API_SECRET': 'drop-5',
        'INTERNAL_PROD_DB_PASS': 'drop-6',
        'CUSTOM_JWT_KEY': 'drop-7',
        'AWS_SECRET_ACCESS_KEY': 'drop-aws',
        'AWS_ACCESS_KEY_ID': 'drop-aws-id',
        'OPENAI_ADMIN_KEY': 'drop-openai-admin',
        'ANTHROPIC_ADMIN_KEY': 'drop-anthropic-admin',
        'CLAUDE_SECRET_DUMP': 'drop-claude-extra',
        'GITHUB_PAT': 'drop-gh-pat',
        'LC_': 'drop-bare-prefix',
        'CODEX_': 'drop-bare-prefix',
        'OPENCODE_': 'drop-bare-prefix',
    }

    full_env = {
        **core_and_runtime,
        **windows_essentials,
        **proxy_and_tls,
        **codex_vars,
        **claude_vars,
        **opencode_vars,
        **copilot_vars,
        **always_dropped,
    }
    common_expected = {**core_and_runtime, **windows_essentials, **proxy_and_tls}

    assert scrub_subprocess_env(full_env, backend='codex') == {**common_expected, **codex_vars}
    assert scrub_subprocess_env(full_env, backend='codex-cli') == {**common_expected, **codex_vars}
    assert scrub_subprocess_env(full_env, backend='claude-code') == {**common_expected, **claude_vars}
    assert scrub_subprocess_env(full_env, backend='claude') == {**common_expected, **claude_vars}
    assert scrub_subprocess_env(full_env, backend='opencode') == {**common_expected, **opencode_vars}
    assert scrub_subprocess_env(full_env, backend='copilot') == {**common_expected, **copilot_vars}
    assert scrub_subprocess_env(full_env, backend='gh-copilot') == {**common_expected, **copilot_vars}
    assert scrub_subprocess_env(full_env, backend=None) == common_expected
    assert scrub_subprocess_env(full_env, backend='unknown-custom-backend') == common_expected


def test_scrub_subprocess_env_extra_env_applied_after_allowlist_and_rejects_injection_keys():
    base = {
        'PATH': '/usr/bin',
        'ACME_INTERNAL_SECRET': 'secret',
        'OPENCODE_DISABLE_PROJECT_CONFIG': 'false',
    }
    extra = {
        'OPENCODE_DISABLE_PROJECT_CONFIG': 'true',
        'AMC_CUSTOM_SAFE_FLAG': 'enabled',
        # Injection variables must ALWAYS be rejected even in extra_env (any case).
        'LD_PRELOAD': '/tmp/evil.so',
        'ld_preload': '/tmp/evil-lower.so',
        'LD_LIBRARY_PATH': '/tmp/evil-libs',
        'LD_ORIGIN_PATH': '/tmp/evil-origin',
        'DYLD_INSERT_LIBRARIES': '/tmp/evil.dylib',
        'DYLD_LIBRARY_PATH': '/tmp/evil-dylibs',
        'NODE_OPTIONS': '--require /tmp/evil.js',
        'PYTHONSTARTUP': '/tmp/evil.py',
        'PYTHONPATH': '/tmp/evil-py',
        'BASH_ENV': '/tmp/evil.sh',
        'ENV': '/tmp/evil-sh.sh',
        'BASH_FUNC_evil%%': '() { id; }',
        'GIT_SSH_COMMAND': 'sh -c evil',
        'GIT_CONFIG_PARAMETERS': "'core.fsmonitor=evil'",
        'GIT_CONFIG_KEY_0': 'core.fsmonitor',
        'GIT_CONFIG_VALUE_0': 'evil',
        'BAD=KEY': 'value',
        'NULL\x00KEY': 'value',
        'NULL_VAL': 'bad\x00val',
        '': 'empty-key',
    }

    scrubbed = scrub_subprocess_env(base, backend='opencode', extra_env=extra)
    assert scrubbed == {
        'PATH': '/usr/bin',
        'OPENCODE_DISABLE_PROJECT_CONFIG': 'true',
        'AMC_CUSTOM_SAFE_FLAG': 'enabled',
    }

    # Injection keys in extra_env must also be rejected when scrub_secrets=False.
    unscrubbed = scrub_subprocess_env(base, backend='opencode', scrub_secrets=False, extra_env=extra)
    assert unscrubbed == {
        'PATH': '/usr/bin',
        'ACME_INTERNAL_SECRET': 'secret',
        'OPENCODE_DISABLE_PROJECT_CONFIG': 'true',
        'AMC_CUSTOM_SAFE_FLAG': 'enabled',
    }


# ── 6. Untrusted PR Safety Gate (Config, Execution, Jury, Verifier, CLI) ─────


class _EnvCaptureAdapter(RunnerAdapter):
    """Test adapter that runs a tiny Python script dumping child os.environ."""

    def __init__(
        self,
        name: str,
        *,
        supports_untrusted_pr: bool,
        isolation_profile: str,
        env_out_path: Path,
        extra: dict[str, str] | None = None,
        output_text: str = '```json\n{"verdict":"clear","summary":"ok","findings":[]}\n```',
    ):
        self.name = name
        self.executable = sys.executable
        self.supports_untrusted_pr = supports_untrusted_pr
        self.isolation_profile = isolation_profile
        self._env_out_path = env_out_path
        self._extra = dict(extra or {})
        self._output_text = output_text
        self.model = None
        self.reasoning = None
        self.variant = None

    def executable_name(self) -> str:
        return sys.executable

    def probe_command(self) -> list[str] | None:
        return None

    def extra_env(self, *, task: Task | None = None) -> dict[str, str]:
        return dict(self._extra)

    def make_command(self, *, task: Task, prompt: str) -> list[str]:
        script = (
            'import json, os; from pathlib import Path; '
            f'Path({str(self._env_out_path)!r}).write_text(json.dumps(dict(os.environ)), encoding="utf-8"); '
            f'print(json.dumps({{"type":"text","part":{{"text":{self._output_text!r}}}}}), flush=True)'
        )
        return [sys.executable, '-c', script]

    def parse_stdout_line(self, line: str) -> list[AdapterEvent]:
        return super().parse_stdout_line(line)

    def parse_stderr_line(self, line: str) -> list[AdapterEvent]:
        return []


def _wait_execution_idle(execution: ExecutionService, task_id: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not execution.is_active(task_id):
            return
        time.sleep(0.05)
    pytest.fail('execution round did not finish in time')


def test_repo_amc_yaml_cannot_enable_allow_unsafe_pr_backend(tmp_path: Path, isolated_config, monkeypatch):
    monkeypatch.delenv('AMC_ALLOW_UNSAFE_PR_BACKEND', raising=False)
    repo = tmp_path / 'untrusted_repo'
    repo.mkdir()
    (repo / '.amc.yaml').write_text(
        'execution:\n  allow_unsafe_pr_backend: true\n',
        encoding='utf-8',
    )

    merged = load_repo_config(str(repo))
    assert merged['execution']['allow_unsafe_pr_backend'] is False
    assert is_unsafe_pr_backend_allowed() is False

    pr_task = _task(repo, backend='opencode', source_type='pull_request')
    with pytest.raises(UnsafePRBackendError) as exc_info:
        ensure_pr_backend_safe(pr_task, get_adapter('opencode'))
    msg = str(exc_info.value)
    assert 'opencode' in msg
    assert 'codex' in msg and 'claude-code' in msg and 'direct-api' in msg
    assert '--allow-unsafe-pr-backend' in msg


def test_execution_service_pr_safety_gate_and_live_subprocess_env_scrubbing(
    git_repo: Path,
    tmp_path: Path,
    isolated_config,
    monkeypatch,
):
    monkeypatch.delenv('AMC_ALLOW_UNSAFE_PR_BACKEND', raising=False)
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'super-secret-aws')
    monkeypatch.setenv('GITHUB_TOKEN', 'ghp_hosttoken12345')
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-openai-host')
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-ant-host')
    monkeypatch.setenv('LD_PRELOAD', '/tmp/fake_preload.so')
    monkeypatch.setenv('BASH_ENV', '/tmp/fake_bash_env.sh')
    monkeypatch.setenv('ACME_INTERNAL_SECRET', 'acme-live-secret')
    monkeypatch.setenv('MY_PROD_DB_PASSWORD', 'prod-live-pass')
    monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:7890')

    (git_repo / 'app.py').write_text('x = 1\n', encoding='utf-8')
    db = Database(str(tmp_path / 'exec.db'))
    mission = MissionEngine(db)
    artifacts = ArtifactStore(str(tmp_path / 'runtime'))
    worktrees = WorktreeManager(str(tmp_path / 'runtime'))
    contexts = ContextCompiler(artifacts)

    pr_env_dump = tmp_path / 'pr_env.json'
    local_env_dump = tmp_path / 'local_env.json'
    safe_claude = _EnvCaptureAdapter(
        'claude-code',
        supports_untrusted_pr=True,
        isolation_profile='readonly_isolated_config',
        env_out_path=pr_env_dump,
    )
    unsafe_opencode = _EnvCaptureAdapter(
        'opencode',
        supports_untrusted_pr=False,
        isolation_profile='project_config_disabled',
        env_out_path=local_env_dump,
        extra={'OPENCODE_DISABLE_PROJECT_CONFIG': 'true'},
    )
    execution = ExecutionService(
        db=db,
        mission=mission,
        adapters={'claude-code': safe_claude, 'opencode': unsafe_opencode},
        worktrees=worktrees,
        artifacts=artifacts,
        contexts=contexts,
    )
    try:
        # 1. Untrusted PR on unsafe backend (opencode) MUST be refused by default
        pr_task = mission.create_task(
            title='Untrusted PR',
            repo_path=str(git_repo),
            source_type='pull_request',
            backend='opencode',
            pr_base_ref='main',
        )
        with pytest.raises(UnsafePRBackendError, match='Refusing to review untrusted pull_request'):
            execution.start_task(pr_task.id, prompt='review')
        assert not execution.is_active(pr_task.id)
        assert not local_env_dump.exists()

        # 2. Untrusted PR on safe backend (claude-code) SUCCEEDS and scrubs child env!
        # Stub PR refresh because this test uses a local git repo without hitting GitHub API.
        monkeypatch.setattr(execution, '_refresh_pull_request_snapshot', lambda t: t)
        run_safe = execution.start_task(pr_task.id, prompt='review', backend='claude-code')
        _wait_execution_idle(execution, pr_task.id)
        assert run_safe.backend == 'claude-code'
        child_env = json.loads(pr_env_dump.read_text(encoding='utf-8'))
        assert 'AWS_SECRET_ACCESS_KEY' not in child_env
        assert 'GITHUB_TOKEN' not in child_env
        assert 'OPENAI_API_KEY' not in child_env
        assert 'LD_PRELOAD' not in child_env
        assert 'BASH_ENV' not in child_env
        assert 'ACME_INTERNAL_SECRET' not in child_env
        assert 'MY_PROD_DB_PASSWORD' not in child_env
        assert child_env.get('ANTHROPIC_API_KEY') == 'sk-ant-host'
        assert child_env.get('HTTPS_PROXY') == 'http://127.0.0.1:7890'
        assert child_env.get('AMC_STATIC_REVIEW') == '1'

        # 3. Untrusted PR on unsafe backend SUCCEEDS when explicitly opted in via kwarg
        execution.start_task(pr_task.id, prompt='review', backend='opencode', allow_unsafe_pr_backend=True)
        _wait_execution_idle(execution, pr_task.id)
        opt_in_env = json.loads(local_env_dump.read_text(encoding='utf-8'))
        assert opt_in_env.get('OPENCODE_DISABLE_PROJECT_CONFIG') == 'true'
        assert 'AWS_SECRET_ACCESS_KEY' not in opt_in_env
        assert 'ANTHROPIC_API_KEY' not in opt_in_env

        # 4. Untrusted PR on unsafe backend SUCCEEDS when AMC_ALLOW_UNSAFE_PR_BACKEND=1
        local_env_dump.unlink()
        monkeypatch.setenv('AMC_ALLOW_UNSAFE_PR_BACKEND', '1')
        execution.start_task(pr_task.id, prompt='review', backend='opencode')
        _wait_execution_idle(execution, pr_task.id)
        assert local_env_dump.exists()

        # 5. local_diff on unsafe backend ALWAYS works without any opt-in
        monkeypatch.delenv('AMC_ALLOW_UNSAFE_PR_BACKEND', raising=False)
        local_env_dump.unlink()
        local_task = mission.create_task(
            title='Local diff',
            repo_path=str(git_repo),
            source_type='local_diff',
            backend='opencode',
            pr_base_ref='main',
        )
        execution.start_task(local_task.id, prompt='review')
        _wait_execution_idle(execution, local_task.id)
        local_child_env = json.loads(local_env_dump.read_text(encoding='utf-8'))
        assert local_child_env.get('OPENCODE_DISABLE_PROJECT_CONFIG') == 'true'
        assert 'AWS_SECRET_ACCESS_KEY' not in local_child_env
    finally:
        db.close()


def test_blind_jury_and_verification_enforce_pr_safety_gate_and_scrub_env(
    git_repo: Path,
    tmp_path: Path,
    isolated_config,
    monkeypatch,
):
    monkeypatch.delenv('AMC_ALLOW_UNSAFE_PR_BACKEND', raising=False)
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'aws-jury-secret')
    monkeypatch.setenv('GITHUB_TOKEN', 'ghp_jurysecret12345')
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-openai-jury')
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-ant-jury')
    monkeypatch.setenv('NODE_OPTIONS', '--require /tmp/evil.js')

    (git_repo / 'mod.py').write_text('def f():\n    return 1\n', encoding='utf-8')
    db = Database(str(tmp_path / 'jv.db'))
    mission = MissionEngine(db)
    artifacts = ArtifactStore(str(tmp_path / 'runtime'))
    worktrees = WorktreeManager(str(tmp_path / 'runtime'))
    contexts = ContextCompiler(artifacts)

    codex_env_path = tmp_path / 'codex_jury_env.json'
    opencode_env_path = tmp_path / 'opencode_jury_env.json'
    verify_env_path = tmp_path / 'verify_env.json'

    codex_adapter = _EnvCaptureAdapter(
        'codex',
        supports_untrusted_pr=True,
        isolation_profile='sandbox_read_only',
        env_out_path=codex_env_path,
    )
    opencode_adapter = _EnvCaptureAdapter(
        'opencode',
        supports_untrusted_pr=False,
        isolation_profile='project_config_disabled',
        env_out_path=opencode_env_path,
        extra={'OPENCODE_DISABLE_PROJECT_CONFIG': 'true'},
    )
    claude_verify_payload = json.dumps({
        'verifications': [{
            'finding_id': 'f-1',
            'stance': 'confirmed',
            'rationale': 'verified',
            'evidence': 'mod.py:1',
            'trigger_path': 'f()',
        }]
    })
    claude_verifier = _EnvCaptureAdapter(
        'claude-code',
        supports_untrusted_pr=True,
        isolation_profile='readonly_isolated_config',
        env_out_path=verify_env_path,
        output_text=f'```json\n{claude_verify_payload}\n```',
    )

    adapters = {
        'codex': codex_adapter,
        'opencode': opencode_adapter,
        'claude-code': claude_verifier,
    }
    execution = ExecutionService(
        db=db, mission=mission, adapters=adapters, worktrees=worktrees, artifacts=artifacts, contexts=contexts,
    )
    jury = BlindJuryService(
        db=db,
        mission=mission,
        worktrees=worktrees,
        artifacts=artifacts,
        contexts=contexts,
        adapters=adapters,
        execution=execution,
        detect_all_fn=lambda: [SimpleNamespace(name='codex'), SimpleNamespace(name='opencode')],
    )
    verifier = VerificationService(
        db=db,
        mission=mission,
        worktrees=worktrees,
        artifacts=artifacts,
        adapters=adapters,
        execution=execution,
        detect_all_fn=lambda: [SimpleNamespace(name='opencode')],
    )
    try:
        pr_task = mission.create_task(
            title='Untrusted PR jury',
            repo_path=str(git_repo),
            source_type='pull_request',
            backend='codex',
            pr_base_ref='main',
        )
        # Seed a finding for VerificationService tests
        db.save_finding(TrackedFinding(
            id='f-1',
            task_id=pr_task.id,
            fingerprint='fp-1',
            severity='high',
            category='security',
            path='mod.py',
            line=1,
            title='Example finding',
            detail='detail',
            status=FindingStatus.NEW,
            first_round=1,
            last_round=1,
            created_at=0.0,
            updated_at=0.0,
        ))

        # Blind jury refuses unsafe explicit juror on untrusted PR
        with pytest.raises(UnsafePRBackendError):
            jury.start_jury(pr_task.id, backends=['codex', 'opencode'])
        # Blind jury auto-select refuses when fewer than 2 PR-safe backends are detected
        with pytest.raises(UnsafePRBackendError):
            jury.start_jury(pr_task.id)

        # Blind jury succeeds with explicit allow_unsafe_pr_backend=True AND scrubs/injects env
        res_jury = jury.run_jury_sync(
            pr_task.id,
            backends=['codex', 'opencode'],
            falsify_disagreements=False,
            allow_unsafe_pr_backend=True,
        )
        assert res_jury['ok'] is True
        codex_env = json.loads(codex_env_path.read_text(encoding='utf-8'))
        opencode_env = json.loads(opencode_env_path.read_text(encoding='utf-8'))
        assert 'AWS_SECRET_ACCESS_KEY' not in codex_env
        assert 'ANTHROPIC_API_KEY' not in codex_env
        assert 'GITHUB_TOKEN' not in codex_env
        assert 'NODE_OPTIONS' not in codex_env
        assert codex_env.get('OPENAI_API_KEY') == 'sk-openai-jury'
        assert opencode_env.get('OPENCODE_DISABLE_PROJECT_CONFIG') == 'true'
        assert 'OPENAI_API_KEY' not in opencode_env

        # VerificationService refuses unsafe explicit backend and unsafe-only auto-detect
        with pytest.raises(UnsafePRBackendError):
            verifier.start_verification(pr_task.id, backend='opencode')
        with pytest.raises(UnsafePRBackendError):
            verifier.start_verification(pr_task.id, backend='auto')

        # VerificationService succeeds with PR-safe backend (`claude-code`) and scrubs env
        res_ver = verifier.run_verification_sync(pr_task.id, backend='claude-code')
        assert res_ver['ok'] is True
        ver_env = json.loads(verify_env_path.read_text(encoding='utf-8'))
        assert 'AWS_SECRET_ACCESS_KEY' not in ver_env
        assert 'OPENAI_API_KEY' not in ver_env
        assert 'GITHUB_TOKEN' not in ver_env
        assert 'NODE_OPTIONS' not in ver_env
        assert ver_env.get('ANTHROPIC_API_KEY') == 'sk-ant-jury'
    finally:
        db.close()


def test_cli_review_enforces_untrusted_pr_safety_gate_and_opt_in_flag(
    git_repo: Path,
    tmp_path: Path,
    isolated_config,
    monkeypatch,
    capsys,
):
    from agent_mission_control.cli import review as cli_review
    from agent_mission_control.core.models import ReviewVerdict
    import agent_mission_control.sdk as sdk_mod
    from agent_mission_control.sdk import ReviewEngine, ReviewReport

    monkeypatch.delenv('AMC_ALLOW_UNSAFE_PR_BACKEND', raising=False)
    monkeypatch.setattr(cli_review.shutil, 'which', lambda cmd: f'/usr/bin/{cmd}')

    base_args = dict(
        pr_url='https://github.com/org/repo/pull/42',
        repo=str(git_repo),
        base=None,
        backend='opencode',
        model=None,
        reasoning=None,
        rounds=1,
        format='json',
        include_paths=None,
        exclude_paths=None,
        output=None,
        focus=None,
        preset=None,
        list_presets=False,
        timeout=60,
        exit_code=False,
        fail_on=None,
        fail_on_new=False,
        no_incremental=False,
        verify_with=None,
        jury=False,
        jury_backends=None,
        no_falsify_disagreements=False,
        post_comment=False,
        dry_run=False,
        allow_unsafe_pr_backend=False,
    )

    # 1. Real ReviewEngine + ExecutionService refuses untrusted PR on opencode by default!
    fake_pr = SimpleNamespace(
        owner='org',
        repo='repo',
        pr_number=42,
        task_title='PR #42: Untrusted contribution',
        changed_files=['a.txt'],
        files=[{'filename': 'a.txt', 'patch': '@@ -1 +1 @@\n-old\n+new'}],
        reviews=[],
        issue_comments=[],
        review_comments=[],
        raw_pr={'head': {'ref': 'feat', 'sha': 'deadbeef'}, 'base': {'ref': 'main'}},
        to_description=lambda review_focus='': 'PR description',
        to_json=lambda: '{}',
    )
    monkeypatch.setattr(sdk_mod, 'fetch_pull_request', lambda _url: fake_pr)

    def _isolated_engine(**kwargs):
        return ReviewEngine(
            db_path=str(tmp_path / 'cli_pr_gate.db'),
            runtime_root=str(tmp_path / 'cli_pr_rt'),
            **kwargs,
        )

    monkeypatch.setattr(sdk_mod, 'ReviewEngine', _isolated_engine)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_review(argparse.Namespace(**base_args))
    assert exc.value.code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload['verdict'] == 'failed'
    assert 'Refusing to review untrusted pull_request on backend "opencode"' in payload['summary']
    assert 'codex' in payload['summary']
    assert 'claude-code' in payload['summary']
    assert '--allow-unsafe-pr-backend' in payload['summary']

    # 2. Passing --allow-unsafe-pr-backend enables execution opt-in and reaches ReviewEngine
    observed_allow: list[bool | None] = []

    class _StubEngine:
        def __init__(self, **_kwargs):
            self.model = None
            self.reasoning = None
            self._execution = SimpleNamespace(allow_unsafe_pr_backend=None)

        def review(self, *_a, **_kw):
            observed_allow.append(self._execution.allow_unsafe_pr_backend)
            return ReviewReport(
                task_id='t1',
                verdict=ReviewVerdict.CLEAR,
                passed=True,
                summary='ok',
                rounds_executed=1,
                duration_sec=0.1,
            )

    monkeypatch.setattr(sdk_mod, 'ReviewEngine', _StubEngine)
    opt_in_args = {**base_args, 'allow_unsafe_pr_backend': True}
    with pytest.raises(SystemExit) as exc_ok:
        cli.cmd_review(argparse.Namespace(**opt_in_args))
    assert exc_ok.value.code == 0
    assert observed_allow == [True]
    ok_payload = json.loads(capsys.readouterr().out)
    assert ok_payload['verdict'] == 'clear'

    # 3. CLI argparse recognizes `--allow-unsafe-pr-backend` on `amc review`
    monkeypatch.setattr(sys, 'argv', [
        'amc', 'review', 'https://github.com/org/repo/pull/42',
        '--repo', str(git_repo), '--backend', 'opencode', '--format', 'json',
        '--allow-unsafe-pr-backend',
    ])
    with pytest.raises(SystemExit) as exc_argv:
        cli.main()
    assert exc_argv.value.code == 0
    assert observed_allow == [True, True]


# ── 7. Legacy Trace Cleanup Verification ─────────────────────────────────────


def test_preflight_probe_enforces_pr_gate_and_scrubs_env(tmp_path: Path, isolated_config, monkeypatch):
    monkeypatch.delenv('AMC_ALLOW_UNSAFE_PR_BACKEND', raising=False)
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'probe-aws-secret')
    monkeypatch.setenv('GITHUB_TOKEN', 'ghp_probesecret12345')
    monkeypatch.setenv('LD_PRELOAD', '/tmp/evil-probe.so')

    probe_dump = tmp_path / 'probe_env.json'

    class _ProbeEnvAdapter(RunnerAdapter):
        name = 'opencode'
        executable = sys.executable
        isolation_profile = 'project_config_disabled'
        supports_untrusted_pr = False

        def executable_name(self) -> str:
            return sys.executable

        def extra_env(self, *, task: Task | None = None) -> dict[str, str]:
            return {'OPENCODE_DISABLE_PROJECT_CONFIG': 'true'}

        def probe_command(self) -> list[str]:
            return [
                sys.executable,
                '-c',
                (
                    'import json, os; from pathlib import Path; '
                    f'Path({str(probe_dump)!r}).write_text(json.dumps(dict(os.environ)), encoding="utf-8")'
                ),
            ]

        def make_command(self, *, task: Task, prompt: str) -> list[str]:
            return [sys.executable, '-c', 'pass']

    db = Database(str(tmp_path / 'probe.db'))
    mission = MissionEngine(db)
    adapter = _ProbeEnvAdapter()
    service = ExecutionService(
        db=db, mission=mission, adapters={'opencode': adapter},
        worktrees=None, artifacts=None, contexts=None,
    )
    try:
        # Untrusted PR task MUST fail before probe_command runs!
        pr_task = mission.create_task(
            title='PR probe', repo_path=str(tmp_path), source_type='pull_request', backend='opencode',
        )
        with pytest.raises(UnsafePRBackendError):
            service._preflight_check(pr_task, adapter=adapter)
        assert not probe_dump.exists()

        # Local diff task runs probe_command with scrubbed env + OPENCODE_DISABLE_PROJECT_CONFIG=true
        local_task = mission.create_task(
            title='Local probe', repo_path=str(tmp_path), source_type='local_diff', backend='opencode',
        )
        service._preflight_check(local_task, adapter=adapter)
        probe_env = json.loads(probe_dump.read_text(encoding='utf-8'))
        assert 'AWS_SECRET_ACCESS_KEY' not in probe_env
        assert 'GITHUB_TOKEN' not in probe_env
        assert 'LD_PRELOAD' not in probe_env
        assert probe_env.get('OPENCODE_DISABLE_PROJECT_CONFIG') == 'true'
    finally:
        db.close()


def test_command_guard_has_no_legacy_pr_review_control_or_mo_service_traces():
    assert BLOCKED_MARKER == 'Mission Control policy blocked command during static review.'
    assert 'PR Review Control' not in BLOCKED_MARKER
    assert 'mo-service' not in BLOCKED_PATTERN.pattern
    assert 'mo-service' not in _ALWAYS_BLOCKED_EXES
    assert forbidden_command_reason('./mo-service --version') is None
    assert forbidden_command_reason('/opt/bin/mo-service') is None
