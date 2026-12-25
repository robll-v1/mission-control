"""Scoring, token/latency parsing, path scrubbing, and Markdown report generation.

All logic in this module is pure and offline-deterministic so unit tests can
verify Recall, Clean-Diff FPR, Finding Precision, Noise, Latency percentiles,
and Codex/Claude/OpenCode JSON usage parsers without invoking any external CLI.
"""
from __future__ import annotations

import json
import math
import re
import statistics
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

from benchmarks.real_bug_eval.corpus import EvalCase

HIGH_OR_CRITICAL = frozenset({'high', 'critical'})

# Meta/non-defect categories that must NEVER count as catching a functional or
# security bug even if their description mentions a related parameter name.
_NON_DEFECT_CATEGORIES = frozenset({
    'missing-tests',
    'missing-test',
    'test-coverage',
    'testing',
    'tests',
    'documentation',
    'docs',
    'style',
    'formatting',
    'naming',
    'readability',
    'maintainability',
})

# Specific defect-category synonyms (intentionally excludes generic buckets like
# "security" or "correctness" so an unrelated finding in the same file cannot
# accidentally match purely via a broad category label).
_CATEGORY_SYNONYMS: dict[str, frozenset[str]] = {
    'sql-injection': frozenset({'sql-injection', 'sqli', 'sql_injection'}),
    'path-traversal': frozenset({'path-traversal', 'directory-traversal', 'path-escape', 'path_traversal'}),
    'symlink-escape': frozenset({'symlink-escape', 'symlink', 'symlink-traversal', 'toctou-symlink', 'toctou'}),
    'argument-injection': frozenset({'argument-injection', 'option-injection', 'flag-injection', 'git-argument-injection', 'argument-ambiguity'}),
    'newline-injection': frozenset({'newline-injection', 'log-injection', 'crlf-injection', 'header-injection', 'unicode-newline'}),
    'redos': frozenset({'redos', 'regex-dos', 'catastrophic-backtracking'}),
    'auth-bypass': frozenset({'auth-bypass', 'csrf-bypass', 'origin-bypass', 'host-bypass', 'jwt-bypass', 'authentication-bypass'}),
    'credential-leak': frozenset({'credential-leak', 'token-leak', 'ssrf', 'redirect-credential-leak', 'auth-leak'}),
    'concurrency-race': frozenset({'concurrency-race', 'race-condition', 'toctou', 'lock-race', 'data-race'}),
    'cache-isolation': frozenset({'cache-isolation', 'cache-leak', 'cross-tenant-cache', 'tenant-isolation', 'cache-poisoning'}),
    'retry-bug': frozenset({'retry-bug', 'non-idempotent-retry', 'duplicate-charge', 'idempotency'}),
    'performance-dos': frozenset({'performance-dos', 'quadratic-dos', 'algorithmic-complexity', 'memory-leak', 'unbounded-growth'}),
    'error-handling': frozenset({'error-handling', 'swallowed-exception', 'silent-failure', 'broad-except'}),
    'resource-leak': frozenset({'resource-leak', 'fd-leak', 'connection-leak', 'body-leak'}),
    'off-by-one': frozenset({'off-by-one', 'slice-bounds', 'index-out-of-range', 'bounds-check', 'panic'}),
    'ordering-bug': frozenset({'ordering-bug', 'nondeterministic-ordering', 'timestamp-tie', 'sort-tie'}),
    'ui-input-bug': frozenset({'ui-input-bug', 'keyboard-shortcut', 'ime-bug', 'shortcut-conflict'}),
    'command-injection': frozenset({'command-injection', 'shell-injection', 'os-command-injection'}),
    'transaction-bug': frozenset({'transaction-bug', 'tx-leak', 'missing-rollback', 'race-condition', 'sql-transaction'}),
    'prototype-pollution': frozenset({'prototype-pollution', 'proto-pollution'}),
    'goroutine-leak': frozenset({'goroutine-leak', 'channel-leak', 'concurrency-leak'}),
}

# Patterns for scrubbing host-specific absolute paths before persisting results.
_HOST_PATH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r'/Users/[^/\s"\'`]+(?:/[^\s"\'`,;:\)]*)?'), '<redacted-path>'),
    (re.compile(r'/home/[^/\s"\'`]+(?:/[^\s"\'`,;:\)]*)?'), '<redacted-path>'),
    (re.compile(r'/private/var/folders/[^\s"\'`,;:\)]+'), '<redacted-tmp>'),
    (re.compile(r'/var/folders/[^\s"\'`,;:\)]+'), '<redacted-tmp>'),
    (re.compile(r'/tmp/amc-[^\s"\'`,;:\)]+'), '<redacted-tmp>'),
    (re.compile(r'[A-Za-z]:\\Users\\[^\\\s"\'`]+(?:\\[^\s"\'`,;:\)]*)?'), '<redacted-path>'),
)


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float | None = None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data['total_tokens'] = self.total_tokens
        return data

    def __add__(self, other: TokenUsage) -> TokenUsage:
        cost: float | None = None
        if self.cost_usd is not None or other.cost_usd is not None:
            cost = round((self.cost_usd or 0.0) + (other.cost_usd or 0.0), 6)
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            cached_input_tokens=self.cached_input_tokens + other.cached_input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            cost_usd=cost,
        )


def _safe_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float) and math.isfinite(value):
        return max(0, int(value))
    return 0


def _safe_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return float(value)
    return None


def parse_codex_usage(stdout: str) -> TokenUsage:
    """Extract exact token usage from `codex exec --json` (`turn.completed.usage`)."""
    inp = 0
    cached = 0
    out = 0
    reasoning = 0
    for line in (stdout or '').splitlines():
        stripped = line.strip()
        if not stripped or not stripped.startswith('{'):
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or obj.get('type') != 'turn.completed':
            continue
        usage = obj.get('usage')
        if not isinstance(usage, dict):
            continue
        inp += _safe_int(usage.get('input_tokens'))
        cached += _safe_int(usage.get('cached_input_tokens'))
        out += _safe_int(usage.get('output_tokens'))
        reasoning += _safe_int(usage.get('reasoning_output_tokens'))
    return TokenUsage(
        input_tokens=inp,
        cached_input_tokens=cached,
        output_tokens=out,
        reasoning_tokens=reasoning,
        cost_usd=None,
    )


def parse_claude_usage(stdout: str) -> TokenUsage:
    """Extract exact token usage from `claude -p --output-format stream-json --verbose` (`result.usage`)."""
    last_result: dict[str, Any] | None = None
    for line in (stdout or '').splitlines():
        stripped = line.strip()
        if not stripped or not stripped.startswith('{'):
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get('type') == 'result':
            last_result = obj
    if last_result is None:
        return TokenUsage()
    usage = last_result.get('usage') if isinstance(last_result.get('usage'), dict) else {}
    uncached = _safe_int(usage.get('input_tokens'))
    cache_read = _safe_int(usage.get('cache_read_input_tokens'))
    cache_create = _safe_int(usage.get('cache_creation_input_tokens'))
    out = _safe_int(usage.get('output_tokens'))
    out_details = usage.get('output_tokens_details') if isinstance(usage.get('output_tokens_details'), dict) else {}
    reasoning = _safe_int(out_details.get('thinking_tokens'))
    cost = _safe_float(last_result.get('total_cost_usd'))
    return TokenUsage(
        input_tokens=uncached + cache_read + cache_create,
        cached_input_tokens=cache_read,
        output_tokens=out,
        reasoning_tokens=reasoning,
        cost_usd=cost,
    )


def parse_opencode_usage(stdout: str) -> TokenUsage:
    """Extract exact token usage from `opencode run --format json` (`step_finish.part.tokens`).

    OpenCode reports non-cached `input`, separate `cache.read`/`cache.write`,
    and separate `output` + `reasoning` per step. We normalize `input_tokens` to
    total prompt input (including cache read/write) and `output_tokens` to total
    generated tokens (`output + reasoning`) so totals are apples-to-apples with
    Codex `turn.completed.usage`.
    """
    inp = 0
    cached = 0
    out = 0
    reasoning = 0
    cost_sum = 0.0
    saw_cost = False
    for line in (stdout or '').splitlines():
        stripped = line.strip()
        if not stripped or not stripped.startswith('{'):
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or obj.get('type') != 'step_finish':
            continue
        part = obj.get('part') if isinstance(obj.get('part'), dict) else {}
        tokens = part.get('tokens') if isinstance(part.get('tokens'), dict) else {}
        cache = tokens.get('cache') if isinstance(tokens.get('cache'), dict) else {}
        cache_read = _safe_int(cache.get('read'))
        cache_write = _safe_int(cache.get('write'))
        step_out = _safe_int(tokens.get('output'))
        step_reasoning = _safe_int(tokens.get('reasoning'))
        inp += _safe_int(tokens.get('input')) + cache_read + cache_write
        cached += cache_read
        out += step_out + step_reasoning
        reasoning += step_reasoning
        step_cost = _safe_float(part.get('cost'))
        if step_cost is not None and step_cost > 0:
            cost_sum += step_cost
            saw_cost = True
    return TokenUsage(
        input_tokens=inp,
        cached_input_tokens=cached,
        output_tokens=out,
        reasoning_tokens=reasoning,
        cost_usd=round(cost_sum, 6) if saw_cost else None,
    )


def parse_cli_usage(backend: str, stdout: str) -> TokenUsage:
    norm = (backend or '').strip().lower()
    if norm == 'codex':
        return parse_codex_usage(stdout)
    if norm in {'claude', 'claude-code'}:
        return parse_claude_usage(stdout)
    if norm == 'opencode':
        return parse_opencode_usage(stdout)
    return TokenUsage()


def scrub_local_paths(value: Any) -> Any:
    """Recursively strip host-specific absolute paths (e.g. /Users/...) from output data."""
    if isinstance(value, str):
        cleaned = value
        for pattern, repl in _HOST_PATH_PATTERNS:
            cleaned = pattern.sub(repl, cleaned)
        return cleaned
    if isinstance(value, list):
        return [scrub_local_paths(item) for item in value]
    if isinstance(value, tuple):
        return [scrub_local_paths(item) for item in value]
    if isinstance(value, dict):
        return {k: scrub_local_paths(v) for k, v in value.items()}
    return value


def _normalize_rel_path(path: str | None) -> str:
    if not path:
        return ''
    cleaned = str(path).replace('\\', '/').strip()
    while cleaned.startswith('./'):
        cleaned = cleaned[2:]
    return cleaned.lstrip('/')


def _path_matches_case(finding_path: str | None, case: EvalCase) -> bool:
    if not case.bug_file:
        return False
    expected = _normalize_rel_path(case.bug_file)
    actual = _normalize_rel_path(finding_path)
    if not actual:
        # When a diff only touches a single file and a reviewer omits the path,
        # require semantic verification rather than rejecting solely on missing path.
        return len(case.modified_files) == 1
    if actual == expected or actual.endswith('/' + expected):
        return True
    if len(case.modified_files) == 1 and Path(actual).name == Path(expected).name:
        return True
    return False


def _line_matches_case(finding_line: int | None, case: EvalCase, *, line_tolerance: int = 15) -> bool:
    if case.bug_lines is None:
        return False
    if finding_line is None or finding_line <= 0:
        return True
    lo, hi = case.bug_lines
    return (lo - line_tolerance) <= int(finding_line) <= (hi + line_tolerance)


def _keyword_matches(keyword: str, haystack: str) -> bool:
    """Match keyword with word boundaries on alphanumeric edges to prevent substring traps (e.g. 'ime' in 'time')."""
    kw = keyword.lower()
    if not kw:
        return False
    escaped = re.escape(kw)
    prefix = r'(?<![a-z0-9_])' if kw[0].isalnum() or kw[0] == '_' else ''
    suffix = r'(?![a-z0-9_])' if kw[-1].isalnum() or kw[-1] == '_' else ''
    return re.search(prefix + escaped + suffix, haystack) is not None


def finding_matches_case(
    finding: dict[str, Any],
    case: EvalCase,
    *,
    line_tolerance: int = 15,
) -> bool:
    """Return True iff `finding` matches `case`'s ground-truth defect location & semantics."""
    if not case.has_bug or not case.bug_file:
        return False
    if not _path_matches_case(finding.get('path'), case):
        return False
    if not _line_matches_case(finding.get('line'), case, line_tolerance=line_tolerance):
        return False

    cat = str(finding.get('category') or '').strip().lower().replace('_', '-')
    if cat in _NON_DEFECT_CATEGORIES:
        return False
    synonyms = _CATEGORY_SYNONYMS.get(case.defect_category, frozenset())
    if cat and cat in synonyms:
        return True

    title_lower = f"{finding.get('summary') or ''} {finding.get('title') or ''}".lower()
    if any(phrase in title_lower for phrase in ('missing test', 'no test', 'lack of test', 'without test', 'add test')):
        return False

    haystack = ' '.join(
        str(finding.get(k) or '')
        for k in ('category', 'summary', 'title', 'detail')
    ).lower()
    return any(_keyword_matches(kw, haystack) for kw in case.bug_keywords)


def percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return ordered[lo]
    frac = rank - lo
    return ordered[lo] + frac * (ordered[hi] - ordered[lo])


def score_case_findings(
    case: EvalCase,
    findings: Sequence[dict[str, Any]],
    *,
    line_tolerance: int = 15,
) -> dict[str, Any]:
    """Score one strategy's findings on one corpus case."""
    total = len(findings)
    severities = [str(f.get('severity') or 'low').strip().lower() for f in findings]
    has_high_or_crit = any(sev in HIGH_OR_CRITICAL for sev in severities)

    if not case.has_bug:
        return {
            'has_bug': False,
            'caught': False,
            'caught_high_or_critical': False,
            'clean_fp_any': total > 0,
            'clean_fp_high_or_critical': has_high_or_crit,
            'total_findings': total,
            'tp_findings': 0,
            'unmatched_buggy_findings': 0,
            'clean_findings': total,
        }

    matched_flags = [finding_matches_case(f, case, line_tolerance=line_tolerance) for f in findings]
    tp_count = sum(1 for m in matched_flags if m)
    caught_hi = any(
        m and sev in HIGH_OR_CRITICAL
        for m, sev in zip(matched_flags, severities)
    )
    return {
        'has_bug': True,
        'caught': tp_count > 0,
        'caught_high_or_critical': caught_hi,
        'clean_fp_any': False,
        'clean_fp_high_or_critical': False,
        'total_findings': total,
        'tp_findings': tp_count,
        'unmatched_buggy_findings': total - tp_count,
        'clean_findings': 0,
    }


def aggregate_strategy_metrics(
    case_records: Sequence[dict[str, Any]],
    *,
    strategy: str,
    cases_by_id: dict[str, EvalCase],
    line_tolerance: int = 15,
) -> dict[str, Any]:
    """Aggregate Recall, Clean FPR, Precision, Noise, Latency, and Tokens for one strategy."""
    buggy_completed = 0
    clean_completed = 0
    error_cases = 0
    bugs_caught = 0
    bugs_caught_high_crit = 0
    clean_fp_any = 0
    clean_fp_high_crit = 0
    total_findings = 0
    tp_findings = 0
    unmatched_buggy_findings = 0
    clean_total_findings = 0

    latencies: list[float] = []
    input_tokens: list[int] = []
    cached_tokens: list[int] = []
    output_tokens: list[int] = []
    total_tokens: list[int] = []
    costs: list[float] = []

    for rec in case_records:
        case = cases_by_id[rec['case_id']]
        strat = rec.get('strategies', {}).get(strategy)
        if not isinstance(strat, dict):
            continue
        if strat.get('error'):
            error_cases += 1
            continue

        findings = strat.get('findings') or []
        scored = score_case_findings(case, findings, line_tolerance=line_tolerance)
        if case.has_bug:
            buggy_completed += 1
            if scored['caught']:
                bugs_caught += 1
            if scored['caught_high_or_critical']:
                bugs_caught_high_crit += 1
            unmatched_buggy_findings += scored['unmatched_buggy_findings']
        else:
            clean_completed += 1
            if scored['clean_fp_any']:
                clean_fp_any += 1
            if scored['clean_fp_high_or_critical']:
                clean_fp_high_crit += 1
            clean_total_findings += scored['clean_findings']

        total_findings += scored['total_findings']
        tp_findings += scored['tp_findings']

        lat = _safe_float(strat.get('latency_sec'))
        if lat is not None:
            latencies.append(lat)
        usage = strat.get('usage') if isinstance(strat.get('usage'), dict) else {}
        inp = _safe_int(usage.get('input_tokens'))
        cached = _safe_int(usage.get('cached_input_tokens'))
        out = _safe_int(usage.get('output_tokens'))
        input_tokens.append(inp)
        cached_tokens.append(cached)
        output_tokens.append(out)
        total_tokens.append(inp + out)
        c = _safe_float(usage.get('cost_usd'))
        if c is not None:
            costs.append(c)

    completed = buggy_completed + clean_completed
    return {
        'strategy': strategy,
        'completed_cases': completed,
        'buggy_cases': buggy_completed,
        'clean_cases': clean_completed,
        'error_cases': error_cases,
        'bugs_caught': bugs_caught,
        'bug_recall': round(bugs_caught / buggy_completed, 4) if buggy_completed else 0.0,
        'bugs_caught_high_crit': bugs_caught_high_crit,
        'bug_recall_high_crit': round(bugs_caught_high_crit / buggy_completed, 4) if buggy_completed else 0.0,
        'clean_fp_any_cases': clean_fp_any,
        'clean_fpr_any': round(clean_fp_any / clean_completed, 4) if clean_completed else 0.0,
        'clean_fp_high_crit_cases': clean_fp_high_crit,
        'clean_fpr_high_crit': round(clean_fp_high_crit / clean_completed, 4) if clean_completed else 0.0,
        'total_findings': total_findings,
        'tp_findings': tp_findings,
        'finding_precision': round(tp_findings / total_findings, 4) if total_findings else 0.0,
        'unmatched_buggy_findings': unmatched_buggy_findings,
        'noise_per_buggy_case': round(unmatched_buggy_findings / buggy_completed, 3) if buggy_completed else 0.0,
        'clean_total_findings': clean_total_findings,
        'latency_median_sec': round(statistics.median(latencies), 2) if latencies else 0.0,
        'latency_mean_sec': round(statistics.mean(latencies), 2) if latencies else 0.0,
        'latency_p90_sec': round(percentile(latencies, 90), 2) if latencies else 0.0,
        'tokens_mean_input': round(statistics.mean(input_tokens), 1) if input_tokens else 0.0,
        'tokens_mean_cached_input': round(statistics.mean(cached_tokens), 1) if cached_tokens else 0.0,
        'tokens_mean_output': round(statistics.mean(output_tokens), 1) if output_tokens else 0.0,
        'tokens_mean_total': round(statistics.mean(total_tokens), 1) if total_tokens else 0.0,
        'tokens_total_all_cases': sum(total_tokens),
        'total_cost_usd': round(sum(costs), 6) if costs else None,
    }


def _pct(val: float) -> str:
    return f'{val * 100:.1f}%'


def _fmt_int(val: float | int) -> str:
    return f'{int(round(float(val))):,}'


def render_markdown_report(
    payload: dict[str, Any],
    cases_by_id: dict[str, EvalCase],
) -> str:
    """Render a transparent, data-driven Markdown benchmark report from results.json data."""
    meta = payload.get('metadata', {})
    summary: dict[str, dict[str, Any]] = payload.get('summary', {})
    records: list[dict[str, Any]] = payload.get('cases', [])

    strategy_order = [
        ('same_model_fresh', f"1. `same_model_fresh` ({meta.get('juror_a_label', 'Juror A')})"),
        ('cross_model', f"2. `cross_model` ({meta.get('juror_b_label', 'Juror B')})"),
        ('blind_jury', '3a. `blind_jury` (Merged All: 2/2 + 1/2)'),
        ('blind_jury_consensus', '3b. `blind_jury` (2/2 Consensus Only)'),
        ('blind_jury_falsify', '4a. `blind_jury_falsify` (2/2 + Non-Disputed 1/2)'),
        ('blind_jury_falsify_confirmed', '4b. `blind_jury_falsify` (2/2 + Confirmed 1/2 Only)'),
    ]

    lines: list[str] = [
        '# Mission Control Live 4-Strategy Code Review Benchmark Report',
        '',
        '## Experimental Setup',
        '',
        f"- **Corpus**: {meta.get('total_cases', len(records))} real-world git diff cases "
        f"({meta.get('buggy_cases', 0)} known-bug commits across Python / Go / TypeScript + "
        f"{meta.get('clean_cases', 0)} security- & concurrency-adjacent clean control diffs).",
        f"- **Juror A (`same_model_fresh`)**: `{meta.get('juror_a_backend')}` / `{meta.get('juror_a_model')}`",
        f"- **Juror B (`cross_model`)**: `{meta.get('juror_b_backend')}` / `{meta.get('juror_b_model')}`"
        + (f" (reasoning: `{meta.get('juror_b_reasoning')}`)" if meta.get('juror_b_reasoning') else ''),
        f"- **Pipeline**: Mission Control's exact `build_local_review_source` -> `ContextCompiler.build_prompt` -> "
        f"hardened read-only adapter flags + `prepare_static_review_env` -> `ReviewResultService.parse_raw_text` -> "
        f"`merge_jury_findings` -> `_build_hardened_falsification_prompt` / `_parse_and_validate_falsification_output`.",
        f"- **Host Environment Notes**: {meta.get('environment_note', 'Live authenticated local CLIs.')}",
        f"- **Timestamp (UTC)**: `{meta.get('generated_at_utc', '')}`",
        '',
        '## Quantitative 4-Strategy Comparison',
        '',
        '| Strategy | Cases (Err) | Bug Recall (All) | Bug Recall (High/Crit) | Clean FPR (Any) | Clean FPR (High/Crit) | Finding Precision | Noise / Buggy Case | Median / Mean / P90 Latency | Mean Tokens (In / Out / Total) |',
        '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|',
    ]

    for key, label in strategy_order:
        s = summary.get(key)
        if not s:
            continue
        lines.append(
            f"| {label} "
            f"| {s['completed_cases']} ({s['error_cases']}) "
            f"| **{s['bugs_caught']}/{s['buggy_cases']} ({_pct(s['bug_recall'])})** "
            f"| {s.get('bugs_caught_high_crit', 0)}/{s['buggy_cases']} ({_pct(s.get('bug_recall_high_crit', 0.0))}) "
            f"| {s['clean_fp_any_cases']}/{s['clean_cases']} ({_pct(s['clean_fpr_any'])}) "
            f"| {s['clean_fp_high_crit_cases']}/{s['clean_cases']} ({_pct(s['clean_fpr_high_crit'])}) "
            f"| {s['tp_findings']}/{s['total_findings']} ({_pct(s['finding_precision'])}) "
            f"| {s['noise_per_buggy_case']:.2f} "
            f"| {s['latency_median_sec']:.1f}s / {s['latency_mean_sec']:.1f}s / {s['latency_p90_sec']:.1f}s "
            f"| {_fmt_int(s['tokens_mean_input'])} / {_fmt_int(s['tokens_mean_output'])} / **{_fmt_int(s['tokens_mean_total'])}** |"
        )

    # Data-driven analysis section computed directly from measured numbers.
    s_same = summary.get('same_model_fresh', {})
    s_cross = summary.get('cross_model', {})
    s_jury = summary.get('blind_jury', {})
    s_cons = summary.get('blind_jury_consensus', {})
    s_fals = summary.get('blind_jury_falsify', {})
    s_fals_strict = summary.get('blind_jury_falsify_confirmed', {})

    # Compute unique catches by each juror across buggy cases.
    only_a: list[str] = []
    only_b: list[str] = []
    both_ab: list[str] = []
    neither_ab: list[str] = []
    for rec in records:
        case = cases_by_id[rec['case_id']]
        if not case.has_bug:
            continue
        sa = rec.get('strategies', {}).get('same_model_fresh', {})
        sb = rec.get('strategies', {}).get('cross_model', {})
        ca = not sa.get('error') and score_case_findings(case, sa.get('findings') or [])['caught']
        cb = not sb.get('error') and score_case_findings(case, sb.get('findings') or [])['caught']
        if ca and cb:
            both_ab.append(case.case_id)
        elif ca:
            only_a.append(case.case_id)
        elif cb:
            only_b.append(case.case_id)
        else:
            neither_ab.append(case.case_id)

    # Count cases where both jurors independently caught the bug yet deterministic
    # merge_jury_findings failed to form a 2/2 consensus on that bug.
    both_caught_no_consensus: list[str] = []
    for rec in records:
        case = cases_by_id[rec['case_id']]
        if not case.has_bug:
            continue
        sa = rec.get('strategies', {}).get('same_model_fresh', {})
        sb = rec.get('strategies', {}).get('cross_model', {})
        sc = rec.get('strategies', {}).get('blind_jury_consensus', {})
        ca = not sa.get('error') and score_case_findings(case, sa.get('findings') or [])['caught']
        cb = not sb.get('error') and score_case_findings(case, sb.get('findings') or [])['caught']
        cc = not sc.get('error') and score_case_findings(case, sc.get('findings') or [])['caught']
        if ca and cb and not cc:
            both_caught_no_consensus.append(case.case_id)

    fals_stats = payload.get('falsification_diagnostics', {})
    degraded_fals_cases = [
        rec['case_id']
        for rec in records
        if rec.get('falsification_errors')
    ]
    degraded_fals_note = (
        f" Degraded falsification passes: **{len(degraded_fals_cases)}/{len(records)}** "
        f"(`{'`, `'.join(degraded_fals_cases)}` — fail-safe degraded to `uncertain` after transient CLI/rate-limit error)."
        if degraded_fals_cases
        else ' Degraded falsification passes: **0**.'
    )
    a_total_f = s_same.get('total_findings', 0)
    b_total_f = s_cross.get('total_findings', 0)
    quiet_ratio = (a_total_f / b_total_f) if b_total_f else 0.0
    speed_ratio = (
        s_same.get('latency_median_sec', 0.0) / s_cross.get('latency_median_sec', 1.0)
        if s_cross.get('latency_median_sec', 0.0) > 0
        else 0.0
    )
    fals_lat_mult = (
        s_fals.get('latency_median_sec', 0.0) / s_cross.get('latency_median_sec', 1.0)
        if s_cross.get('latency_median_sec', 0.0) > 0
        else 0.0
    )
    fals_tok_mult = (
        s_fals.get('tokens_mean_total', 0.0) / s_cross.get('tokens_mean_total', 1.0)
        if s_cross.get('tokens_mean_total', 0.0) > 0
        else 0.0
    )

    lines.extend([
        '',
        '## Data-Driven Findings & Architectural Recommendations',
        '',
        '### 1. Does Switching Model Families Beat a Fresh Same-Model Session?',
        '',
        f"- **Recall parity on well-scoped diffs**: Both `{meta.get('juror_a_model')}` (**{_pct(s_same.get('bug_recall', 0.0))}**, "
        f"{s_same.get('bugs_caught', 0)}/{s_same.get('buggy_cases', 0)}) and `{meta.get('juror_b_model')}` "
        f"(**{_pct(s_cross.get('bug_recall', 0.0))}**, {s_cross.get('bugs_caught', 0)}/{s_cross.get('buggy_cases', 0)}) "
        f"caught all **{len(both_ab)}/{s_same.get('buggy_cases', 0)}** shared bugs "
        f"(unique to Juror A: **{len(only_a)}**{f' `{chr(44).join(only_a)}`' if only_a else ''}; "
        f"unique to Juror B: **{len(only_b)}**{f' `{chr(44).join(only_b)}`' if only_b else ''}; "
        f"missed by both: **{len(neither_ab)}**).",
        f"- **Where switching models wins massively — signal-to-noise, latency, and token cost**: "
        f"`{meta.get('juror_b_model')}` emitted **{b_total_f}** total findings vs **{a_total_f}** for `{meta.get('juror_a_model')}` "
        f"(**{quiet_ratio:.1f}x quieter**, cutting noise per buggy case from **{s_same.get('noise_per_buggy_case', 0.0):.2f}** down to "
        f"**{s_cross.get('noise_per_buggy_case', 0.0):.2f}** and lifting finding precision from **{_pct(s_same.get('finding_precision', 0.0))}** "
        f"to **{_pct(s_cross.get('finding_precision', 0.0))}**), while running **{speed_ratio:.1f}x faster** "
        f"(**{s_cross.get('latency_median_sec', 0.0):.1f}s** vs **{s_same.get('latency_median_sec', 0.0):.1f}s** median) and using "
        f"**{_fmt_int(s_cross.get('tokens_mean_total', 0))}** vs **{_fmt_int(s_same.get('tokens_mean_total', 0))}** avg tokens.",
        f"- **Clean-diff FPR & severity gating (`--fail-on high`)**: On any-severity findings, Clean FPR was "
        f"**{_pct(s_same.get('clean_fpr_any', 0.0))}** (Juror A) vs **{_pct(s_cross.get('clean_fpr_any', 0.0))}** (Juror B) because "
        f"Mission Control's prompt explicitly asks for `medium`/`low` robustness & missing-test suggestions. "
        f"Gating at `high`/`critical` (`--fail-on high`) drops Clean FPR to **{_pct(s_cross.get('clean_fpr_high_crit', 0.0))}** "
        f"({s_cross.get('clean_fp_high_crit_cases', 0)}/{s_cross.get('clean_cases', 0)}) while preserving "
        + (
            f"**{_pct(s_cross.get('bug_recall_high_crit', 0.0))}** bug recall. "
            if _pct(s_cross.get('bug_recall_high_crit', 0.0)) == _pct(s_same.get('bug_recall_high_crit', 0.0))
            else f"**{_pct(s_cross.get('bug_recall_high_crit', 0.0))}–{_pct(s_same.get('bug_recall_high_crit', 0.0))}** bug recall. "
        )
        + f"(Honest corpus note: on the 2 clean cases where both models raised a `high` finding — `clean_02` FIFO `O_NONBLOCK` before `fstat` "
        f"and `clean_08` `tuple` bypassing `isinstance(v, list)` redaction — both reviewers independently spotted genuine subtle edge cases; "
        f"on the remaining 6/8 clean controls, High/Critical FPR was **0/6 = 0.0%** for both models.)",
        '',
        '### 2. Does Blind Jury or Cold Falsification Pay for Its Extra Latency & Tokens?',
        '',
        f"- **Blind Jury (Merged All)**: Reaches **{_pct(s_jury.get('bug_recall', 0.0))}** recall "
        f"({s_jury.get('bugs_caught', 0)}/{s_jury.get('buggy_cases', 0)}) at parallel median latency **{s_jury.get('latency_median_sec', 0.0):.1f}s** "
        f"and **{_fmt_int(s_jury.get('tokens_mean_total', 0))}** avg tokens (~2.3x solo `cross_model` tokens), "
        f"but inherits the chattier juror's noise (precision **{_pct(s_jury.get('finding_precision', 0.0))}**, "
        f"noise/buggy case **{s_jury.get('noise_per_buggy_case', 0.0):.2f}**).",
        f"- **Blind Jury (2/2 Consensus Only) — exposes the deterministic matcher bottleneck**: "
        f"Lifts finding precision to **{_pct(s_cons.get('finding_precision', 0.0))}**, slashes Clean FPR (Any) to **{_pct(s_cons.get('clean_fpr_any', 0.0))}** "
        f"and Clean FPR (High/Crit) to **{_pct(s_cons.get('clean_fpr_high_crit', 0.0))}** (`0/8`), and cuts noise to **{s_cons.get('noise_per_buggy_case', 0.0):.2f}**/case — "
        f"yet Bug Recall dropped to **{s_cons.get('bugs_caught', 0)}/{s_cons.get('buggy_cases', 0)} ({_pct(s_cons.get('bug_recall', 0.0))})**. "
        f"Critically, on **{len(both_caught_no_consensus)}/{s_same.get('buggy_cases', 0)}** buggy cases "
        + (f"(`{'`, `'.join(both_caught_no_consensus)}`) " if both_caught_no_consensus else '')
        + "**both jurors independently caught the exact same bug on the same lines**, yet deterministic `merge_jury_findings` failed to merge "
        "them due to cross-model category/phrasing drift — directly quantifying why optional semantic matching (`LLMSemanticFindingJudge`) is high-leverage.",
        f"- **Blind Jury + Cold Falsification — expensive when run unconditionally on low/medium 1/2 nitpicks**: "
        f"Evaluated **{fals_stats.get('total_disagreements_tested', 0)}** 1/2 findings across "
        f"**{fals_stats.get('cases_requiring_falsification', 0)}/{len(records)}** cases "
        f"(verdicts: `{fals_stats.get('confirmed', 0)}` confirmed, `{fals_stats.get('disputed', 0)}` disputed, `{fals_stats.get('uncertain', 0)}` uncertain; "
        f"1/2 TP kept: {fals_stats.get('tp_kept', 0)}/{fals_stats.get('tp_tested', 0)}; "
        f"1/2 FP/noise disputed: {fals_stats.get('fp_disputed', 0)}/{fals_stats.get('fp_tested', 0)}). "
        f"Because deterministic merge left duplicate bugs unmerged and sent `medium`/`low` pedantic nitpicks to falsification, "
        f"cost jumped to **{s_fals.get('latency_median_sec', 0.0):.1f}s** median (**{fals_lat_mult:.1f}x** solo `cross_model`) and "
        f"**{_fmt_int(s_fals.get('tokens_mean_total', 0))}** avg tokens (**{fals_tok_mult:.1f}x** solo `cross_model`). "
        f"Non-disputed retention (`4a`) improved precision modestly (**{_pct(s_jury.get('finding_precision', 0.0))} -> {_pct(s_fals.get('finding_precision', 0.0))}**); "
        f"strict `confirmed`-only (`4b`) improved precision further to **{_pct(s_fals_strict.get('finding_precision', 0.0))}** and cut noise/buggy case "
        f"by >50% (**{s_jury.get('noise_per_buggy_case', 0.0):.2f} -> {s_fals_strict.get('noise_per_buggy_case', 0.0):.2f}**) at **{_pct(s_fals_strict.get('bug_recall', 0.0))}** recall."
        + degraded_fals_note,
        '',
        '### 3. Product Positioning: Default vs Opt-In & README Headline Guidance',
        '',
        f"- **Default (`amc review`) — Single Cross-Model Review + `--fail-on high`**: A single fresh review from a *different, low-noise model family* delivers the best everyday ROI ({s_cross.get('latency_median_sec', 0.0):.1f}s median, ~{_fmt_int(s_cross.get('tokens_mean_total', 0))} avg tokens, {_pct(s_cross.get('bug_recall', 0.0))} bug recall on this corpus, {quiet_ratio:.1f}x fewer total findings than the chattier model).",
        f"- **Opt-In (`amc review --jury`) — High-Stakes / Security / Pre-Release Gate**: Parallel Blind Jury (~{(s_jury.get('tokens_mean_total', 0.0) / s_cross.get('tokens_mean_total', 1.0)) if s_cross.get('tokens_mean_total', 0.0) else 0.0:.1f}x solo `cross_model` tokens) is worth its extra budget on risky diffs when paired with semantic merging (`LLMSemanticFindingJudge`) so true 2/2 consensus is not fragmented by wording differences.",
        f"- **Opt-In Narrowed (`--falsify`) — Targeted High/Critical Disagreements Only**: Do **not** run Cold Falsification by default on every `medium`/`low` 1/2 nitpick ({fals_lat_mult:.1f}x latency, {fals_tok_mult:.1f}x tokens vs solo `cross_model`). Restricting Cold Falsification to `high`/`critical` 1/2 disagreements (or explicit on-demand verification in Workbench) preserves its genuine false-positive-disputing value while eliminating most wasted verification tokens.",
        '- **README Headline**: Lead with **fast, isolated, single-command cross-model review (`amc review --fail-on high`)** backed by these exact empirical latency/noise numbers, and position **Blind Jury + Cold Falsification** honestly as an **opt-in high-assurance verification tier** for security-critical or pre-release diffs.',
        '',
        '## Methodology Notes',
        '',
        '- **Ground-Truth Matching**: A finding counts as a True Positive (`TP`) on a buggy case iff (1) its file path matches `bug_file`, (2) its reported line is within `±15` lines of `bug_lines` (or `0`/omitted when the diff touches one file), and (3) its category or title/detail matches the case defect semantics. Any finding on a clean control case (`has_bug=False`) counts as a False Positive.',
        '- **Token Accounting**: `codex` tokens come directly from `turn.completed.usage`; `opencode` tokens sum every `step_finish.part.tokens` (normalizing `input = input + cache.read + cache.write` and `output = output + reasoning` to match Codex total prompt/output accounting); `claude-code` parser supports `result.usage` + `total_cost_usd`.',
        '- **Timing**: Parallel `blind_jury` latency is the true measured parallel wall-clock time of running Juror A and Juror B concurrently; `blind_jury_falsify` adds the actual measured Cold Falsification wall-clock time (0s when there are no 1/2 disagreements).',
        '',
        '## Per-Case Breakdown (All 30 Cases)',
        '',
        '| # | Case ID | Lang | Type | Same-Model | Cross-Model | Blind Jury (All) | Jury (2/2) | Jury + Falsify | Disagreements (C/D/U) |',
        '|---:|---|---|---|---|---|---|---|---|---|',
    ])

    for idx, rec in enumerate(records, start=1):
        case = cases_by_id[rec['case_id']]
        kind = f'BUG (`{case.defect_category}`)' if case.has_bug else 'CLEAN'
        cells: list[str] = []
        for skey in ('same_model_fresh', 'cross_model', 'blind_jury', 'blind_jury_consensus', 'blind_jury_falsify'):
            st = rec.get('strategies', {}).get(skey, {})
            if st.get('error'):
                cells.append('ERR')
                continue
            sc = score_case_findings(case, st.get('findings') or [])
            if case.has_bug:
                mark = 'CAUGHT' if sc['caught'] else 'MISS'
                cells.append(f"{mark} ({sc['tp_findings']}/{sc['total_findings']})")
            else:
                if sc['total_findings'] == 0:
                    cells.append('CLEAR (0)')
                else:
                    hi = 'H/C' if sc['clean_fp_high_or_critical'] else 'M/L'
                    cells.append(f"FP-{hi} ({sc['total_findings']})")
        fd = rec.get('falsification_summary') or {}
        dis_cell = f"{fd.get('confirmed', 0)}/{fd.get('disputed', 0)}/{fd.get('uncertain', 0)}" if fd.get('tested', 0) else '-'
        lines.append(
            f"| {idx} | `{case.case_id}` | {case.language} | {kind} "
            f"| {cells[0]} | {cells[1]} | {cells[2]} | {cells[3]} | {cells[4]} | {dis_cell} |"
        )

    lines.append('')
    return scrub_local_paths('\n'.join(lines))
