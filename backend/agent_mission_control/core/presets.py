"""Built-in and repository-defined review presets."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_mission_control.core.config import _load_yaml_file, load_global_config


@dataclass(frozen=True)
class ReviewPreset:
    name: str
    description: str
    focus: str
    include_paths: tuple[str, ...] = ()
    exclude_paths: tuple[str, ...] = ()
    source: str = 'builtin'


BUILTIN_PRESETS: dict[str, ReviewPreset] = {
    'security': ReviewPreset('security', 'Security vulnerabilities and trust boundaries', 'Check for authentication or authorization bypasses; SQL, command, XSS, path traversal, and SSRF injection; secret or token leakage; unsafe deserialization; symlink and TOCTOU file access; and escalation through untrusted repository configuration.'),
    'concurrency': ReviewPreset('concurrency', 'Concurrency, cleanup, and cancellation safety', 'Check for race conditions and TOCTOU bugs; deadlocks and inconsistent lock ordering; shared mutable state across threads, async tasks, or processes; unclosed subprocesses and file descriptors; and correct cleanup after cancellation and timeouts.'),
    'api': ReviewPreset('api', 'API and interface contract stability', 'Check for breaking schema, route, and CLI contract changes; correct HTTP status codes; input validation; pagination and idempotency; error handling; and serialization edge cases.'),
    'performance': ReviewPreset('performance', 'Runtime and resource efficiency', 'Check for O(n^2) hot loops; unbounded memory or buffer growth; N+1 database or network calls; blocking I/O on async event loops; and missing timeouts or resource bounds.'),
    'correctness': ReviewPreset('correctness', 'Logic and edge-case correctness', 'Check for logic bugs; boundary and off-by-one errors; null, empty, encoding, and Windows path edge cases; invalid state transitions; and missing error propagation.'),
}


def _paths(value: Any) -> tuple[str, ...] | None:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) or not item.strip() for item in value):
        return None
    return tuple(item.strip() for item in value)


def _merge_preset_entries(
    presets: dict[str, ReviewPreset],
    raw: Any,
    *,
    source: str,
    allow_builtin_override: bool,
) -> None:
    if not isinstance(raw, dict):
        return
    for raw_name, entry in raw.items():
        if not isinstance(raw_name, str) or not isinstance(entry, dict):
            continue
        name = raw_name.strip().lower()
        if not name or (not allow_builtin_override and name in BUILTIN_PRESETS):
            continue
        description, focus = entry.get('description'), entry.get('focus')
        include_paths, exclude_paths = _paths(entry.get('include_paths')), _paths(entry.get('exclude_paths'))
        if (not isinstance(description, str) or not description.strip()
                or not isinstance(focus, str) or not focus.strip()
                or include_paths is None or exclude_paths is None):
            continue
        presets[name] = ReviewPreset(name, description.strip(), focus.strip(), include_paths, exclude_paths, source)


def load_presets(repo_path: str | None = None) -> dict[str, ReviewPreset]:
    """Return built-ins plus trusted global presets and non-builtin repo presets.

    Untrusted repository `.amc.yaml` files cannot shadow built-in preset names
    such as ``security`` or ``concurrency``.
    """
    presets = dict(BUILTIN_PRESETS)

    global_cfg = load_global_config()
    global_review = global_cfg.get('review') if isinstance(global_cfg, dict) else None
    if isinstance(global_review, dict):
        _merge_preset_entries(
            presets,
            global_review.get('presets'),
            source='global',
            allow_builtin_override=True,
        )

    if repo_path:
        repo_cfg_path = Path(repo_path) / '.amc.yaml'
        if repo_cfg_path.exists():
            repo_cfg = _load_yaml_file(repo_cfg_path)
            repo_review = repo_cfg.get('review') if isinstance(repo_cfg, dict) else None
            if isinstance(repo_review, dict):
                _merge_preset_entries(
                    presets,
                    repo_review.get('presets'),
                    source='repo',
                    allow_builtin_override=False,
                )
    return presets


def resolve_preset(name: str, *, repo_path: str | None = None) -> ReviewPreset:
    normalized = name.strip().lower() if isinstance(name, str) else ''
    presets = load_presets(repo_path)
    if normalized not in presets:
        available = ', '.join(sorted(presets)) or '(none)'
        raise ValueError(f'Unknown review preset {name!r}. Available presets: {available}.')
    return presets[normalized]


def merge_preset_options(
    preset: ReviewPreset,
    *,
    review_focus: str = '',
    include_paths: list[str] | None = None,
    exclude_paths: list[str] | None = None,
) -> tuple[str, list[str], list[str]]:
    """Explicit include paths replace preset includes to allow narrowing; excludes union."""
    focus = f'[Preset: {preset.name}] {preset.focus}'
    if review_focus.strip():
        focus += f'\n\nAdditional focus: {review_focus.strip()}'
    includes = list(include_paths) if include_paths is not None else list(preset.include_paths)
    excludes = list(dict.fromkeys([*preset.exclude_paths, *(exclude_paths or [])]))
    return focus, includes, excludes
