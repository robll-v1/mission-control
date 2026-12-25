"""Render and publish idempotent GitHub pull request review comments."""
from __future__ import annotations

import json
import re
import shutil
from typing import Any

from agent_mission_control.core import proc
from agent_mission_control.core.finding_matcher import score_finding_pair
from agent_mission_control.core.finding_tracker import compute_fingerprint
from agent_mission_control.core.github_ingest import PULL_REQUEST_URL_RE

STICKY_MARKER = '<!-- amc-review-comment -->'
_STRICT_PR_URL_RE = re.compile(r'^https://github\.com/([^/]+)/([^/]+)/pull/([1-9][0-9]*)/?$')
_GH_OWNER_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$')
_GH_REPO_RE = re.compile(r'^[A-Za-z0-9._-]{1,100}$')


def parse_github_pr_url(pr_url: str) -> tuple[str, str, int]:
    value = str(pr_url or '').strip()
    match = _STRICT_PR_URL_RE.fullmatch(value)
    # Keep this compatible with the ingest parser's accepted path structure,
    # while enforcing this publisher's canonical HTTPS URL contract.
    if not match or not PULL_REQUEST_URL_RE.match(value):
        raise ValueError('Expected a GitHub pull request URL: https://github.com/<owner>/<repo>/pull/<number>')
    owner, repo, number = match.groups()
    if not _GH_OWNER_RE.fullmatch(owner) or not _GH_REPO_RE.fullmatch(repo) or repo in {'.', '..'}:
        raise ValueError('GitHub pull request owner and repository must be valid path segments')
    return owner, repo, int(number)


def _get(obj: Any, *keys: str, default: Any = None) -> Any:
    for key in keys:
        if isinstance(obj, dict) and key in obj:
            return obj[key]
        if hasattr(obj, key):
            return getattr(obj, key)
    return default


def _cell(value: Any) -> str:
    text = str(value if value is not None else '—')
    return text.replace('\\', '\\\\').replace('|', '\\|').replace('\r\n', '<br>').replace('\n', '<br>').replace('\r', '<br>')


def _finding_location(finding: Any) -> str:
    path = _get(finding, 'file_path', 'path', 'file', default='') or ''
    line = _get(finding, 'line_number', 'line', default=None)
    return f'{path}:{line}' if path and line else (path or '—')


def _attestation_summary(attestations: list[Any], *, jury: bool = False) -> tuple[str, str]:
    reporters = []
    latest_falsification = None
    for att in attestations:
        kind = str(_get(att, 'kind', default=''))
        backend = str(_get(att, 'backend', default='') or '')
        if kind == 'independent_review' and backend and backend not in reporters:
            reporters.append(backend)
        elif kind == 'falsification':
            latest_falsification = att
    consensus = f'{len(reporters)}/2' if reporters else '—'
    falsification = '—'
    if latest_falsification is not None:
        stance = _get(latest_falsification, 'stance', default='—')
        falsification = str(getattr(stance, 'value', stance))
    return consensus, falsification


def render_review_comment(report_or_jury: Any, *, verification: dict | None = None,
                          tracked_findings: list | None = None, pr_url: str | None = None) -> str:
    jury = isinstance(report_or_jury, dict)
    findings = list(_get(report_or_jury, 'findings', default=[]) or [])
    if not jury:
        unverified = list(_get(report_or_jury, 'unverified_findings', default=[]) or [])
        if unverified:
            existing_fps = {
                str(_get(f, 'fingerprint', default='') or '') or compute_fingerprint(
                    str(_get(f, 'path', default='') or ''),
                    str(_get(f, 'category', default='') or ''),
                    str(_get(f, 'summary', 'title', default='') or ''),
                )
                for f in findings
            }
            for retained in unverified:
                rfp = str(_get(retained, 'fingerprint', default='') or '') or compute_fingerprint(
                    str(_get(retained, 'path', default='') or ''),
                    str(_get(retained, 'category', default='') or ''),
                    str(_get(retained, 'summary', 'title', default='') or ''),
                )
                if rfp in existing_fps:
                    continue
                existing_fps.add(rfp)
                findings.append({
                    'severity': _get(retained, 'severity', default='medium'),
                    'path': _get(retained, 'path', default=None),
                    'line': _get(retained, 'line', default=None),
                    'category': _get(retained, 'category', default=''),
                    'summary': _get(retained, 'summary', 'title', default=''),
                    'status': 'unverified',
                    'fingerprint': rfp,
                })
    raw_verdict = _get(report_or_jury, 'verdict', default='unknown')
    verdict = str(getattr(raw_verdict, 'value', raw_verdict)).upper()
    if verdict.startswith('REVIEWVERDICT.'):
        verdict = verdict.split('.', 1)[1]
    mode = 'Blind Dual-Review Jury' if jury else 'Standard'
    metadata = f'**Mode:** {mode} · **Verdict:** {verdict} · **Findings:** {len(findings)}'
    if jury:
        metadata += f' · **Consensus:** {_get(report_or_jury, "consensus_count", default=0)}/{len(findings)} findings'
        errors = _get(report_or_jury, 'juror_errors', default={}) or {}
    else:
        errors = {}
    if verification is not None:
        attest = list(verification.get('attestations') or [])
        metadata += f' · **Verifier:** {_cell(verification.get("summary") or verification.get("verdict") or (f"{len(attest)} attestations" if attest else "ran"))}'
    elif jury:
        jury_atts = [att for finding in findings for att in (_get(finding, 'attestations', default=[]) or [])
                     if _get(att, 'kind', default='') == 'falsification']
        if jury_atts:
            _, verifier = _attestation_summary(jury_atts, jury=True)
            metadata += f' · **Verifier:** {verifier}'
    excluded = _get(report_or_jury, 'excluded_files_count', 'excluded_count', default=None)
    if excluded is None:
        excluded_list = _get(report_or_jury, 'excluded_files', default=None)
        if isinstance(excluded_list, (list, tuple)) and excluded_list:
            excluded = len(excluded_list)
    if excluded is not None:
        metadata += f' · **Excluded files:** {excluded}'
    lines = [STICKY_MARKER, f'## Mission Control Review — {verdict}', '', metadata]
    if errors:
        lines += ['', '> [!WARNING]', '> One or more jurors reported errors; review consensus with caution.']
    uncovered = _get(report_or_jury, 'uncovered_submodules', default=[]) or []
    if uncovered:
        lines += ['', '> [!WARNING]', '> Changes in these submodules were not covered by this review:']
        lines.extend(f'> - {_cell(sub)}' for sub in uncovered)
    if findings:
        lines += ['', '| Severity | Location | Status/Consensus | Falsification | Summary |',
                  '| --- | --- | --- | --- | --- |']
        for f in findings[:50]:
            raw_sev = _get(f, 'severity', default='—')
            severity = getattr(raw_sev, 'value', raw_sev)
            raw_status = _get(f, 'status', default=None)
            status = getattr(raw_status, 'value', raw_status) if raw_status is not None else None
            falsification = _get(f, 'falsification', 'falsification_status', default=None)
            atts = list(_get(f, 'attestations', default=[]) or [])
            if jury and atts:
                status, falsification = _attestation_summary(atts, jury=True)
            if tracked_findings:
                fid = str(_get(f, 'id', default='') or '')
                fp = str(_get(f, 'fingerprint', default='') or '')
                computed_fp = compute_fingerprint(
                    str(_get(f, 'file_path', 'path', 'file', default='') or ''),
                    str(_get(f, 'category', default='') or ''),
                    str(_get(f, 'summary', 'title', default='') or ''),
                )
                if not fp:
                    fp = computed_fp
                match = next(
                    (
                        tf for tf in tracked_findings
                        if (fid and str(_get(tf, 'id', default='')) == fid)
                        or (fp and str(_get(tf, 'fingerprint', default='')) == fp)
                    ),
                    None,
                )
                if match is None:
                    f_line = _get(f, 'line_number', 'line', default=None)
                    match = next(
                        (
                            tf for tf in tracked_findings
                            if compute_fingerprint(
                                str(_get(tf, 'file_path', 'path', 'file', default='') or ''),
                                str(_get(tf, 'category', default='') or ''),
                                str(_get(tf, 'summary', 'title', default='') or ''),
                            ) == computed_fp
                            and (f_line is None or _get(tf, 'line_number', 'line', default=None) == f_line)
                        ),
                        None,
                    )
                if match is None:
                    best_score = 0.0
                    for tf in tracked_findings:
                        res = score_finding_pair(f, tf, same_snapshot=True)
                        if res.matched and res.score > best_score:
                            best_score = res.score
                            match = tf
                if match:
                    matched_status = _get(match, 'status', default=status)
                    status = getattr(matched_status, 'value', matched_status) if matched_status is not None else status
                    atts = list(_get(match, 'attestations', default=[]) or atts)
                    fid = fid or str(_get(match, 'id', default='') or '')
            if verification and not atts:
                fid = str(_get(f, 'id', default='') or '') or (str(_get(match, 'id', default='') or '') if tracked_findings and match else '')
                atts.extend(a for a in (verification.get('attestations') or []) if str(_get(a, 'finding_id', default='')) == fid)
            if atts and falsification is None:
                _, falsification = _attestation_summary(atts, jury=jury)
            status = status or '—'
            falsification = falsification or '—'
            lines.append('| ' + ' | '.join(_cell(v) for v in (severity, _finding_location(f), status, falsification, _get(f, 'summary', 'title', default=''))) + ' |')
        if len(findings) > 50:
            lines += ['', f'... and {len(findings) - 50} more findings']
    lines += ['', '### Summary', '', str(_get(report_or_jury, 'summary', default='') or 'No summary provided.')]
    if pr_url:
        lines += ['', f'PR: {_cell(pr_url)}']
    return '\n'.join(lines)


def _json_result(result: Any, action: str) -> dict[str, Any]:
    if getattr(result, 'returncode', 0) != 0:
        raise RuntimeError(f'gh API {action} failed (exit {result.returncode}); check gh authentication and repository access')
    try:
        value = json.loads(getattr(result, 'stdout', '') or '{}')
    except (TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f'gh API {action} returned invalid JSON') from exc
    return value


def publish_pr_comment(pr_url: str, body: str, *, dry_run: bool = False, run_cmd_fn=None) -> dict[str, Any]:
    owner, repo, pr_number = parse_github_pr_url(pr_url)
    base = {'owner': owner, 'repo': repo, 'pr_number': pr_number}
    if dry_run:
        return {'ok': True, 'dry_run': True, 'action': 'dry_run', **base, 'body': body}
    runner = run_cmd_fn or proc.run_text
    if run_cmd_fn is None and not shutil.which('gh'):
        raise RuntimeError('GitHub CLI (gh) is required; install gh and run gh auth login before publishing comments.')
    listing = runner(['gh', 'api', '--paginate', '--slurp', f'repos/{owner}/{repo}/issues/{pr_number}/comments'])
    pages = _json_result(listing, 'comment listing')
    if not isinstance(pages, list):
        raise RuntimeError('gh API comment listing returned an unexpected JSON shape')
    if any(isinstance(page, list) for page in pages):
        if any(not isinstance(page, list) for page in pages):
            raise RuntimeError('gh API comment listing returned malformed pages')
        comments = [comment for page in pages for comment in page]
    else:
        comments = pages
    if any(not isinstance(comment, dict) or 'id' not in comment or not isinstance(comment.get('body'), str)
           for comment in comments):
        raise RuntimeError('gh API comment listing returned malformed comment entries')
    matches = [c for c in comments if STICKY_MARKER in str(c.get('body') or '')]
    if matches and any(isinstance(c.get('user'), dict) and c['user'].get('login') for c in matches):
        viewer_login: str | None = None
        try:
            viewer_res = runner(['gh', 'api', 'user'])
            viewer_data = _json_result(viewer_res, 'viewer lookup')
            if isinstance(viewer_data, dict) and isinstance(viewer_data.get('login'), str):
                viewer_login = viewer_data['login'].strip().lower() or None
        except Exception:
            viewer_login = None
        if viewer_login:
            matches = [
                c for c in matches
                if isinstance(c.get('user'), dict)
                and str(c['user'].get('login') or '').strip().lower() == viewer_login
            ]
        elif all(isinstance(c.get('node_id'), str) and c['node_id'] for c in matches):
            # GitHub Actions installation tokens can verify comment ownership
            # through GraphQL when the authenticated-user endpoint is unavailable.
            query = (
                'query($ids:[ID!]!){nodes(ids:$ids){... on IssueComment '
                '{id viewerDidAuthor}}}'
            )
            try:
                response = runner(
                    ['gh', 'api', 'graphql', '--input', '-'],
                    input=json.dumps({'query': query, 'variables': {'ids': [c['node_id'] for c in matches]}}),
                )
                data = _json_result(response, 'comment ownership lookup')
                nodes = data.get('data', {}).get('nodes', []) if isinstance(data, dict) else []
                authored_ids = {
                    node.get('id') for node in nodes
                    if isinstance(node, dict) and node.get('viewerDidAuthor') is True
                }
                matches = [c for c in matches if c['node_id'] in authored_ids]
            except Exception:
                matches = []
        else:
            matches = [c for c in matches if not (isinstance(c.get('user'), dict) and c['user'].get('login'))]
    existing = max(matches, key=lambda c: int(c.get('id') or 0)) if matches else None
    action = 'updated' if existing else 'created'
    endpoint = f'repos/{owner}/{repo}/issues/comments/{existing["id"]}' if existing else f'repos/{owner}/{repo}/issues/{pr_number}/comments'
    method = 'PATCH' if existing else 'POST'
    result = runner(['gh', 'api', '--method', method, endpoint, '--input', '-'], input=json.dumps({'body': body}),)
    response = _json_result(result, f'comment {action}')
    return {'ok': True, 'dry_run': False, 'action': action, 'comment_id': response.get('id'),
            'comment_url': response.get('html_url'), **base}
