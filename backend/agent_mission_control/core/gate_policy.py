"""Review severity gates and persistent finding suppressions."""
from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_mission_control.core.config import load_global_config, load_project_config, load_repo_config
from agent_mission_control.core.finding_tracker import compute_fingerprint
from agent_mission_control.core.path_filter import _matches, normalize_path

SEVERITY_RANK = {'critical': 4, 'high': 3, 'medium': 2, 'low': 1, 'info': 0}
VALID_FAIL_ON = ('critical', 'high', 'medium', 'low', 'info', 'any', 'none')
_MATCHERS = ('fingerprint', 'path', 'category', 'severity', 'summary_contains')
_MAX_IGNORE_BYTES = 256 * 1024
_CLOSED_STATUSES = {'dismissed', 'resolved'}


def normalize_fail_on(value: str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in VALID_FAIL_ON:
            return normalized
    raise ValueError(f'invalid fail-on value {value!r}; valid values: {", ".join(VALID_FAIL_ON)}')


@dataclass(frozen=True)
class SuppressionRule:
    fingerprint: str | None = None
    path: str | None = None
    category: str | None = None
    severity: str | None = None
    summary_contains: str | None = None
    reason: str = ''
    source: str = 'repo'


@dataclass
class PolicyEvaluation:
    fail_on: str | None
    fail_on_new: bool
    gate_passed: bool
    gate_reason: str
    blocking_findings: list[dict[str, Any]] = field(default_factory=list)
    suppressed_findings: list[dict[str, Any]] = field(default_factory=list)
    active_findings: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            'fail_on': self.fail_on,
            'fail_on_new': self.fail_on_new,
            'gate_passed': self.gate_passed,
            'gate_reason': self.gate_reason,
            'blocking_count': len(self.blocking_findings),
            'suppressed_count': len(self.suppressed_findings),
            'suppressed_fingerprints': [detail['fingerprint'] for detail in self.suppressed_findings],
            'suppressed_details': self.suppressed_findings,
        }


def _valid_rule(rule: SuppressionRule) -> bool:
    matchers = [getattr(rule, key) for key in _MATCHERS]
    if not any(matchers) or any(
        value is not None and (not isinstance(value, str) or not value.strip())
        for value in matchers
    ):
        return False
    if rule.path is not None:
        if not normalize_path(rule.path):
            return False
        try:
            _matches('', rule.path)
        except (re.error, RecursionError):
            return False
    return True


def _configured_rules(items: Any, source: str) -> Iterable[SuppressionRule]:
    if not isinstance(items, list):
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        matchers = {key: item[key] for key in _MATCHERS if key in item}
        rule = SuppressionRule(
            **{key: value.strip() if isinstance(value, str) else value for key, value in matchers.items()},
            reason=str(item.get('reason') or ''),
            source=source,
        )
        if _valid_rule(rule):
            yield rule


def _read_amcignore(repo_path: str) -> str:
    """Read a bounded regular file without following the ignore file's symlinks."""
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
    try:
        root = Path(repo_path).resolve()
        with ExitStack() as handles:
            root_fd = None
            path: Path | str = root / '.amcignore'
            if os.open in os.supports_dir_fd and hasattr(os, 'O_DIRECTORY') and hasattr(os, 'O_NOFOLLOW'):
                root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                handles.callback(os.close, root_fd)
                path = '.amcignore'

            before = os.stat(path, dir_fd=root_fd, follow_symlinks=False)
            if not stat.S_ISREG(before.st_mode) or before.st_size > _MAX_IGNORE_BYTES:
                return ''
            if getattr(before, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return ''
            fd = os.open(path, flags, dir_fd=root_fd)
            handles.callback(os.close, fd)
            after = os.fstat(fd)
            if not stat.S_ISREG(after.st_mode) or after.st_size > _MAX_IGNORE_BYTES:
                return ''
            if not os.path.samestat(before, after):
                return ''
            with open(fd, 'rb', closefd=False) as handle:
                data = handle.read(_MAX_IGNORE_BYTES + 1)
            return data.decode('utf-8') if len(data) <= _MAX_IGNORE_BYTES else ''
    except (OSError, RuntimeError, ValueError):
        return ''


def _ignore_rules(repo_path: str) -> Iterable[SuppressionRule]:
    for line in _read_amcignore(repo_path).splitlines():
        value, _, comment = line.partition('#')
        pattern = value.strip()
        if not pattern:
            continue
        if pattern.startswith('fp:'):
            rule = SuppressionRule(fingerprint=pattern[3:].strip(), reason=comment.strip(), source='amcignore')
        else:
            rule = SuppressionRule(path=pattern, reason=comment.strip(), source='amcignore')
        if _valid_rule(rule):
            yield rule


def _review_settings(config: dict[str, Any]) -> dict[str, Any]:
    review = config.get('review')
    return review if isinstance(review, dict) else {}


def load_suppression_rules(repo_path: str | None = None) -> list[SuppressionRule]:
    global_review = _review_settings(load_global_config())
    rules = list(_configured_rules(global_review.get('suppress'), 'global'))
    if repo_path:
        repo_review = _review_settings(load_project_config(repo_path))
        rules.extend(_configured_rules(repo_review.get('suppress'), 'repo'))
        rules.extend(_ignore_rules(repo_path))
    return rules


def _configured_fail_on(config: dict[str, Any]) -> str | None:
    try:
        return normalize_fail_on(_review_settings(config).get('fail_on'))
    except ValueError:
        return None


def load_effective_fail_on(repo_path: str | None = None, *, cli_fail_on: str | None = None) -> str | None:
    if cli_fail_on is not None:
        return normalize_fail_on(cli_fail_on)
    if repo_path:
        repo_fail_on = _configured_fail_on(load_repo_config(repo_path))
        if repo_fail_on is not None:
            return repo_fail_on
    return _configured_fail_on(load_global_config())


def _value(finding: Any, key: str) -> Any:
    return finding.get(key) if isinstance(finding, Mapping) else getattr(finding, key, None)


def _rule_matches(
    rule: SuppressionRule,
    detail: dict[str, Any],
    candidate_fingerprints: Sequence[str] = (),
) -> bool:
    path = normalize_path(detail['path'])
    fps = candidate_fingerprints or (detail['fingerprint'],)
    return (
        (rule.fingerprint is None or rule.fingerprint in fps)
        and (rule.path is None or (bool(path) and _matches(path, rule.path)))
        and (rule.category is None or rule.category.casefold() == detail['category'].casefold())
        and (rule.severity is None or rule.severity.casefold() == detail['severity'])
        and (rule.summary_contains is None or rule.summary_contains.casefold() in detail['summary'].casefold())
    )


def evaluate_policy(
    findings: Iterable[Any],
    *,
    fail_on: str | None = None,
    fail_on_new: bool = False,
    suppression_rules: Sequence[SuppressionRule] = (),
    finding_statuses: dict[str, str] | None = None,
    verdict: str | None = None,
    has_error: bool = False,
) -> PolicyEvaluation:
    """Apply suppression rules and evaluate the gate without changing report findings."""
    fail_on = normalize_fail_on(fail_on)
    rules = [rule for rule in suppression_rules if _valid_rule(rule)]
    statuses = finding_statuses or {}
    has_status_info = bool(statuses)
    active: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    for finding in findings:
        path = str(_value(finding, 'path') or '')
        category = str(_value(finding, 'category') or '')
        summary = str(_value(finding, 'summary') or _value(finding, 'title') or '')
        persisted_fp = str(_value(finding, 'fingerprint') or '').strip()
        computed_fp = compute_fingerprint(path, category, summary)
        fingerprint = persisted_fp or computed_fp
        candidate_fps = (
            (persisted_fp, computed_fp)
            if (persisted_fp and persisted_fp != computed_fp)
            else (fingerprint,)
        )
        status = statuses.get(fingerprint)
        if status is None and computed_fp != fingerprint:
            status = statuses.get(computed_fp)
        if status is None:
            status = _value(finding, 'status')
        has_status_info = has_status_info or bool(status)
        detail = {
            'fingerprint': fingerprint,
            'path': path,
            'category': category,
            'severity': str(_value(finding, 'severity') or 'info').strip().lower(),
            'summary': summary,
            'line': _value(finding, 'line'),
            'status': status,
        }
        match = next((rule for rule in rules if _rule_matches(rule, detail, candidate_fps)), None)
        if match is not None:
            suppressed.append({**detail, 'reason': match.reason, 'source': match.source})
        else:
            active.append(detail)

    blocking: list[dict[str, Any]] = []
    if has_error or verdict in ('failed', 'inconclusive'):
        passed, reason = False, 'review_failed_or_inconclusive'
    elif fail_on == 'none':
        passed, reason = True, 'policy_fail_on_none'
    else:
        threshold = SEVERITY_RANK.get(fail_on or 'any', 0)
        new_only = fail_on_new and has_status_info
        blocking = [
            detail for detail in active
            if detail['status'] not in _CLOSED_STATUSES
            and SEVERITY_RANK.get(detail['severity'], 0) >= threshold
            and (not new_only or detail['status'] == 'new')
        ]
        passed = not blocking
        reason = 'policy_passed' if passed else 'policy_threshold_breached'
    return PolicyEvaluation(
        fail_on=fail_on,
        fail_on_new=fail_on_new,
        gate_passed=passed,
        gate_reason=reason,
        blocking_findings=blocking,
        suppressed_findings=suppressed,
        active_findings=active,
    )
