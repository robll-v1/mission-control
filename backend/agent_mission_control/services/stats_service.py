from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from agent_mission_control.core.db import Database
from agent_mission_control.core.models import FindingStatus


def _value(value: Any) -> str:
    return str(getattr(value, 'value', value))


def compute_review_stats(
    db: Database,
    *,
    repo_path: str | None = None,
    limit_tasks: int | None = None,
) -> dict[str, Any]:
    resolved_repo = str(Path(repo_path).resolve()) if repo_path is not None else None
    tasks = db.list_tasks()
    if resolved_repo is not None:
        tasks = [task for task in tasks if task.repo_path and str(Path(task.repo_path).resolve()) == resolved_repo]
    if limit_tasks is not None:
        tasks = tasks[:max(0, limit_tasks)]

    task_statuses: Counter[str] = Counter()
    source_types: Counter[str] = Counter()
    verdicts: Counter[str] = Counter()
    backends: Counter[str] = Counter()
    finding_severities: Counter[str] = Counter()
    finding_statuses: Counter[str] = Counter()
    total_runs = completed_runs = failed_runs = 0
    durations: list[float] = []
    findings_total = findings_closed = 0
    attestation_stances: Counter[str] = Counter()
    attestations_total = falsifications_total = jury_consensus = 0

    closed_statuses = {FindingStatus.RESOLVED.value, FindingStatus.DISMISSED.value}
    for task in tasks:
        task_statuses[_value(task.status)] += 1
        source_types[_value(task.source_type)] += 1
        result = task.latest_review_result
        if result is not None:
            verdicts[_value(result.verdict)] += 1
        runs = db.list_runs(task.id)
        total_runs += len(runs)
        for run in runs:
            backends[_value(run.backend)] += 1
            status = _value(run.status)
            if status == 'completed':
                completed_runs += 1
                if run.ended_at is not None:
                    durations.append(max(0.0, float(run.ended_at) - float(run.started_at)))
            elif status == 'failed':
                failed_runs += 1
        findings = db.list_findings(task.id)
        findings_total += len(findings)
        task_attestations = db.list_attestations(task.id)
        attestations_total += len(task_attestations)
        for attestation in task_attestations:
            if attestation.kind != 'falsification':
                continue
            falsifications_total += 1
            stance = _value(attestation.stance)
            if stance in {'confirmed', 'disputed', 'uncertain'}:
                attestation_stances[stance] += 1
        for finding in findings:
            severity = _value(finding.severity).lower()
            status = _value(finding.status)
            finding_severities[severity] += 1
            finding_statuses[status] += 1
            findings_closed += status in closed_statuses
            by_revision: dict[str, set[str]] = {}
            for att in finding.attestations:
                if att.kind == 'independent_review' and att.backend:
                    rev_key = str(getattr(att, 'review_revision', None) or '')
                    by_revision.setdefault(rev_key, set()).add(att.backend)
            jury_consensus += any(len(reviewers) >= 2 for reviewers in by_revision.values())

    def sorted_counts(counts: Counter[str]) -> dict[str, int]:
        return dict(sorted(counts.items()))

    return {
        'scope': {'repo_path': resolved_repo, 'tasks_analyzed': len(tasks)},
        'tasks': {
            'total': len(tasks), 'by_status': sorted_counts(task_statuses),
            'by_source_type': sorted_counts(source_types), 'by_verdict': sorted_counts(verdicts),
        },
        'rounds': {
            'total': total_runs, 'completed': completed_runs, 'failed': failed_runs,
            'avg_duration_sec': sum(durations) / len(durations) if durations else None,
            'by_backend': sorted_counts(backends),
        },
        'findings': {
            'total': findings_total, 'open': findings_total - findings_closed, 'closed': findings_closed,
            'by_severity': sorted_counts(finding_severities), 'by_status': sorted_counts(finding_statuses),
        },
        'verification': {
            'total_attestations': attestations_total,
            'falsification_by_stance': {key: attestation_stances[key] for key in ('confirmed', 'disputed', 'uncertain')},
            'confirmed_rate': attestation_stances['confirmed'] / falsifications_total if falsifications_total else None,
            'disputed_rate': attestation_stances['disputed'] / falsifications_total if falsifications_total else None,
            'blind_jury_consensus_findings': jury_consensus,
        },
    }


def render_stats_markdown(stats: dict[str, Any]) -> str:
    scope = stats['scope']
    lines = ['Mission Control Review Statistics', '',
             f"Scope: {scope.get('repo_path') or 'all repositories'} ({scope['tasks_analyzed']} tasks)", '',
             '| Area | Metric | Value |', '| --- | --- | --- |']
    for section in ('tasks', 'rounds', 'findings', 'verification'):
        for key, value in stats[section].items():
            if isinstance(value, dict):
                for nested_key, nested_value in value.items():
                    lines.append(f'| {section} | {key}.{nested_key} | {nested_value} |')
            else:
                lines.append(f'| {section} | {key} | {value} |')
    return '\n'.join(lines) + '\n'
