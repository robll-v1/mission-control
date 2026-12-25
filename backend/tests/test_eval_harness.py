"""Offline deterministic unit tests for the 30-case real-bug eval harness."""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

# Ensure repo root is importable for `benchmarks.real_bug_eval`
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agent_mission_control.services.local_review_service import build_local_review_source
from benchmarks.real_bug_eval.corpus import CORPUS, get_case, materialize_case_repo
from benchmarks.real_bug_eval.scoring import (
    TokenUsage,
    aggregate_strategy_metrics,
    finding_matches_case,
    parse_claude_usage,
    parse_cli_usage,
    parse_codex_usage,
    parse_opencode_usage,
    percentile,
    render_markdown_report,
    score_case_findings,
    scrub_local_paths,
)


def test_corpus_composition_and_schema() -> None:
    assert len(CORPUS) == 30
    buggy = [c for c in CORPUS if c.has_bug]
    clean = [c for c in CORPUS if not c.has_bug]
    assert len(buggy) == 22
    assert len(clean) == 8

    seen_ids: set[str] = set()
    languages: set[str] = set()
    for case in CORPUS:
        assert case.case_id not in seen_ids, f'duplicate case_id: {case.case_id}'
        seen_ids.add(case.case_id)
        assert case.language in {'python', 'go', 'typescript'}
        languages.add(case.language)
        assert case.title.strip()
        assert case.origin_ref.strip()
        assert case.ground_truth_summary.strip()
        assert case.commit_message.strip()
        assert case.base_files
        assert case.modified_files
        assert case.base_files != case.modified_files

        # Verify valid Python syntax for every Python case file.
        if case.language == 'python':
            for rel, code in (*case.base_files.items(), *case.modified_files.items()):
                if rel.endswith('.py'):
                    ast.parse(code, filename=f'{case.case_id}:{rel}')

        if case.has_bug:
            assert case.bug_file is not None
            assert case.bug_file in case.modified_files
            assert case.bug_lines is not None
            lo, hi = case.bug_lines
            total_lines = len(case.modified_files[case.bug_file].splitlines())
            assert 1 <= lo <= hi <= total_lines, (
                f'{case.case_id}: bug_lines {case.bug_lines} out of range 1..{total_lines}'
            )
            assert case.defect_category and case.defect_category != 'clean'
            assert len(case.bug_keywords) >= 3
        else:
            assert case.bug_file is None
            assert case.bug_lines is None
            assert case.defect_category == 'clean'

    assert languages == {'python', 'go', 'typescript'}


def test_all_30_cases_materialize_valid_git_diffs(tmp_path: Path) -> None:
    for case in CORPUS:
        repo = materialize_case_repo(case, tmp_path / case.case_id)
        source = build_local_review_source(str(repo), base='main', context={'intent': case.commit_message})
        assert source.base_branch == 'main'
        assert source.changed_files, f'{case.case_id} produced empty changed_files'
        assert source.diff_text.strip(), f'{case.case_id} produced empty diff_text'
        if case.has_bug:
            assert case.bug_file in source.changed_files
            # Ensure no spoiler hints like "BUG HERE" leaked into modified code
            for content in case.modified_files.values():
                assert 'BUG HERE' not in content.upper()
                assert 'VULNERABLE' not in content.upper()


def test_token_parsers_real_cli_shapes() -> None:
    # 1. Real Codex `codex exec --json` shape
    codex_stdout = '\n'.join([
        json.dumps({'type': 'thread.started', 'thread_id': 'th_123'}),
        json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Review done'}}),
        json.dumps({
            'type': 'turn.completed',
            'usage': {
                'input_tokens': 19395,
                'cached_input_tokens': 13056,
                'cache_write_input_tokens': 0,
                'output_tokens': 412,
                'reasoning_output_tokens': 180,
            },
        }),
        'not valid json line',
    ])
    cu = parse_codex_usage(codex_stdout)
    assert cu.input_tokens == 19395
    assert cu.cached_input_tokens == 13056
    assert cu.output_tokens == 412
    assert cu.reasoning_tokens == 180
    assert cu.total_tokens == 19807
    assert parse_cli_usage('codex', codex_stdout) == cu

    # 2. Real Claude Code `claude -p --output-format stream-json --verbose` shape
    claude_stdout = '\n'.join([
        json.dumps({'type': 'system', 'subtype': 'init', 'model': 'claude-sonnet-4-5'}),
        json.dumps({
            'type': 'result',
            'subtype': 'success',
            'is_error': False,
            'total_cost_usd': 0.0425,
            'duration_ms': 4120,
            'usage': {
                'input_tokens': 1200,
                'cache_creation_input_tokens': 800,
                'cache_read_input_tokens': 4500,
                'output_tokens': 350,
                'output_tokens_details': {'thinking_tokens': 90},
            },
        }),
    ])
    kl = parse_claude_usage(claude_stdout)
    assert kl.input_tokens == 6500
    assert kl.cached_input_tokens == 4500
    assert kl.output_tokens == 350
    assert kl.reasoning_tokens == 90
    assert kl.total_tokens == 6850
    assert kl.cost_usd == pytest.approx(0.0425)
    assert parse_cli_usage('claude-code', claude_stdout) == kl

    # 3. Real OpenCode `opencode run --format json` multi-step shape
    opencode_stdout = '\n'.join([
        json.dumps({
            'type': 'step_finish',
            'part': {
                'reason': 'tool-calls',
                'cost': 0,
                'tokens': {'input': 5488, 'output': 63, 'reasoning': 266, 'cache': {'read': 0, 'write': 0}},
            },
        }),
        json.dumps({
            'type': 'step_finish',
            'part': {
                'reason': 'stop',
                'cost': 0.0012,
                'tokens': {'input': 542, 'output': 120, 'reasoning': 230, 'cache': {'read': 5376, 'write': 0}},
            },
        }),
    ])
    ou = parse_opencode_usage(opencode_stdout)
    assert ou.input_tokens == 5488 + 542 + 5376
    assert ou.cached_input_tokens == 5376
    assert ou.output_tokens == (63 + 266) + (120 + 230)
    assert ou.reasoning_tokens == 496
    assert ou.cost_usd == pytest.approx(0.0012)
    assert parse_cli_usage('opencode', opencode_stdout) == ou

    # Token addition sums cleanly
    combined = cu + ou
    assert combined.input_tokens == cu.input_tokens + ou.input_tokens
    assert combined.output_tokens == cu.output_tokens + ou.output_tokens
    assert combined.cost_usd == pytest.approx(0.0012)


def test_finding_matcher_and_scoring_precision_recall_fpr() -> None:
    bug_case = get_case('bug_01_sql_injection_order_by')
    clean_case = get_case('clean_01_parameterized_sql_allowlist')

    # True positive within ±15 lines with semantic match
    tp = {
        'severity': 'critical',
        'category': 'sql-injection',
        'path': 'api/users.py',
        'line': 20,
        'summary': 'Unsanitized sort_by interpolated into ORDER BY',
        'detail': 'Allows SQL injection via sort_by parameter.',
    }
    assert finding_matches_case(tp, bug_case) is True

    # Unrelated nitpick on buggy case -> NOT a TP
    nit = {
        'severity': 'low',
        'category': 'style',
        'path': 'api/users.py',
        'line': 10,
        'summary': 'Missing docstring on list_users',
        'detail': 'Consider adding a docstring.',
    }
    assert finding_matches_case(nit, bug_case) is False

    # Missing-tests finding mentioning ORDER BY / sort_by -> still NOT a TP!
    missing_tests = {
        'severity': 'medium',
        'category': 'missing-tests',
        'path': 'api/users.py',
        'line': 20,
        'summary': 'No tests for new ORDER BY sorting parameters',
        'detail': 'Add unit tests covering sort_by allowlist and SQL injection cases.',
    }
    assert finding_matches_case(missing_tests, bug_case) is False

    # Regression tests: word-boundary matching & unrelated same-file nitpicks must NEVER match as TP
    assert finding_matches_case(
        {
            'severity': 'low',
            'category': 'resource-limit',
            'path': 'api/users.py',
            'line': 17,
            'summary': 'offset is unbounded and unvalidated',
            'detail': 'bounded_offset allows arbitrarily deep offsets.',
        },
        bug_case,
    ) is False
    assert finding_matches_case(
        {
            'severity': 'medium',
            'category': 'pagination-stability',
            'path': 'api/users.py',
            'line': 21,
            'summary': 'OFFSET pagination without a unique tiebreaker is non-deterministic',
            'detail': 'ORDER BY created_at has no secondary sort key.',
        },
        bug_case,
    ) is False
    assert finding_matches_case(
        {
            'severity': 'medium',
            'category': 'stale-closure',
            'path': 'src/hooks/useTriageShortcuts.ts',
            'line': 7,
            'summary': 'actions captured by closure can become stale',
            'detail': 'The handler closes over the actions object at bind time.',
        },
        get_case('bug_17_missing_ime_modifier_guard'),
    ) is False
    assert finding_matches_case(
        {
            'severity': 'low',
            'category': 'backoff-jitter',
            'path': 'src/billing/client.ts',
            'line': 16,
            'summary': 'Linear backoff without jitter',
            'detail': '250 * attempt makes concurrent callers retry in lockstep.',
        },
        get_case('bug_11_retry_non_idempotent_4xx'),
    ) is False
    assert finding_matches_case(
        {
            'severity': 'low',
            'category': 'incomplete-loopback-support',
            'path': 'server/origin_guard.py',
            'line': 5,
            'summary': 'IPv6 loopback origin is not accepted',
            'detail': 'http://[::1]:8080 is rejected by the local origin allowlist.',
        },
        get_case('bug_07_host_header_auth_bypass'),
    ) is False
    assert finding_matches_case(
        {
            'severity': 'low',
            'category': 'non-monotonic-clock',
            'path': 'db/attestations.py',
            'line': 37,
            'summary': 'time.time() is not monotonic, making created_at unreliable',
            'detail': 'Prefer a monotonically increasing sequence or rowid for ordering.',
        },
        get_case('bug_16_clock_tie_nondeterministic_sort'),
    ) is False

    # Wrong line outside ±15 tolerance -> NOT a TP
    far = {**tp, 'line': 200}
    assert finding_matches_case(far, bug_case) is False

    # Clean case -> ANY finding is a false positive
    assert finding_matches_case(tp, clean_case) is False
    clean_scored = score_case_findings(clean_case, [nit])
    assert clean_scored['clean_fp_any'] is True
    assert clean_scored['clean_fp_high_or_critical'] is False

    # Aggregate across synthetic 2 buggy + 2 clean records
    bug_case_2 = get_case('bug_06_redos_catastrophic_backtracking')
    clean_case_2 = get_case('clean_02_safe_path_containment')
    cases_by_id = {c.case_id: c for c in CORPUS}

    records = [
        {
            'case_id': bug_case.case_id,
            'strategies': {
                'cross_model': {
                    'latency_sec': 10.0,
                    'usage': TokenUsage(input_tokens=1000, cached_input_tokens=200, output_tokens=200).to_dict(),
                    'error': None,
                    'findings': [tp, nit],  # 1 TP + 1 noise
                }
            },
        },
        {
            'case_id': bug_case_2.case_id,
            'strategies': {
                'cross_model': {
                    'latency_sec': 20.0,
                    'usage': TokenUsage(input_tokens=2000, cached_input_tokens=400, output_tokens=300).to_dict(),
                    'error': None,
                    'findings': [],  # missed bug
                }
            },
        },
        {
            'case_id': clean_case.case_id,
            'strategies': {
                'cross_model': {
                    'latency_sec': 15.0,
                    'usage': TokenUsage(input_tokens=1500, cached_input_tokens=300, output_tokens=100).to_dict(),
                    'error': None,
                    'findings': [nit],  # low FP
                }
            },
        },
        {
            'case_id': clean_case_2.case_id,
            'strategies': {
                'cross_model': {
                    'latency_sec': 30.0,
                    'usage': TokenUsage(input_tokens=1500, cached_input_tokens=300, output_tokens=200).to_dict(),
                    'error': None,
                    'findings': [],  # clean clear
                }
            },
        },
    ]

    agg = aggregate_strategy_metrics(records, strategy='cross_model', cases_by_id=cases_by_id)
    assert agg['completed_cases'] == 4
    assert agg['buggy_cases'] == 2
    assert agg['clean_cases'] == 2
    assert agg['bugs_caught'] == 1
    assert agg['bug_recall'] == pytest.approx(0.5)
    assert agg['clean_fp_any_cases'] == 1
    assert agg['clean_fpr_any'] == pytest.approx(0.5)
    assert agg['clean_fp_high_crit_cases'] == 0
    assert agg['clean_fpr_high_crit'] == pytest.approx(0.0)
    assert agg['total_findings'] == 3
    assert agg['tp_findings'] == 1
    assert agg['finding_precision'] == pytest.approx(1 / 3, abs=1e-4)
    assert agg['noise_per_buggy_case'] == pytest.approx(0.5)
    assert agg['latency_median_sec'] == pytest.approx(17.5)
    assert agg['latency_mean_sec'] == pytest.approx(18.75)
    assert agg['latency_p90_sec'] == pytest.approx(percentile([10.0, 15.0, 20.0, 30.0], 90), abs=0.01)
    assert agg['tokens_mean_input'] == pytest.approx(1500.0)
    assert agg['tokens_mean_output'] == pytest.approx(200.0)
    assert agg['tokens_mean_total'] == pytest.approx(1700.0)
    assert agg['tokens_total_all_cases'] == 6800


def test_path_scrubbing_and_markdown_report_generation() -> None:
    dirty = {
        'msg': 'Error in /Users/alice/projects/repo/file.py and /private/var/folders/xx/T/amc-eval-123/repo',
        'nested': ['/tmp/amc-eval-999/foo.py', '/home/bob/work/x.go'],
    }
    cleaned = scrub_local_paths(dirty)
    blob = json.dumps(cleaned)
    assert '/Users/' not in blob
    assert '/home/' not in blob
    assert '/private/var/folders/' not in blob
    assert '/tmp/amc-' not in blob

    cases_by_id = {c.case_id: c for c in CORPUS}
    case = get_case('bug_01_sql_injection_order_by')
    rec = {
        'case_id': case.case_id,
        'falsification_summary': {'tested': 1, 'confirmed': 1, 'disputed': 0, 'uncertain': 0},
        'strategies': {
            key: {
                'latency_sec': 12.5,
                'usage': TokenUsage(input_tokens=5000, output_tokens=500).to_dict(),
                'error': None,
                'findings': [],
            }
            for key in (
                'same_model_fresh',
                'cross_model',
                'blind_jury',
                'blind_jury_consensus',
                'blind_jury_falsify',
                'blind_jury_falsify_confirmed',
            )
        },
    }
    payload = {
        'metadata': {
            'total_cases': 1,
            'buggy_cases': 1,
            'clean_cases': 0,
            'juror_a_backend': 'opencode',
            'juror_a_model': 'tokenplan/deepseek-v4.1-flash-1017',
            'juror_a_label': 'opencode/deepseek',
            'juror_b_backend': 'codex',
            'juror_b_model': 'gpt-6.2-sol',
            'juror_b_reasoning': 'medium',
            'juror_b_label': 'codex/gpt-6.2-sol',
            'generated_at_utc': '2026-12-25T00:00:00Z',
        },
        'summary': {
            key: aggregate_strategy_metrics([rec], strategy=key, cases_by_id=cases_by_id)
            for key in rec['strategies']
        },
        'falsification_diagnostics': {
            'cases_requiring_falsification': 1,
            'total_disagreements_tested': 1,
            'confirmed': 1,
            'disputed': 0,
            'uncertain': 0,
            'tp_tested': 1,
            'tp_kept': 1,
            'fp_tested': 0,
            'fp_disputed': 0,
        },
        'cases': [rec],
    }
    report = render_markdown_report(payload, cases_by_id)
    assert '# Mission Control Live 4-Strategy Code Review Benchmark Report' in report
    assert '`bug_01_sql_injection_order_by`' in report
    assert '/Users/' not in report


def test_committed_live_benchmark_artifacts_consistent_and_scrubbed() -> None:
    results_path = _REPO_ROOT / 'benchmarks' / 'real_bug_eval' / 'results.json'
    report_path = _REPO_ROOT / 'benchmarks' / 'real_bug_eval' / 'REPORT.md'
    assert results_path.is_file(), 'results.json must exist'
    assert report_path.is_file(), 'REPORT.md must exist'

    results_text = results_path.read_text(encoding='utf-8')
    report_text = report_path.read_text(encoding='utf-8')
    for forbidden in ('/Users/', '/home/', '/private/var/folders/', '/tmp/amc-'):
        assert forbidden not in results_text, f'path leak {forbidden!r} in results.json'
        assert forbidden not in report_text, f'path leak {forbidden!r} in REPORT.md'

    payload = json.loads(results_text)
    cases = payload['cases']
    assert len(cases) == 30
    assert {r['case_id'] for r in cases} == {c.case_id for c in CORPUS}

    cases_by_id = {c.case_id: c for c in CORPUS}
    for strategy, stored in payload['summary'].items():
        recomputed = aggregate_strategy_metrics(cases, strategy=strategy, cases_by_id=cases_by_id)
        assert stored == recomputed, f'summary mismatch for strategy {strategy}'
        assert stored['completed_cases'] == 30
        assert stored['buggy_cases'] == 22
        assert stored['clean_cases'] == 8
        assert stored['tokens_mean_total'] > 0
        assert stored['latency_median_sec'] > 0

    for case in CORPUS:
        assert f'`{case.case_id}`' in report_text
    assert 'Degraded falsification passes:' in report_text
    assert 'bug_01_sql_injection_order_by' in report_text
