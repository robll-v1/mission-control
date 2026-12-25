"""Auto-detect available AI backends and their models."""
from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_ANSI_ESCAPE_RE = re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-~]')
_SAFE_MODEL_TOKEN_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_./:@#+-]{0,127}$')
_SAFE_REASONING_TOKEN_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$')
_NAMESPACED_MODEL_RE = re.compile(r'^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.:@+-]+)+$')

_CANONICAL_REASONING_ORDER = ('minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra')
_CODEX_VISIBLE_VALUES = frozenset({'list', 'default', 'public', 'visible', 'shown'})
_CODEX_HIDDEN_VALUES = frozenset({'hidden', 'hide', 'internal', 'private', 'archived'})
_CLAUDE_NOISE_TOKENS = frozenset({
    'default', 'choices', 'choice', 'allowed', 'values', 'value', 'options',
    'option', 'or', 'and', 'e.g', 'eg', 'level', 'levels', 'effort', 'one', 'of',
})

PROBE_CACHE_TTL_SEC = 60.0
PROBE_FAILURE_CACHE_TTL_SEC = 10.0
_PROBE_CACHE_MAX_ENTRIES = 128

_FORCE_REFRESH: contextvars.ContextVar[bool] = contextvars.ContextVar(
    'amc_detector_force_refresh', default=False
)
_THREAD_STATE = threading.local()


@dataclass
class _ProbeCacheEntry:
    success: bool
    output: str
    expires_at: float
    run_fn_ref: weakref.ReferenceType[Any]
    subprocess_run_ref: weakref.ReferenceType[Any]
    exe_sig: tuple[Any, ...]
    env_sig: tuple[str, ...]


_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: dict[tuple[Any, ...], _ProbeCacheEntry] = {}


def _strip_ansi(text: str) -> str:
    if not text:
        return ''
    return _ANSI_ESCAPE_RE.sub('', text)


def _executable_signature(command: str) -> tuple[Any, ...]:
    """Capture executable path + symlink target + stat fingerprint for cache keying."""
    resolved = shutil.which(command) if command else None
    if not resolved:
        return (None, None, None, None, None)
    try:
        realpath = os.path.realpath(resolved)
        st = os.stat(resolved)
        return (resolved, realpath, st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        # Stubbed PATH entries in unit tests (e.g. '/bin/opencode') may not exist on disk.
        return (resolved, resolved, None, None, None)


def _env_signature() -> tuple[str, ...]:
    return (
        os.environ.get('PATH', ''),
        os.environ.get('HOME', ''),
        os.environ.get('USERPROFILE', ''),
        os.environ.get('CODEX_HOME', ''),
        os.environ.get('XDG_CONFIG_HOME', ''),
        os.environ.get('XDG_DATA_HOME', ''),
        os.environ.get('PATHEXT', ''),
    )


def _record_diagnostic(diagnostics: list[str], message: str) -> None:
    if message and message not in diagnostics:
        diagnostics.append(message)
        logger.warning('backend_detector: %s', message)


class BackendInfo:
    """Information about a detected backend.

    ``models_source`` says where the model list came from. It is a fact about
    enumeration, never about usability: a list from any source only proves
    those IDs were returned by the CLI, its config or a catalog cache. Whether
    the current account may actually call a given model is NOT verified by
    detection — ``models_call_verified`` stays False until a real round has
    run that model, and ``models_note`` states the caveat. An empty list never
    means the backend is unusable, only that we could not enumerate.
    """

    SOURCE_CLI = 'cli'                # live CLI enumeration query
    SOURCE_CATALOG_CACHE = 'catalog_cache'  # full public catalog, NOT account-validated
    SOURCE_CACHE = 'cache'            # backend's own local cache file
    SOURCE_CONFIG = 'config'          # model explicitly set in backend config
    SOURCE_UNKNOWN = 'unknown'        # no reliable enumeration available

    REASONING_SOURCE_CACHE = 'cache'
    REASONING_SOURCE_CLI_HELP = 'cli_help'
    REASONING_SOURCE_CONFIG = 'config'
    REASONING_SOURCE_UNSUPPORTED = 'unsupported'
    REASONING_SOURCE_UNKNOWN = 'unknown'

    def __init__(
        self,
        name: str,
        command: str,
        version: str,
        models: list[str],
        models_source: str = SOURCE_UNKNOWN,
        models_note: str | None = None,
        models_call_verified: bool = False,
        reasoning_supported: bool = False,
        reasoning_levels: list[str] | None = None,
        reasoning_default: str | None = None,
        reasoning_source: str = REASONING_SOURCE_UNSUPPORTED,
        reasoning_note: str | None = None,
        model_reasoning: dict[str, dict[str, Any]] | None = None,
        diagnostics: list[str] | None = None,
    ):
        self.name = name
        self.command = command
        self.version = version
        self.models = list(models)
        self.models_source = models_source
        self.models_note = models_note
        self.models_call_verified = models_call_verified
        self.reasoning_supported = reasoning_supported
        self.reasoning_levels = list(reasoning_levels or [])
        self.reasoning_default = reasoning_default
        self.reasoning_source = reasoning_source
        self.reasoning_note = reasoning_note
        self.model_reasoning = {
            slug: {
                'levels': list(entry.get('levels') or []),
                'default': entry.get('default'),
            }
            for slug, entry in (model_reasoning or {}).items()
            if isinstance(entry, dict)
        }
        self.diagnostics = list(diagnostics or [])

    def __repr__(self) -> str:
        return (
            f'BackendInfo({self.name}, version={self.version}, '
            f'models={len(self.models)}, source={self.models_source})'
        )


class ModelFilter:
    """Smart filtering for large model lists."""

    # Popular model families to prioritize
    PRIORITY_PATTERNS = [
        r'^gpt-6',           # GPT-6 family
        r'^gpt-5',           # GPT-5 family
        r'^gpt-4',           # GPT-4 family
        r'^claude-opus',     # Claude Opus
        r'^claude-sonnet',   # Claude Sonnet
        r'^claude-haiku',    # Claude Haiku
        r'^deepseek-v[3-9]', # DeepSeek v3+
        r'^gemini-2',        # Gemini 2.x
        r'^o1',              # OpenAI o1
        r'^o3',              # OpenAI o3
    ]

    # Patterns to exclude (test/deprecated/internal models)
    EXCLUDE_PATTERNS = [
        r'test',
        r'debug',
        r'internal',
        r'deprecated',
        r'legacy',
        r'old',
        r'-preview$',
        r'^experimental',
    ]

    @staticmethod
    def filter_models(models: list[str], max_models: int = 50) -> list[str]:
        """Filter and prioritize models for display.

        Args:
            models: Full list of models
            max_models: Maximum models to return

        Returns:
            Filtered and sorted list of models
        """
        if len(models) <= max_models:
            return list(models)

        # Step 1: Exclude test/deprecated models (match against leaf model ID
        # after any `<provider>/` namespace so provider names do not break regexes).
        filtered = []
        for model in models:
            model_leaf = model.rsplit('/', 1)[-1].lower()
            if not any(re.search(pattern, model_leaf) for pattern in ModelFilter.EXCLUDE_PATTERNS):
                filtered.append(model)

        # Step 2: Prioritize popular families (match against leaf model ID so
        # namespaced IDs like `openai/gpt-6` rank alongside `gpt-6`).
        priority = []
        remaining = []

        for model in filtered:
            model_leaf = model.rsplit('/', 1)[-1]
            if any(re.match(pattern, model_leaf, re.IGNORECASE) for pattern in ModelFilter.PRIORITY_PATTERNS):
                priority.append(model)
            else:
                remaining.append(model)

        # Step 3: Combine and limit
        result = priority + remaining
        return result[:max_models]

    @staticmethod
    def group_models(models: list[str]) -> dict[str, list[str]]:
        """Group models by provider/family for organized display.

        Returns:
            Dict mapping group name to list of models
        """
        groups: dict[str, list[str]] = {
            'GPT': [],
            'Claude': [],
            'DeepSeek': [],
            'Gemini': [],
            'Other': [],
        }

        for model in models:
            model_lower = model.lower()

            if 'gpt-' in model_lower or 'o1' in model_lower or 'o3' in model_lower:
                groups['GPT'].append(model)
            elif 'claude' in model_lower:
                groups['Claude'].append(model)
            elif 'deepseek' in model_lower:
                groups['DeepSeek'].append(model)
            elif 'gemini' in model_lower:
                groups['Gemini'].append(model)
            else:
                groups['Other'].append(model)

        # Remove empty groups
        return {k: v for k, v in groups.items() if v}


class BackendDetector:
    """Detect available AI coding backends on the system."""

    @staticmethod
    def clear_cache() -> None:
        """Clear cached subprocess probe results (e.g. for tests or manual refresh)."""
        with _PROBE_CACHE_LOCK:
            _PROBE_CACHE.clear()

    @staticmethod
    def cache_size() -> int:
        """Return the number of currently cached subprocess probe entries."""
        with _PROBE_CACHE_LOCK:
            return len(_PROBE_CACHE)

    @staticmethod
    def _detect_safely(name: str, command: str, detector) -> BackendInfo | None:
        """Run one backend's detection; a crash must not sink the whole API.

        Unexpected failures (a cache with a shape nobody anticipated) degrade
        to an unknown-model entry carrying the reason, so one bad source can
        never take /api/config/detect down with it.
        """
        try:
            return detector()
        except Exception as exc:  # noqa: BLE001 - isolation boundary by design
            msg = f'model discovery failed unexpectedly: {exc.__class__.__name__}: {exc}'
            logger.warning('backend_detector: %s (%s)', name, msg)
            return BackendInfo(
                name, command, 'unknown', [],
                models_source=BackendInfo.SOURCE_UNKNOWN,
                models_note=msg,
                diagnostics=[msg],
            )

    @staticmethod
    def detect_all(*, force_refresh: bool = False) -> list[BackendInfo]:
        """Detect all available backends.

        Args:
            force_refresh: When True, bypasses the subprocess probe cache and
                refreshes cached probe entries.

        Returns:
            List of BackendInfo objects for each detected backend.
        """
        token = _FORCE_REFRESH.set(bool(force_refresh))
        try:
            backends: list[BackendInfo] = []

            # OpenCode
            if shutil.which('opencode'):
                info = BackendDetector._detect_safely('opencode', 'opencode', BackendDetector._detect_opencode)
                if info:
                    backends.append(info)

            # Claude Code
            if shutil.which('claude'):
                info = BackendDetector._detect_safely('claude-code', 'claude', BackendDetector._detect_claude_code)
                if info:
                    backends.append(info)

            # GitHub Copilot (gh copilot extension or standalone copilot CLI)
            if shutil.which('gh') or shutil.which('copilot'):
                copilot_cmd = 'gh' if shutil.which('gh') else 'copilot'
                info = BackendDetector._detect_safely('copilot', copilot_cmd, BackendDetector._detect_copilot)
                if info:
                    backends.append(info)

            # Codex CLI
            if shutil.which('codex'):
                info = BackendDetector._detect_safely('codex', 'codex', BackendDetector._detect_codex)
                if info:
                    backends.append(info)

            return backends
        finally:
            _FORCE_REFRESH.reset(token)

    @staticmethod
    def _run_command(cmd: list[str], timeout: int = 5) -> tuple[bool, str]:
        """Run a command and return (success, output)."""
        from agent_mission_control.adapters.base import resolve_executable

        _THREAD_STATE.last_run_timed_out = False
        resolved_cmd = [resolve_executable(cmd[0]), *cmd[1:]] if cmd else cmd
        try:
            result = subprocess.run(
                resolved_cmd,
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                timeout=timeout,
            )
            stdout = (result.stdout or '').strip()
            stderr = (result.stderr or '').strip()
            output = stdout or (stderr if result.returncode == 0 else '')
            return result.returncode == 0, output
        except subprocess.TimeoutExpired:
            _THREAD_STATE.last_run_timed_out = True
            return False, ''
        except (FileNotFoundError, OSError):
            return False, ''

    @staticmethod
    def _run_probe(
        cmd: list[str],
        *,
        timeout: int = 5,
        force_refresh: bool = False,
        ttl_sec: float = PROBE_CACHE_TTL_SEC,
        failure_ttl_sec: float = PROBE_FAILURE_CACHE_TTL_SEC,
    ) -> tuple[bool, str]:
        """Run a subprocess probe with mtime/TTL caching and clean invalidation."""
        effective_refresh = bool(force_refresh or _FORCE_REFRESH.get())
        run_fn = BackendDetector._run_command
        subprocess_run_fn = subprocess.run

        try:
            run_fn_ref = weakref.ref(run_fn)
            subprocess_run_ref = weakref.ref(subprocess_run_fn)
        except TypeError:
            # Non-weakrefable custom callable stub — bypass cache safely.
            return run_fn(cmd, timeout=timeout)

        exe_sig = _executable_signature(cmd[0] if cmd else '')
        env_sig = _env_signature()
        cache_key = (tuple(cmd), exe_sig, env_sig)
        now = time.monotonic()

        if not effective_refresh:
            with _PROBE_CACHE_LOCK:
                entry = _PROBE_CACHE.get(cache_key)
                if (
                    entry is not None
                    and entry.expires_at > now
                    and entry.run_fn_ref() is run_fn
                    and entry.subprocess_run_ref() is subprocess_run_fn
                    and entry.exe_sig == exe_sig
                    and entry.env_sig == env_sig
                ):
                    return entry.success, entry.output

        _THREAD_STATE.last_run_timed_out = False
        success, output = run_fn(cmd, timeout=timeout)
        timed_out = bool(getattr(_THREAD_STATE, 'last_run_timed_out', False))

        # Never cache transient timeouts; cache successes and deterministic failures.
        if not timed_out:
            entry_ttl = ttl_sec if success else failure_ttl_sec
            if entry_ttl > 0:
                now_after = time.monotonic()
                new_entry = _ProbeCacheEntry(
                    success=success,
                    output=output,
                    expires_at=now_after + entry_ttl,
                    run_fn_ref=run_fn_ref,
                    subprocess_run_ref=subprocess_run_ref,
                    exe_sig=exe_sig,
                    env_sig=env_sig,
                )
                with _PROBE_CACHE_LOCK:
                    if len(_PROBE_CACHE) >= _PROBE_CACHE_MAX_ENTRIES:
                        expired = [
                            k
                            for k, v in _PROBE_CACHE.items()
                            if v.expires_at <= now_after
                            or v.run_fn_ref() is None
                            or v.subprocess_run_ref() is None
                        ]
                        for k in expired:
                            _PROBE_CACHE.pop(k, None)
                        while len(_PROBE_CACHE) >= _PROBE_CACHE_MAX_ENTRIES:
                            _PROBE_CACHE.pop(next(iter(_PROBE_CACHE)))
                    _PROBE_CACHE[cache_key] = new_entry

        return success, output

    @staticmethod
    def _first_version_line(output: str, fallback: str = 'unknown') -> str:
        cleaned = _strip_ansi(output or '')
        for line in cleaned.splitlines():
            stripped = line.strip()
            if stripped:
                return stripped
        return fallback

    @staticmethod
    def _detect_opencode(*, force_refresh: bool = False) -> BackendInfo | None:
        """Detect OpenCode installation and available models."""
        if not shutil.which('opencode'):
            return None

        diagnostics: list[str] = []
        success, output = BackendDetector._run_probe(
            ['opencode', '--version'], timeout=5, force_refresh=force_refresh
        )
        version = 'installed' if not success else BackendDetector._first_version_line(output, fallback='unknown')

        opencode_reasoning_note = (
            'OpenCode does not expose reasoning effort levels; legacy model#variant syntax in config remains supported.'
        )
        models, note = BackendDetector._probe_opencode_models_cli(
            force_refresh=force_refresh, diagnostics=diagnostics
        )
        if models:
            return BackendInfo(
                'opencode', 'opencode', version, models,
                models_source=BackendInfo.SOURCE_CLI,
                models_note=(
                    'IDs enumerated by `opencode models`; per-model call '
                    'availability for this account is not verified.'
                ),
                reasoning_supported=False,
                reasoning_source=BackendInfo.REASONING_SOURCE_CONFIG,
                reasoning_note=opencode_reasoning_note,
                diagnostics=diagnostics,
            )

        catalog, catalog_note = BackendDetector._probe_opencode_catalog_cache(diagnostics=diagnostics)
        if catalog:
            total_catalog = len(catalog)
            if total_catalog > 100:
                catalog = ModelFilter.filter_models(catalog, max_models=50)
                cache_note = (
                    f'Showing top {len(catalog)} of {total_catalog} models from local models-dev catalog cache; '
                    'account permissions and per-model call availability are not verified.'
                )
            else:
                cache_note = (
                    'List from the local models-dev catalog cache; account '
                    'permissions and per-model call availability are not verified.'
                )
            return BackendInfo(
                'opencode', 'opencode', version, catalog,
                models_source=BackendInfo.SOURCE_CATALOG_CACHE,
                models_note=cache_note,
                reasoning_supported=False,
                reasoning_source=BackendInfo.REASONING_SOURCE_CONFIG,
                reasoning_note=opencode_reasoning_note,
                diagnostics=diagnostics,
            )

        return BackendInfo(
            'opencode', 'opencode', version, [],
            models_source=BackendInfo.SOURCE_UNKNOWN,
            models_note=(
                'Could not enumerate models: `opencode models` failed'
                f' ({note or "no output"}); catalog cache unusable'
                f' ({catalog_note or "not found"}).'
                ' The backend still runs with its own default or configured model.'
            ),
            reasoning_supported=False,
            reasoning_source=BackendInfo.REASONING_SOURCE_CONFIG,
            reasoning_note=opencode_reasoning_note,
            diagnostics=diagnostics,
        )

    @staticmethod
    def _extract_namespaced_models_from_json(
        data: Any, diagnostics: list[str] | None = None
    ) -> list[str]:
        """Extract provider/model IDs from JSON output of `opencode models`."""
        items: list[Any] = []
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            for key in ('models', 'data', 'items'):
                candidate = data.get(key)
                if isinstance(candidate, list):
                    items = candidate
                    break
                if isinstance(candidate, dict):
                    for k, v in candidate.items():
                        if isinstance(k, str) and isinstance(v, dict):
                            items.append({'id': k, **v})
                    break
        models: list[str] = []
        seen: set[str] = set()
        for item in items:
            raw_id: str | None = None
            if isinstance(item, str):
                raw_id = item.strip()
            elif isinstance(item, dict):
                provider = item.get('provider') or item.get('providerID')
                slug = item.get('id') or item.get('slug') or item.get('model') or item.get('name')
                if isinstance(slug, str) and slug.strip():
                    slug = slug.strip()
                    if '/' in slug:
                        raw_id = slug
                    elif isinstance(provider, str) and provider.strip():
                        raw_id = f'{provider.strip()}/{slug}'
            if raw_id and _NAMESPACED_MODEL_RE.fullmatch(raw_id) and not raw_id.lower().startswith(('http://', 'https://')):
                if raw_id not in seen:
                    seen.add(raw_id)
                    models.append(raw_id)
        if models and diagnostics is not None:
            _record_diagnostic(diagnostics, 'opencode models returned JSON schema; parsed via schema-tolerant extractor.')
        return models

    @staticmethod
    def _probe_opencode_models_cli(
        *,
        force_refresh: bool = False,
        diagnostics: list[str] | None = None,
    ) -> tuple[list[str], str | None]:
        """Ask the CLI directly; returns (models, failure reason)."""
        success, raw_output = BackendDetector._run_probe(
            ['opencode', 'models'], timeout=15, force_refresh=force_refresh
        )
        if not success:
            return [], 'command failed or timed out'

        output = _strip_ansi(raw_output).strip()
        if not output:
            return [], 'empty output'

        # Schema drift: tolerate JSON output from future `opencode models` versions.
        if output[0] in ('[', '{'):
            try:
                parsed = json.loads(output)
            except json.JSONDecodeError:
                if diagnostics is not None:
                    _record_diagnostic(diagnostics, 'opencode models emitted malformed JSON; falling back to line parser.')
            else:
                json_models = BackendDetector._extract_namespaced_models_from_json(parsed, diagnostics=diagnostics)
                if json_models:
                    return json_models, None

        # Output is one or more `provider/model` IDs per line (they can nest
        # further, e.g. openrouter/anthropic/claude-sonnet); tolerate optional
        # bullet prefixes or trailing status annotations while rejecting error
        # lines, URLs, filesystem paths, and bare IDs without a namespace.
        models: list[str] = []
        seen: set[str] = set()
        used_annotated_format = False
        for raw_line in output.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            low = line.lower()
            if low.startswith(('error:', 'warn:', 'warning:', 'usage:', 'fatal:', 'http://', 'https://', '/', './', '~/')):
                continue
            candidate = line
            if re.match(r'^[-*•]\s+', candidate):
                candidate = re.sub(r'^[-*•]\s+', '', candidate, count=1).strip()
                used_annotated_format = True
            # Split off trailing columns/annotations if separated by whitespace
            parts = candidate.split()
            if not parts:
                continue
            token = parts[0]
            if len(parts) > 1:
                # Only accept trailing annotations when they look like metadata
                # (e.g. `(default)`, `[active]`, or separated by 2+ spaces / tab),
                # never arbitrary prose sentences like `foo/bar is not valid`.
                remainder = candidate[len(token):]
                is_columnar = remainder.startswith(('  ', '\t'))
                is_tagged = bool(re.match(r'^\s+[\(\[]', remainder))
                if not (is_columnar or is_tagged):
                    continue
                used_annotated_format = True
            if _NAMESPACED_MODEL_RE.fullmatch(token) and token not in seen:
                seen.add(token)
                models.append(token)

        if used_annotated_format and models and diagnostics is not None:
            _record_diagnostic(diagnostics, 'opencode models output used bulleted/annotated line format.')
        if not models:
            return [], 'unrecognized output format'
        return models, None

    @staticmethod
    def _extract_provider_models_from_mapping(
        body: dict[str, Any], diagnostics: list[str] | None = None
    ) -> list[str]:
        models: list[str] = []
        seen: set[str] = set()
        used_list_models = False
        skipped = 0

        for provider_key, provider_data in body.items():
            if not isinstance(provider_key, str) or not provider_key.strip() or not isinstance(provider_data, dict):
                continue
            provider_models = provider_data.get('models')
            if isinstance(provider_models, dict):
                for model_id, model_info in provider_models.items():
                    if not isinstance(model_id, str) or not model_id.strip():
                        skipped += 1
                        continue
                    if isinstance(model_info, dict) and (
                        model_info.get('status') == 'deprecated' or model_info.get('deprecated') is True
                    ):
                        continue
                    namespaced = f'{provider_key}/{model_id.strip()}'
                    if namespaced not in seen:
                        seen.add(namespaced)
                        models.append(namespaced)
            elif isinstance(provider_models, list):
                used_list_models = True
                for item in provider_models:
                    if isinstance(item, str) and item.strip():
                        model_id = item.strip()
                    elif isinstance(item, dict):
                        if item.get('status') == 'deprecated' or item.get('deprecated') is True:
                            continue
                        raw_id = item.get('id') or item.get('slug') or item.get('name') or item.get('model')
                        model_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else ''
                    else:
                        skipped += 1
                        continue
                    if not model_id:
                        skipped += 1
                        continue
                    namespaced = model_id if '/' in model_id else f'{provider_key}/{model_id}'
                    if namespaced not in seen:
                        seen.add(namespaced)
                        models.append(namespaced)

        if diagnostics is not None:
            if used_list_models and models:
                _record_diagnostic(diagnostics, 'opencode catalog cache used list-shaped provider.models schema.')
            if skipped:
                _record_diagnostic(diagnostics, f'opencode catalog cache skipped {skipped} malformed model entries.')
        return models

    @staticmethod
    def _probe_opencode_catalog_cache(
        *, diagnostics: list[str] | None = None
    ) -> tuple[list[str], str | None]:
        """Read the models-dev catalog cache; returns (models, failure reason).

        This is a public catalog snapshot, not an account capability check.
        """
        db_path = Path.home() / '.local' / 'share' / 'opencode' / 'opencode.db'
        if not db_path.exists():
            return [], 'no catalog cache file'

        conn: sqlite3.Connection | None = None
        try:
            try:
                uri = f'{db_path.resolve().as_uri()}?mode=ro'
                conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            except (sqlite3.Error, ValueError, OSError):
                conn = sqlite3.connect(str(db_path), timeout=2.0)

            cursor = conn.cursor()
            cursor.execute(
                "SELECT key, value FROM kv WHERE key IN "
                "('models-dev:catalog', 'models:catalog', 'models.dev:catalog', 'provider:catalog') "
                "LIMIT 4"
            )
            rows = cursor.fetchall()
            if not rows:
                return [], 'catalog cache is empty'

            priority = {
                'models-dev:catalog': 0,
                'models:catalog': 1,
                'models.dev:catalog': 2,
                'provider:catalog': 3,
            }
            rows.sort(key=lambda r: priority.get(str(r[0]), 99))
            raw_value = rows[0][1]

            catalog_data = json.loads(raw_value)
            body: Any = None
            if isinstance(catalog_data, dict):
                if isinstance(catalog_data.get('body'), str):
                    body = json.loads(catalog_data['body'])
                elif isinstance(catalog_data.get('body'), (dict, list)):
                    body = catalog_data['body']
                    if diagnostics is not None:
                        _record_diagnostic(diagnostics, 'opencode catalog cache stored inline JSON body instead of string.')
                elif isinstance(catalog_data.get('providers'), dict):
                    body = catalog_data['providers']
                    if diagnostics is not None:
                        _record_diagnostic(diagnostics, 'opencode catalog cache used top-level providers wrapper.')
                elif isinstance(catalog_data.get('data'), (dict, list)):
                    body = catalog_data['data']
                    if diagnostics is not None:
                        _record_diagnostic(diagnostics, 'opencode catalog cache used top-level data wrapper.')
                elif any(isinstance(v, dict) and 'models' in v for v in catalog_data.values()):
                    body = catalog_data
                    if diagnostics is not None:
                        _record_diagnostic(diagnostics, 'opencode catalog cache stored direct provider mapping without body wrapper.')
                else:
                    return [], 'catalog cache has an unexpected structure'
            else:
                return [], 'catalog cache has an unexpected structure'

            if isinstance(body, dict):
                models = BackendDetector._extract_provider_models_from_mapping(body, diagnostics=diagnostics)
                if not models:
                    return [], 'catalog cache has no models'
                return models, None

            if isinstance(body, list):
                # Preserve exact error note for empty/unusable array body (e.g. `{"body": "[]"}`),
                # while gracefully parsing non-empty list-of-models schema drift!
                list_models = BackendDetector._extract_namespaced_models_from_json(body, diagnostics=diagnostics)
                if list_models:
                    return list_models, None
                return [], 'catalog cache body is not a mapping'

            return [], 'catalog cache body is not a mapping'

        except (sqlite3.Error, json.JSONDecodeError, KeyError, TypeError, AttributeError, ValueError) as exc:
            if diagnostics is not None:
                _record_diagnostic(diagnostics, f'opencode catalog cache unreadable: {exc.__class__.__name__}.')
            return [], 'catalog cache is corrupt or unreadable'
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    @staticmethod
    def _tokenize_effort_choices(raw_choices: str) -> list[str]:
        """Parse comma/pipe/slash/`or`-separated effort choice tokens."""
        # Normalize `a, b, or c` into `a, b, c` before splitting.
        cleaned = re.sub(r'\bor\b', ',', raw_choices, flags=re.IGNORECASE)
        parts = re.split(r'[,|/]+', cleaned)
        levels: list[str] = []
        for part in parts:
            token = part.strip().strip('"\'`<>[]().;:').strip()
            if not token:
                continue
            if token.lower() in _CLAUDE_NOISE_TOKENS:
                continue
            if _SAFE_REASONING_TOKEN_RE.fullmatch(token) and token not in levels:
                levels.append(token)
        return levels

    @staticmethod
    def _parse_claude_effort_levels(
        help_output: str,
        *,
        diagnostics: list[str] | None = None,
    ) -> tuple[bool, list[str]]:
        """Parse `--effort <level>` options from `claude --help` output with drift tolerance."""
        cleaned_help = _strip_ansi(help_output or '')
        if not cleaned_help or not re.search(r'(?:^|[\s,])--effort(?:\b|=)', cleaned_help, re.MULTILINE):
            return False, []

        lines = cleaned_help.splitlines()
        block_lines: list[str] = []
        capturing = False
        for line in lines:
            if not capturing:
                if re.search(r'(?:^|[\s,])--effort(?:\b|=)', line):
                    capturing = True
                    block_lines.append(line)
                continue
            stripped = line.strip()
            if not stripped:
                break
            if re.match(r'^-{1,2}[A-Za-z0-9]', stripped):
                break
            if re.match(r'^[A-Z][A-Za-z0-9 _-]+:$', stripped):
                break
            block_lines.append(line)
            if len(block_lines) >= 6:
                break

        block = ' '.join(part.strip() for part in block_lines)
        levels: list[str] = []
        format_used: str | None = None

        # Strategy 1: Explicit choices / allowed values / one of clauses (bracketed, parenthesized, or inline).
        choices_match = re.search(
            r'(?:choices|allowed\s+values|possible\s+values|valid\s+values|values|options|one\s+of)\s*[:=]\s*([^\)\];\n]+)',
            block,
            re.IGNORECASE,
        )
        if choices_match:
            candidate = BackendDetector._tokenize_effort_choices(choices_match.group(1))
            if candidate:
                levels = candidate
                format_used = 'choices_clause'

        # Strategy 2: Pipe-separated inline value list like `<low|medium|high>`, `[low|medium|high]`, `(low|medium|high)`.
        if not levels:
            pipe_match = re.search(r'[\<\[\(]\s*([A-Za-z0-9_.-]+(?:\s*\|\s*[A-Za-z0-9_.-]+)+)\s*[\>\]\)]', block)
            if pipe_match:
                candidate = BackendDetector._tokenize_effort_choices(pipe_match.group(1))
                if candidate:
                    levels = candidate
                    format_used = 'pipe_list'

        # Strategy 3: Canonical parenthesized list `(low, medium, high, ...)`, skipping `(default: ...)` / `(env: ...)`.
        if not levels:
            for paren_match in re.finditer(r'\(([^()]{2,200})\)', block):
                inner = paren_match.group(1).strip()
                if not inner:
                    continue
                if re.match(r'^(?:default|env|deprecated|experimental|optional|required)\b', inner, re.IGNORECASE):
                    continue
                if ',' not in inner and '|' not in inner and '/' not in inner:
                    continue
                candidate = BackendDetector._tokenize_effort_choices(inner)
                if len(candidate) >= 2:
                    levels = candidate
                    format_used = 'paren_list'
                    break

        if diagnostics is not None:
            if format_used in ('choices_clause', 'pipe_list'):
                _record_diagnostic(diagnostics, f'claude --help used alternate effort format ({format_used}).')
            elif not levels:
                _record_diagnostic(diagnostics, 'claude --help advertised --effort but effort choices could not be parsed.')
            unknown = [lvl for lvl in levels if lvl not in _CANONICAL_REASONING_ORDER]
            if unknown:
                _record_diagnostic(diagnostics, f'claude --help advertised non-canonical effort levels: {", ".join(unknown)}.')

        return True, levels

    @staticmethod
    def _detect_claude_code(*, force_refresh: bool = False) -> BackendInfo | None:
        """Detect Claude Code installation."""
        success, output = BackendDetector._run_probe(
            ['claude', '--version'], timeout=5, force_refresh=force_refresh
        )
        if not success:
            return None

        diagnostics: list[str] = []
        version = BackendDetector._first_version_line(output, fallback='unknown')

        help_ok, help_output = BackendDetector._run_probe(
            ['claude', '--help'], timeout=5, force_refresh=force_refresh
        )
        has_effort, effort_levels = (
            BackendDetector._parse_claude_effort_levels(help_output, diagnostics=diagnostics)
            if help_ok
            else (False, [])
        )
        if has_effort and effort_levels:
            reasoning_supported = True
            reasoning_source = BackendInfo.REASONING_SOURCE_CLI_HELP
            reasoning_note = (
                'Parsed from `claude --help` (--effort); effective support depends on the selected Claude model.'
            )
        elif has_effort:
            reasoning_supported = False
            reasoning_source = BackendInfo.REASONING_SOURCE_UNKNOWN
            reasoning_note = (
                '`claude --help` exposes --effort but did not list allowed levels; '
                'CLI default will be used unless configured explicitly.'
            )
        else:
            reasoning_supported = False
            reasoning_source = BackendInfo.REASONING_SOURCE_UNSUPPORTED
            reasoning_note = 'This Claude Code CLI version did not advertise --effort in `--help`.'

        return BackendInfo(
            'claude-code', 'claude', version, [],
            models_source=BackendInfo.SOURCE_UNKNOWN,
            models_note=(
                'Claude Code exposes no model-listing command; it uses its own '
                'default or the model set via `claude config` / --model.'
            ),
            reasoning_supported=reasoning_supported,
            reasoning_levels=effort_levels,
            reasoning_default=None,
            reasoning_source=reasoning_source,
            reasoning_note=reasoning_note,
            diagnostics=diagnostics,
        )

    @staticmethod
    def _detect_copilot(*, force_refresh: bool = False) -> BackendInfo | None:
        """Detect GitHub Copilot via `gh copilot` extension or standalone `copilot` CLI."""
        diagnostics: list[str] = []

        if shutil.which('gh'):
            success, _help_out = BackendDetector._run_probe(
                ['gh', 'copilot', '--help'], timeout=5, force_refresh=force_refresh
            )
            if success:
                _v_ok, version_output = BackendDetector._run_probe(
                    ['gh', '--version'], timeout=5, force_refresh=force_refresh
                )
                version = BackendDetector._first_version_line(version_output, fallback='unknown')
                return BackendInfo(
                    'copilot', 'gh', version, [],
                    models_source=BackendInfo.SOURCE_UNKNOWN,
                    models_note='Copilot CLI does not expose model selection; the service chooses the model.',
                    reasoning_supported=False,
                    reasoning_levels=[],
                    reasoning_default=None,
                    reasoning_source=BackendInfo.REASONING_SOURCE_UNSUPPORTED,
                    reasoning_note='Copilot CLI does not expose a reasoning effort option.',
                    diagnostics=diagnostics,
                )

        # Fallback: standalone `copilot` CLI (@github/copilot) when `gh copilot` is unavailable.
        if shutil.which('copilot'):
            ok, version_output = BackendDetector._run_probe(
                ['copilot', '--version'], timeout=5, force_refresh=force_refresh
            )
            if not ok:
                ok, version_output = BackendDetector._run_probe(
                    ['copilot', '--help'], timeout=5, force_refresh=force_refresh
                )
            if ok:
                version = BackendDetector._first_version_line(version_output, fallback='installed')
                _record_diagnostic(
                    diagnostics,
                    'Detected standalone `copilot` CLI; `gh copilot` extension was not available.',
                )
                return BackendInfo(
                    'copilot', 'copilot', version, [],
                    models_source=BackendInfo.SOURCE_UNKNOWN,
                    models_note=(
                        'Detected standalone `copilot` CLI (no model enumeration); '
                        'note that the Copilot adapter launches via `gh copilot` when available.'
                    ),
                    reasoning_supported=False,
                    reasoning_levels=[],
                    reasoning_default=None,
                    reasoning_source=BackendInfo.REASONING_SOURCE_UNSUPPORTED,
                    reasoning_note='Copilot CLI does not expose a reasoning effort option.',
                    diagnostics=diagnostics,
                )

        return None

    @staticmethod
    def _detect_codex(*, force_refresh: bool = False) -> BackendInfo | None:
        """Detect Codex CLI installation."""
        success, output = BackendDetector._run_probe(
            ['codex', '--version'], timeout=5, force_refresh=force_refresh
        )
        if not success:
            return None

        diagnostics: list[str] = []
        version = BackendDetector._first_version_line(output, fallback='unknown')

        parsed = BackendDetector._parse_codex_cache_and_config(diagnostics=diagnostics)
        return BackendInfo(
            'codex', 'codex', version, parsed['models'],
            models_source=parsed['models_source'],
            models_note=parsed['models_note'],
            reasoning_supported=parsed['reasoning_supported'],
            reasoning_levels=parsed['reasoning_levels'],
            reasoning_default=parsed['reasoning_default'],
            reasoning_source=parsed['reasoning_source'],
            reasoning_note=parsed['reasoning_note'],
            model_reasoning=parsed['model_reasoning'],
            diagnostics=diagnostics,
        )

    @staticmethod
    def detect_backend(name: str, *, force_refresh: bool = False) -> BackendInfo | None:
        """Detect a single backend by name without probing unrelated CLIs."""
        token = _FORCE_REFRESH.set(bool(force_refresh))
        try:
            if name == 'copilot':
                if not (shutil.which('gh') or shutil.which('copilot')):
                    return None
                cmd = 'gh' if shutil.which('gh') else 'copilot'
                return BackendDetector._detect_safely('copilot', cmd, BackendDetector._detect_copilot)

            mapping = {
                'opencode': ('opencode', BackendDetector._detect_opencode),
                'claude-code': ('claude', BackendDetector._detect_claude_code),
                'codex': ('codex', BackendDetector._detect_codex),
            }
            spec = mapping.get(name)
            if spec is None:
                return None
            cmd, fn = spec
            if not shutil.which(cmd):
                return None
            return BackendDetector._detect_safely(name, cmd, fn)
        finally:
            _FORCE_REFRESH.reset(token)

    @staticmethod
    def _codex_home() -> Path:
        raw = os.environ.get('CODEX_HOME', '').strip()
        if raw:
            return Path(raw).expanduser()
        return Path.home() / '.codex'

    @staticmethod
    def _extract_codex_cache_entries(
        data: Any, diagnostics: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Normalize Codex models_cache.json payload into a list of model dicts."""
        raw_items: Any = None
        schema_note: str | None = None

        if isinstance(data, list):
            raw_items = data
            schema_note = 'codex models_cache.json used top-level list schema.'
        elif isinstance(data, dict):
            if 'models' in data:
                raw_items = data.get('models')
                if isinstance(raw_items, dict):
                    schema_note = 'codex models_cache.json used dict-keyed models mapping.'
            elif 'data' in data:
                inner = data.get('data')
                if isinstance(inner, dict) and 'models' in inner:
                    raw_items = inner.get('models')
                    schema_note = 'codex models_cache.json used nested data.models wrapper.'
                else:
                    raw_items = inner
                    schema_note = 'codex models_cache.json used top-level data wrapper.'
            elif 'items' in data:
                raw_items = data.get('items')
                schema_note = 'codex models_cache.json used top-level items wrapper.'
            elif isinstance(data.get('catalog'), dict) and 'models' in data['catalog']:
                raw_items = data['catalog'].get('models')
                schema_note = 'codex models_cache.json used nested catalog.models wrapper.'
            else:
                if diagnostics is not None:
                    _record_diagnostic(diagnostics, 'codex models_cache.json has an unrecognized top-level schema.')
                return []
        else:
            if diagnostics is not None:
                _record_diagnostic(diagnostics, 'codex models_cache.json root is neither object nor array.')
            return []

        if schema_note and diagnostics is not None:
            _record_diagnostic(diagnostics, schema_note)

        entries: list[dict[str, Any]] = []
        skipped = 0

        if isinstance(raw_items, dict):
            for key, val in raw_items.items():
                if not isinstance(key, str) or not key.strip():
                    skipped += 1
                    continue
                if isinstance(val, dict):
                    merged = dict(val)
                    merged.setdefault('slug', key.strip())
                    entries.append(merged)
                elif val is True or isinstance(val, str):
                    entries.append({'slug': key.strip()})
                else:
                    skipped += 1
        elif isinstance(raw_items, list):
            has_dict_entries = any(isinstance(item, dict) for item in raw_items)
            for item in raw_items:
                if isinstance(item, dict):
                    entries.append(item)
                elif not has_dict_entries and isinstance(item, str) and _SAFE_MODEL_TOKEN_RE.fullmatch(item.strip()):
                    entries.append({'slug': item.strip()})
                else:
                    skipped += 1
            if not has_dict_entries and entries and diagnostics is not None:
                _record_diagnostic(diagnostics, 'codex models_cache.json used bare string model list.')
        elif raw_items is not None:
            if diagnostics is not None:
                _record_diagnostic(diagnostics, 'codex models_cache.json models container has unexpected type.')
            return []

        if skipped and diagnostics is not None:
            _record_diagnostic(diagnostics, f'codex models_cache.json skipped {skipped} malformed model entries.')
        return entries

    @staticmethod
    def _extract_codex_model_reasoning(
        model: dict[str, Any], diagnostics: list[str] | None = None
    ) -> tuple[list[str], str | None]:
        """Extract (levels, default_level) from a single Codex model entry."""
        raw_levels: Any = None
        for key in (
            'supported_reasoning_levels',
            'reasoning_levels',
            'reasoning_efforts',
            'supported_efforts',
            'efforts',
        ):
            if key in model:
                raw_levels = model.get(key)
                if key != 'supported_reasoning_levels' and diagnostics is not None:
                    _record_diagnostic(diagnostics, f'codex models_cache.json used alternate reasoning key `{key}`.')
                break

        nested_reasoning = model.get('reasoning') if isinstance(model.get('reasoning'), dict) else None
        if raw_levels is None and nested_reasoning is not None:
            raw_levels = (
                nested_reasoning.get('levels')
                or nested_reasoning.get('supported_levels')
                or nested_reasoning.get('efforts')
            )
            if raw_levels is not None and diagnostics is not None:
                _record_diagnostic(diagnostics, 'codex models_cache.json used nested `reasoning` object.')

        if raw_levels is None and isinstance(model.get('capabilities'), dict):
            caps = model['capabilities']
            raw_levels = caps.get('reasoning_levels') or caps.get('supported_reasoning_levels')
            if raw_levels is not None and diagnostics is not None:
                _record_diagnostic(diagnostics, 'codex models_cache.json used nested `capabilities` reasoning levels.')

        levels: list[str] = []
        skipped_levels = 0
        if isinstance(raw_levels, list):
            for item in raw_levels:
                if isinstance(item, dict):
                    effort = (
                        item.get('effort')
                        or item.get('level')
                        or item.get('name')
                        or item.get('id')
                        or item.get('value')
                    )
                else:
                    effort = item
                if isinstance(effort, str):
                    cleaned = effort.strip()
                    if _SAFE_REASONING_TOKEN_RE.fullmatch(cleaned):
                        if cleaned not in levels:
                            levels.append(cleaned)
                        continue
                skipped_levels += 1
        elif isinstance(raw_levels, dict):
            for key, val in raw_levels.items():
                if val is False:
                    continue
                if isinstance(key, str) and _SAFE_REASONING_TOKEN_RE.fullmatch(key.strip()):
                    cleaned = key.strip()
                    if cleaned not in levels:
                        levels.append(cleaned)

        if skipped_levels and diagnostics is not None:
            _record_diagnostic(diagnostics, f'codex models_cache.json skipped {skipped_levels} malformed reasoning level entries.')

        raw_default: Any = None
        for key in ('default_reasoning_level', 'default_reasoning_effort', 'default_effort'):
            if model.get(key) is not None:
                raw_default = model.get(key)
                break
        if raw_default is None and nested_reasoning is not None:
            raw_default = nested_reasoning.get('default') or nested_reasoning.get('default_level')
        default_level = (
            raw_default.strip()
            if isinstance(raw_default, str) and _SAFE_REASONING_TOKEN_RE.fullmatch(raw_default.strip())
            else None
        )
        return levels, default_level

    @staticmethod
    def _parse_codex_cache_and_config(
        *, diagnostics: list[str] | None = None
    ) -> dict[str, Any]:
        """Single-pass read of Codex models_cache.json + config.toml fallback."""
        codex_home = BackendDetector._codex_home()
        cache_path = codex_home / 'models_cache.json'

        models: list[str] = []
        seen_models: set[str] = set()
        model_reasoning: dict[str, dict[str, Any]] = {}
        union_levels: list[str] = []
        cache_state = 'missing'  # 'missing' | 'unreadable' | 'loaded'

        if cache_path.exists():
            try:
                with open(cache_path, 'r', encoding='utf-8-sig') as f:
                    data = json.load(f)
                cache_state = 'loaded'
            except (json.JSONDecodeError, OSError, UnicodeError) as exc:
                cache_state = 'unreadable'
                if diagnostics is not None:
                    _record_diagnostic(diagnostics, f'codex models_cache.json is unreadable: {exc.__class__.__name__}.')
                data = None

            if cache_state == 'loaded':
                entries = BackendDetector._extract_codex_cache_entries(data, diagnostics=diagnostics)
                used_alt_slug = False
                unknown_visibilities: set[str] = set()
                for entry in entries:
                    slug: str | None = None
                    for key in ('slug', 'id', 'name', 'model'):
                        val = entry.get(key)
                        if isinstance(val, str) and val.strip():
                            slug = val.strip()
                            if key != 'slug':
                                used_alt_slug = True
                            break
                    if not slug or not _SAFE_MODEL_TOKEN_RE.fullmatch(slug):
                        continue

                    if entry.get('hidden') is True or entry.get('enabled') is False or entry.get('deprecated') is True:
                        continue
                    if isinstance(entry.get('status'), str) and entry['status'].strip().lower() == 'deprecated':
                        continue

                    visibility = entry.get('visibility', 'list')
                    if not isinstance(visibility, str):
                        continue
                    vis_norm = visibility.strip().lower()
                    if vis_norm in _CODEX_HIDDEN_VALUES:
                        continue
                    if vis_norm not in _CODEX_VISIBLE_VALUES:
                        unknown_visibilities.add(visibility)
                        continue

                    if slug not in seen_models:
                        seen_models.add(slug)
                        models.append(slug)

                    levels, default_level = BackendDetector._extract_codex_model_reasoning(
                        entry, diagnostics=diagnostics
                    )
                    if levels:
                        model_reasoning[slug] = {'levels': levels, 'default': default_level}
                        for lvl in levels:
                            if lvl not in union_levels:
                                union_levels.append(lvl)

                if diagnostics is not None:
                    if used_alt_slug:
                        _record_diagnostic(diagnostics, 'codex models_cache.json used alternate model identifier field (id/name/model).')
                    if unknown_visibilities:
                        _record_diagnostic(
                            diagnostics,
                            f'codex models_cache.json skipped unknown visibility values: {", ".join(sorted(unknown_visibilities))}.',
                        )

        # Resolve model source & config.toml fallback when cache had no models.
        models_source = BackendInfo.SOURCE_UNKNOWN
        models_note: str | None = None
        if models:
            models_source = BackendInfo.SOURCE_CACHE
            models_note = "From Codex's own model cache; per-model call availability is not verified."
        else:
            config_path = codex_home / 'config.toml'
            if config_path.exists():
                try:
                    import tomllib

                    raw_toml = config_path.read_text(encoding='utf-8-sig')
                    config = tomllib.loads(raw_toml)
                    model = config.get('model') if isinstance(config, dict) else None
                    if isinstance(model, str) and model.strip():
                        models = [model.strip()]
                        models_source = BackendInfo.SOURCE_CONFIG
                        models_note = (
                            'The model configured in ~/.codex/config.toml; '
                            'call availability is not verified.'
                        )
                except (OSError, ValueError, UnicodeError) as exc:
                    if diagnostics is not None:
                        _record_diagnostic(diagnostics, f'codex config.toml could not be parsed: {exc.__class__.__name__}.')

            if not models:
                models_source = BackendInfo.SOURCE_UNKNOWN
                models_note = (
                    'Codex exposes no model-listing command and no usable cache/config was found; '
                    'the backend runs with its own default or the model set in ~/.codex/config.toml.'
                )

        # Resolve reasoning capabilities
        if union_levels:
            ordered_levels = [lvl for lvl in _CANONICAL_REASONING_ORDER if lvl in union_levels] + [
                lvl for lvl in union_levels if lvl not in _CANONICAL_REASONING_ORDER
            ]
            unknown_levels = [lvl for lvl in ordered_levels if lvl not in _CANONICAL_REASONING_ORDER]
            if unknown_levels and diagnostics is not None:
                _record_diagnostic(
                    diagnostics,
                    f'codex models_cache.json included non-canonical reasoning levels: {", ".join(unknown_levels)}.',
                )
            reasoning_supported = True
            reasoning_levels = ordered_levels
            reasoning_default = None
            reasoning_source = BackendInfo.REASONING_SOURCE_CACHE
            reasoning_note = "Read from Codex's local models_cache.json (passed via `-c model_reasoning_effort=<level>`)."
        else:
            reasoning_supported = False
            reasoning_levels = []
            reasoning_default = None
            reasoning_source = BackendInfo.REASONING_SOURCE_UNKNOWN
            if cache_state == 'missing':
                reasoning_note = (
                    'Codex model cache (~/.codex/models_cache.json) not found; '
                    'reasoning levels are hidden and the CLI default will be used.'
                )
            elif cache_state == 'unreadable':
                reasoning_note = (
                    'Codex model cache (~/.codex/models_cache.json) is unreadable; '
                    'reasoning levels are hidden and the CLI default will be used.'
                )
            else:
                reasoning_note = (
                    'Codex model cache did not include supported_reasoning_levels; '
                    'reasoning levels are hidden and the CLI default will be used.'
                )

        return {
            'models': models,
            'models_source': models_source,
            'models_note': models_note,
            'reasoning_supported': reasoning_supported,
            'reasoning_levels': reasoning_levels,
            'reasoning_default': reasoning_default,
            'reasoning_source': reasoning_source,
            'reasoning_note': reasoning_note,
            'model_reasoning': model_reasoning,
        }

    @staticmethod
    def _probe_codex_reasoning() -> tuple[
        bool, list[str], str | None, str, str | None, dict[str, dict[str, Any]]
    ]:
        """Read per-model reasoning levels from $CODEX_HOME/models_cache.json."""
        parsed = BackendDetector._parse_codex_cache_and_config()
        return (
            parsed['reasoning_supported'],
            parsed['reasoning_levels'],
            parsed['reasoning_default'],
            parsed['reasoning_source'],
            parsed['reasoning_note'],
            parsed['model_reasoning'],
        )

    @staticmethod
    def _probe_codex_models() -> tuple[list[str], str, str | None]:
        """Read models from Codex's own cache/config; returns (models, source, note)."""
        parsed = BackendDetector._parse_codex_cache_and_config()
        return parsed['models'], parsed['models_source'], parsed['models_note']


def main() -> None:
    """CLI tool to test backend detection."""
    print('Detecting AI backends...\n')

    backends = BackendDetector.detect_all()

    if not backends:
        print('No AI backend found.')
        print('\nPlease install one of:')
        print('  • OpenCode: https://github.com/opencode-ai/opencode')
        print('  • Claude Code: https://docs.anthropic.com/claude-code')
        print('  • GitHub Copilot: gh extension install github/gh-copilot')
        print('  • Codex CLI: https://github.com/openai/codex-cli')
        sys.exit(1)

    print(f'Found {len(backends)} backend(s):\n')

    for i, backend in enumerate(backends, 1):
        print(f'{i}. {backend.name}')
        print(f'   Command: {backend.command}')
        print(f'   Version: {backend.version}')
        if backend.models:
            print(f'   Models: {", ".join(backend.models[:3])}{"..." if len(backend.models) > 3 else ""}')
            print(f'   Source: {backend.models_source}')
            if not backend.models_call_verified:
                print('   Call availability: not verified (enumeration only)')
        elif backend.models_note:
            print(f'   Models: (not enumerated — {backend.models_note})')
        print()


if __name__ == '__main__':
    main()
