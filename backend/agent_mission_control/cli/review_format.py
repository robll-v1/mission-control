"""Formatting helpers for CLI review reports (JSON and terminal markdown)."""
from __future__ import annotations

from . import common


def _print_policy_summary(policy: dict | None) -> None:
    if not policy:
        return
    suppressed = policy['suppressed_count']
    if policy['fail_on'] is not None or policy['fail_on_new'] or suppressed:
        gate = 'pass' if policy['gate_passed'] else 'fail'
        print(f'Gate: {gate} | Suppressed: {suppressed}')


def _report_to_json(report, *, verification: dict | None = None) -> dict:
    """Convert ReviewReport to JSON-serializable dict."""
    verdict = str(report.verdict.value) if hasattr(report.verdict, 'value') else str(report.verdict)
    error_message = ''
    if isinstance(report.error, dict):
        error_message = str(report.error.get('message') or '')
    output = {
        'task_id': report.task_id,
        'status': 'failed' if report.error is not None or verdict == 'failed' else 'reviewed',
        'verdict': verdict,
        'passed': report.passed,
        'finding_count': report.finding_count,
        'current_round_finding_count': len(report.findings),
        'findings': [
            {
                'severity': f.severity,
                'path': f.path,
                'line': f.line,
                'summary': f.summary,
            }
            for f in report.findings
        ],
        'summary': report.summary or error_message,
        'rounds_executed': report.rounds_executed,
        'duration_sec': report.duration_sec,
        'can_continue': report.can_continue,
    }
    if getattr(report, 'policy', None) is not None:
        output['policy'] = report.policy
    if getattr(report, 'metrics', None):
        output['metrics'] = report.metrics
    if getattr(report, 'excluded_files', None):
        output['excluded_files'] = report.excluded_files

    # Incremental info
    if report.is_incremental:
        output['incremental'] = {
            'is_incremental': True,
            'previous_sha': report.previous_sha,
            'inferred_focus': report.inferred_focus,
            'new_findings': [
                {'severity': fs.finding.severity, 'path': fs.finding.path, 'line': fs.finding.line, 'summary': fs.finding.summary}
                for fs in report.finding_statuses if fs.status == 'new'
            ],
            'persistent_findings': [
                {'severity': fs.finding.severity, 'path': fs.finding.path, 'line': fs.finding.line, 'summary': fs.finding.summary}
                for fs in report.finding_statuses if fs.status == 'persistent'
            ],
            'resolved_findings': [
                {'severity': f.severity, 'path': f.path, 'line': f.line, 'summary': f.summary}
                for f in report.resolved_findings
            ],
            'unverified_findings': [
                {'severity': f.severity, 'path': f.path, 'line': f.line, 'summary': f.summary}
                for f in report.unverified_findings
            ],
            'likely_fixed_findings': [
                {'severity': f.severity, 'path': f.path, 'line': f.line, 'summary': f.summary}
                for f in (getattr(report, 'likely_fixed_findings', None) or [])
            ],
        }
    elif getattr(report, 'unverified_findings', None) or getattr(report, 'likely_fixed_findings', None):
        output['unverified_findings'] = [
            {'severity': f.severity, 'path': f.path, 'line': f.line, 'summary': f.summary}
            for f in (report.unverified_findings or [])
        ]
        output['likely_fixed_findings'] = [
            {'severity': f.severity, 'path': f.path, 'line': f.line, 'summary': f.summary}
            for f in (getattr(report, 'likely_fixed_findings', None) or [])
        ]

    if getattr(report, 'raw_verdict', None) is not None:
        raw_v = report.raw_verdict
        output['raw_verdict'] = str(raw_v.value) if hasattr(raw_v, 'value') else str(raw_v)
    if getattr(report, 'round_plan', None) is not None:
        output['round_plan'] = report.round_plan.to_dict()
    if getattr(report, 'disposition', None) is not None:
        output['disposition'] = report.disposition.to_dict()
    if getattr(report, 'continuation', None) is not None:
        output['continuation'] = report.continuation.to_dict()
    if getattr(report, 'uncovered_submodules', None):
        output['uncovered_submodules'] = list(report.uncovered_submodules)

    if verification is not None:
        output['verification'] = verification

    if report.error is not None:
        output['error'] = report.error
    elif verdict == 'failed':
        output['error'] = {
            'code': 'review_failed',
            'message': report.summary or 'The backend did not produce a usable review result.',
            'recoverable': True,
        }

    return output


def _print_review_markdown(report, *, verification: dict | None = None) -> None:
    """Pretty-print review report to terminal."""
    marker = common._SYM_OK if report.passed else common._SYM_FAIL
    print(f'{marker} Verdict: {report.verdict}')
    print(f'   Rounds: {report.rounds_executed} | Duration: {report.duration_sec:.1f}s')
    _print_policy_summary(getattr(report, 'policy', None))
    excluded_files = getattr(report, 'excluded_files', None) or []
    if excluded_files:
        print(f'   Excluded {len(excluded_files)} file(s) by scope filter')

    if report.is_incremental:
        print(f'   Mode: incremental (since {report.previous_sha[:7]})')
    if report.inferred_focus:
        print(f'   Auto-focus: {report.inferred_focus}')
    print()

    if report.error:
        print(f'{common._SYM_WARN} Error: {report.error["message"]}')
        print()

    if getattr(report, 'uncovered_submodules', None):
        print(
            f'{common._SYM_WARN} Uncovered submodule(s) (uncommitted changes excluded from parent snapshot): '
            f'{", ".join(report.uncovered_submodules)}'
        )
        print()

    if report.summary:
        print(f'Summary: {report.summary}')
        print()

    # Show findings with cross-round status whenever reconciled statuses exist
    if report.findings or report.finding_statuses:
        if report.finding_statuses:
            new_count = sum(1 for fs in report.finding_statuses if fs.status == 'new')
            persistent_count = sum(1 for fs in report.finding_statuses if fs.status == 'persistent')
            unverified_count = sum(1 for fs in report.finding_statuses if fs.status == 'unverified')
            likely_fixed_count = sum(1 for fs in report.finding_statuses if fs.status == 'likely_fixed')
            parts = [f'{new_count} new', f'{persistent_count} persistent', f'{unverified_count} unverified']
            if likely_fixed_count:
                parts.append(f'{likely_fixed_count} likely_fixed')
            print(f'Findings ({report.finding_count}): {", ".join(parts)}')
            for fs in report.finding_statuses:
                f = fs.finding
                loc = ''
                if f.path:
                    loc = f' ({f.path}'
                    if f.line:
                        loc += f':{f.line}'
                    loc += ')'
                print(f'   - [{fs.status}] [{f.severity}]{loc} {f.summary}')
        else:
            print(f'Findings ({report.finding_count}):')
            for f in report.findings:
                loc = ''
                if f.path:
                    loc = f' ({f.path}'
                    if f.line:
                        loc += f':{f.line}'
                    loc += ')'
                print(f'   - [{f.severity}]{loc} {f.summary}')
        print()

    # Show resolved findings
    if report.resolved_findings:
        print(f'Resolved ({len(report.resolved_findings)}):')
        for f in report.resolved_findings:
            loc = f' ({f.path}:{f.line})' if f.path else ''
            print(f'   - [fixed] [{f.severity}]{loc} {f.summary}')
        print()

    if verification is not None:
        if verification.get('ok'):
            v_summary = verification.get('summary') or {}
            v_backend = verification.get('verifier_backend', 'unknown')
            cross_tag = 'cross-model' if verification.get('cross_model') else 'same-agent cold context'
            print(
                f'Verification ({v_backend}, {cross_tag}): '
                f'{v_summary.get("confirmed", 0)} confirmed, '
                f'{v_summary.get("disputed", 0)} disputed, '
                f'{v_summary.get("uncertain", 0)} uncertain'
            )
            for att in verification.get('attestations') or []:
                ev = f' ({att["evidence"]})' if att.get('evidence') else ''
                print(f'   - [{att.get("stance", "uncertain")}] {att.get("finding_id", "")}{ev}: {att.get("rationale", "")}')
            print()
        else:
            print(f'{common._SYM_WARN} Verification failed: {verification.get("error", "unknown error")}')
            print()

    if report.can_continue:
        print('Note: more rounds are available to address findings.')
