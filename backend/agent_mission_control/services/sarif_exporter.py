"""Pure SARIF 2.1.0 exporter for standard reviews, Cold Falsification, and Blind Dual-Review Jury.

Zero external dependencies: emits GitHub Code Scanning / VS Code SARIF Viewer
compatible SARIF 2.1.0 JSON payloads directly from AMC review results.
"""
from __future__ import annotations

import importlib.metadata
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

from agent_mission_control.core.finding_matcher import score_finding_pair
from agent_mission_control.core.finding_tracker import compute_fingerprint

SARIF_SCHEMA_URI = 'https://json.schemastore.org/sarif-2.1.0.json'
SARIF_VERSION = '2.1.0'
TOOL_NAME = 'Agent Mission Control'
TOOL_INFO_URI = 'https://github.com/robll-v1/mission-control'

_SEVERITY_TO_SARIF_LEVEL: dict[str, str] = {
    'critical': 'error',
    'high': 'error',
    'medium': 'warning',
    'warning': 'warning',
    'low': 'note',
    'info': 'note',
}

_SEVERITY_RANK: dict[str, int] = {
    'error': 3,
    'warning': 2,
    'note': 1,
}


def _resolve_tool_version(override: str | None = None) -> str:
    if override:
        return str(override)
    try:
        return importlib.metadata.version('agent-mission-control')
    except importlib.metadata.PackageNotFoundError:
        return '0.0.0-dev'


def _normalize_severity(raw: Any) -> str:
    val = str(raw or 'medium').strip().lower()
    return val or 'medium'


def _sarif_level(severity: str) -> str:
    return _SEVERITY_TO_SARIF_LEVEL.get(severity.lower(), 'warning')


def _normalize_category(raw: Any) -> str:
    text = str(raw or 'general').strip().lower()
    slug = re.sub(r'[^a-z0-9_-]+', '-', text).strip('-')
    return slug or 'general'


_WINDOWS_DRIVE_RE = re.compile(r'^([A-Za-z]):[\\/](.*)$')


def _normalize_artifact_uri(path: Any, *, repo_root: str | Path | None = None) -> str | None:
    raw = str(path or '').strip()
    if not raw:
        return None
    posix = raw.replace('\\', '/')
    posix = re.sub(r'/+', '/', posix)

    # Relativize absolute paths against repo_root when available
    if repo_root is not None:
        root_posix = str(repo_root).replace('\\', '/').rstrip('/')
        root_posix = re.sub(r'/+', '/', root_posix)
        if root_posix:
            win_path = _WINDOWS_DRIVE_RE.match(posix)
            win_root = _WINDOWS_DRIVE_RE.match(root_posix)
            if win_path and win_root:
                if posix.lower().startswith(root_posix.lower() + '/'):
                    posix = posix[len(root_posix) + 1:]
            elif posix.startswith(root_posix + '/'):
                posix = posix[len(root_posix) + 1:]
            else:
                try:
                    p_obj = Path(raw)
                    if p_obj.is_absolute():
                        rel = p_obj.resolve().relative_to(Path(repo_root).resolve())
                        posix = rel.as_posix()
                except (OSError, ValueError):
                    pass

    # Handle remaining Windows drive absolute paths as valid file:/// URIs
    win_match = _WINDOWS_DRIVE_RE.match(posix)
    if win_match:
        drive, rest = win_match.group(1).upper(), win_match.group(2).lstrip('/')
        encoded_rest = quote(rest, safe='/-_.~:@')
        return f'file:///{drive}:/{encoded_rest}'

    # Handle Unix absolute paths that genuinely point outside repo_root on disk
    if posix.startswith('/'):
        try:
            if Path(posix).exists():
                return f'file://{quote(posix, safe="/-_.~:@")}'
        except OSError:
            pass
        posix = posix.lstrip('/')

    while posix.startswith('./'):
        posix = posix[2:]
    posix = re.sub(r'/+', '/', posix).lstrip('/')
    if not posix:
        return None
    return quote(posix, safe='/-_.~:@')


def _valid_line(raw: Any) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if raw >= 1 else None


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _policy_suppression_index(policy: Any) -> dict[str, list[dict[str, Any]]]:
    by_fingerprint: dict[str, list[dict[str, Any]]] = {}
    if isinstance(policy, dict):
        for detail in policy.get('suppressed_details') or []:
            if isinstance(detail, dict) and isinstance(detail.get('fingerprint'), str):
                by_fingerprint.setdefault(detail['fingerprint'], []).append(detail)
    return by_fingerprint


def _policy_suppression(details: list[dict[str, Any]], finding: Any) -> dict[str, str] | None:
    values = {
        'path': str(_get_field(finding, 'path') or ''),
        'category': str(_get_field(finding, 'category') or ''),
        'severity': _normalize_severity(_get_field(finding, 'severity') or 'info'),
        'summary': str(_get_field(finding, 'summary') or _get_field(finding, 'title') or ''),
        'line': _get_field(finding, 'line'),
    }
    for detail in details:
        if any(key in detail and detail[key] != value for key, value in values.items()):
            continue
        return {
            'kind': 'inSource',
            'status': 'accepted',
            'justification': str(detail.get('reason') or f"Suppressed by {detail.get('source', 'repo')} policy"),
        }
    return None


def _reviewer_suppression(finding: Any) -> dict[str, str] | None:
    raw_status = _get_field(finding, 'user_status')
    status = str(getattr(raw_status, 'value', raw_status) or '')
    if status in {'dismissed', 'resolved'}:
        return {
            'kind': 'external',
            'status': 'accepted',
            'justification': f'{status.capitalize()} by reviewer in Mission Control',
        }
    return None


def _register_rule(rules: dict[str, dict[str, Any]], *, category: str, level: str) -> str:
    rule_id = f'amc/{category}'
    existing = rules.get(rule_id)
    if existing is None:
        rules[rule_id] = {
            'id': rule_id,
            'name': f'Amc{"".join(part.capitalize() for part in re.split(r"[-_]+", category) if part)}',
            'shortDescription': {'text': f'AMC {category} review finding'},
            'defaultConfiguration': {'level': level},
            'properties': {
                'category': category,
                'tags': ['code-review', category],
            },
        }
    else:
        prev_level = existing['defaultConfiguration']['level']
        if _SEVERITY_RANK.get(level, 0) > _SEVERITY_RANK.get(prev_level, 0):
            existing['defaultConfiguration']['level'] = level
    return rule_id


def _build_location(
    path: Any,
    line: Any,
    *,
    repo_root: str | Path | None = None,
) -> list[dict[str, Any]] | None:
    uri = _normalize_artifact_uri(path, repo_root=repo_root)
    if not uri:
        return None
    phys: dict[str, Any] = {
        'artifactLocation': {'uri': uri},
    }
    valid_line = _valid_line(line)
    if valid_line is not None:
        phys['region'] = {'startLine': valid_line}
    return [{'physicalLocation': phys}]


def _build_message_text(summary: str, detail: str, *, provenance_tags: list[str] | None = None) -> str:
    summary_clean = summary.strip()
    detail_clean = detail.strip()
    if detail_clean and detail_clean != summary_clean:
        base = f'{summary_clean}\n\n{detail_clean}' if summary_clean else detail_clean
    else:
        base = summary_clean or detail_clean or 'Code review finding'
    if provenance_tags:
        base = f'{base}\n\n[{"; ".join(provenance_tags)}]'
    return base


def _uncovered_submodules_notifications(uncovered_submodules: list[str]) -> list[dict[str, Any]]:
    if not uncovered_submodules:
        return []
    return [
        {
            'level': 'warning',
            'descriptor': {'id': 'amc/warning/uncovered-submodules'},
            'message': {
                'text': (
                    f'Uncommitted changes inside git submodule(s) ({", ".join(uncovered_submodules)}) '
                    'are excluded from parent snapshot reviews.'
                )
            },
            'properties': {
                'uncoveredSubmodules': list(uncovered_submodules),
            },
        }
    ]


def _extract_attestation_fields(
    attestations: list[Any],
    *,
    juror_count: int | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Extract Blind Jury consensus and Cold Falsification provenance for SARIF properties."""
    props: dict[str, Any] = {}
    tags: list[str] = []

    reporters: list[str] = []
    latest_falsification: Any = None
    for att in attestations:
        kind = str(_get_field(att, 'kind', '') or '')
        if kind == 'independent_review':
            backend = str(_get_field(att, 'backend', '') or '').strip()
            if backend and backend not in reporters:
                reporters.append(backend)
        elif kind == 'falsification':
            latest_falsification = att

    if reporters:
        denom = juror_count if (juror_count and juror_count >= len(reporters)) else max(2, len(reporters))
        props['independentReporters'] = reporters
        props['consensus'] = f'{len(reporters)}/{denom}'
        props['isConsensus'] = len(reporters) >= 2
        if len(reporters) >= 2:
            tags.append(f'consensus {len(reporters)}/{denom}: {", ".join(reporters)}')
        else:
            tags.append(f'reported by {reporters[0]} ({len(reporters)}/{denom})')

    if latest_falsification is not None:
        stance_raw = _get_field(latest_falsification, 'stance', '')
        stance = str(getattr(stance_raw, 'value', stance_raw) or '').strip()
        verifier = str(_get_field(latest_falsification, 'backend', '') or '').strip()
        model = _get_field(latest_falsification, 'model')
        rationale = str(_get_field(latest_falsification, 'rationale', '') or '').strip()
        evidence = str(_get_field(latest_falsification, 'evidence', '') or '').strip()
        cross_model = bool(_get_field(latest_falsification, 'cross_model', False))
        if stance:
            props['falsificationStance'] = stance
        if verifier:
            props['falsificationBackend'] = verifier
        if model:
            props['falsificationModel'] = str(model)
        if rationale:
            props['falsificationRationale'] = rationale
        if evidence:
            props['falsificationEvidence'] = evidence
        props['crossModelVerified'] = cross_model
        if stance:
            by_part = f' by {verifier}' if verifier else ''
            tags.append(f'cold falsification: {stance}{by_part}')

    return props, tags


def _sarif_envelope(
    *,
    tool_version: str | None,
    rules: dict[str, dict[str, Any]],
    results: list[dict[str, Any]],
    execution_successful: bool,
    invocation_properties: dict[str, Any],
    run_properties: dict[str, Any],
    tool_config_notifications: list[dict[str, Any]] | None = None,
    tool_exec_notifications: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    invocation: dict[str, Any] = {
        'executionSuccessful': execution_successful,
        'properties': invocation_properties,
    }
    if tool_config_notifications:
        invocation['toolConfigurationNotifications'] = tool_config_notifications
    if tool_exec_notifications:
        invocation['toolExecutionNotifications'] = tool_exec_notifications

    run: dict[str, Any] = {
        'tool': {
            'driver': {
                'name': TOOL_NAME,
                'informationUri': TOOL_INFO_URI,
                'version': _resolve_tool_version(tool_version),
                'rules': list(rules.values()),
            }
        },
        'invocations': [invocation],
        'results': results,
    }
    if run_properties:
        run['properties'] = run_properties

    return {
        '$schema': SARIF_SCHEMA_URI,
        'version': SARIF_VERSION,
        'runs': [run],
    }


def report_to_sarif(
    report: Any,
    *,
    verification: dict[str, Any] | None = None,
    tracked_findings: list[Any] | None = None,
    repo_root: str | Path | None = None,
    tool_version: str | None = None,
) -> dict[str, Any]:
    """Convert a standard ``ReviewReport`` (with optional Cold Falsification) into SARIF 2.1.0."""
    verdict_raw = getattr(report, 'verdict', 'inconclusive')
    verdict = str(getattr(verdict_raw, 'value', verdict_raw))
    error = getattr(report, 'error', None)
    execution_ok = error is None and verdict != 'failed'
    uncovered = list(getattr(report, 'uncovered_submodules', None) or [])
    policy = getattr(report, 'policy', None)
    suppressed_by_fp = _policy_suppression_index(policy)

    # Index tracked findings by persisted fingerprint, id, and computed fallback
    # so Round 2 findings after agent/language switches recover persisted fingerprints.
    tracked_by_fp: dict[str, Any] = {}
    tracked_by_id: dict[str, Any] = {}
    tracked_by_computed_line: dict[tuple[str, int | None], Any] = {}
    tracked_by_computed: dict[str, Any] = {}
    tracked_list = list(tracked_findings or [])
    for tf in tracked_list:
        fp = str(_get_field(tf, 'fingerprint', '') or '')
        if fp:
            tracked_by_fp[fp] = tf
        tid = str(_get_field(tf, 'id', '') or '')
        if tid:
            tracked_by_id[tid] = tf
        tf_computed = compute_fingerprint(
            str(_get_field(tf, 'path', '') or ''),
            str(_get_field(tf, 'category', '') or ''),
            str(_get_field(tf, 'title', '') or _get_field(tf, 'summary', '') or ''),
        )
        tracked_by_computed_line.setdefault((tf_computed, _get_field(tf, 'line', None)), tf)
        tracked_by_computed.setdefault(tf_computed, tf)

    # Index verification attestations by finding_id as well (for callers without tracked_findings).
    ver_atts_by_fid: dict[str, list[dict[str, Any]]] = {}
    if isinstance(verification, dict) and verification.get('ok'):
        for att in verification.get('attestations') or []:
            fid = str(_get_field(att, 'finding_id', '') or '')
            if fid:
                ver_atts_by_fid.setdefault(fid, []).append(att)

    rules: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []

    for finding in getattr(report, 'findings', None) or []:
        severity = _normalize_severity(_get_field(finding, 'severity', 'medium'))
        level = _sarif_level(severity)
        raw_category = str(_get_field(finding, 'category', '') or '')
        category = _normalize_category(raw_category or 'general')
        rule_id = _register_rule(rules, category=category, level=level)

        raw_path = _get_field(finding, 'path', '')
        raw_line = _get_field(finding, 'line', None)
        summary = str(_get_field(finding, 'summary', '') or _get_field(finding, 'title', '') or '')
        detail = str(_get_field(finding, 'detail', '') or '')
        computed_fp = compute_fingerprint(
            str(raw_path or ''),
            raw_category,
            summary,
        )
        explicit_fp = str(_get_field(finding, 'fingerprint', '') or '')
        fp = explicit_fp or computed_fp

        # Gather attestations from tracked findings or direct verification dict
        attestations: list[Any] = list(_get_field(finding, 'attestations', None) or [])
        fid = str(_get_field(finding, 'id', '') or '')
        matched_tf = (
            tracked_by_id.get(fid)
            if fid
            else (
                tracked_by_fp.get(fp)
                or tracked_by_computed_line.get((computed_fp, raw_line))
                or tracked_by_computed.get(computed_fp)
            )
        )
        if matched_tf is None and tracked_list:
            best_score = 0.0
            for tf in tracked_list:
                res = score_finding_pair(finding, tf, same_snapshot=True)
                if res.matched and res.score > best_score:
                    best_score = res.score
                    matched_tf = tf
        if matched_tf is not None:
            persisted_tf_fp = str(_get_field(matched_tf, 'fingerprint', '') or '')
            if not explicit_fp and persisted_tf_fp:
                fp = persisted_tf_fp
            tf_atts = list(_get_field(matched_tf, 'attestations', None) or [])
            if tf_atts:
                attestations = tf_atts
            elif not fid:
                fid = str(_get_field(matched_tf, 'id', '') or '')
        if not attestations and fid and fid in ver_atts_by_fid:
            attestations = ver_atts_by_fid[fid]

        att_props, tags = _extract_attestation_fields(attestations)
        props: dict[str, Any] = {
            'severity': severity,
            'category': category,
            **att_props,
        }

        result_entry: dict[str, Any] = {
            'ruleId': rule_id,
            'level': level,
            'message': {'text': _build_message_text(summary, detail, provenance_tags=tags)},
            'partialFingerprints': {'amcFingerprint/v1': fp},
            'properties': props,
        }
        locations = _build_location(raw_path, raw_line, repo_root=repo_root)
        if locations:
            result_entry['locations'] = locations
        reviewer_suppression = _reviewer_suppression(finding) or _reviewer_suppression(matched_tf)
        if reviewer_suppression:
            result_entry['suppressions'] = [reviewer_suppression]
        supp_candidates = list(suppressed_by_fp.get(fp, []))
        if computed_fp != fp and computed_fp in suppressed_by_fp:
            supp_candidates.extend(suppressed_by_fp[computed_fp])
        if supp_candidates:
            policy_suppression = _policy_suppression(supp_candidates, finding)
            if policy_suppression:
                result_entry.setdefault('suppressions', []).append(policy_suppression)
        results.append(result_entry)

    exec_notifications: list[dict[str, Any]] = []
    if not execution_ok:
        err_msg = ''
        err_code = 'review_failed'
        if isinstance(error, dict):
            err_msg = str(error.get('message') or '')
            err_code = str(error.get('code') or 'review_failed')
        if not err_msg:
            err_msg = str(getattr(report, 'summary', '') or 'Review failed to produce a usable result.')
        exec_notifications.append({
            'level': 'error',
            'descriptor': {'id': f'amc/error/{err_code}'},
            'message': {'text': err_msg},
        })

    inv_props: dict[str, Any] = {
        'mode': 'standard',
        'taskId': str(getattr(report, 'task_id', '') or ''),
        'verdict': verdict,
        'passed': bool(getattr(report, 'passed', False)),
        'roundsExecuted': int(getattr(report, 'rounds_executed', 0) or 0),
    }
    if uncovered:
        inv_props['uncoveredSubmodules'] = uncovered
    if isinstance(verification, dict):
        inv_props['verificationOk'] = bool(verification.get('ok'))
        if verification.get('verifier_backend'):
            inv_props['verifierBackend'] = str(verification['verifier_backend'])

    run_props: dict[str, Any] = {'verdict': verdict, 'passed': bool(getattr(report, 'passed', False))}
    if uncovered:
        run_props['uncoveredSubmodules'] = uncovered
    if policy is not None:
        run_props['policy'] = policy

    return _sarif_envelope(
        tool_version=tool_version,
        rules=rules,
        results=results,
        execution_successful=execution_ok,
        invocation_properties=inv_props,
        run_properties=run_props,
        tool_config_notifications=_uncovered_submodules_notifications(uncovered),
        tool_exec_notifications=exec_notifications,
    )


def jury_result_to_sarif(
    jury_res: dict[str, Any],
    *,
    repo_root: str | Path | None = None,
    tool_version: str | None = None,
) -> dict[str, Any]:
    """Convert a ``BlindJuryService.run_jury_sync`` dict into SARIF 2.1.0 with consensus & falsification provenance."""
    execution_ok = bool(jury_res.get('ok'))
    verdict = str(jury_res.get('verdict') or ('failed' if not execution_ok else 'inconclusive'))
    passed = bool(jury_res.get('passed'))
    jurors = [str(j) for j in (jury_res.get('jurors') or [])]
    uncovered = [str(s) for s in (jury_res.get('uncovered_submodules') or [])]
    policy = jury_res.get('policy')
    suppressed_by_fp = _policy_suppression_index(policy)

    rules: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []

    for finding in jury_res.get('findings') or []:
        severity = _normalize_severity(_get_field(finding, 'severity', 'medium'))
        level = _sarif_level(severity)
        raw_category = str(_get_field(finding, 'category', '') or '')
        category = _normalize_category(raw_category or 'general')
        rule_id = _register_rule(rules, category=category, level=level)

        raw_path = _get_field(finding, 'path', '')
        raw_line = _get_field(finding, 'line', None)
        summary = str(_get_field(finding, 'summary', '') or _get_field(finding, 'title', '') or '')
        detail = str(_get_field(finding, 'detail', '') or '')
        fp = str(_get_field(finding, 'fingerprint', '') or '') or compute_fingerprint(
            str(raw_path or ''),
            raw_category,
            summary,
        )

        attestations = list(_get_field(finding, 'attestations', None) or [])
        att_props, tags = _extract_attestation_fields(attestations, juror_count=len(jurors) or 2)
        props: dict[str, Any] = {
            'severity': severity,
            'category': category,
            **att_props,
        }

        result_entry: dict[str, Any] = {
            'ruleId': rule_id,
            'level': level,
            'message': {'text': _build_message_text(summary, detail, provenance_tags=tags)},
            'partialFingerprints': {'amcFingerprint/v1': fp},
            'properties': props,
        }
        locations = _build_location(raw_path, raw_line, repo_root=repo_root)
        if locations:
            result_entry['locations'] = locations
        reviewer_suppression = _reviewer_suppression(finding)
        if reviewer_suppression:
            result_entry['suppressions'] = [reviewer_suppression]
        if fp in suppressed_by_fp:
            policy_suppression = _policy_suppression(suppressed_by_fp[fp], finding)
            if policy_suppression:
                result_entry.setdefault('suppressions', []).append(policy_suppression)
        results.append(result_entry)

    exec_notifications: list[dict[str, Any]] = []
    if not execution_ok:
        err_msg = str(jury_res.get('error') or 'Blind dual-review jury failed.')
        exec_notifications.append({
            'level': 'error',
            'descriptor': {'id': 'amc/error/jury_failed'},
            'message': {'text': err_msg},
        })
    for juror_name, juror_err in (jury_res.get('juror_errors') or {}).items():
        exec_notifications.append({
            'level': 'warning',
            'descriptor': {'id': 'amc/warning/juror_error'},
            'message': {'text': f'Juror {juror_name} failed: {juror_err}'},
            'properties': {'juror': str(juror_name)},
        })

    inv_props: dict[str, Any] = {
        'mode': 'blind_jury',
        'taskId': str(jury_res.get('task_id') or ''),
        'juryId': str(jury_res.get('jury_id') or ''),
        'jurors': jurors,
        'verdict': verdict,
        'passed': passed,
        'consensusCount': int(jury_res.get('consensus_count') or 0),
        'totalFindings': int(jury_res.get('total_findings') or len(results)),
    }
    if uncovered:
        inv_props['uncoveredSubmodules'] = uncovered

    run_props: dict[str, Any] = {
        'mode': 'blind_jury',
        'jurors': jurors,
        'verdict': verdict,
        'passed': passed,
        'consensusCount': int(jury_res.get('consensus_count') or 0),
    }
    if uncovered:
        run_props['uncoveredSubmodules'] = uncovered
    if policy is not None:
        run_props['policy'] = policy

    return _sarif_envelope(
        tool_version=tool_version,
        rules=rules,
        results=results,
        execution_successful=execution_ok,
        invocation_properties=inv_props,
        run_properties=run_props,
        tool_config_notifications=_uncovered_submodules_notifications(uncovered),
        tool_exec_notifications=exec_notifications,
    )


def no_changes_to_sarif(
    *,
    base: str | None = None,
    message: str = '',
    uncovered_submodules: list[str] | None = None,
    tool_version: str | None = None,
) -> dict[str, Any]:
    """Emit a valid empty SARIF 2.1.0 report when there are no parent-repo changes to review."""
    uncovered = list(uncovered_submodules or [])
    inv_props: dict[str, Any] = {
        'mode': 'no_changes',
        'base': base,
        'verdict': 'inconclusive',
        'passed': True,
        'message': message,
    }
    if uncovered:
        inv_props['uncoveredSubmodules'] = uncovered

    run_props: dict[str, Any] = {'mode': 'no_changes', 'passed': True}
    if uncovered:
        run_props['uncoveredSubmodules'] = uncovered

    return _sarif_envelope(
        tool_version=tool_version,
        rules={},
        results=[],
        execution_successful=True,
        invocation_properties=inv_props,
        run_properties=run_props,
        tool_config_notifications=_uncovered_submodules_notifications(uncovered),
    )


def error_to_sarif(
    *,
    message: str,
    code: str,
    recoverable: bool = False,
    tool_version: str | None = None,
) -> dict[str, Any]:
    """Emit a valid SARIF 2.1.0 failure envelope so CI pipelines parsing stdout never choke."""
    return _sarif_envelope(
        tool_version=tool_version,
        rules={},
        results=[],
        execution_successful=False,
        invocation_properties={
            'mode': 'error',
            'errorCode': code,
            'recoverable': recoverable,
            'passed': False,
        },
        run_properties={'passed': False, 'errorCode': code},
        tool_exec_notifications=[
            {
                'level': 'error',
                'descriptor': {'id': f'amc/error/{code}'},
                'message': {'text': message},
                'properties': {'code': code, 'recoverable': recoverable},
            }
        ],
    )


def task_to_sarif(task: Any, tracked_findings: list[Any], *, tool_version: str | None = None) -> dict[str, Any]:
    """Convert persisted task state and cross-round findings to SARIF 2.1.0."""
    latest = _get_field(task, 'latest_review_result')
    verdict_raw = _get_field(latest, 'verdict', 'inconclusive')
    verdict = str(getattr(verdict_raw, 'value', verdict_raw))
    summary = str(_get_field(latest, 'summary', '') or '')
    uncovered = list(_get_field(task, 'uncovered_submodules', None) or [])
    repo_root = _get_field(task, 'repo_path')
    rules: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []

    for finding in tracked_findings:
        severity = _normalize_severity(_get_field(finding, 'severity', 'medium'))
        level = _sarif_level(severity)
        raw_category = str(_get_field(finding, 'category', '') or '')
        rule_category = _normalize_category(raw_category or 'general')
        rule_id = _register_rule(rules, category=rule_category, level=level)
        title = str(_get_field(finding, 'title', '') or '')
        detail = str(_get_field(finding, 'detail', '') or '')
        status_raw = _get_field(finding, 'status', 'new')
        status = str(getattr(status_raw, 'value', status_raw))
        attestations = list(_get_field(finding, 'attestations', None) or [])
        att_props, tags = _extract_attestation_fields(attestations, juror_count=2)
        raw_path = _get_field(finding, 'path')
        fp = str(_get_field(finding, 'fingerprint', '') or '') or compute_fingerprint(
            str(raw_path or ''),
            raw_category,
            title,
        )
        props: dict[str, Any] = {
            'severity': severity,
            'category': raw_category or 'general',
            'status': status,
            **att_props,
        }
        entry: dict[str, Any] = {
            'ruleId': rule_id,
            'level': level,
            'message': {'text': _build_message_text(title, detail, provenance_tags=tags)},
            'partialFingerprints': {'amcFingerprint/v1': fp},
            'properties': props,
        }
        reviewer_suppression = _reviewer_suppression(finding)
        if reviewer_suppression:
            entry['suppressions'] = [reviewer_suppression]
        locations = _build_location(raw_path, _get_field(finding, 'line'), repo_root=repo_root)
        if locations:
            entry['locations'] = locations
        results.append(entry)

    run_props: dict[str, Any] = {'taskId': str(_get_field(task, 'id', '') or ''), 'verdict': verdict, 'summary': summary}
    if uncovered:
        run_props['uncoveredSubmodules'] = uncovered
    return _sarif_envelope(
        tool_version=tool_version,
        rules=rules,
        results=results,
        execution_successful=verdict != 'failed',
        invocation_properties={**run_props, 'mode': 'task_export'},
        run_properties=run_props,
        tool_config_notifications=_uncovered_submodules_notifications(uncovered),
    )
