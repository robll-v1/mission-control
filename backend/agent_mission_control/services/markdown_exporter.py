from __future__ import annotations

from collections import defaultdict
import re
from typing import Any

_HTML_TAG_RE = re.compile(
    r'<(/?)(script|iframe|object|embed|svg|img|style|form|input|button|textarea|select|'
    r'link|meta|base|details|summary|table|tr|td|th|thead|tbody|a|div|span|p|br|hr|'
    r'h[1-6]|pre|code|blockquote|video|audio|source|marquee|math|noscript)\b',
    re.IGNORECASE,
)


def _get(obj: Any, name: str, default: Any = None) -> Any:
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


_EXTRA_LINEBREAK_RE = re.compile(r'[\x0b\x0c\x1c-\x1e\u0085\u2028\u2029]')


def _clean(value: Any) -> str:
    text = str(value if value is not None else '').replace('\x00', '')
    text = text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    # Double any backslashes immediately preceding `|` so `a\|b` cannot turn
    # into `a\\|b` (which would leave `|` unescaped and break Markdown tables).
    text = re.sub(r'\\+(?=\|)', lambda m: m.group(0) * 2, text)
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = _EXTRA_LINEBREAK_RE.sub('\n', text)
    return text.replace('\n', '<br>').replace('|', '\\|').strip()


def _clean_block(value: Any) -> str:
    """Sanitize multi-line prose blocks against raw HTML/details/comment breakout."""
    text = str(value if value is not None else '').replace('\x00', '')
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = text.replace('<!--', '&lt;!--').replace('-->', '--&gt;')
    text = _HTML_TAG_RE.sub(r'&lt;\1\2', text)
    return text


def _enum(value: Any) -> str:
    return str(getattr(value, 'value', value if value is not None else ''))


def task_to_markdown(task, *, findings, attestations=None, runs=None) -> str:
    attestations = list(attestations or [])
    runs = list(runs or [])
    by_finding: dict[str, list[Any]] = defaultdict(list)
    for attestation in attestations:
        by_finding[str(_get(attestation, 'finding_id', ''))].append(attestation)
    for finding in findings:
        for attestation in (_get(finding, 'attestations', []) or []):
            if attestation not in by_finding[str(_get(finding, 'id', ''))]:
                by_finding[str(_get(finding, 'id', ''))].append(attestation)

    result = _get(task, 'latest_review_result')
    verdict = _enum(_get(result, 'verdict', 'inconclusive')).upper()
    backend = _get(task, 'backend', '')
    model = _get(task, 'model')
    if runs:
        # Database.list_runs already provides stable round order, retaining
        # insertion order for repeated round indices. Its final item is latest.
        latest = runs[-1]
        backend = _get(latest, 'backend', backend)
        model = _get(latest, 'model', model)
    source_url = _get(task, 'source_url')
    repo = _get(task, 'repo_path', '')
    source = source_url or repo
    open_statuses = {'new', 'persistent', 'unverified', 'likely_fixed'}
    closed_statuses = {'resolved', 'dismissed'}
    open_count = sum(_enum(_get(f, 'status')).lower() in open_statuses for f in findings)
    closed_count = sum(_enum(_get(f, 'status')).lower() in closed_statuses for f in findings)
    lines = [f'## Mission Control Review — {_clean(verdict)}', '',
             f"Task ID: {_clean(_get(task, 'id', ''))} | Source/Repo: {_clean(source)} | "
             f"Backend/Model: {_clean(backend)}{('/' + _clean(model)) if model else ''} | "
             f"Rounds: {len(runs)} | Findings: {len(findings)} (Open: {open_count}, Closed: {closed_count})"]

    uncovered = _get(task, 'uncovered_submodules', []) or []
    if uncovered:
        lines.extend(['', '> Warning: Some submodules were not covered by this review: ' +
                      ', '.join(_clean(item) for item in uncovered)])

    severity_rank = {'critical': 0, 'high': 1, 'medium': 2, 'low': 3, 'info': 4}
    sorted_findings = sorted(
        findings,
        key=lambda item: (
            _enum(_get(item, 'status')).lower() in closed_statuses,
            severity_rank.get(_enum(_get(item, 'severity')).lower(), 99),
            _clean(_get(item, 'path', '')),
        ),
    )
    lines.extend(['', '### Findings', '', '| Severity | Location | Status | Verification | Summary |',
                  '| --- | --- | --- | --- | --- |'])
    for finding in sorted_findings:
        location = _get(finding, 'path') or ''
        if _get(finding, 'line') is not None:
            location = f'{location}:{_get(finding, "line")}'
        evidence = by_finding.get(str(_get(finding, 'id', '')), [])
        jury_by_rev: dict[str, set[str]] = defaultdict(set)
        for att in evidence:
            if _get(att, 'kind') == 'independent_review' and _get(att, 'backend'):
                rev_key = str(_get(att, 'review_revision', '') or '')
                jury_by_rev[rev_key].add(str(_get(att, 'backend')))
        max_jury = max((len(backends) for backends in jury_by_rev.values()), default=0)
        stances = sorted({_enum(_get(att, 'stance')).lower() for att in evidence
                          if _get(att, 'kind') != 'independent_review' and _get(att, 'stance')})
        verification = f'{max_jury}/2' if max_jury else ''
        if stances:
            verification = '; '.join(filter(None, [verification, ', '.join(stances)]))
        lines.append('| ' + ' | '.join((
            _clean(_get(finding, 'severity', '')),
            _clean(location),
            _clean(_enum(_get(finding, 'status', ''))),
            _clean(verification),
            _clean(_get(finding, 'title', _get(finding, 'summary', ''))),
        )) + ' |')

    open_findings = [f for f in sorted_findings if _enum(_get(f, 'status')).lower() in open_statuses]
    if open_findings:
        lines.extend(['', '### Open Finding Details'])
        for finding in open_findings:
            location = _get(finding, 'path') or 'Location not specified'
            if _get(finding, 'line') is not None:
                location = f'{location}:{_get(finding, "line")}'
            detail = _get(finding, 'detail', '')
            lines.extend(['', f"- **{_clean(_get(finding, 'title', 'Finding'))}** ({_clean(location)}): "
                          f"{_clean(detail or _get(finding, 'title', ''))}"])

    summary = _get(result, 'summary', '') if result is not None else ''
    lines.extend(['', '### Summary', '', _clean_block(summary or 'No summary is available.')])
    return '\n'.join(lines).rstrip() + '\n'
