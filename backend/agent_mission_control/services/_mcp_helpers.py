"""Shared internal validation, serialization, policy, and probe helpers for
:mod:`agent_mission_control.services.mcp_service` and :mod:`agent_mission_control.mcp_server`.
"""
from __future__ import annotations

import math
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from agent_mission_control.adapters import get_adapter
from agent_mission_control.core.config import resolve_backend_config
from agent_mission_control.core.context_compiler import normalize_review_language
from agent_mission_control.core.finding_tracker import FindingTracker
from agent_mission_control.core.gate_policy import (
    evaluate_policy,
    load_effective_fail_on,
    load_suppression_rules,
)
from agent_mission_control.core.github_ingest import is_github_pr_url
from agent_mission_control.core.models import Task, TaskStatus, TrackedFinding
from agent_mission_control.core.presets import merge_preset_options, resolve_preset
from agent_mission_control.core.proc import run_text
from agent_mission_control.core.reviewer_selection import normalize_agent_name, select_reviewer_backend
from agent_mission_control.core.verification_protocol import summarize_attestations
from agent_mission_control.services._sdk_helpers import (
    ingest_local_task,
    ingest_pr_task,
    redact_sensitive_text,
    resolve_repo_exclude_paths,
    sanitize_exception_message,
    write_review_scope_artifact,
)

MAX_WAIT_SEC = 45
SEVERITY_ORDER = {'critical': 4, 'high': 3, 'medium': 2, 'low': 1}
_SAFE_ID_RE = re.compile(r'\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z')
_UNSAFE_PATH_CHARS_RE = re.compile(r'[\x00-\x1f\x7f\u0085\u2028\u2029]')
_MAX_STRING_ARG_CHARS = 16_000


def error_payload(code: str, message: str, **extra: Any) -> dict[str, Any]:
    """Return a structured MCP tool error envelope with secret/traceback redaction."""
    safe_message = redact_sensitive_text(message)
    payload: dict[str, Any] = {
        'ok': False,
        'error': {'code': code, 'message': safe_message},
    }
    for key, val in extra.items():
        if key == 'error' and isinstance(val, str):
            payload[key] = redact_sensitive_text(val)
        else:
            payload[key] = val
    return payload


def validate_identifier(
    value: Any,
    *,
    field_name: str,
    error_code: str,
    required: bool = True,
) -> tuple[str | None, dict[str, Any] | None]:
    """Validate task_id / finding_id against traversal, control characters, and non-strings."""
    if value is None:
        if required:
            return None, error_payload(error_code, f'{field_name} is required.')
        return None, None
    if not isinstance(value, str):
        return None, error_payload(error_code, f'{field_name} must be a string.')
    cleaned = value.strip()
    if not cleaned:
        if required:
            return None, error_payload(error_code, f'{field_name} is required.')
        return None, None
    if '\x00' in cleaned or '..' in cleaned or not _SAFE_ID_RE.fullmatch(cleaned):
        return None, error_payload(
            error_code,
            f'Malformed {field_name}: must be 1..128 safe identifier characters without path separators or traversal.',
        )
    return cleaned, None


def validate_wait_sec(
    wait_sec: Any,
    *,
    max_wait_sec: int = MAX_WAIT_SEC,
) -> tuple[float | None, dict[str, Any] | None]:
    """Validate bounded non-negative MCP long-poll timeout in seconds."""
    if isinstance(wait_sec, bool) or not isinstance(wait_sec, (int, float)):
        return None, error_payload(
            'invalid_timeout',
            f'wait_sec must be a non-negative number between 0 and {max_wait_sec}.',
        )
    numeric = float(wait_sec)
    if not math.isfinite(numeric) or numeric < 0:
        return None, error_payload(
            'invalid_timeout',
            f'wait_sec must be a non-negative number between 0 and {max_wait_sec}.',
        )
    return min(numeric, float(max_wait_sec)), None


def validate_repo_path(
    repo_path: Any,
    *,
    fallback_repo: str = '',
    required_message: str = 'repo_path is required when starting a new review.',
) -> tuple[str | None, dict[str, Any] | None]:
    """Validate and resolve a local repository directory path."""
    if repo_path is not None and not isinstance(repo_path, str):
        return None, error_payload('invalid_repo_path', 'repo_path must be a string.')
    raw = (repo_path or '').strip() or (fallback_repo or '').strip()
    if not raw:
        return None, error_payload('invalid_repo_path', required_message)
    if _UNSAFE_PATH_CHARS_RE.search(raw):
        return None, error_payload('invalid_repo_path', 'repo_path contains invalid control characters.')
    try:
        resolved = Path(raw).expanduser().resolve()
    except (OSError, ValueError, RuntimeError):
        return None, error_payload('invalid_repo_path', f'Invalid repo_path: {raw}')
    if not resolved.exists() or not resolved.is_dir():
        return None, error_payload(
            'invalid_repo_path',
            f'repo_path does not exist or is not a directory: {raw}',
        )
    return str(resolved), None


def validate_min_severity(min_severity: Any) -> tuple[int | None, dict[str, Any] | None]:
    """Validate optional min_severity filter and return numeric rank threshold."""
    if min_severity is None:
        return 1, None
    if not isinstance(min_severity, str):
        return None, error_payload(
            'invalid_severity',
            'min_severity must be one of: critical, high, medium, low.',
        )
    sev_key = min_severity.strip().lower()
    if not sev_key:
        return 1, None
    if sev_key not in SEVERITY_ORDER:
        return None, error_payload(
            'invalid_severity',
            f'Invalid min_severity {min_severity!r}. Expected one of: critical, high, medium, low.',
        )
    return SEVERITY_ORDER[sev_key], None


def validate_optional_text(
    value: Any,
    *,
    field_name: str,
    error_code: str = 'invalid_arguments',
    max_chars: int = _MAX_STRING_ARG_CHARS,
) -> tuple[str | None, dict[str, Any] | None]:
    """Validate optional string arguments against non-strings, null bytes, and runaway sizes."""
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, error_payload(error_code, f'{field_name} must be a string.')
    if '\x00' in value:
        return None, error_payload(error_code, f'{field_name} contains invalid null byte.')
    cleaned = value.strip()
    if len(cleaned) > max_chars:
        return None, error_payload(error_code, f'{field_name} exceeds maximum length ({max_chars} chars).')
    return cleaned or None, None


def validate_language(language: Any) -> tuple[str | None, dict[str, Any] | None]:
    """Validate and normalize review/verification output language."""
    if not isinstance(language, str):
        return None, error_payload('invalid_language', 'language must be a string.')
    try:
        return normalize_review_language(language), None
    except ValueError as exc:
        return None, error_payload('invalid_language', str(exc))


def validate_optional_fields(
    specs: dict[str, tuple[Any, int]],
) -> tuple[dict[str, str | None], dict[str, Any] | None]:
    """Validate multiple optional string fields in one pass."""
    cleaned: dict[str, str | None] = {}
    for field_name, (raw_value, max_chars) in specs.items():
        val, err = validate_optional_text(raw_value, field_name=field_name, max_chars=max_chars)
        if err is not None:
            return {}, err
        cleaned[field_name] = val
    return cleaned, None


def resolve_mcp_preset(
    preset_name: str | None,
    *,
    repo_path: str,
    focus: str,
    is_existing_task: bool,
) -> tuple[tuple[str, list[str] | None, list[str] | None, str | None] | None, dict[str, Any] | None]:
    """Resolve optional preset and enforce existing-task path-scope rules."""
    if not preset_name:
        return (focus, None, None, None), None
    try:
        resolved = resolve_preset(preset_name, repo_path=repo_path)
    except ValueError as exc:
        return None, error_payload('unknown_preset', str(exc))
    if is_existing_task:
        if resolved.include_paths or resolved.exclude_paths:
            return None, error_payload(
                'preset_scope_unavailable',
                'This preset has path filters that cannot be applied to an existing task. Start a new review without task_id to use it.',
            )
        merged_focus, _, _ = merge_preset_options(resolved, review_focus=focus)
        return (merged_focus, None, None, resolved.name), None
    merged_focus, includes, excludes = merge_preset_options(resolved, review_focus=focus)
    return (merged_focus, includes, excludes, resolved.name), None


def select_mcp_reviewer(
    *,
    repo_path: str,
    existing_task: Task | None,
    requested: str | None,
    exclude_agent: str | None,
    installed_names: list[str],
    known_backends: set[str],
) -> tuple[Any, dict[str, Any] | None]:
    """Select reviewer backend using Option A cross-agent policy and validate against known backends."""
    configured_default: str | None = None
    if existing_task is not None and not exclude_agent:
        configured_default = existing_task.backend
    else:
        try:
            configured_default = str(resolve_backend_config(repo_path).get('backend') or '') or None
        except Exception:
            configured_default = None

    selection = select_reviewer_backend(
        requested=requested,
        exclude=exclude_agent,
        installed=installed_names,
        configured_default=configured_default,
    )
    if selection.backend is None:
        return None, error_payload(
            'no_backend_available',
            selection.note or 'No supported coding agent CLI detected on PATH.',
            selection_reason=selection.reason,
        )
    if selection.backend not in known_backends:
        return None, error_payload(
            'unknown_backend',
            f'Unknown backend {selection.backend!r}. Supported: {", ".join(sorted(known_backends))}.',
            selection_reason=selection.reason,
        )
    return selection, None


def validate_finding_ids(finding_ids: Any) -> tuple[list[str] | None, dict[str, Any] | None]:
    """Validate optional list of finding IDs for targeted Cold Falsification."""
    if finding_ids is None:
        return None, None
    if not isinstance(finding_ids, list) or not finding_ids:
        return None, error_payload(
            'invalid_verification_request',
            'finding_ids must be a non-empty list of finding IDs when provided.',
        )
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in finding_ids:
        fid, err = validate_identifier(
            item,
            field_name='finding_id',
            error_code='invalid_verification_request',
            required=True,
        )
        if err is not None:
            return None, err
        assert fid is not None
        if fid not in seen:
            seen.add(fid)
            cleaned.append(fid)
    return cleaned, None


def validate_jury_backends(
    backends: Any,
    *,
    known_backends: set[str],
) -> tuple[list[str] | None, dict[str, Any] | None]:
    """Validate optional explicit blind jury backends list before creating any task."""
    if backends is None:
        return None, None
    if not isinstance(backends, list):
        return None, error_payload(
            'invalid_jury_request',
            'backends must be a list of 2 distinct reviewer backend names.',
        )
    normalized: list[str] = []
    for raw in backends:
        if not isinstance(raw, str):
            return None, error_payload('invalid_jury_request', 'Every backend name must be a string.')
        if '\x00' in raw:
            return None, error_payload('invalid_jury_request', 'Backend name contains invalid null byte.')
        name = normalize_agent_name(raw)
        if not name:
            continue
        if name not in known_backends:
            return None, error_payload(
                'unknown_backend',
                f'Unknown backend {name!r}. Supported: {", ".join(sorted(known_backends))}.',
            )
        if name not in normalized:
            normalized.append(name)
    if len(normalized) < 2:
        return None, error_payload(
            'invalid_jury_request',
            'Blind jury requires at least 2 distinct reviewer backends (e.g. ["codex", "claude-code"]).',
        )
    return normalized, None


def static_probe_backend(
    backend_name: str,
    *,
    model: str | None = None,
    reasoning: str | None = None,
    adapter_factory: Callable[..., Any] = get_adapter,
    which_fn: Callable[[str], str | None] = shutil.which,
    run_text_fn: Callable[..., Any] = run_text,
) -> dict[str, Any]:
    """Run a non-LLM static probe for one backend without FastAPI coupling."""
    try:
        adapter = adapter_factory(backend_name, model=model, reasoning=reasoning)
    except (KeyError, ValueError) as exc:
        return {
            'ok': False,
            'backend': backend_name,
            'executable': '',
            'message': redact_sensitive_text(str(exc)),
        }

    executable = adapter.executable_name()
    cmd = adapter.doctor_command()
    if not which_fn(executable):
        return {
            'ok': False,
            'backend': backend_name,
            'executable': executable,
            'command': cmd,
            'exit_code': None,
            'message': f'Executable `{executable}` was not found on PATH.',
        }

    try:
        res = run_text_fn(cmd, timeout=15)
    except subprocess.TimeoutExpired:
        return {
            'ok': False,
            'backend': backend_name,
            'executable': executable,
            'command': cmd,
            'exit_code': None,
            'message': f'Static probe timed out after 15s: {" ".join(cmd)}',
        }
    except OSError as exc:
        return {
            'ok': False,
            'backend': backend_name,
            'executable': executable,
            'command': cmd,
            'exit_code': None,
            'message': redact_sensitive_text(f'Failed to launch `{executable}`: {exc}'),
        }

    stdout = (res.stdout or '').strip()
    stderr = (res.stderr or '').strip()
    detail = (stdout.splitlines()[0] if stdout else '') or (stderr.splitlines()[0] if stderr else '')
    if res.returncode != 0:
        raw_msg = stderr or stdout or f'Exited with code {res.returncode}'
        return {
            'ok': False,
            'backend': backend_name,
            'executable': executable,
            'command': cmd,
            'exit_code': res.returncode,
            'message': redact_sensitive_text(raw_msg),
        }
    return {
        'ok': True,
        'backend': backend_name,
        'executable': executable,
        'command': cmd,
        'exit_code': res.returncode,
        'message': redact_sensitive_text(detail) or f'{backend_name} static check passed.',
    }


def format_backend_check(name: str, cap: Any, probe: dict[str, Any]) -> dict[str, Any]:
    return {
        'backend': name,
        'ok': bool(probe.get('ok')),
        'installed': cap is not None,
        'version': getattr(cap, 'version', '') if cap is not None else '',
        'executable': probe.get('executable', ''),
        'models': list(getattr(cap, 'models', []) or []) if cap is not None else [],
        'models_source': getattr(cap, 'models_source', 'unknown') if cap is not None else 'unknown',
        'models_call_verified': False,
        'reasoning_supported': bool(getattr(cap, 'reasoning_supported', False)) if cap is not None else False,
        'reasoning_levels': list(getattr(cap, 'reasoning_levels', []) or []) if cap is not None else [],
        'reasoning_default': getattr(cap, 'reasoning_default', None) if cap is not None else None,
        'model_reasoning': dict(getattr(cap, 'model_reasoning', {}) or {}) if cap is not None else {},
        'message': redact_sensitive_text(str(probe.get('message', ''))),
    }


def serialize_tracked_finding(finding: TrackedFinding) -> dict[str, Any]:
    return {
        'id': finding.id,
        'severity': finding.severity,
        'status': finding.status.value,
        'system_status': finding.system_status.value,
        'user_status': finding.user_status.value if finding.user_status is not None else None,
        'category': finding.category,
        'path': finding.path,
        'line': finding.line,
        'title': finding.title,
        'detail': finding.detail,
        'first_round': finding.first_round,
        'last_round': finding.last_round,
        'attestations': [a.model_dump() for a in finding.attestations],
    }


def serialize_finding_summary(finding: TrackedFinding) -> dict[str, Any]:
    return {
        'id': finding.id,
        'severity': finding.severity,
        'status': finding.status.value,
        'system_status': finding.system_status.value,
        'user_status': finding.user_status.value if finding.user_status is not None else None,
        'path': finding.path,
        'line': finding.line,
        'title': finding.title,
    }


def evaluate_mcp_policy(
    repo_path: str | None,
    findings: list[Any],
    *,
    verdict: str,
    has_error: bool,
) -> tuple[dict[str, Any] | None, bool | None]:
    """Evaluate configured fail_on & suppressions for MCP `wait_review` responses.

    Returns ``(policy_dict_or_none, override_passed_or_none)``. When neither
    ``fail_on`` nor suppression rules are configured, returns ``(None, None)``
    so legacy gate semantics stay untouched.
    """
    try:
        effective_fail_on = load_effective_fail_on(repo_path)
        suppression_rules = load_suppression_rules(repo_path)
    except Exception:
        return None, None
    if effective_fail_on is None and not suppression_rules:
        return None, None
    # Match sdk.py policy semantics: findings already transitioned to likely_fixed
    # in a clean follow-up round are non-blocking and excluded from gate checks.
    policy_candidates = [
        f for f in findings
        if str(getattr(f, 'status', '') if not isinstance(f, dict) else f.get('status', '')).lower()
        != 'likely_fixed'
    ]
    policy = evaluate_policy(
        policy_candidates,
        fail_on=effective_fail_on,
        suppression_rules=suppression_rules,
        verdict=verdict,
        has_error=has_error,
    )
    override_passed = (
        policy.gate_passed
        if (effective_fail_on is not None or policy.suppressed_findings)
        else None
    )
    return policy.to_dict(), override_passed


def build_running_progress_payload(
    *,
    task_id: str,
    task: Task,
    latest_run: Any,
    launch: Any,
    run_count: int,
    important_events: list[Any],
) -> dict[str, Any]:
    started_at = (
        latest_run.started_at
        if latest_run is not None
        else (launch.started_at if launch is not None else task.updated_at)
    )
    return {
        'ok': True,
        'done': False,
        'task_id': task_id,
        'status': task.status.value,
        'stage': task.current_stage,
        'round_index': (
            latest_run.round_index
            if latest_run is not None
            else (launch.expected_round_index if launch is not None else run_count + 1)
        ),
        'backend': (
            latest_run.backend
            if latest_run is not None
            else (launch.selected_backend if launch is not None else task.backend)
        ),
        'elapsed_sec': round(max(0.0, time.time() - started_at), 1),
        'recent_events': [
            {'seq': ev.seq, 'kind': ev.kind, 'level': ev.level.value}
            for ev in important_events[-5:]
        ],
        'next_step': f"Call wait_review(task_id='{task_id}') again.",
    }


def build_completed_review_payload(
    *,
    task_id: str,
    task: Task,
    latest_run: Any,
    launch: Any,
    events: list[Any],
    tracked_findings: list[TrackedFinding],
    min_level: int,
) -> dict[str, Any]:
    counts = FindingTracker.counts(tracked_findings)
    filtered = [
        f for f in tracked_findings
        if SEVERITY_ORDER.get(f.severity.lower(), 0) >= min_level
    ]
    result = task.latest_review_result

    error_detail: str | None = None
    launch_failed = bool(
        task.status != TaskStatus.ABORTED
        and launch is not None
        and launch.finished.is_set()
        and launch.error
    )
    if launch_failed and launch is not None:
        error_detail = redact_sensitive_text(launch.error)
    elif task.status == TaskStatus.FAILED:
        for ev in reversed(events):
            if ev.kind == 'error' or ev.level.value == 'error':
                msg = ev.payload.get('message') or ev.payload.get('error')
                if msg:
                    error_detail = redact_sensitive_text(str(msg))
                    break
        if error_detail is None:
            error_detail = f'Review failed at stage {task.current_stage}.'

    has_error = launch_failed or task.status == TaskStatus.FAILED
    if has_error:
        verdict = 'failed'
        passed = False
    elif task.status == TaskStatus.ABORTED:
        verdict = 'inconclusive'
        passed = False
    elif result is not None:
        verdict = result.verdict.value
        blocking_open = (
            counts.get('new', 0)
            + counts.get('persistent', 0)
            + counts.get('unverified', 0)
        )
        passed = verdict == 'clear' and blocking_open == 0
    else:
        verdict = 'inconclusive'
        passed = False

    policy_dict, policy_passed = evaluate_mcp_policy(
        task.repo_path,
        tracked_findings,
        verdict=verdict,
        has_error=has_error,
    )
    if policy_passed is not None:
        passed = policy_passed

    payload: dict[str, Any] = {
        'ok': not has_error,
        'done': True,
        'task_id': task_id,
        'status': task.status.value,
        'stage': task.current_stage,
        'round_index': latest_run.round_index if latest_run is not None else 0,
        'backend': latest_run.backend if latest_run is not None else task.backend,
        'model': latest_run.model if latest_run is not None else task.model,
        'reasoning': latest_run.reasoning if latest_run is not None else task.reasoning,
        'selection_reason': launch.selection_reason if launch is not None else None,
        'selection_note': launch.selection_note if launch is not None else None,
        'verdict': verdict,
        'passed': passed,
        'summary': result.summary if result is not None else '',
        'finding_counts': counts,
        'attestation_counts': summarize_attestations(tracked_findings),
        'uncovered_submodules': list(task.uncovered_submodules),
        'findings': [serialize_tracked_finding(f) for f in filtered],
        'error': error_detail,
    }
    if policy_dict is not None:
        payload['policy'] = policy_dict
    return payload


def run_agents_check(
    backend: str | None,
    *,
    known_backends: set[str],
    detect_backend_fn: Callable[[str], Any],
    detect_all_fn: Callable[[], list[Any]],
    probe_backend_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Run non-LLM static detection and probes against one or all installed CLIs."""
    raw_backend, err = validate_optional_text(
        backend, field_name='backend', error_code='unknown_backend', max_chars=128,
    )
    if err is not None:
        return err

    target = normalize_agent_name(raw_backend)
    if target:
        if target not in known_backends:
            return error_payload(
                'unknown_backend',
                f'Unknown backend {target!r}. Supported: {", ".join(sorted(known_backends))}.',
            )
        try:
            cap = detect_backend_fn(target)
            probe = probe_backend_fn(target)
        except Exception as exc:
            return error_payload('probe_failed', sanitize_exception_message(exc))
        entry = format_backend_check(target, cap, probe)
        return {
            'ok': bool(entry['ok']),
            'installed_backends': [target] if cap is not None else [],
            'backends': [entry],
        }

    try:
        detected_caps = list(detect_all_fn())
    except Exception as exc:
        return error_payload('probe_failed', sanitize_exception_message(exc))

    entries: list[dict[str, Any]] = []
    installed_names: list[str] = []
    for cap in detected_caps:
        installed_names.append(cap.name)
        try:
            probe = probe_backend_fn(cap.name)
        except Exception as exc:
            probe = {'ok': False, 'backend': cap.name, 'executable': '', 'message': sanitize_exception_message(exc)}
        entries.append(format_backend_check(cap.name, cap, probe))

    return {
        'ok': bool(entries) and all(bool(item['ok']) for item in entries),
        'installed_backends': installed_names,
        'backends': entries,
        'note': (
            None
            if entries
            else 'No supported coding agent CLI detected on PATH (codex, claude, opencode, gh copilot).'
        ),
    }


def create_and_compile_mcp_task(
    *,
    db: Any,
    mission: Any,
    artifacts: Any,
    contexts: Any,
    pr_fetcher: Callable[[str], Any],
    generated_paths_fn: Callable[[str], list[str]],
    repo_path: str,
    pr_url: str | None,
    base: str | None,
    backend: str,
    model: str | None,
    reasoning: str | None,
    language: str,
    review_focus: str,
    include_paths: list[str] | None = None,
    exclude_paths: list[str] | None = None,
    preset: str | None = None,
) -> Task | dict[str, Any]:
    """Ingest a PR or local-diff task, write scope metadata, and compile context."""
    effective_excludes = resolve_repo_exclude_paths(repo_path, exclude_paths)
    if pr_url:
        if not is_github_pr_url(pr_url):
            return error_payload('invalid_pr_url', 'pr_url must be a valid GitHub pull request URL.')
        try:
            task, excluded_files = ingest_pr_task(
                mission=mission,
                artifacts=artifacts,
                repo_path=repo_path,
                pr_url=pr_url,
                pr_fetcher=pr_fetcher,
                backend=backend,
                model=model,
                reasoning=reasoning,
                language=language,
                review_focus=review_focus,
                include_paths=include_paths,
                exclude_paths=effective_excludes,
            )
        except (ValueError, RuntimeError) as exc:
            return error_payload('pr_ingest_failed', sanitize_exception_message(exc))
    else:
        try:
            task, excluded_files = ingest_local_task(
                mission=mission,
                artifacts=artifacts,
                repo_path=repo_path,
                base=base,
                backend=backend,
                model=model,
                reasoning=reasoning,
                language=language,
                review_focus=review_focus,
                generated_paths=generated_paths_fn(repo_path),
                include_paths=include_paths,
                exclude_paths=effective_excludes,
            )
        except (ValueError, RuntimeError) as exc:
            return error_payload('local_ingest_failed', sanitize_exception_message(exc))

    write_review_scope_artifact(
        artifacts,
        task.id,
        include_paths=include_paths,
        exclude_paths=effective_excludes,
        excluded_files=excluded_files,
        preset=preset,
    )
    try:
        compiled = contexts.compile_task(task)
    except Exception as exc:
        try:
            mission.set_stage(task.id, status=TaskStatus.FAILED, stage='context_compile_failed')
        except Exception:
            pass
        return error_payload(
            'context_compile_failed',
            f'Failed to compile review context: {sanitize_exception_message(exc)}',
        )

    mission.append_event(
        task_id=task.id,
        kind='task.context_compiled',
        payload={
            'markdown_path': compiled.markdown_path,
            'json_path': compiled.json_path,
            'candidate_files': len(compiled.payload.get('candidate_files', [])),
            'changed_files': len(compiled.payload.get('review', {}).get('changed_files', [])),
        },
    )
    mission.set_stage(task.id, status=TaskStatus.CONTEXT_READY, stage='review_ready')
    return db.get_task(task.id) or task


def attach_policy_to_jury_result(task: Task | None, payload: dict[str, Any]) -> dict[str, Any]:
    """Attach configured policy evaluation summary to a completed blind jury payload."""
    if task is None or 'policy' in payload or not isinstance(payload.get('findings'), list):
        return payload
    verdict = str(payload.get('verdict') or ('failed' if not payload.get('ok') else 'inconclusive'))
    has_error = (not payload.get('ok')) or bool(payload.get('error'))
    policy_dict, policy_passed = evaluate_mcp_policy(
        task.repo_path,
        payload['findings'],
        verdict=verdict,
        has_error=has_error,
    )
    if policy_dict is None:
        return payload
    enriched = {**payload, 'policy': policy_dict}
    if policy_passed is not None:
        enriched['passed'] = policy_passed
    return enriched


def build_launch_started_payload(
    *,
    task: Task,
    expected_round: int,
    selection: Any,
) -> dict[str, Any]:
    """Format the immediate non-blocking response returned by ``start_review``."""
    return {
        'ok': True,
        'task_id': task.id,
        'round_index': expected_round,
        'status': task.status.value,
        'stage': task.current_stage,
        'source_type': task.source_type,
        'snapshot_sha': task.local_snapshot_sha or task.pr_head_sha,
        'selected_backend': selection.backend,
        'selection_reason': selection.reason,
        'selection_note': selection.note,
        'next_step': f"Call wait_review(task_id='{task.id}') to wait for progress or findings.",
    }


def build_launch_failed_payload(
    *,
    task_id: str,
    error_message: str,
    latest: Task | None,
    selection: Any,
) -> dict[str, Any]:
    """Format a structured launch failure envelope when preflight/start fails synchronously."""
    extra: dict[str, Any] = {
        'task_id': task_id,
        'selected_backend': selection.backend,
        'selection_reason': selection.reason,
    }
    if latest is not None:
        extra['status'] = latest.status.value
        extra['stage'] = latest.current_stage
    else:
        extra['status'] = 'failed'
        extra['stage'] = 'preflight_failed'
    return error_payload('launch_failed', error_message, **extra)


def prepare_new_jury_task(
    *,
    repo_path: str | None,
    pr_url: str | None,
    base: str | None,
    focus: str | None,
    preset: str | None,
    language: str,
    backends: list[str] | None,
    resolve_jurors_fn: Callable[[list[str] | None], tuple[str, str]],
    create_task_fn: Callable[..., Task | dict[str, Any]],
) -> tuple[str | None, dict[str, Any] | None]:
    """Validate inputs, resolve jurors/preset, and create a new task for ``run_blind_jury``."""
    if not (isinstance(repo_path, str) and repo_path.strip()):
        return None, error_payload('invalid_arguments', 'Either task_id or repo_path is required.')
    resolved_repo, err = validate_repo_path(repo_path)
    if err is not None:
        return None, err
    assert resolved_repo is not None
    if pr_url and not is_github_pr_url(pr_url):
        return None, error_payload('invalid_pr_url', 'pr_url must be a valid GitHub pull request URL.')
    try:
        juror_a, _juror_b = resolve_jurors_fn(backends)
    except ValueError as exc:
        return None, error_payload('invalid_jury_request', sanitize_exception_message(exc))
    except RuntimeError as exc:
        return None, error_payload('jury_requires_two_backends', sanitize_exception_message(exc))
    preset_resolved, err = resolve_mcp_preset(
        preset,
        repo_path=resolved_repo,
        focus=focus or '',
        is_existing_task=False,
    )
    if err is not None:
        return None, err
    assert preset_resolved is not None
    jury_focus, jury_includes, jury_excludes, clean_preset = preset_resolved
    created = create_task_fn(
        repo_path=resolved_repo,
        pr_url=pr_url,
        base=base,
        backend=juror_a,
        model=None,
        reasoning=None,
        language=language,
        review_focus=jury_focus,
        include_paths=jury_includes,
        exclude_paths=jury_excludes,
        preset=clean_preset,
    )
    if isinstance(created, dict):
        return None, created
    return created.id, None


def validate_verify_findings_args(
    *,
    task_id: Any,
    backend: Any,
    model: Any,
    reasoning: Any,
    finding_ids: Any,
    language: Any,
    wait_sec: Any,
    known_backends: set[str],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Validate all inputs for ``verify_findings`` in one cohesive pass."""
    clean_id, err = validate_identifier(task_id, field_name='task_id', error_code='invalid_task_id', required=True)
    if err is not None:
        return None, err
    clamped_wait, err = validate_wait_sec(wait_sec, max_wait_sec=MAX_WAIT_SEC)
    if err is not None:
        return None, err
    clean_lang, err = validate_language(language)
    if err is not None:
        return None, err
    clean_finding_ids, err = validate_finding_ids(finding_ids)
    if err is not None:
        return None, err
    fields, err = validate_optional_fields({
        'backend': (backend, 128),
        'model': (model, 256),
        'reasoning': (reasoning, 128),
    })
    if err is not None:
        return None, err

    clean_backend = fields['backend']
    if clean_backend and clean_backend.lower() != 'auto':
        norm_backend = normalize_agent_name(clean_backend)
        if not norm_backend or norm_backend not in known_backends:
            return None, error_payload(
                'unknown_backend',
                f'Unknown backend {clean_backend!r}. Supported: {", ".join(sorted(known_backends))}.',
            )
        clean_backend = norm_backend

    return {
        'task_id': clean_id,
        'wait_sec': clamped_wait,
        'language': clean_lang,
        'finding_ids': clean_finding_ids,
        'backend': clean_backend,
        'model': fields['model'],
        'reasoning': fields['reasoning'],
    }, None


def validate_update_finding_args(
    *,
    task_id: Any,
    finding_id: Any,
    action: Any,
) -> tuple[tuple[str, str, str] | None, dict[str, Any] | None]:
    """Validate inputs for ``update_finding``."""
    clean_task_id, err = validate_identifier(task_id, field_name='task_id', error_code='invalid_task_id', required=True)
    if err is not None:
        return None, err
    clean_finding_id, err = validate_identifier(
        finding_id, field_name='finding_id', error_code='invalid_finding_id', required=True,
    )
    if err is not None:
        return None, err
    if not isinstance(action, str) or not action.strip():
        return None, error_payload('invalid_action', "action must be one of: 'resolve', 'dismiss', or 'reopen'.")
    assert clean_task_id is not None and clean_finding_id is not None
    return (clean_task_id, clean_finding_id, action.strip().lower()), None


def validate_wait_review_args(
    *,
    task_id: Any,
    wait_sec: Any,
    min_severity: Any,
) -> tuple[tuple[str, float, int] | None, dict[str, Any] | None]:
    """Validate inputs for ``wait_review``."""
    clean_id, err = validate_identifier(task_id, field_name='task_id', error_code='invalid_task_id', required=True)
    if err is not None:
        return None, err
    clamped_wait, err = validate_wait_sec(wait_sec, max_wait_sec=MAX_WAIT_SEC)
    if err is not None:
        return None, err
    min_level, err = validate_min_severity(min_severity)
    if err is not None:
        return None, err
    assert clean_id is not None and clamped_wait is not None and min_level is not None
    return (clean_id, clamped_wait, min_level), None


def validate_blind_jury_args(
    *,
    task_id: Any,
    pr_url: Any,
    base: Any,
    backends: Any,
    focus: Any,
    preset: Any,
    language: Any,
    wait_sec: Any,
    known_backends_fn: Callable[[], set[str]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Validate common inputs for ``run_blind_jury`` (preserving preset check ordering)."""
    clean_lang, err = validate_language(language)
    if err is not None:
        return None, err
    clean_id, err = validate_identifier(task_id, field_name='task_id', error_code='invalid_task_id', required=False)
    if err is not None:
        return None, err
    clamped_wait, err = validate_wait_sec(wait_sec, max_wait_sec=MAX_WAIT_SEC)
    if err is not None:
        return None, err
    fields, err = validate_optional_fields({
        'preset': (preset, 256),
        'focus': (focus, 16_000),
        'pr_url': (pr_url, 2048),
        'base': (base, 256),
    })
    if err is not None:
        return None, err
    if clean_id is not None and fields['preset']:
        return None, error_payload(
            'preset_scope_unavailable',
            'A review preset can only be applied when creating a new jury task. Start a new jury without task_id to use it.',
        )
    clean_backends, err = validate_jury_backends(backends, known_backends=known_backends_fn())
    if err is not None:
        return None, err
    return {
        'language': clean_lang,
        'task_id': clean_id,
        'wait_sec': clamped_wait,
        'backends': clean_backends,
        'fields': fields,
    }, None


def validate_start_review_optional_fields(
    *,
    focus: Any,
    preset: Any,
    backend: Any,
    exclude_agent: Any,
    model: Any,
    reasoning: Any,
    note: Any,
    pr_url: Any,
    base: Any,
    is_existing_task: bool,
) -> tuple[dict[str, str | None], dict[str, Any] | None]:
    """Validate optional string arguments and PR URL syntax for ``start_review``."""
    fields, err = validate_optional_fields({
        'focus': (focus, 16_000),
        'preset': (preset, 256),
        'backend': (backend, 128),
        'exclude_agent': (exclude_agent, 128),
        'model': (model, 256),
        'reasoning': (reasoning, 128),
        'note': (note, 16_000),
        'pr_url': (pr_url, 2048),
        'base': (base, 256),
    })
    if err is not None:
        return {}, err
    if fields['pr_url'] and not is_existing_task and not is_github_pr_url(fields['pr_url']):
        return {}, error_payload('invalid_pr_url', 'pr_url must be a valid GitHub pull request URL.')
    return fields, None
