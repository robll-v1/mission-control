from __future__ import annotations

import copy
import math
import os
import stat
import sys
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

_MAX_CONFIG_BYTES = 1_048_576  # 1 MiB guard against special/oversized files
_TRUTHY_ENV_VALUES = frozenset({'1', 'true', 'yes', 'on'})
_FALSY_ENV_VALUES = frozenset({'0', 'false', 'no', 'off'})


class ConfigError(RuntimeError):
    """A config file exists but cannot be parsed."""


class UnsafePRBackendError(ValueError):
    """Raised when an untrusted PR task targets a backend without PR isolation."""


DEFAULT_CONFIG: dict[str, Any] = {
    'review': {
        'exclude_paths': [],
        'presets': {},
        'fail_on': None,
        'suppress': [],
    },
    'backend': {
        'default': 'opencode',
    },
    'context': {
        'adaptive_budget': True,
        'hunk_snippets_enabled': True,
        'include_recent_commits': 8,
        'candidate_files_limit': 12,
        'keywords_limit': 12,
        'top_level_entries_limit': 12,
        'include_top_level_entries': False,
        'hunk_snippet_file_limit': 3,
        'hunk_snippet_hunks_per_file': 1,
        'hunk_snippet_context_lines': 8,
    },
    'execution': {
        'idle_timeout_sec': 180,
        'allow_unsafe_pr_backend': False,
    },
    'worktree': {
        'auto_cleanup': True,
        'prune_on_start': True,
    },
    'validation': {
        'default_mode': 'standard',
        'checks': {},
    },
    'matching': {
        'semantic_judge': False,
        'semantic_backend': 'auto',
        'semantic_model': '',
        'semantic_timeout_sec': 20.0,
        'semantic_max_pairs': 40,
        'semantic_promote_confidence': 0.70,
        'semantic_veto_confidence': 0.75,
    },
}


def _global_config_path() -> Path:
    """Locate the user-level config file in a platform-appropriate place.

    * ``XDG_CONFIG_HOME`` / ``~/.config/amc/config.yaml`` on macOS & Linux.
    * ``%APPDATA%\\amc\\config.yaml`` on Windows (with a fall-back to the
      Linux-style location so legacy installs keep working).
    """
    xdg = os.environ.get('XDG_CONFIG_HOME', '')
    if xdg:
        return Path(xdg) / 'amc' / 'config.yaml'
    if sys.platform == 'win32':
        appdata = os.environ.get('APPDATA')
        if appdata:
            primary = Path(appdata) / 'amc' / 'config.yaml'
            legacy = Path.home() / '.config' / 'amc' / 'config.yaml'
            if primary.exists() or not legacy.exists():
                return primary
            return legacy
    return Path.home() / '.config' / 'amc' / 'config.yaml'


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge override into base (override wins)."""
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _drop_unset_values(mapping: dict) -> dict:
    """Copy ``mapping`` without blank strings or nulls, at any depth."""
    cleaned: dict = {}
    for key, value in mapping.items():
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        cleaned[key] = _drop_unset_values(value) if isinstance(value, dict) else value
    return cleaned


def _without_unset_backend_values(layer: dict[str, Any]) -> dict[str, Any]:
    """Treat blank values under ``backend`` as "not set" for this layer.

    ``model: ''`` and ``variant: ''`` mean "let the agent decide", exactly
    like leaving the key out, and a blank ``default`` means no preference.
    Merged as plain values they used to override the layer below, so a
    project ``.amc.yaml`` written with ``model: ''`` (this repo's own, the
    README example, ``amc init`` with no model) silently discarded the model
    saved in the global config or on the Web model selection page.

    Only ``backend`` is treated this way: elsewhere a blank can be a real
    override, e.g. ``validation.checks.build.command: ''`` in a project turns
    off a check the global config enables.
    """
    backend = layer.get('backend')
    if not isinstance(backend, dict):
        return layer
    return {**layer, 'backend': _drop_unset_values(backend)}


def _load_yaml_file(path: Path, *, strict: bool = False, reject_symlink: bool = False) -> dict[str, Any]:
    """Read a YAML config file as UTF-8.

    Config files are written as UTF-8 (``amc init`` emits UTF-8, and users paste
    non-ASCII comments into them), but ``Path.read_text()`` without an explicit
    encoding decodes using the locale codepage. On a zh-CN/ja-JP Windows install
    that raises ``UnicodeDecodeError`` and the config is silently ignored, so the
    user gets default behaviour with no clue why. Decode explicitly, and warn
    rather than swallow so a broken config is visible.

    ``strict=True`` raises :class:`ConfigError` instead of warning, for callers
    about to rewrite the file — silently treating a parseable-but-recoverable
    file as empty and saving over it destroys the user's content.
    """
    fd = -1
    try:
        if reject_symlink and path.is_symlink():
            raise OSError(f'refusing symlinked config file: {path}')
        flags = (
            os.O_RDONLY
            | getattr(os, 'O_NONBLOCK', 0)
            | getattr(os, 'O_BINARY', 0)
            | (getattr(os, 'O_NOFOLLOW', 0) if reject_symlink else 0)
        )
        fd = os.open(str(path), flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f'not a regular file: {path}')
        if st.st_size > _MAX_CONFIG_BYTES:
            raise OSError(f'config file exceeds {_MAX_CONFIG_BYTES} bytes: {path}')
        with os.fdopen(fd, 'rb') as handle:
            fd = -1
            raw = handle.read(_MAX_CONFIG_BYTES + 1)
        if len(raw) > _MAX_CONFIG_BYTES:
            raise OSError(f'config file exceeds {_MAX_CONFIG_BYTES} bytes: {path}')
        loaded = yaml.safe_load(raw.decode('utf-8'))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        if strict:
            raise ConfigError(f'{path}: {exc}') from exc
        print(f'[amc] warning: ignoring unreadable config {path}: {exc}', file=sys.stderr)
        return {}
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        if strict:
            raise ConfigError(f'{path}: expected a mapping, got {type(loaded).__name__}')
        print(
            f'[amc] warning: ignoring config {path}: expected a mapping, got {type(loaded).__name__}',
            file=sys.stderr,
        )
        return {}
    return loaded


def load_repo_yaml_file(repo_path: str) -> dict[str, Any]:
    """Safely load ``<repo_path>/.amc.yaml`` without following symlinks escaping the repository."""
    if not repo_path or '\x00' in repo_path:
        return {}
    try:
        repo_root = Path(repo_path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return {}
    cfg_path = repo_root / '.amc.yaml'
    if not cfg_path.exists() and not cfg_path.is_symlink():
        return {}
    if cfg_path.is_symlink():
        try:
            resolved_cfg = cfg_path.resolve(strict=True)
            resolved_cfg.relative_to(repo_root)
        except (OSError, RuntimeError, ValueError) as exc:
            print(f'[amc] warning: ignoring symlinked config escaping repo {cfg_path}: {exc}', file=sys.stderr)
            return {}
        return _load_yaml_file(resolved_cfg, reject_symlink=True)
    return _load_yaml_file(cfg_path, reject_symlink=True)


def load_global_config(*, strict: bool = False) -> dict[str, Any]:
    """Load global user config from the platform config path."""
    path = _global_config_path()
    if not path.exists():
        return {}
    return _load_yaml_file(path, strict=strict)


def load_project_config(repo_path: str) -> dict[str, Any]:
    """Load the unmerged, untrusted project config layer."""
    return load_repo_yaml_file(repo_path)


def load_repo_config(repo_path: str) -> dict[str, Any]:
    """Load merged config: DEFAULT < global < project .amc.yaml."""
    # Layer 1: defaults
    merged = copy.deepcopy(DEFAULT_CONFIG)

    # Layer 2: global user config
    global_cfg = load_global_config()
    if global_cfg:
        merged = _deep_merge(merged, _without_unset_backend_values(global_cfg))

    # Layer 3: project-level .amc.yaml
    project_cfg = load_project_config(repo_path)
    if project_cfg:
        # Repository config is untrusted. It may select a model, but must
        # never control or erase the Direct API destination/credentials or
        # weaken untrusted-PR backend isolation policy.
        backend = project_cfg.get('backend')
        if 'backend' in project_cfg and not isinstance(backend, dict):
            project_cfg = copy.deepcopy(project_cfg)
            project_cfg.pop('backend', None)
        elif isinstance(backend, dict) and 'direct_api' in backend:
            direct_api = backend.get('direct_api')
            project_cfg = copy.deepcopy(project_cfg)
            if isinstance(direct_api, dict):
                project_cfg['backend']['direct_api'] = {
                    key: value for key, value in direct_api.items()
                    if key not in {'base_url', 'api_key', 'api_key_env', 'headers', 'wire_api'}
                }
            else:
                project_cfg['backend'].pop('direct_api', None)
        execution_cfg = project_cfg.get('execution')
        if 'execution' in project_cfg and not isinstance(execution_cfg, dict):
            project_cfg = copy.deepcopy(project_cfg)
            project_cfg.pop('execution', None)
        elif isinstance(execution_cfg, dict) and 'allow_unsafe_pr_backend' in execution_cfg:
            project_cfg = copy.deepcopy(project_cfg)
            project_cfg['execution'].pop('allow_unsafe_pr_backend', None)
        matching_cfg = project_cfg.get('matching')
        if 'matching' in project_cfg and not isinstance(matching_cfg, dict):
            project_cfg = copy.deepcopy(project_cfg)
            project_cfg.pop('matching', None)
        merged = _deep_merge(merged, _without_unset_backend_values(project_cfg))

    return merged


def is_unsafe_pr_backend_allowed(
    *,
    allow_unsafe_pr_backend: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True only when explicitly opted in via arg, trusted env, or global config.

    Repository-level ``.amc.yaml`` is untrusted and can NEVER enable this override.
    """
    if allow_unsafe_pr_backend is not None:
        return bool(allow_unsafe_pr_backend)
    env_map = os.environ if env is None else env
    raw_env = str(env_map.get('AMC_ALLOW_UNSAFE_PR_BACKEND', '') or '').strip().lower()
    if raw_env in _TRUTHY_ENV_VALUES:
        return True
    if raw_env in _FALSY_ENV_VALUES:
        return False
    global_cfg = load_global_config()
    exec_cfg = global_cfg.get('execution', {}) if isinstance(global_cfg, dict) else {}
    if isinstance(exec_cfg, dict) and exec_cfg.get('allow_unsafe_pr_backend') is True:
        return True
    return False


def ensure_pr_backend_safe(
    task: Any,
    adapter: Any,
    *,
    allow_unsafe_pr_backend: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Refuse untrusted ``pull_request`` execution on backends lacking PR isolation."""
    source_type = str(getattr(task, 'source_type', '') or '').strip().lower()
    if source_type != 'pull_request':
        return
    if bool(getattr(adapter, 'supports_untrusted_pr', False)):
        return
    if is_unsafe_pr_backend_allowed(allow_unsafe_pr_backend=allow_unsafe_pr_backend, env=env):
        return
    backend_name = str(getattr(adapter, 'name', None) or getattr(task, 'backend', None) or 'unknown')
    isolation_profile = str(getattr(adapter, 'isolation_profile', 'unisolated') or 'unisolated')
    raise UnsafePRBackendError(
        f'Refusing to review untrusted pull_request on backend "{backend_name}" '
        f'(isolation_profile={isolation_profile!r}, supports_untrusted_pr=False): '
        f'this backend cannot guarantee strict read-only and project-config isolation '
        f'against untrusted repository content. Use a PR-safe backend ("codex", '
        f'"claude-code", or "direct-api"), or explicitly opt in with '
        f'--allow-unsafe-pr-backend / allow_unsafe_pr_backend=True / '
        f'AMC_ALLOW_UNSAFE_PR_BACKEND=1.'
    )


def _clean_opt(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _extract_backend_section(cfg: dict[str, Any]) -> dict[str, Any]:
    cleaned = _without_unset_backend_values(cfg)
    section = cleaned.get('backend', {})
    return section if isinstance(section, dict) else {}


def _extract_agent_entry(section: dict[str, Any], agent: str) -> dict[str, Any]:
    entry = section.get(agent, {})
    return entry if isinstance(entry, dict) else {}


def _extract_reasoning(entry: dict[str, Any]) -> str | None:
    """Read reasoning effort from an agent config mapping, honoring `variant` alias."""
    return _clean_opt(entry.get('reasoning')) or _clean_opt(entry.get('variant'))


class _UnsetType:
    pass


UNSET = _UnsetType()


class SettingsResolver:
    """Single source of truth for resolving effective per-round RunSettings.

    Precedence per field (highest to lowest):
      round override > env (AMC_MODEL / AMC_REASONING) > review default > repo (.amc.yaml) > global > default

    Cross-agent isolation:
      When a higher layer selects a different agent (e.g. round switches from
      task's `codex` to `claude-code`), model and reasoning from the previous
      agent's review-level defaults are NEVER inherited. Config files are
      always looked up under `backend.<selected_agent>`.

    Explicit reset:
      Passing `round_model=None` or `round_reasoning=None` (as opposed to
      `UNSET`) explicitly forces CLI/model default (`None`) for this round,
      overriding env/review/repo/global values.
    """

    @staticmethod
    def resolve(
        repo_path: str | None = None,
        *,
        # Explicit round / CLI overrides (UNSET = not provided; None = explicit reset to default)
        round_agent: str | None | _UnsetType = UNSET,
        round_model: str | None | _UnsetType = UNSET,
        round_reasoning: str | None | _UnsetType = UNSET,
        round_language: str | None | _UnsetType = UNSET,
        round_focus: str | None = None,
        round_note: str | None = None,
        # Explicit CLI / SDK constructor overrides (beats env for matching agent;
        # still overridden by per-round overrides and isolated on agent switch)
        explicit_agent: str | None = None,
        explicit_model: str | None = None,
        explicit_reasoning: str | None = None,
        # Review (task)-level defaults
        review_agent: str | None = None,
        review_model: str | None = None,
        review_reasoning: str | None = None,
        review_language: str | None = None,
        review_focus: str = '',
        # Reserved optional speed tier
        speed: str | None = None,
    ):
        from agent_mission_control.core.context_compiler import DEFAULT_REVIEW_LANGUAGE, normalize_review_language
        from agent_mission_control.core.models import RunSettings

        default_agent = str(DEFAULT_CONFIG['backend']['default'])
        global_section = _extract_backend_section(load_global_config())
        repo_section: dict[str, Any] = {}
        if repo_path:
            repo_section = _extract_backend_section(load_repo_yaml_file(repo_path))

        global_default_agent = _clean_opt(global_section.get('default'))
        repo_default_agent = _clean_opt(repo_section.get('default'))

        # 1. Resolve agent
        configured_default_agent = repo_default_agent or global_default_agent or default_agent
        cleaned_round_agent = None if isinstance(round_agent, _UnsetType) else _clean_opt(round_agent)
        cleaned_explicit_agent = _clean_opt(explicit_agent)
        cleaned_review_agent = _clean_opt(review_agent)
        if cleaned_round_agent:
            selected_agent = cleaned_round_agent
            agent_source = 'round'
        elif cleaned_review_agent:
            selected_agent = cleaned_review_agent
            agent_source = 'review'
        elif cleaned_explicit_agent:
            selected_agent = cleaned_explicit_agent
            agent_source = 'explicit'
        elif repo_default_agent:
            selected_agent = repo_default_agent
            agent_source = 'repo'
        elif global_default_agent:
            selected_agent = global_default_agent
            agent_source = 'global'
        else:
            selected_agent = default_agent
            agent_source = 'default'

        # Cross-agent guard:
        # - Explicit constructor/CLI model/reasoning apply only when the selected
        #   agent still matches the explicit/base agent (beats env).
        # - Review-level model/reasoning only apply when the selected agent
        #   still matches the review's agent.
        # - AMC_MODEL / AMC_REASONING belong to AMC_BACKEND (when set) or the
        #   base agent (review agent, else explicit agent, else configured
        #   default). Switching to another agent must NOT inherit env vars.
        base_agent = cleaned_review_agent or cleaned_explicit_agent or configured_default_agent
        explicit_owner = cleaned_explicit_agent or base_agent
        explicit_matches_agent = selected_agent == explicit_owner
        effective_explicit_model = _clean_opt(explicit_model) if explicit_matches_agent else None
        effective_explicit_reasoning = _clean_opt(explicit_reasoning) if explicit_matches_agent else None

        review_matches_agent = (
            cleaned_review_agent is not None and cleaned_review_agent == selected_agent
        )
        effective_review_model = _clean_opt(review_model) if review_matches_agent else None
        effective_review_reasoning = _clean_opt(review_reasoning) if review_matches_agent else None

        env_owner_agent = _clean_opt(os.environ.get('AMC_BACKEND', '')) or base_agent
        env_applies = selected_agent == env_owner_agent

        repo_agent_cfg = _extract_agent_entry(repo_section, selected_agent)
        global_agent_cfg = _extract_agent_entry(global_section, selected_agent)
        env_model = _clean_opt(os.environ.get('AMC_MODEL', '')) if env_applies else None
        env_reasoning = _clean_opt(os.environ.get('AMC_REASONING', '')) if env_applies else None

        # 2. Resolve model
        if not isinstance(round_model, _UnsetType):
            resolved_model = _clean_opt(round_model)
            model_source = 'round'
        elif effective_explicit_model:
            resolved_model = effective_explicit_model
            model_source = 'explicit'
        elif env_model:
            resolved_model = env_model
            model_source = 'env'
        elif effective_review_model:
            resolved_model = effective_review_model
            model_source = 'review'
        elif _clean_opt(repo_agent_cfg.get('model')):
            resolved_model = _clean_opt(repo_agent_cfg.get('model'))
            model_source = 'repo'
        elif _clean_opt(global_agent_cfg.get('model')):
            resolved_model = _clean_opt(global_agent_cfg.get('model'))
            model_source = 'global'
        else:
            resolved_model = None
            model_source = 'default'

        # 3. Resolve reasoning (with `variant` backward-compat alias)
        if not isinstance(round_reasoning, _UnsetType):
            resolved_reasoning = _clean_opt(round_reasoning)
            reasoning_source = 'round'
        elif effective_explicit_reasoning:
            resolved_reasoning = effective_explicit_reasoning
            reasoning_source = 'explicit'
        elif env_reasoning:
            resolved_reasoning = env_reasoning
            reasoning_source = 'env'
        elif effective_review_reasoning:
            resolved_reasoning = effective_review_reasoning
            reasoning_source = 'review'
        elif _extract_reasoning(repo_agent_cfg):
            resolved_reasoning = _extract_reasoning(repo_agent_cfg)
            reasoning_source = 'repo'
        elif _extract_reasoning(global_agent_cfg):
            resolved_reasoning = _extract_reasoning(global_agent_cfg)
            reasoning_source = 'global'
        else:
            resolved_reasoning = None
            reasoning_source = 'default'

        # Unify effective reasoning with what the adapter can actually pass on
        # the CLI so /effective preview, Run records, and CLI argv agree.
        if resolved_reasoning is not None:
            if selected_agent == 'copilot':
                resolved_reasoning = None
                reasoning_source = 'unsupported'
            elif selected_agent == 'opencode' and resolved_model is None:
                resolved_reasoning = None
                reasoning_source = 'default'

        # 4. Resolve language
        cleaned_round_lang = None if isinstance(round_language, _UnsetType) else _clean_opt(round_language)
        cleaned_review_lang = _clean_opt(review_language)
        if cleaned_round_lang:
            resolved_language = normalize_review_language(cleaned_round_lang)
            language_source = 'round'
        elif cleaned_review_lang:
            resolved_language = normalize_review_language(cleaned_review_lang)
            language_source = 'review'
        else:
            resolved_language = DEFAULT_REVIEW_LANGUAGE
            language_source = 'default'

        resolved_focus = (round_focus if round_focus is not None else review_focus).strip()
        resolved_note = (round_note or '').strip()

        return RunSettings(
            agent=selected_agent,
            model=resolved_model,
            reasoning=resolved_reasoning,
            speed=_clean_opt(speed),
            language=resolved_language,
            focus=resolved_focus,
            note=resolved_note,
            sources={
                'agent': agent_source,
                'model': model_source,
                'reasoning': reasoning_source,
                'language': language_source,
            },
        )


def resolve_run_settings(
    repo_path: str | None = None,
    **kwargs: Any,
):
    """Convenience wrapper around :meth:`SettingsResolver.resolve`."""
    return SettingsResolver.resolve(repo_path, **kwargs)


def resolve_backend_config(
    repo_path: str,
    *,
    backend: str | None = None,
    model: str | None = None,
    reasoning: str | None = None,
    variant: str | None = None,
) -> dict[str, str | None]:
    """Resolve the selected backend and its model/variant from merged configuration.

    Kept as a thin backward-compatible view over :class:`SettingsResolver`.
    """
    eff_reasoning = reasoning if reasoning is not None else variant
    resolved = SettingsResolver.resolve(
        repo_path,
        round_agent=backend if backend is not None else UNSET,
        round_model=model if model is not None else UNSET,
        round_reasoning=eff_reasoning if eff_reasoning is not None else UNSET,
    )
    return {
        'backend': resolved.agent,
        'model': resolved.model,
        'variant': resolved.reasoning,
    }


_SEMANTIC_BACKEND_ALIASES: dict[str, str] = {
    'auto': 'auto',
    'direct-api': 'direct-api',
    'direct_api': 'direct-api',
    'directapi': 'direct-api',
    'claude': 'claude-code',
    'claude-code': 'claude-code',
    'claude_code': 'claude-code',
    'codex': 'codex',
}


def _clamp_finite_float(value: Any, default: float, *, minimum: float, maximum: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return max(minimum, min(maximum, parsed))


def _clamp_int_opt(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def resolve_semantic_matching_config(
    repo_path: str | None = None,
    *,
    trust_repo_config: bool = True,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve effective LLM semantic finding matcher settings.

    Precedence (highest to lowest):
      ``AMC_SEMANTIC_MATCHER`` / ``AMC_SEMANTIC_MATCHER_*`` env
      > repo ``.amc.yaml`` (ONLY when ``trust_repo_config=True``)
      > global ``config.yaml``
      > ``DEFAULT_CONFIG['matching']`` (disabled by default)
    """
    if repo_path and trust_repo_config:
        merged = load_repo_config(repo_path)
    else:
        merged = copy.deepcopy(DEFAULT_CONFIG)
        global_cfg = load_global_config()
        if global_cfg:
            merged = _deep_merge(merged, _without_unset_backend_values(global_cfg))

    section = merged.get('matching', {})
    if not isinstance(section, dict):
        section = {}

    enabled = section.get('semantic_judge') is True
    raw_backend = str(section.get('semantic_backend', 'auto') or 'auto').strip().lower()
    backend = _SEMANTIC_BACKEND_ALIASES.get(raw_backend, 'auto')
    model = _clean_opt(section.get('semantic_model'))
    timeout_sec = _clamp_finite_float(
        section.get('semantic_timeout_sec', 20.0), 20.0, minimum=1.0, maximum=120.0
    )
    max_pairs = _clamp_int_opt(
        section.get('semantic_max_pairs', 40), 40, minimum=1, maximum=200
    )
    promote_conf = _clamp_finite_float(
        section.get('semantic_promote_confidence', 0.70), 0.70, minimum=0.50, maximum=1.0
    )
    veto_conf = _clamp_finite_float(
        section.get('semantic_veto_confidence', 0.75), 0.75, minimum=0.50, maximum=1.0
    )

    env_map = os.environ if env is None else env
    raw_toggle = str(env_map.get('AMC_SEMANTIC_MATCHER', '') or '').strip().lower()
    if raw_toggle in _TRUTHY_ENV_VALUES:
        enabled = True
    elif raw_toggle in _FALSY_ENV_VALUES:
        enabled = False
    elif raw_toggle in _SEMANTIC_BACKEND_ALIASES and raw_toggle != 'auto':
        enabled = True
        backend = _SEMANTIC_BACKEND_ALIASES[raw_toggle]

    raw_env_backend = str(env_map.get('AMC_SEMANTIC_MATCHER_BACKEND', '') or '').strip().lower()
    if raw_env_backend in _SEMANTIC_BACKEND_ALIASES:
        backend = _SEMANTIC_BACKEND_ALIASES[raw_env_backend]

    env_model = _clean_opt(env_map.get('AMC_SEMANTIC_MATCHER_MODEL'))
    if env_model:
        model = env_model

    raw_env_timeout = env_map.get('AMC_SEMANTIC_MATCHER_TIMEOUT')
    if raw_env_timeout is not None and str(raw_env_timeout).strip():
        timeout_sec = _clamp_finite_float(raw_env_timeout, timeout_sec, minimum=1.0, maximum=120.0)

    return {
        'enabled': enabled,
        'backend': backend,
        'model': model,
        'timeout_sec': timeout_sec,
        'max_pairs': max_pairs,
        'promote_confidence': promote_conf,
        'veto_confidence': veto_conf,
    }


def save_global_config(config: dict[str, Any]) -> None:
    """Atomically save the full global config mapping."""
    path = _global_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix='.config.', dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            yaml.safe_dump(config, handle, default_flow_style=False, allow_unicode=True, sort_keys=False)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == 'posix':
            os.chmod(temp_path, 0o600)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


# Serialises read-modify-write cycles on the global config within this process:
# the backend serves /api/config/save from concurrent request threads, and the
# atomic replace inside save_global_config only prevents torn files, not the
# lost update where two savers both load the same base and the last write wins.
global_config_lock = threading.Lock()
