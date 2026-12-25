"""Real live 4-strategy empirical benchmark runner for Mission Control.

Runs all 4 strategies on the exact same frozen 30-case git diff corpus using
Mission Control's actual hardened CLI invocation, scrubbed subprocess env,
ContextCompiler prompts, ReviewResultService parser, merge_jury_findings, and
VerificationService Cold Falsification protocol:

1. `same_model_fresh`   — Juror A solo fresh session
2. `cross_model`        — Juror B solo fresh session (distinct model family)
3. `blind_jury`         — Parallel Juror A + Juror B merged via `merge_jury_findings`
                          (scored as both Merged All AND strict 2/2 Consensus)
4. `blind_jury_falsify` — `blind_jury` + real Cold Falsification on 1/2 disagreements
                          (0 extra tokens on 2/2 consensus or 0-finding diffs)

Incremental atomic checkpointing saves `results.json` after every completed case.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_mission_control.adapters.base import RunnerAdapter
from agent_mission_control.adapters.claude_code_adapter import ClaudeCodeAdapter
from agent_mission_control.adapters.codex_adapter import CodexAdapter
from agent_mission_control.adapters.opencode_adapter import OpenCodeAdapter
from agent_mission_control.core.command_guard import prepare_static_review_env
from agent_mission_control.core.context_compiler import ContextCompiler
from agent_mission_control.core.models import (
    AttestationStance,
    ReviewFinding,
    Task,
    TrackedFinding,
)
from agent_mission_control.services.artifact_store import ArtifactStore
from agent_mission_control.services.blind_jury_service import merge_jury_findings
from agent_mission_control.services.local_review_service import build_local_review_source
from agent_mission_control.services.review_result_service import ReviewResultService
from agent_mission_control.services.verification_service import (
    _build_hardened_falsification_prompt,
    _parse_and_validate_falsification_output,
)

from benchmarks.real_bug_eval.corpus import CORPUS, EvalCase, get_case, materialize_case_repo
from benchmarks.real_bug_eval.scoring import (
    TokenUsage,
    aggregate_strategy_metrics,
    finding_matches_case,
    parse_cli_usage,
    render_markdown_report,
    scrub_local_paths,
)

DEFAULT_RESULTS_PATH = Path(__file__).resolve().parent / 'results.json'
DEFAULT_REPORT_PATH = Path(__file__).resolve().parent / 'REPORT.md'
SMOKE_CASE_IDS = (
    'bug_01_sql_injection_order_by',
    'clean_01_parameterized_sql_allowlist',
)
ALL_STRATEGIES = (
    'same_model_fresh',
    'cross_model',
    'blind_jury',
    'blind_jury_consensus',
    'blind_jury_falsify',
    'blind_jury_falsify_confirmed',
)


def build_adapter(
    backend: str,
    *,
    model: str | None = None,
    reasoning: str | None = None,
) -> RunnerAdapter:
    norm = backend.strip().lower()
    if norm == 'codex':
        return CodexAdapter(model=model, reasoning=reasoning)
    if norm in {'claude', 'claude-code'}:
        return ClaudeCodeAdapter(model=model, reasoning=reasoning)
    if norm == 'opencode':
        return OpenCodeAdapter(model=model, reasoning=reasoning)
    raise ValueError(f'unsupported benchmark backend: {backend!r}')


def _run_adapter_once(
    *,
    adapter: RunnerAdapter,
    task: Task,
    prompt: str,
    cwd: Path,
    policy_bin_dir: Path,
    timeout_sec: float,
) -> dict[str, Any]:
    """Run one hardened Mission Control CLI invocation and collect exact usage + latency."""
    isolated_task = task.model_copy(update={'repo_path': str(cwd), 'worktree_path': str(cwd)})
    cmd = adapter.make_command(task=isolated_task, prompt=prompt)
    extra_env = adapter.extra_env(task=isolated_task)
    env = prepare_static_review_env(
        policy_bin_dir,
        base_env=None,
        backend=adapter.name,
        extra_env=extra_env,
    )

    t0 = time.monotonic()
    timed_out = False
    stdout = ''
    stderr = ''
    returncode: int | None = None
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        stdout = proc.stdout or ''
        stderr = proc.stderr or ''
        returncode = proc.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = exc.stdout.decode('utf-8', errors='replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
        stderr = exc.stderr.decode('utf-8', errors='replace') if isinstance(exc.stderr, bytes) else (exc.stderr or '')
    latency_sec = round(time.monotonic() - t0, 3)

    text_parts: list[str] = []
    stream_errors: list[str] = []
    for raw_line in stdout.splitlines():
        for ev in adapter.parse_stdout_line(raw_line):
            if ev.kind == 'agent.text':
                chunk = ev.payload.get('text')
                if isinstance(chunk, str) and chunk:
                    text_parts.append(chunk)
            elif ev.kind == 'agent.error':
                msg = ev.payload.get('error_message') or ev.payload.get('text')
                if msg:
                    stream_errors.append(str(msg))

    combined_text = '\n'.join(text_parts).strip()
    usage = parse_cli_usage(adapter.name, stdout)

    error: str | None = None
    retryable = False
    if timed_out:
        error = f'{adapter.name} timed out after {int(timeout_sec)}s'
        retryable = True
    elif returncode not in (0, None):
        diag = adapter.classify_failure(exit_code=returncode, stderr=stderr, stdout=stdout)
        detail = stream_errors[-1] if stream_errors else diag.get('message', f'exit {returncode}')
        error = f"{adapter.name} failed ({diag.get('category', 'error')}): {detail[:240]}"
        retryable = bool(diag.get('retryable'))
    elif not combined_text:
        if stream_errors:
            error = f'{adapter.name} stream error: {stream_errors[-1][:240]}'
        else:
            error = f'{adapter.name} produced empty output'
        retryable = True

    return {
        'combined_text': combined_text,
        'usage': usage,
        'latency_sec': latency_sec,
        'returncode': returncode,
        'error': error,
        'retryable': retryable,
    }


def run_adapter_with_retry(
    *,
    adapter: RunnerAdapter,
    task: Task,
    prompt: str,
    cwd: Path,
    policy_bin_dir: Path,
    timeout_sec: float,
    max_retries: int = 1,
) -> dict[str, Any]:
    attempt = 0
    while True:
        res = _run_adapter_once(
            adapter=adapter,
            task=task,
            prompt=prompt,
            cwd=cwd,
            policy_bin_dir=policy_bin_dir,
            timeout_sec=timeout_sec,
        )
        if not res['error'] or not res['retryable'] or attempt >= max_retries:
            return res
        attempt += 1
        time.sleep(3.0 * attempt)


def _serialize_finding(
    rf: ReviewFinding,
    *,
    reporters: list[str] | None = None,
    falsification: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        'severity': rf.severity,
        'category': rf.category,
        'path': rf.path,
        'line': rf.line,
        'summary': rf.summary,
        'detail': rf.detail,
    }
    if reporters is not None:
        out['reporters'] = list(reporters)
    if falsification is not None:
        out['falsification'] = falsification
    return out


def _compile_case_prompt(case: EvalCase, repo_dir: Path, artifacts_root: Path) -> tuple[Task, str]:
    """Use Mission Control's real LocalReviewSource + ContextCompiler to build the review prompt."""
    source = build_local_review_source(str(repo_dir), base='main', context={'intent': case.commit_message})
    artifacts = ArtifactStore(artifacts_root)
    now = time.time()
    task = Task(
        id=f'eval-{case.case_id}',
        title=source.title,
        description=source.description,
        source_type='local_diff',
        repo_path=str(repo_dir),
        worktree_path=str(repo_dir),
        backend='codex',
        pr_base_ref=source.base_branch,
        local_head_sha=source.head_sha,
        local_snapshot_sha=source.snapshot_sha,
        review_paths=list(source.changed_files),
        created_at=now,
        updated_at=now,
    )
    artifacts.write_text(task.id, 'context/local_diff.patch', source.diff_text)
    compiler = ContextCompiler(artifacts)
    compiled = compiler.compile_task(task, worktree_path=str(repo_dir))
    prompt = compiler.build_prompt(task, compiled, language='en')
    return task, prompt


def _run_falsification_pass(
    *,
    case: EvalCase,
    task: Task,
    targets: list[tuple[str, ReviewFinding]],
    verifier_adapter: RunnerAdapter,
    repo_dir: Path,
    policy_bin_dir: Path,
    timeout_sec: float,
) -> tuple[dict[str, dict[str, Any]], TokenUsage, float, str | None]:
    if not targets:
        return {}, TokenUsage(), 0.0, None
    tracked = [
        TrackedFinding(
            id=fid,
            task_id=task.id,
            fingerprint=fid,
            category=rf.category,
            severity=rf.severity,
            path=rf.path,
            line=rf.line,
            title=rf.summary,
            detail=rf.detail,
        )
        for fid, rf in targets
    ]
    prompt = _build_hardened_falsification_prompt(tracked, language='en')
    outcome = run_adapter_with_retry(
        adapter=verifier_adapter,
        task=task,
        prompt=prompt,
        cwd=repo_dir,
        policy_bin_dir=policy_bin_dir,
        timeout_sec=timeout_sec,
    )
    if outcome['error']:
        verdicts = {
            fid: {
                'stance': AttestationStance.UNCERTAIN.value,
                'verifier': verifier_adapter.name,
                'rationale': f"falsification degraded: {outcome['error']}",
                'evidence': '',
                'trigger_path': '',
            }
            for fid, _rf in targets
        }
        return verdicts, outcome['usage'], outcome['latency_sec'], outcome['error']

    ordered_ids = [fid for fid, _rf in targets]
    parsed, parse_mode, _diag = _parse_and_validate_falsification_output(
        outcome['combined_text'],
        ordered_finding_ids=ordered_ids,
    )
    verdicts = {
        item.finding_id: {
            'stance': item.stance.value,
            'verifier': verifier_adapter.name,
            'parse_mode': parse_mode,
            'rationale': item.rationale,
            'evidence': item.evidence,
            'trigger_path': item.trigger_path,
        }
        for item in parsed
    }
    return verdicts, outcome['usage'], outcome['latency_sec'], None


def evaluate_single_case(
    case: EvalCase,
    *,
    juror_a_backend: str,
    juror_a_model: str | None,
    juror_a_reasoning: str | None,
    juror_b_backend: str,
    juror_b_model: str | None,
    juror_b_reasoning: str | None,
    timeout_sec: float,
) -> dict[str, Any]:
    """Run all 4 strategies on one materialized case repository."""
    adapter_a = build_adapter(juror_a_backend, model=juror_a_model, reasoning=juror_a_reasoning)
    adapter_b = build_adapter(juror_b_backend, model=juror_b_model, reasoning=juror_b_reasoning)
    juror_a_key = f'{juror_a_backend}:{juror_a_model or "default"}'
    juror_b_key = f'{juror_b_backend}:{juror_b_model or "default"}'

    with tempfile.TemporaryDirectory(prefix=f'amc-eval-{case.case_id[:16]}-') as tmp:
        tmp_path = Path(tmp)
        repo_a = materialize_case_repo(case, tmp_path / 'repo-a')
        repo_b = materialize_case_repo(case, tmp_path / 'repo-b')
        task, prompt = _compile_case_prompt(case, repo_a, tmp_path / 'artifacts')

        # Run Juror A (same_model_fresh) and Juror B (cross_model) blindly in parallel
        # on separate byte-identical git repos so Blind Jury latency is true wall clock.
        t_jury_start = time.monotonic()
        with ThreadPoolExecutor(max_workers=2) as pair_pool:
            fut_a = pair_pool.submit(
                run_adapter_with_retry,
                adapter=adapter_a,
                task=task,
                prompt=prompt,
                cwd=repo_a,
                policy_bin_dir=tmp_path / 'policy-a',
                timeout_sec=timeout_sec,
            )
            fut_b = pair_pool.submit(
                run_adapter_with_retry,
                adapter=adapter_b,
                task=task,
                prompt=prompt,
                cwd=repo_b,
                policy_bin_dir=tmp_path / 'policy-b',
                timeout_sec=timeout_sec,
            )
            raw_a = fut_a.result()
            raw_b = fut_b.result()
        jury_wall_sec = round(time.monotonic() - t_jury_start, 3)

        parsed_a = (
            ReviewResultService.parse_raw_text(raw_a['combined_text'], language='en')
            if not raw_a['error']
            else None
        )
        parsed_b = (
            ReviewResultService.parse_raw_text(raw_b['combined_text'], language='en')
            if not raw_b['error']
            else None
        )
        findings_a: list[ReviewFinding] = list(parsed_a.findings) if parsed_a else []
        findings_b: list[ReviewFinding] = list(parsed_b.findings) if parsed_b else []

        usage_a: TokenUsage = raw_a['usage']
        usage_b: TokenUsage = raw_b['usage']
        jury_error: str | None = None
        if raw_a['error'] or raw_b['error']:
            parts = [p for p in (raw_a['error'], raw_b['error']) if p]
            jury_error = '; '.join(parts)

        merged = merge_jury_findings(juror_a_key, findings_a, juror_b_key, findings_b) if not jury_error else []

        consensus_items: list[tuple[str, ReviewFinding, list[str]]] = []
        unique_a_items: list[tuple[str, ReviewFinding]] = []
        unique_b_items: list[tuple[str, ReviewFinding]] = []
        all_merged_indexed: list[tuple[str, ReviewFinding, list[str]]] = []

        for idx, (rf, reps) in enumerate(merged, start=1):
            fid = f'{case.case_id}-f{idx}'
            all_merged_indexed.append((fid, rf, reps))
            if len(reps) >= 2:
                consensus_items.append((fid, rf, reps))
            elif reps == [juror_a_key]:
                unique_a_items.append((fid, rf))
            elif reps == [juror_b_key]:
                unique_b_items.append((fid, rf))

        # Targeted Cold Falsification ONLY on 1/2 disagreements (exact Mission Control flow)
        fals_verdicts: dict[str, dict[str, Any]] = {}
        fals_usage = TokenUsage()
        fals_wall_sec = 0.0
        fals_errors: list[str] = []

        if not jury_error and (unique_a_items or unique_b_items):
            t_fals_start = time.monotonic()
            # Run A->B and B->A disagreement falsification in parallel when both exist.
            with ThreadPoolExecutor(max_workers=2) as fals_pool:
                futs = []
                if unique_a_items:
                    futs.append(
                        fals_pool.submit(
                            _run_falsification_pass,
                            case=case,
                            task=task,
                            targets=unique_a_items,
                            verifier_adapter=adapter_b,
                            repo_dir=repo_b,
                            policy_bin_dir=tmp_path / 'policy-fals-b',
                            timeout_sec=timeout_sec,
                        )
                    )
                if unique_b_items:
                    futs.append(
                        fals_pool.submit(
                            _run_falsification_pass,
                            case=case,
                            task=task,
                            targets=unique_b_items,
                            verifier_adapter=adapter_a,
                            repo_dir=repo_a,
                            policy_bin_dir=tmp_path / 'policy-fals-a',
                            timeout_sec=timeout_sec,
                        )
                    )
                for fut in futs:
                    vmap, u, _dt, err = fut.result()
                    fals_verdicts.update(vmap)
                    fals_usage = fals_usage + u
                    if err:
                        fals_errors.append(err)
            fals_wall_sec = round(time.monotonic() - t_fals_start, 3)

        # Build serialized findings for each strategy view
        jury_all_serialized: list[dict[str, Any]] = []
        jury_consensus_serialized: list[dict[str, Any]] = []
        jury_falsify_kept: list[dict[str, Any]] = []
        jury_falsify_confirmed_only: list[dict[str, Any]] = []

        fals_counts = {'tested': 0, 'confirmed': 0, 'disputed': 0, 'uncertain': 0, 'tp_tested': 0, 'tp_kept': 0, 'fp_tested': 0, 'fp_disputed': 0}

        for fid, rf, reps in all_merged_indexed:
            finfo = fals_verdicts.get(fid)
            serialized = _serialize_finding(rf, reporters=reps, falsification=finfo)
            jury_all_serialized.append(serialized)
            if len(reps) >= 2:
                jury_consensus_serialized.append(serialized)
                jury_falsify_kept.append(serialized)
                jury_falsify_confirmed_only.append(serialized)
            else:
                stance = (finfo or {}).get('stance', AttestationStance.UNCERTAIN.value)
                fals_counts['tested'] += 1
                if stance in ('confirmed', 'disputed', 'uncertain'):
                    fals_counts[stance] += 1
                is_tp = finding_matches_case(serialized, case)
                if is_tp:
                    fals_counts['tp_tested'] += 1
                    if stance != AttestationStance.DISPUTED.value:
                        fals_counts['tp_kept'] += 1
                else:
                    fals_counts['fp_tested'] += 1
                    if stance == AttestationStance.DISPUTED.value:
                        fals_counts['fp_disputed'] += 1

                if stance != AttestationStance.DISPUTED.value:
                    jury_falsify_kept.append(serialized)
                if stance == AttestationStance.CONFIRMED.value:
                    jury_falsify_confirmed_only.append(serialized)

        jury_usage = usage_a + usage_b
        falsify_total_usage = jury_usage + fals_usage
        falsify_total_latency = round(jury_wall_sec + fals_wall_sec, 3)

        record = {
            'case_id': case.case_id,
            'title': case.title,
            'language': case.language,
            'origin_ref': case.origin_ref,
            'has_bug': case.has_bug,
            'defect_category': case.defect_category,
            'bug_file': case.bug_file,
            'bug_lines': list(case.bug_lines) if case.bug_lines else None,
            'consensus_count': len(consensus_items),
            'unique_a_count': len(unique_a_items),
            'unique_b_count': len(unique_b_items),
            'falsification_summary': fals_counts,
            'falsification_errors': fals_errors,
            'strategies': {
                'same_model_fresh': {
                    'backend': juror_a_backend,
                    'model': juror_a_model,
                    'verdict': parsed_a.verdict.value if parsed_a else 'failed',
                    'parse_mode': parsed_a.parse_mode if parsed_a else 'none',
                    'latency_sec': raw_a['latency_sec'],
                    'usage': usage_a.to_dict(),
                    'error': raw_a['error'],
                    'findings': [_serialize_finding(f) for f in findings_a],
                },
                'cross_model': {
                    'backend': juror_b_backend,
                    'model': juror_b_model,
                    'reasoning': juror_b_reasoning,
                    'verdict': parsed_b.verdict.value if parsed_b else 'failed',
                    'parse_mode': parsed_b.parse_mode if parsed_b else 'none',
                    'latency_sec': raw_b['latency_sec'],
                    'usage': usage_b.to_dict(),
                    'error': raw_b['error'],
                    'findings': [_serialize_finding(f) for f in findings_b],
                },
                'blind_jury': {
                    'latency_sec': jury_wall_sec,
                    'usage': jury_usage.to_dict(),
                    'error': jury_error,
                    'findings': jury_all_serialized,
                },
                'blind_jury_consensus': {
                    'latency_sec': jury_wall_sec,
                    'usage': jury_usage.to_dict(),
                    'error': jury_error,
                    'findings': jury_consensus_serialized,
                },
                'blind_jury_falsify': {
                    'latency_sec': falsify_total_latency,
                    'falsification_latency_sec': fals_wall_sec,
                    'usage': falsify_total_usage.to_dict(),
                    'falsification_usage': fals_usage.to_dict(),
                    'error': jury_error,
                    'findings': jury_falsify_kept,
                },
                'blind_jury_falsify_confirmed': {
                    'latency_sec': falsify_total_latency,
                    'falsification_latency_sec': fals_wall_sec,
                    'usage': falsify_total_usage.to_dict(),
                    'falsification_usage': fals_usage.to_dict(),
                    'error': jury_error,
                    'findings': jury_falsify_confirmed_only,
                },
            },
        }
        return scrub_local_paths(record)


def _compute_falsification_diagnostics(records: list[dict[str, Any]]) -> dict[str, int]:
    totals = {
        'cases_requiring_falsification': 0,
        'total_disagreements_tested': 0,
        'confirmed': 0,
        'disputed': 0,
        'uncertain': 0,
        'tp_tested': 0,
        'tp_kept': 0,
        'fp_tested': 0,
        'fp_disputed': 0,
    }
    for rec in records:
        fs = rec.get('falsification_summary') or {}
        tested = int(fs.get('tested', 0))
        if tested > 0:
            totals['cases_requiring_falsification'] += 1
        totals['total_disagreements_tested'] += tested
        for k in ('confirmed', 'disputed', 'uncertain', 'tp_tested', 'tp_kept', 'fp_tested', 'fp_disputed'):
            totals[k] += int(fs.get(k, 0))
    return totals


def _build_payload(
    *,
    records_by_id: dict[str, dict[str, Any]],
    selected_cases: list[EvalCase],
    metadata: dict[str, Any],
) -> dict[str, Any]:
    cases_by_id = {c.case_id: c for c in CORPUS}
    ordered_records = [records_by_id[c.case_id] for c in selected_cases if c.case_id in records_by_id]
    summary = {
        strategy: aggregate_strategy_metrics(
            ordered_records,
            strategy=strategy,
            cases_by_id=cases_by_id,
        )
        for strategy in ALL_STRATEGIES
    }
    payload = {
        'metadata': {
            **metadata,
            'generated_at_utc': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'total_cases': len(selected_cases),
            'completed_cases': len(ordered_records),
            'buggy_cases': sum(1 for c in selected_cases if c.has_bug),
            'clean_cases': sum(1 for c in selected_cases if not c.has_bug),
        },
        'summary': summary,
        'falsification_diagnostics': _compute_falsification_diagnostics(ordered_records),
        'cases': ordered_records,
    }
    return scrub_local_paths(payload)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + f'.tmp.{os.getpid()}')
    tmp_path.write_text(text, encoding='utf-8')
    os.replace(tmp_path, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Run live 4-strategy Mission Control bug-review benchmark.')
    parser.add_argument('--smoke', action='store_true', help='Run quick 2-case smoke test (1 buggy + 1 clean).')
    parser.add_argument('--cases', type=str, default='', help='Comma-separated list of case_ids to run.')
    parser.add_argument('--workers', type=int, default=3, help='Bounded concurrent case workers (default: 3).')
    parser.add_argument('--timeout', type=float, default=150.0, help='Per-CLI-call timeout in seconds (default: 150).')
    parser.add_argument('--juror-a-backend', type=str, default='opencode')
    parser.add_argument('--juror-a-model', type=str, default='tokenplan/deepseek-v4.1-flash-1017')
    parser.add_argument('--juror-a-reasoning', type=str, default=None)
    parser.add_argument('--juror-b-backend', type=str, default='codex')
    parser.add_argument('--juror-b-model', type=str, default='gpt-6.2-sol')
    parser.add_argument('--juror-b-reasoning', type=str, default='medium')
    parser.add_argument('--output', type=Path, default=DEFAULT_RESULTS_PATH)
    parser.add_argument('--report', type=Path, default=DEFAULT_REPORT_PATH)
    parser.add_argument('--resume', action='store_true', help='Reuse already-completed error-free cases in --output.')
    parser.add_argument('--environment-note', type=str, default='')
    args = parser.parse_args(argv)

    if args.smoke:
        selected_cases = [get_case(cid) for cid in SMOKE_CASE_IDS]
    elif args.cases.strip():
        selected_cases = [get_case(cid.strip()) for cid in args.cases.split(',') if cid.strip()]
    else:
        selected_cases = list(CORPUS)

    cases_by_id = {c.case_id: c for c in CORPUS}
    records_by_id: dict[str, dict[str, Any]] = {}
    if args.resume and args.output.exists():
        try:
            existing = json.loads(args.output.read_text(encoding='utf-8'))
            for rec in existing.get('cases', []):
                cid = rec.get('case_id')
                strats = rec.get('strategies', {})
                if cid and not strats.get('same_model_fresh', {}).get('error') and not strats.get('cross_model', {}).get('error'):
                    records_by_id[cid] = rec
            print(f'[resume] loaded {len(records_by_id)} completed case(s) from {args.output.name}', flush=True)
        except Exception as exc:
            print(f'[resume] warning: could not load {args.output.name}: {exc}', file=sys.stderr, flush=True)

    env_note = args.environment_note.strip() or (
        f'Live authenticated CLIs on macOS arm64: {args.juror_a_backend} ({args.juror_a_model}) '
        f'and {args.juror_b_backend} ({args.juror_b_model}, reasoning={args.juror_b_reasoning}); '
        'claude CLI 2.1.337 returned unauthenticated ("Not logged in") on this host and was not used.'
    )
    metadata = {
        'juror_a_backend': args.juror_a_backend,
        'juror_a_model': args.juror_a_model,
        'juror_a_reasoning': args.juror_a_reasoning,
        'juror_a_label': f'{args.juror_a_backend}/{args.juror_a_model}',
        'juror_b_backend': args.juror_b_backend,
        'juror_b_model': args.juror_b_model,
        'juror_b_reasoning': args.juror_b_reasoning,
        'juror_b_label': f'{args.juror_b_backend}/{args.juror_b_model}',
        'timeout_sec': args.timeout,
        'workers': args.workers,
        'environment_note': env_note,
    }

    pending = [c for c in selected_cases if c.case_id not in records_by_id]
    print(
        f'[bench] running {len(pending)} pending / {len(selected_cases)} total cases '
        f'(workers={args.workers}, juror_a={args.juror_a_backend}:{args.juror_a_model}, '
        f'juror_b={args.juror_b_backend}:{args.juror_b_model})',
        flush=True,
    )

    write_lock = threading.Lock()

    def _save_checkpoint() -> dict[str, Any]:
        payload = _build_payload(records_by_id=records_by_id, selected_cases=selected_cases, metadata=metadata)
        _atomic_write_text(args.output, json.dumps(payload, indent=2, ensure_ascii=False) + '\n')
        if args.report:
            report_md = render_markdown_report(payload, cases_by_id)
            _atomic_write_text(args.report, report_md)
        return payload

    if pending:
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            future_map = {
                pool.submit(
                    evaluate_single_case,
                    case,
                    juror_a_backend=args.juror_a_backend,
                    juror_a_model=args.juror_a_model,
                    juror_a_reasoning=args.juror_a_reasoning,
                    juror_b_backend=args.juror_b_backend,
                    juror_b_model=args.juror_b_model,
                    juror_b_reasoning=args.juror_b_reasoning,
                    timeout_sec=args.timeout,
                ): case
                for case in pending
            }
            for fut in as_completed(future_map):
                case = future_map[fut]
                rec = fut.result()
                with write_lock:
                    records_by_id[case.case_id] = rec
                    _save_checkpoint()
                    sa = rec['strategies']['same_model_fresh']
                    sb = rec['strategies']['cross_model']
                    sf = rec['strategies']['blind_jury_falsify']
                    fs = rec['falsification_summary']
                    print(
                        f'[{len(records_by_id)}/{len(selected_cases)}] {case.case_id}: '
                        f'A={len(sa["findings"])}f/{sa["latency_sec"]}s(err={bool(sa["error"])}) '
                        f'B={len(sb["findings"])}f/{sb["latency_sec"]}s(err={bool(sb["error"])}) '
                        f'Jury={rec["consensus_count"]}cons+{rec["unique_a_count"]}A+{rec["unique_b_count"]}B '
                        f'Fals={fs["confirmed"]}C/{fs["disputed"]}D/{fs["uncertain"]}U '
                        f'({sf["latency_sec"]}s)',
                        flush=True,
                    )

    final_payload = _save_checkpoint()
    print('\n=== SUMMARY ===', flush=True)
    for skey in ALL_STRATEGIES:
        s = final_payload['summary'][skey]
        print(
            f"  {skey:30s} recall={s['bugs_caught']}/{s['buggy_cases']} ({s['bug_recall']*100:5.1f}%) "
            f"fpr={s['clean_fp_any_cases']}/{s['clean_cases']} ({s['clean_fpr_any']*100:5.1f}%) "
            f"prec={s['tp_findings']}/{s['total_findings']} ({s['finding_precision']*100:5.1f}%) "
            f"med={s['latency_median_sec']:5.1f}s tok={int(s['tokens_mean_total']):,}",
            flush=True,
        )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
