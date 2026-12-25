"""Cross-agent / cross-language finding matcher regression & benchmark suite.

Covers all 5 audited gaps and verifies unified matching semantics across all 3
consumers (FindingTracker, BlindJuryService, ReviewHistoryStore / round_plan):
  (a) Canonical category synonym groups & bounded non-matching category penalty
  (b) Severity calibration drift tolerance (adjacent severities)
  (c) Language-invariant code-symbol anchor extraction from title + detail
  (d) Smooth untouched-code line proximity decay (±12–15 lines) with corroboration
  (e) Blind Jury multi-round persistence, finding_sync_state consistency, and
      persisted-fingerprint `.amcignore` / SARIF / PR-comment stability
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_mission_control.adapters.base import RunnerAdapter
from agent_mission_control.core.context_compiler import ContextCompiler
from agent_mission_control.core.db import Database
from agent_mission_control.core.execution import ExecutionService
from agent_mission_control.core.finding_matcher import (
    DiffRevisionState,
    MATCH_THRESHOLD,
    canonical_category,
    compare_categories,
    compute_fingerprint,
    describe_finding,
    extract_code_symbols,
    extract_content_tokens,
    findings_match,
    score_finding_pair,
)
from agent_mission_control.core.finding_tracker import FindingTracker
from agent_mission_control.core.gate_policy import evaluate_policy, load_suppression_rules
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import (
    FindingStatus,
    ReviewFinding,
    ReviewResult,
    ReviewVerdict,
    Run,
    TaskStatus,
    TrackedFinding,
)
from agent_mission_control.core.round_plan import compute_round_disposition
from agent_mission_control.core.worktree import WorktreeManager
from agent_mission_control.sdk import ReviewReport
from agent_mission_control.services.artifact_store import ArtifactStore
from agent_mission_control.services.blind_jury_service import (
    BlindJuryService,
    _findings_match as jury_findings_match,
    merge_jury_findings,
)
from agent_mission_control.services.local_review_service import (
    build_local_review_source,
    capture_local_snapshot,
)
from agent_mission_control.services.pr_comment_service import render_review_comment
from agent_mission_control.services.review_history import ReviewHistoryStore, StoredFinding
from agent_mission_control.services.sarif_exporter import report_to_sarif


def _tracked_from_rf(rf: ReviewFinding, *, task_id: str = 't1', first_round: int = 1) -> TrackedFinding:
    return TrackedFinding(
        task_id=task_id,
        fingerprint=compute_fingerprint(rf.path, rf.category, rf.summary),
        category=rf.category,
        severity=rf.severity,
        path=rf.path,
        line=rf.line,
        title=rf.summary,
        detail=rf.detail or rf.summary,
        first_round=first_round,
        last_round=first_round,
        status=FindingStatus.NEW,
        system_status=FindingStatus.NEW,
        created_at=1.0,
        updated_at=1.0,
    )


def _stored_from_rf(rf: ReviewFinding) -> StoredFinding:
    return StoredFinding(
        severity=rf.severity,
        path=rf.path or '',
        line=rf.line,
        summary=rf.summary,
        fingerprint=compute_fingerprint(rf.path, rf.category, rf.summary),
        category=rf.category,
        detail=rf.detail,
    )


# ---------------------------------------------------------------------------
# 1. Gap (a): Canonical category synonym groups & bounded penalty (no hard veto)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('slugs', 'expected_family'),
    [
        (('sql-injection', 'sqli', 'injection', 'sql-injection-vulnerability'), 'sql-injection'),
        (('null-deref', 'null-check', 'none-deref', 'npe', 'nil-deref'), 'null-deref'),
        (('race-condition', 'concurrency', 'data-race', 'deadlock', 'toctou'), 'concurrency'),
        (('resource-leak', 'fd-leak', 'memory-leak', 'connection-leak', 'handle-leak'), 'resource-leak'),
        (('error-handling', 'exception-handling', 'unchecked-error', 'swallowed-error'), 'error-handling'),
        (('auth', 'authorization', 'access-control', 'authz', 'auth-bypass'), 'auth'),
        (('xss', 'cross-site-scripting', 'stored-xss'), 'xss'),
        (('path-traversal', 'directory-traversal', 'zip-slip'), 'path-traversal'),
        (('command-injection', 'shell-injection', 'rce', 'os-command-injection'), 'command-injection'),
        (('input-validation', 'validation', 'bounds-check', 'off-by-one'), 'input-validation'),
        (('perf', 'performance', 'n-plus-one', 'slow-query'), 'performance'),
    ],
)
def test_canonical_category_synonym_families(slugs, expected_family):
    for slug in slugs:
        assert canonical_category(slug) == expected_family


def test_umbrella_category_compatibility_and_bounded_conflict_without_hard_veto():
    # Umbrella `security` is compatible with specific `sql-injection`
    umbrella_cmp = compare_categories('sql-injection', 'security')
    assert umbrella_cmp.conflict is False
    assert umbrella_cmp.relation == 'umbrella'

    # Non-matching non-empty categories apply a bounded penalty rather than an
    # unconditional 0.0 veto when path + close line + multiple code symbols strongly agree.
    agent_a = ReviewFinding(
        severity='high',
        category='error-handling',
        path='backend/store.py',
        line=42,
        summary='fetch_user ignores timeout and leaves self._mu locked',
        detail='On sqlite3.OperationalError inside fetch_user, self._mu.release() is skipped.',
    )
    agent_b = ReviewFinding(
        severity='medium',
        category='concurrency',
        path='backend/store.py',
        line=44,
        summary='Deadlock in fetch_user when self._mu is not released on timeout',
        detail='sqlite3.OperationalError leaves self._mu held indefinitely.',
    )
    res = score_finding_pair(agent_a, agent_b)
    assert res.category_relation == 'conflict'
    assert res.matched is True
    assert res.score >= MATCH_THRESHOLD
    assert 'fetch_user' in res.shared_symbols
    assert 'self._mu' in res.shared_symbols

    # Consistent across all 3 consumers
    empty_diff = DiffRevisionState(set(), set(), {}, {}, True)
    assert FindingTracker._match_score(agent_b, _tracked_from_rf(agent_a), empty_diff) >= MATCH_THRESHOLD
    assert jury_findings_match(agent_a, agent_b) is True
    store = object.__new__(ReviewHistoryStore)
    assert store._similarity(_stored_from_rf(agent_b), _stored_from_rf(agent_a)) >= MATCH_THRESHOLD


# ---------------------------------------------------------------------------
# 2. Gap (b): Severity calibration drift tolerance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('sev_a', 'sev_b'),
    [
        ('critical', 'high'),
        ('high', 'medium'),
        ('medium', 'low'),
        ('low', 'info'),
    ],
)
def test_adjacent_severity_drift_matches_across_all_three_consumers(sev_a, sev_b):
    f1 = ReviewFinding(
        severity=sev_a,
        category='null-deref',
        path='src/parser.py',
        line=80,
        summary='Missing null check in parse_header before accessing raw_value',
        detail='parse_header may return None when Content-Type is absent.',
    )
    f2 = ReviewFinding(
        severity=sev_b,
        category='null-check',
        path='src/parser.py',
        line=84,
        summary='parse_header 可能返回空值导致 raw_value 空指针解引用',
        detail='调用 parse_header 后未判空直接读取 raw_value。',
    )
    empty_diff = DiffRevisionState(set(), set(), {}, {}, True)
    res_adjacent = score_finding_pair(f2, f1)
    res_same_sev = score_finding_pair(f2.model_copy(update={'severity': sev_a}), f1)
    assert res_adjacent.matched is True
    assert res_same_sev.score >= res_adjacent.score
    assert FindingTracker._match_score(f2, _tracked_from_rf(f1), empty_diff) >= MATCH_THRESHOLD
    assert jury_findings_match(f1, f2) is True
    store = object.__new__(ReviewHistoryStore)
    assert store._similarity(_stored_from_rf(f2), _stored_from_rf(f1)) >= MATCH_THRESHOLD


# ---------------------------------------------------------------------------
# 3. Gap (c): Language-invariant code-symbol anchor extraction (title + detail)
# ---------------------------------------------------------------------------


def test_code_symbol_extraction_from_title_and_detail_including_cjk_boundaries():
    idents, tech = extract_code_symbols(
        title='在get_user函数中通过NoteStore.search查询存在注入',
        detail='请求 `DELETE /api/tasks/{id}` 最终调用 `sqlite3.execute()`，位于 `notes.py:24`。',
        path='app/notes.py',
    )
    assert 'get_user' in idents
    assert 'notestore.search' in idents
    assert 'notestore' in idents
    assert 'sqlite3.execute' in idents
    assert 'delete /api/tasks' in idents
    assert '/api/tasks' in idents
    assert 'sqlite3' in tech
    # Own filename must NOT pollute symbol anchors (prevents false merges in same file).
    assert 'notes.py' not in idents
    assert 'app/notes.py' not in idents


def test_cross_language_symbol_anchor_in_detail_matches_paraphrased_title():
    codex_en = ReviewFinding(
        severity='critical',
        category='sql-injection',
        path='notes.py',
        line=20,
        summary='Unsanitized f-string SQL query in search endpoint',
        detail='NoteStore.search interpolates keyword directly into sqlite3.execute.',
    )
    claude_zh = ReviewFinding(
        severity='high',
        category='security',
        path='notes.py',
        line=28,
        summary='检索接口存在 SQL 注入风险',
        detail='NoteStore.search 直接拼接用户输入并传入 sqlite3.execute，请改用参数化查询。',
    )
    res = score_finding_pair(claude_zh, codex_en)
    assert res.matched is True
    assert res.line_diff == 8
    assert 'notestore.search' in res.shared_symbols
    assert 'sqlite3.execute' in res.shared_symbols
    assert res.category_relation == 'exact_via_inference'


# ---------------------------------------------------------------------------
# 4. Gap (d): Smooth untouched-code line proximity decay (±12–15 lines)
# ---------------------------------------------------------------------------


def test_smooth_proximity_decay_without_five_line_cliff_and_requires_corroboration():
    base = ReviewFinding(
        severity='high',
        category='sql-injection',
        path='db/queries.py',
        line=50,
        summary='SQL injection in build_query',
        detail='User filter interpolated directly in build_query.',
    )
    # Smooth monotonic decay across 0, 4, 6, 8, 12, 15 lines (no cliff at 5 -> 6!)
    scores: list[float] = []
    for delta in (0, 4, 6, 8, 12, 15):
        cand = ReviewFinding(
            severity='high',
            category='security',
            path='db/queries.py',
            line=50 + delta,
            summary='build_query 存在 SQL 注入漏洞',
            detail='在 build_query 中直接拼接过滤条件。',
        )
        res = score_finding_pair(cand, base)
        assert res.matched is True, f'expected corroborated match at +{delta} lines: {res}'
        scores.append(res.score)
    assert scores[0] > scores[1] > scores[2] > scores[3] > scores[4] > scores[5]

    # Without corroborating evidence (no shared symbol, no canonical category, unrelated title),
    # even 2 lines apart with same severity MUST NOT merge!
    unrelated_a = ReviewFinding(
        severity='high',
        category='',
        path='worker.py',
        line=30,
        summary='Retry counter never resets after success',
    )
    unrelated_b = ReviewFinding(
        severity='high',
        category='',
        path='worker.py',
        line=32,
        summary='Log formatter drops request trace header',
    )
    res_uncorr = score_finding_pair(unrelated_b, unrelated_a)
    assert res_uncorr.matched is False
    assert res_uncorr.reason == 'uncorroborated_proximity'


# ---------------------------------------------------------------------------
# 5. Realistic positive cross-agent / rename / hunk-shift pairs
# ---------------------------------------------------------------------------


def test_paraphrased_concurrency_bugs_match_across_agents_and_consumers():
    codex = ReviewFinding(
        severity='high',
        category='race-condition',
        path='core/scheduler.py',
        line=50,
        summary='Concurrent map mutation without mutex in scheduler',
        detail='dispatch_jobs mutates active_slots without holding slot_lock.',
    )
    claude = ReviewFinding(
        severity='medium',
        category='deadlock',
        path='core/scheduler.py',
        line=57,
        summary='Missing lock causes data race on scheduler state',
        detail='dispatch_jobs updates active_slots concurrently without slot_lock.',
    )
    empty_diff = DiffRevisionState(set(), set(), {}, {}, True)
    assert score_finding_pair(claude, codex).matched is True
    assert FindingTracker._match_score(claude, _tracked_from_rf(codex), empty_diff) >= MATCH_THRESHOLD
    assert jury_findings_match(codex, claude) is True
    store = object.__new__(ReviewHistoryStore)
    assert store._similarity(_stored_from_rf(claude), _stored_from_rf(codex)) >= MATCH_THRESHOLD


def test_renamed_file_with_hunk_shift_and_category_drift_in_tracker_and_round_plan(git_repo, tmp_path):
    lines = [f'line_{i} = {i}' for i in range(1, 31)]
    lines[19] = 'query = f"SELECT * FROM notes WHERE title LIKE \'%{kw}%\'"  # line 20'
    (git_repo / 'notes.py').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    _, snap1, _, _, _ = capture_local_snapshot(str(git_repo), 'main')

    db = Database(str(tmp_path / 'rename_drift.db'))
    mission = MissionEngine(db)
    task = mission.create_task(title='Rename + drift', repo_path=str(git_repo), source_type='local_diff')
    try:
        r1 = Run(
            task_id=task.id,
            backend='codex',
            round_index=1,
            review_revision=snap1,
            status='completed',
            started_at=1.0,
            ended_at=2.0,
            review_result=ReviewResult(
                verdict=ReviewVerdict.CONCERNS,
                parse_mode='json',
                findings=[
                    ReviewFinding(
                        severity='critical',
                        category='sql-injection',
                        path='notes.py',
                        line=20,
                        summary='SQL injection in NoteStore.search',
                        detail='Interpolates kw into sqlite3.execute.',
                    )
                ],
                finding_count=1,
            ),
        )
        db.save_run(r1)
        f1 = FindingTracker.sync_round(db=db, task=task, run=r1)
        assert len(f1) == 1
        orig_id = f1[0].id
        orig_fp = f1[0].fingerprint

        # Rename notes.py -> storage.py AND insert 15 lines above line 20 (shifting line 20 -> 35)
        padded = [f'header_{i} = {i}' for i in range(1, 16)] + lines
        (git_repo / 'notes.py').unlink()
        (git_repo / 'storage.py').write_text('\n'.join(padded) + '\n', encoding='utf-8')
        _, snap2, _, _, _ = capture_local_snapshot(str(git_repo), 'main')

        r2_finding = ReviewFinding(
            severity='high',
            category='sqli',
            path='storage.py',
            line=37,  # +2 from projected line 35
            summary='NoteStore.search 存在 SQL 注入漏洞',
            detail='请对 sqlite3.execute 使用参数化查询。',
        )
        r2 = Run(
            task_id=task.id,
            backend='claude-code',
            round_index=2,
            review_revision=snap2,
            status='completed',
            started_at=3.0,
            ended_at=4.0,
            review_result=ReviewResult(
                verdict=ReviewVerdict.CONCERNS,
                parse_mode='json',
                findings=[r2_finding],
                finding_count=1,
            ),
        )
        db.save_run(r2)
        f2 = FindingTracker.sync_round(db=db, task=task, run=r2)
        assert len(f2) == 1
        assert f2[0].id == orig_id
        assert f2[0].fingerprint == orig_fp
        assert f2[0].first_round == 1 and f2[0].last_round == 2
        assert f2[0].status == FindingStatus.PERSISTENT
        assert f2[0].location_changed is True
        assert f2[0].previous_path == 'notes.py' and f2[0].path == 'storage.py'
        assert f2[0].previous_line == 20 and f2[0].line == 37

        # Verify compute_round_disposition (round_plan + ReviewHistoryStore) matches identically
        # and preserves the prior canonical fingerprint on the persistent finding!
        diff_state = DiffRevisionState(
            modified_files={'notes.py', 'storage.py'},
            deleted_files=set(),
            renames={'notes.py': 'storage.py'},
            hunks_by_path={'notes.py': [(1, 0, 1, 15)], 'storage.py': [(1, 0, 1, 15)]},
            ranges_complete=True,
        )
        prior_stored = [
            StoredFinding(
                severity='critical',
                path='notes.py',
                line=20,
                summary='SQL injection in NoteStore.search',
                fingerprint=orig_fp,
                category='sql-injection',
                detail='Interpolates kw into sqlite3.execute.',
            )
        ]
        disp = compute_round_disposition(
            r2.review_result,
            is_incremental=True,
            previous_findings=prior_stored,
            diff_state=diff_state,
        )
        assert len(disp.persistent_findings) == 1
        assert len(disp.new_findings) == 0
        assert len(disp.unverified_findings) == 0
        assert disp.persistent_findings[0].finding.fingerprint == orig_fp
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 6. Strict negative anti-false-merge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('name', 'finding_a', 'finding_b'),
    [
        (
            'distinct_bugs_4_lines_apart_unrelated_symbols_and_categories',
            ReviewFinding(
                severity='high',
                category='sql-injection',
                path='db.py',
                line=10,
                summary='SQL injection in build_query',
                detail='User input concatenated directly inside build_query.',
            ),
            ReviewFinding(
                severity='high',
                category='resource-leak',
                path='db.py',
                line=14,
                summary='Connection leak in open_conn',
                detail='open_conn never closes database handle on error.',
            ),
        ),
        (
            'distinct_bugs_same_line_same_function_conflicting_categories',
            ReviewFinding(
                severity='critical',
                category='sql-injection',
                path='app/accounts.py',
                line=11,
                summary='SQL injection in get_user',
                detail='Unparameterized SQL string in get_user.',
            ),
            ReviewFinding(
                severity='critical',
                category='resource-leak',
                path='app/accounts.py',
                line=11,
                summary='Connection leak in get_user',
                detail='Cursor never closed in get_user.',
            ),
        ),
        (
            'distinct_bugs_same_function_5_lines_apart_generic_category_different_callees',
            ReviewFinding(
                severity='high',
                category='bug',
                path='api.py',
                line=40,
                summary='Null dereference in handle_request when calling parse_header',
                detail='parse_header can return None.',
            ),
            ReviewFinding(
                severity='high',
                category='bug',
                path='api.py',
                line=45,
                summary='Unclosed socket in handle_request when calling open_socket',
                detail='open_socket leaks file descriptor on timeout.',
            ),
        ),
        (
            'distinct_bugs_3_lines_apart_empty_categories_no_symbols',
            ReviewFinding(
                severity='high',
                category='',
                path='worker.py',
                line=10,
                summary='Retry counter never resets after success',
            ),
            ReviewFinding(
                severity='high',
                category='',
                path='worker.py',
                line=13,
                summary='Log message drops request header',
            ),
        ),
        (
            'two_distinct_sqli_in_different_functions_10_lines_apart',
            ReviewFinding(
                severity='high',
                category='sql-injection',
                path='repo.py',
                line=10,
                summary='SQL injection in build_query',
            ),
            ReviewFinding(
                severity='high',
                category='sql-injection',
                path='repo.py',
                line=20,
                summary='SQL injection in delete_note',
            ),
        ),
        (
            'single_dotted_method_name_cannot_override_conflicting_categories',
            ReviewFinding(
                severity='high',
                category='sql-injection',
                path='notes.py',
                line=20,
                summary='SQL injection in NoteStore.search',
                detail='Unsanitized keyword in NoteStore.search.',
            ),
            ReviewFinding(
                severity='high',
                category='resource-leak',
                path='notes.py',
                line=22,
                summary='Cursor leak in NoteStore.search',
                detail='Cursor never closed in NoteStore.search.',
            ),
        ),
    ],
)
def test_strict_negative_anti_false_merge_across_all_three_consumers(name, finding_a, finding_b):
    empty_diff = DiffRevisionState(set(), set(), {}, {}, True)
    res = score_finding_pair(finding_b, finding_a, diff_state=empty_diff)
    assert res.matched is False, f'False merge on {name}: {res}'
    assert FindingTracker._match_score(finding_b, _tracked_from_rf(finding_a), empty_diff) == 0.0
    assert jury_findings_match(finding_a, finding_b) is False
    merged = merge_jury_findings('codex', [finding_a], 'claude-code', [finding_b])
    assert len(merged) == 2
    store = object.__new__(ReviewHistoryStore)
    cmp = store.compare_findings([_stored_from_rf(finding_b)], previous_findings=[_stored_from_rf(finding_a)])
    assert len(cmp['persistent']) == 0
    assert len(cmp['new']) == 1
    assert len(cmp['unverified']) == 1


# ---------------------------------------------------------------------------
# 7. Gap (e-1): Blind Jury multi-round persistence & finding_sync_state
# ---------------------------------------------------------------------------


class _StaticJuryAdapter(RunnerAdapter):
    def __init__(self, name: str, payload: dict):
        self.name = name
        self.executable = sys.executable
        self.model = f'{name}-test'
        self.reasoning = None
        self.variant = None
        self._payload = payload

    def executable_name(self) -> str:  # type: ignore[override]
        return sys.executable

    def make_command(self, *, task, prompt: str) -> list[str]:
        body = json.dumps(self._payload)
        line = json.dumps({'type': 'text', 'part': {'text': f'```json\n{body}\n```'}})
        return [sys.executable, '-c', f'print({line!r}, flush=True)']


def test_blind_jury_multi_round_persistence_zero_duplicates_and_sync_state(
    git_repo: Path, tmp_path: Path, isolated_config
):
    lines = [f'line_{i} = {i}' for i in range(1, 35)]
    lines[4] = 'conn = open_db()  # line 5'
    lines[19] = 'query = f"SELECT * FROM notes WHERE q={kw}"  # line 20'
    (git_repo / 'notes.py').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    local = build_local_review_source(str(git_repo), base='main')
    db = Database(str(tmp_path / 'jury_persist.db'))
    mission = MissionEngine(db)
    artifacts = ArtifactStore(str(tmp_path / 'runtime'))
    worktrees = WorktreeManager(str(tmp_path / 'runtime'), worktrees_root=str(tmp_path / 'wt'))
    contexts = ContextCompiler(artifacts)
    task = mission.create_task(
        title='Multi-round jury persistence',
        repo_path=str(git_repo),
        source_type='local_diff',
        backend='codex',
        pr_base_ref=local.base_branch,
        review_paths=local.changed_files,
        local_head_sha=local.head_sha,
        local_snapshot_sha=local.snapshot_sha,
    )
    artifacts.write_text(task.id, 'context/local_diff.patch', local.diff_text)
    mission.set_stage(task.id, status=TaskStatus.CONTEXT_READY, stage='review_ready')

    try:
        # Round 1: normal single-agent Codex EN run finds SQLi (line 20) + leak (line 5)
        r1 = Run(
            task_id=task.id,
            backend='codex',
            round_index=1,
            review_revision=local.snapshot_sha,
            status='completed',
            started_at=1.0,
            ended_at=2.0,
            review_result=ReviewResult(
                verdict=ReviewVerdict.CONCERNS,
                parse_mode='json',
                findings=[
                    ReviewFinding(
                        severity='critical',
                        category='sql-injection',
                        path='notes.py',
                        line=20,
                        summary='SQL injection in NoteStore.search',
                        detail='Interpolates kw directly into sqlite3.execute.',
                    ),
                    ReviewFinding(
                        severity='medium',
                        category='resource-leak',
                        path='notes.py',
                        line=5,
                        summary='Connection leak in open_db',
                        detail='conn returned by open_db is never closed.',
                    ),
                ],
                finding_count=2,
            ),
        )
        db.save_run(r1)
        f_r1 = FindingTracker.sync_round(db=db, task=task, run=r1)
        assert len(f_r1) == 2
        by_cat_r1 = {f.category: f for f in f_r1}
        sqli_orig = by_cat_r1['sql-injection']
        leak_orig = by_cat_r1['resource-leak']
        assert db.get_synced_round(task.id) == 1

        # User marks SQLi as resolved and leak as dismissed before running Blind Jury.
        FindingTracker.set_user_status(db=db, task_id=task.id, finding_id=sqli_orig.id, action='resolve')
        FindingTracker.set_user_status(db=db, task_id=task.id, finding_id=leak_orig.id, action='dismiss')

        # Round 2: Blind Jury with cross-language / category-drift / shifted-line output
        codex_jury_payload = {
            'verdict': 'concerns',
            'summary': 'Found SQLi and leak.',
            'findings': [
                {
                    'severity': 'high',
                    'category': 'security',
                    'path': 'notes.py',
                    'line': 24,
                    'title': 'NoteStore.search 存在 SQL 注入漏洞',
                    'detail': '将用户输入拼接进 sqlite3.execute。',
                },
                {
                    'severity': 'medium',
                    'category': 'fd-leak',
                    'path': 'notes.py',
                    'line': 6,
                    'title': 'open_db 未关闭数据库连接',
                    'detail': 'open_db 打开的 conn 未释放。',
                },
            ],
        }
        claude_jury_payload = {
            'verdict': 'concerns',
            'summary': 'Found SQLi.',
            'findings': [
                {
                    'severity': 'critical',
                    'category': 'sqli',
                    'path': 'notes.py',
                    'line': 26,
                    'title': 'Unsanitized query in NoteStore.search',
                    'detail': 'Direct string interpolation into sqlite3.execute.',
                },
            ],
        }
        adapters = {
            'codex': _StaticJuryAdapter('codex', codex_jury_payload),
            'claude-code': _StaticJuryAdapter('claude-code', claude_jury_payload),
        }
        execution = ExecutionService(
            db=db, mission=mission, adapters=adapters, worktrees=worktrees, artifacts=artifacts, contexts=contexts,
        )
        jury = BlindJuryService(
            db=db,
            mission=mission,
            worktrees=worktrees,
            artifacts=artifacts,
            contexts=contexts,
            adapters=adapters,
            execution=execution,
            detect_all_fn=lambda: [SimpleNamespace(name='codex'), SimpleNamespace(name='claude-code')],
        )

        res = jury.run_jury_sync(task.id, falsify_disagreements=False, parallel=False)
        assert res['ok'] is True
        assert res['consensus_count'] == 1
        assert res['total_findings'] == 2

        # ZERO duplicate rows in SQLite!
        after_jury = db.list_findings(task.id)
        assert len(after_jury) == 2
        by_id = {f.id: f for f in after_jury}

        # SQLi preserved id, fingerprint, first_round=1; updated last_round=2; reopened from RESOLVED!
        sqli_after = by_id[sqli_orig.id]
        assert sqli_after.fingerprint == sqli_orig.fingerprint
        assert sqli_after.first_round == 1
        assert sqli_after.last_round == 2
        assert sqli_after.status == FindingStatus.PERSISTENT
        assert sqli_after.reopened is True
        assert sqli_after.location_changed is True
        assert sqli_after.previous_line == 20
        assert len([a for a in sqli_after.attestations if a.kind == 'independent_review']) == 2

        # Leak preserved id, fingerprint, first_round=1; stayed DISMISSED with mentioned_after_dismiss=True!
        leak_after = by_id[leak_orig.id]
        assert leak_after.fingerprint == leak_orig.fingerprint
        assert leak_after.first_round == 1
        assert leak_after.last_round == 2
        assert leak_after.status == FindingStatus.DISMISSED
        assert leak_after.mentioned_after_dismiss is True
        assert len([a for a in leak_after.attestations if a.kind == 'independent_review']) == 1

        # finding_sync_state stays at 1 (synced Run round) so normal Round 2 Run is NOT skipped!
        assert db.get_synced_round(task.id) == 1

        # Fix line 20 in working tree, capture new snapshot, and run normal Round 2 Run (clear).
        fixed_lines = (git_repo / 'notes.py').read_text(encoding='utf-8').splitlines()
        fixed_lines[19] = 'query = "SELECT * FROM notes WHERE q=?"  # parameterized'
        (git_repo / 'notes.py').write_text('\n'.join(fixed_lines) + '\n', encoding='utf-8')
        _, snap2, _, _, _ = capture_local_snapshot(str(git_repo), 'main')

        r2 = Run(
            task_id=task.id,
            backend='codex',
            round_index=2,
            review_revision=snap2,
            status='completed',
            started_at=10.0,
            ended_at=11.0,
            review_result=ReviewResult(verdict=ReviewVerdict.CLEAR, parse_mode='json', findings=[]),
        )
        db.save_run(r2)
        after_r2 = FindingTracker.sync_round(db=db, task=task, run=r2)
        assert db.get_synced_round(task.id) == 2
        by_id_r2 = {f.id: f for f in after_r2}
        # SQLi (last seen near line 20..26, diff touched line 20) becomes LIKELY_FIXED (not skipped!)
        assert by_id_r2[sqli_orig.id].system_status == FindingStatus.LIKELY_FIXED
        assert by_id_r2[sqli_orig.id].status == FindingStatus.LIKELY_FIXED
        # Dismissed leak stays dismissed (system_status=UNVERIFIED because line 5 untouched)
        assert by_id_r2[leak_orig.id].status == FindingStatus.DISMISSED
        assert by_id_r2[leak_orig.id].system_status == FindingStatus.UNVERIFIED
    finally:
        db.close()


def test_repeated_blind_jury_on_fresh_task_keeps_sync_state_and_avoids_duplicates(
    git_repo: Path, tmp_path: Path, isolated_config
):
    (git_repo / 'notes.py').write_text('def search(q):\n    return f"SELECT {q}"\n', encoding='utf-8')
    local = build_local_review_source(str(git_repo), base='main')
    db = Database(str(tmp_path / 'jury_fresh.db'))
    mission = MissionEngine(db)
    artifacts = ArtifactStore(str(tmp_path / 'runtime'))
    worktrees = WorktreeManager(str(tmp_path / 'runtime'), worktrees_root=str(tmp_path / 'wt'))
    contexts = ContextCompiler(artifacts)
    task = mission.create_task(
        title='Fresh task jury',
        repo_path=str(git_repo),
        source_type='local_diff',
        backend='codex',
        pr_base_ref=local.base_branch,
        review_paths=local.changed_files,
        local_head_sha=local.head_sha,
        local_snapshot_sha=local.snapshot_sha,
    )
    artifacts.write_text(task.id, 'context/local_diff.patch', local.diff_text)
    mission.set_stage(task.id, status=TaskStatus.CONTEXT_READY, stage='review_ready')

    payload_en = {
        'verdict': 'concerns',
        'summary': 'SQLi found.',
        'findings': [
            {'severity': 'critical', 'category': 'sql-injection', 'path': 'notes.py', 'line': 2, 'title': 'SQL injection in search()', 'detail': 'f-string SQL'}
        ],
    }
    payload_zh = {
        'verdict': 'concerns',
        'summary': '发现 SQL 注入。',
        'findings': [
            {'severity': 'high', 'category': 'security', 'path': 'notes.py', 'line': 2, 'title': 'search() 存在 SQL 注入漏洞', 'detail': '直接拼接 SQL 字符串'}
        ],
    }

    try:
        adapters1 = {
            'codex': _StaticJuryAdapter('codex', payload_en),
            'claude-code': _StaticJuryAdapter('claude-code', payload_en),
        }
        exec1 = ExecutionService(db=db, mission=mission, adapters=adapters1, worktrees=worktrees, artifacts=artifacts, contexts=contexts)
        jury1 = BlindJuryService(
            db=db, mission=mission, worktrees=worktrees, artifacts=artifacts, contexts=contexts,
            adapters=adapters1, execution=exec1,
            detect_all_fn=lambda: [SimpleNamespace(name='codex'), SimpleNamespace(name='claude-code')],
        )
        res1 = jury1.run_jury_sync(task.id, falsify_disagreements=False, parallel=False)
        assert res1['ok'] is True
        f1 = db.list_findings(task.id)
        assert len(f1) == 1
        assert f1[0].first_round == 1 and f1[0].last_round == 1
        # Explicit finding_sync_state row = 0 so future normal Run #1 is never skipped!
        assert db.get_synced_round(task.id) == 0

        # Run Jury #2 in zh-CN on the same task -> matches existing finding with 0 duplicates!
        adapters2 = {
            'codex': _StaticJuryAdapter('codex', payload_zh),
            'claude-code': _StaticJuryAdapter('claude-code', payload_zh),
        }
        exec2 = ExecutionService(db=db, mission=mission, adapters=adapters2, worktrees=worktrees, artifacts=artifacts, contexts=contexts)
        jury2 = BlindJuryService(
            db=db, mission=mission, worktrees=worktrees, artifacts=artifacts, contexts=contexts,
            adapters=adapters2, execution=exec2,
            detect_all_fn=lambda: [SimpleNamespace(name='codex'), SimpleNamespace(name='claude-code')],
        )
        res2 = jury2.run_jury_sync(task.id, falsify_disagreements=False, parallel=False)
        assert res2['ok'] is True
        f2 = db.list_findings(task.id)
        assert len(f2) == 1
        assert f2[0].id == f1[0].id
        assert f2[0].fingerprint == f1[0].fingerprint
        assert f2[0].first_round == 1 and f2[0].last_round == 2
        assert f2[0].status == FindingStatus.PERSISTENT
        assert db.get_synced_round(task.id) == 0

        # Subsequent normal Run #1 syncs cleanly (not skipped!) and never regresses last_round!
        run1 = Run(
            task_id=task.id,
            backend='codex',
            round_index=1,
            review_revision=local.snapshot_sha,
            status='completed',
            started_at=5.0,
            ended_at=6.0,
            review_result=ReviewResult(
                verdict=ReviewVerdict.CONCERNS,
                parse_mode='json',
                findings=[ReviewFinding(severity='critical', category='sql-injection', path='notes.py', line=2, summary='SQL injection in search()')],
            ),
        )
        db.save_run(run1)
        f3 = FindingTracker.sync_round(db=db, task=task, run=run1)
        assert len(f3) == 1
        assert f3[0].id == f1[0].id
        assert f3[0].last_round == 2
        assert db.get_synced_round(task.id) == 1

        # Incomplete jury (one juror crashes) must NOT downgrade prior findings to unverified/likely_fixed!
        class _CrashingAdapter(RunnerAdapter):
            name = 'claude-code'
            executable = sys.executable
            model = None
            reasoning = None
            variant = None

            def executable_name(self) -> str:  # type: ignore[override]
                return sys.executable

            def make_command(self, *, task, prompt: str) -> list[str]:
                return [sys.executable, '-c', 'import sys; sys.exit(2)']

        adapters_partial = {
            'codex': _StaticJuryAdapter('codex', {'verdict': 'clear', 'summary': 'clean', 'findings': []}),
            'claude-code': _CrashingAdapter(),
        }
        exec_partial = ExecutionService(
            db=db, mission=mission, adapters=adapters_partial, worktrees=worktrees, artifacts=artifacts, contexts=contexts,
        )
        jury_partial = BlindJuryService(
            db=db, mission=mission, worktrees=worktrees, artifacts=artifacts, contexts=contexts,
            adapters=adapters_partial, execution=exec_partial,
            detect_all_fn=lambda: [SimpleNamespace(name='codex'), SimpleNamespace(name='claude-code')],
        )
        res_partial = jury_partial.run_jury_sync(task.id, falsify_disagreements=False, parallel=False)
        assert res_partial['ok'] is True
        assert res_partial['verdict'] == 'inconclusive'
        f4 = db.list_findings(task.id)
        assert len(f4) == 1
        assert f4[0].status == FindingStatus.PERSISTENT
    finally:
        db.close()


def test_mixed_run_and_blind_jury_shifted_revisions_diff_against_latest_jury_revision(
    git_repo: Path, tmp_path: Path, isolated_config
):
    """Regression: Run1(snap1, line 20) -> Jury(shifted snap2, line 50) -> Run2 CLEAR(fixed snap3)
    and Run1(snap1, line 20) -> Jury1(shifted snap2, line 50) -> Jury2 CLEAR(fixed snap3)
    must diff against snap2 (not stale snap1) so fixing line 50 marks LIKELY_FIXED.
    """
    base_lines = [f'line_{i} = {i}' for i in range(1, 31)]
    base_lines[19] = 'query = f"SELECT * FROM notes WHERE q={kw}"  # line 20'
    (git_repo / 'notes.py').write_text('\n'.join(base_lines) + '\n', encoding='utf-8')
    local1 = build_local_review_source(str(git_repo), base='main')

    # snap2: insert 30 lines above so buggy line shifts from line 20 -> line 50
    shifted_lines = [f'pad_{i} = {i}' for i in range(1, 31)] + base_lines
    (git_repo / 'notes.py').write_text('\n'.join(shifted_lines) + '\n', encoding='utf-8')
    _, snap2, _, _, _ = capture_local_snapshot(str(git_repo), 'main')

    # snap3: fix the buggy line at line 50 (0-indexed 49)
    fixed_lines = list(shifted_lines)
    fixed_lines[49] = 'query = "SELECT * FROM notes WHERE q=?"  # fixed at line 50'
    (git_repo / 'notes.py').write_text('\n'.join(fixed_lines) + '\n', encoding='utf-8')
    _, snap3, _, _, _ = capture_local_snapshot(str(git_repo), 'main')

    # --- Case A: Run1(snap1) -> Jury(snap2) -> Run2 CLEAR(snap3) ---
    db_a = Database(str(tmp_path / 'mixed_a.db'))
    mission_a = MissionEngine(db_a)
    artifacts_a = ArtifactStore(str(tmp_path / 'rt_a'))
    worktrees_a = WorktreeManager(str(tmp_path / 'rt_a'), worktrees_root=str(tmp_path / 'wt_a'))
    contexts_a = ContextCompiler(artifacts_a)
    task_a = mission_a.create_task(
        title='Mixed Run->Jury->Run',
        repo_path=str(git_repo),
        source_type='local_diff',
        backend='codex',
        pr_base_ref=local1.base_branch,
        review_paths=local1.changed_files,
        local_head_sha=local1.head_sha,
        local_snapshot_sha=snap2,
    )
    artifacts_a.write_text(task_a.id, 'context/local_diff.patch', local1.diff_text)
    mission_a.set_stage(task_a.id, status=TaskStatus.CONTEXT_READY, stage='review_ready')

    try:
        r1 = Run(
            task_id=task_a.id,
            backend='codex',
            round_index=1,
            review_revision=local1.snapshot_sha,
            status='completed',
            started_at=1.0,
            ended_at=2.0,
            review_result=ReviewResult(
                verdict=ReviewVerdict.CONCERNS,
                parse_mode='json',
                findings=[
                    ReviewFinding(
                        severity='critical',
                        category='sql-injection',
                        path='notes.py',
                        line=20,
                        summary='SQL injection in NoteStore.search',
                        detail='Interpolates kw into sqlite3.execute.',
                    )
                ],
                finding_count=1,
            ),
        )
        db_a.save_run(r1)
        f1 = FindingTracker.sync_round(db=db_a, task=task_a, run=r1)
        assert len(f1) == 1 and f1[0].line == 20

        # Blind Jury runs against snap2 where the same bug now lives at line 50
        jury_payload_snap2 = {
            'verdict': 'concerns',
            'summary': 'SQLi at line 50.',
            'findings': [
                {
                    'severity': 'high',
                    'category': 'security',
                    'path': 'notes.py',
                    'line': 50,
                    'title': 'NoteStore.search 存在 SQL 注入漏洞',
                    'detail': '将 kw 拼接到 sqlite3.execute。',
                }
            ],
        }
        adapters_a = {
            'codex': _StaticJuryAdapter('codex', jury_payload_snap2),
            'claude-code': _StaticJuryAdapter('claude-code', jury_payload_snap2),
        }
        exec_a = ExecutionService(
            db=db_a, mission=mission_a, adapters=adapters_a, worktrees=worktrees_a, artifacts=artifacts_a, contexts=contexts_a,
        )
        jury_a = BlindJuryService(
            db=db_a, mission=mission_a, worktrees=worktrees_a, artifacts=artifacts_a, contexts=contexts_a,
            adapters=adapters_a, execution=exec_a,
            detect_all_fn=lambda: [SimpleNamespace(name='codex'), SimpleNamespace(name='claude-code')],
        )
        res_jury = jury_a.run_jury_sync(task_a.id, falsify_disagreements=False, parallel=False)
        assert res_jury['ok'] is True
        after_jury = db_a.list_findings(task_a.id)
        assert len(after_jury) == 1
        assert after_jury[0].id == f1[0].id
        assert after_jury[0].line == 50
        assert after_jury[0].last_round == 2
        jury_evs = [ev for ev in db_a.list_events(task_a.id) if ev.kind == 'jury.completed']
        assert jury_evs[-1].payload.get('jury_round') == 2

        # Run 2 CLEAR on snap3 (fixed line 50) must diff snap2..snap3 -> LIKELY_FIXED!
        r2 = Run(
            task_id=task_a.id,
            backend='codex',
            round_index=2,
            review_revision=snap3,
            status='completed',
            started_at=10.0,
            ended_at=11.0,
            review_result=ReviewResult(verdict=ReviewVerdict.CLEAR, parse_mode='json', findings=[]),
        )
        db_a.save_run(r2)
        after_r2 = FindingTracker.sync_round(db=db_a, task=task_a, run=r2)
        assert len(after_r2) == 1
        assert after_r2[0].status == FindingStatus.LIKELY_FIXED
        assert after_r2[0].system_status == FindingStatus.LIKELY_FIXED
    finally:
        db_a.close()

    # --- Case B: Run1(snap1) -> Jury1(snap2, including legacy event without jury_round) -> Jury2 CLEAR(snap3) ---
    db_b = Database(str(tmp_path / 'mixed_b.db'))
    mission_b = MissionEngine(db_b)
    artifacts_b = ArtifactStore(str(tmp_path / 'rt_b'))
    worktrees_b = WorktreeManager(str(tmp_path / 'rt_b'), worktrees_root=str(tmp_path / 'wt_b'))
    contexts_b = ContextCompiler(artifacts_b)
    task_b = mission_b.create_task(
        title='Mixed Run->Jury1->Jury2',
        repo_path=str(git_repo),
        source_type='local_diff',
        backend='codex',
        pr_base_ref=local1.base_branch,
        review_paths=local1.changed_files,
        local_head_sha=local1.head_sha,
        local_snapshot_sha=snap2,
    )
    artifacts_b.write_text(task_b.id, 'context/local_diff.patch', local1.diff_text)
    mission_b.set_stage(task_b.id, status=TaskStatus.CONTEXT_READY, stage='review_ready')

    try:
        r1_b = Run(
            task_id=task_b.id,
            backend='codex',
            round_index=1,
            review_revision=local1.snapshot_sha,
            status='completed',
            started_at=1.0,
            ended_at=2.0,
            review_result=ReviewResult(
                verdict=ReviewVerdict.CONCERNS,
                parse_mode='json',
                findings=[
                    ReviewFinding(
                        severity='critical',
                        category='sql-injection',
                        path='notes.py',
                        line=20,
                        summary='SQL injection in NoteStore.search',
                        detail='Interpolates kw into sqlite3.execute.',
                    )
                ],
                finding_count=1,
            ),
        )
        db_b.save_run(r1_b)
        FindingTracker.sync_round(db=db_b, task=task_b, run=r1_b)

        # Simulate Jury1 shifting finding to line 50 at snap2 AND a legacy jury.completed event without jury_round
        shifted_rf = ReviewFinding(
            severity='high',
            category='security',
            path='notes.py',
            line=50,
            summary='NoteStore.search 存在 SQL 注入漏洞',
            detail='将 kw 拼接到 sqlite3.execute。',
        )
        FindingTracker.sync_jury_findings(
            db=db_b,
            task=task_b,
            incoming_list=[shifted_rf],
            review_revision=snap2,
            reconcile_absent=True,
        )
        mission_b.append_event(
            task_id=task_b.id,
            kind='jury.completed',
            payload={'jury_id': 'legacy-j1', 'jurors': ['codex', 'claude-code'], 'review_revision': snap2},
        )

        # Jury2 runs CLEAR on snap3 (line 50 fixed) -> must diff snap2..snap3 (NOT snap1..snap3) -> LIKELY_FIXED!
        mission_b.update_task(task_b.id, local_snapshot_sha=snap3)
        clear_payload = {'verdict': 'clear', 'summary': 'All clean.', 'findings': []}
        adapters_b = {
            'codex': _StaticJuryAdapter('codex', clear_payload),
            'claude-code': _StaticJuryAdapter('claude-code', clear_payload),
        }
        exec_b = ExecutionService(
            db=db_b, mission=mission_b, adapters=adapters_b, worktrees=worktrees_b, artifacts=artifacts_b, contexts=contexts_b,
        )
        jury_b = BlindJuryService(
            db=db_b, mission=mission_b, worktrees=worktrees_b, artifacts=artifacts_b, contexts=contexts_b,
            adapters=adapters_b, execution=exec_b,
            detect_all_fn=lambda: [SimpleNamespace(name='codex'), SimpleNamespace(name='claude-code')],
        )
        res_j2 = jury_b.run_jury_sync(task_b.id, falsify_disagreements=False, parallel=False)
        assert res_j2['ok'] is True
        after_j2 = db_b.list_findings(task_b.id)
        assert len(after_j2) == 1
        assert after_j2[0].status == FindingStatus.LIKELY_FIXED
        assert after_j2[0].system_status == FindingStatus.LIKELY_FIXED
    finally:
        db_b.close()


def test_describe_finding_preserves_line_number_and_file_path_aliases():
    dict_finding = {
        'severity': 'high',
        'file_path': 'src/app.py',
        'line_number': 240,
        'category': 'security',
        'summary': 'Unvalidated user input',
    }
    desc = describe_finding(dict_finding)
    assert desc.path == 'src/app.py'
    assert desc.line == 240

    # Distant line_number dict MUST NOT falsely merge with line=12 on same_snapshot=True
    tracked_line_12 = TrackedFinding(
        task_id='t1',
        fingerprint='fp-12',
        category='security',
        severity='high',
        path='src/app.py',
        line=12,
        title='Unvalidated user input',
        status=FindingStatus.DISMISSED,
    )
    assert score_finding_pair(dict_finding, tracked_line_12, same_snapshot=True).matched is False
    # And PR comment must not attach line 12's dismissed status to line 240's finding
    comment = render_review_comment(
        {'verdict': 'concerns', 'findings': [dict_finding], 'summary': 'Found issue'},
        tracked_findings=[tracked_line_12],
    )
    assert 'dismissed' not in comment


# ---------------------------------------------------------------------------
# 8. Gap (e-2): .amcignore suppression & SARIF/PR comment fingerprint stability
# ---------------------------------------------------------------------------


def test_amcignore_suppression_survives_agent_and_language_switch(git_repo: Path, tmp_path: Path, isolated_config):
    db = Database(str(tmp_path / 'suppress.db'))
    mission = MissionEngine(db)
    task = mission.create_task(title='Suppression stability', repo_path=str(git_repo), backend='codex')
    try:
        # Round 1 (Codex EN)
        r1_rf = ReviewFinding(
            severity='critical',
            category='sql-injection',
            path='notes.py',
            line=20,
            summary='SQL injection in NoteStore.search',
            detail='Interpolates kw into sqlite3.execute.',
        )
        r1 = Run(
            task_id=task.id,
            backend='codex',
            round_index=1,
            status='completed',
            started_at=1.0,
            ended_at=2.0,
            review_result=ReviewResult(verdict=ReviewVerdict.CONCERNS, parse_mode='json', findings=[r1_rf]),
        )
        db.save_run(r1)
        f1 = FindingTracker.sync_round(db=db, task=task, run=r1)
        round1_fp = f1[0].fingerprint

        # User suppresses the Round 1 fingerprint in `.amcignore`.
        (git_repo / '.amcignore').write_text(f'fp:{round1_fp} # accepted legacy query\n', encoding='utf-8')
        rules = load_suppression_rules(str(git_repo))

        # Round 2 (Claude Code zh-CN, category drift + shifted line)
        r2_rf = ReviewFinding(
            severity='high',
            category='security',
            path='notes.py',
            line=28,
            summary='NoteStore.search 存在 SQL 注入风险',
            detail='请对 sqlite3.execute 使用参数化查询。',
        )
        r2 = Run(
            task_id=task.id,
            backend='claude-code',
            round_index=2,
            status='completed',
            started_at=3.0,
            ended_at=4.0,
            review_result=ReviewResult(verdict=ReviewVerdict.CONCERNS, parse_mode='json', findings=[r2_rf]),
        )
        db.save_run(r2)
        f2 = FindingTracker.sync_round(db=db, task=task, run=r2)
        assert len(f2) == 1
        assert f2[0].fingerprint == round1_fp

        # Persisted fingerprint matches `.amcignore` fp:<round1_fp> -> gate passes!
        ev_persisted = evaluate_policy(f2, fail_on='high', suppression_rules=rules)
        assert ev_persisted.gate_passed is True
        assert ev_persisted.suppressed_findings[0]['fingerprint'] == round1_fp
        assert ev_persisted.suppressed_findings[0]['reason'] == 'accepted legacy query'

        # Recomputed Round 2 fingerprint fallback ALSO works if a user suppresses the new wording!
        round2_recomputed_fp = compute_fingerprint(f2[0].path, f2[0].category, f2[0].title)
        assert round2_recomputed_fp != round1_fp
        (git_repo / '.amcignore').write_text(f'fp:{round2_recomputed_fp} # new wording fp\n', encoding='utf-8')
        rules_r2 = load_suppression_rules(str(git_repo))
        ev_fallback = evaluate_policy(f2, fail_on='high', suppression_rules=rules_r2)
        assert ev_fallback.gate_passed is True
        assert ev_fallback.suppressed_findings[0]['reason'] == 'new wording fp'

        # SARIF & PR comment recover the persisted Round 1 fingerprint and tracked status
        # even when report.findings contains raw Round 2 ReviewFindings without a fingerprint field.
        report = ReviewReport(
            task_id=task.id,
            verdict=ReviewVerdict.CONCERNS,
            passed=False,
            findings=[r2_rf],
            finding_count=1,
            policy=ev_persisted.to_dict(),
        )
        sarif = report_to_sarif(report, tracked_findings=f2)
        sarif_res = sarif['runs'][0]['results'][0]
        assert sarif_res['partialFingerprints']['amcFingerprint/v1'] == round1_fp

        comment = render_review_comment(report, tracked_findings=f2)
        assert '| persistent |' in comment
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 9. Deterministic Cross-Agent / Cross-Language Corpus Benchmark
# ---------------------------------------------------------------------------


_POSITIVE_CORPUS: list[tuple[str, ReviewFinding, ReviewFinding, DiffRevisionState | None]] = [
    (
        'codex_en_vs_claude_zh_sqli_shifted_8_lines',
        ReviewFinding(
            severity='critical', category='sql-injection', path='notes.py', line=20,
            summary='SQL injection in NoteStore.search',
            detail='Interpolates keyword directly into sqlite3.execute.',
        ),
        ReviewFinding(
            severity='high', category='security', path='notes.py', line=28,
            summary='NoteStore.search 存在 SQL 注入漏洞',
            detail='用户输入直接拼接后传给 sqlite3.execute。',
        ),
        None,
    ),
    (
        'paraphrased_concurrency_codex_vs_claude',
        ReviewFinding(
            severity='high', category='race-condition', path='core/scheduler.py', line=50,
            summary='Concurrent map access without mutex in dispatch_jobs',
            detail='active_slots mutated concurrently without slot_lock.',
        ),
        ReviewFinding(
            severity='medium', category='deadlock', path='core/scheduler.py', line=58,
            summary='Missing lock causes data race on scheduler active_slots',
            detail='dispatch_jobs accesses active_slots without acquiring slot_lock.',
        ),
        None,
    ),
    (
        'null_deref_en_vs_zh_synonym_and_adjacent_severity',
        ReviewFinding(
            severity='high', category='null-deref', path='api/users.py', line=112,
            summary='None dereference in load_profile when user_record is missing',
            detail='load_profile reads user_record.email without null check.',
        ),
        ReviewFinding(
            severity='medium', category='null-check', path='api/users.py', line=118,
            summary='load_profile 未判空导致 user_record.email 空指针异常',
            detail='未检查 user_record 是否为 None。',
        ),
        None,
    ),
    (
        'resource_leak_fd_vs_memory_synonym_shifted_10_lines',
        ReviewFinding(
            severity='medium', category='resource-leak', path='io/reader.py', line=30,
            summary='File handle leak in read_manifest',
            detail='open_manifest never closes stream on JSONDecodeError.',
        ),
        ReviewFinding(
            severity='low', category='fd-leak', path='io/reader.py', line=40,
            summary='read_manifest 异常路径未关闭文件句柄',
            detail='open_manifest 缺少 context manager 导致句柄泄漏。',
        ),
        None,
    ),
    (
        'auth_route_anchor_en_vs_zh',
        ReviewFinding(
            severity='critical', category='auth', path='api/routes_tasks.py', line=95,
            summary='Missing authorization check on DELETE /api/tasks/{id}',
            detail='Any authenticated user can delete another tenant task.',
        ),
        ReviewFinding(
            severity='high', category='access-control', path='api/routes_tasks.py', line=101,
            summary='DELETE /api/tasks 接口缺少越权校验',
            detail='未校验当前用户是否有权删除目标任务。',
        ),
        None,
    ),
    (
        'xss_en_vs_zh_camelcase_symbol',
        ReviewFinding(
            severity='high', category='xss', path='web/render.ts', line=64,
            summary='DOM XSS via innerHTML in renderCommentCard',
            detail='renderCommentCard writes unsanitized markdown into innerHTML.',
        ),
        ReviewFinding(
            severity='high', category='cross-site-scripting', path='web/render.ts', line=70,
            summary='renderCommentCard 使用 innerHTML 存在跨站脚本注入',
            detail='未转义用户评论直接写入 innerHTML。',
        ),
        None,
    ),
    (
        'path_traversal_zip_slip_synonym',
        ReviewFinding(
            severity='critical', category='path-traversal', path='pkg/extract.go', line=44,
            summary='Zip Slip path traversal in extractArchive',
            detail='filepath.Join in extractArchive allows ../ escape.',
        ),
        ReviewFinding(
            severity='high', category='directory-traversal', path='pkg/extract.go', line=49,
            summary='extractArchive 解压存在目录穿越漏洞',
            detail='filepath.Join 未校验目标路径是否逃逸根目录。',
        ),
        None,
    ),
    (
        'command_injection_rce_synonym',
        ReviewFinding(
            severity='critical', category='command-injection', path='runner/exec.py', line=71,
            summary='OS command injection in run_hook via subprocess.Popen',
            detail='Passing shell=True with unescaped branch_name to subprocess.Popen.',
        ),
        ReviewFinding(
            severity='critical', category='rce', path='runner/exec.py', line=75,
            summary='run_hook 调用 subprocess.Popen 存在命令注入风险',
            detail='使用 shell=True 拼接 branch_name 可能导致任意命令执行。',
        ),
        None,
    ),
    (
        'error_handling_vs_exception_handling_go',
        ReviewFinding(
            severity='medium', category='error-handling', path='pkg/txn/commit.go', line=120,
            summary='Swallowed error in CommitBatch hides partial write failure',
            detail='flushWal error in CommitBatch is discarded.',
        ),
        ReviewFinding(
            severity='high', category='exception-handling', path='pkg/txn/commit.go', line=126,
            summary='CommitBatch 忽略 flushWal 返回的错误导致静默失败',
            detail='吞掉 flushWal 错误会导致数据不一致。',
        ),
        None,
    ),
    (
        'performance_n_plus_one_synonym',
        ReviewFinding(
            severity='medium', category='perf', path='services/feed.py', line=88,
            summary='N+1 query in list_task_summaries',
            detail='Calls fetch_attestations inside a loop over all tasks.',
        ),
        ReviewFinding(
            severity='low', category='n-plus-one', path='services/feed.py', line=94,
            summary='list_task_summaries 循环调用 fetch_attestations 存在 N+1 慢查询',
            detail='建议批量预加载 attestations。',
        ),
        None,
    ),
    (
        'non_matching_categories_overcome_by_strong_multi_symbol_agreement',
        ReviewFinding(
            severity='high', category='error-handling', path='core/db.py', line=210,
            summary='acquire_lease ignores sqlite3.OperationalError and leaks self._lock',
            detail='In acquire_lease, sqlite3.OperationalError skips self._lock.release().',
        ),
        ReviewFinding(
            severity='medium', category='concurrency', path='core/db.py', line=212,
            summary='Deadlock in acquire_lease when self._lock is not released on sqlite3.OperationalError',
            detail='acquire_lease leaves self._lock acquired after exception.',
        ),
        None,
    ),
    (
        'renamed_file_hunk_shift_and_category_drift',
        ReviewFinding(
            severity='critical', category='sql-injection', path='legacy/notes.py', line=20,
            summary='SQL injection in NoteStore.search',
            detail='Interpolates kw into sqlite3.execute.',
        ),
        ReviewFinding(
            severity='high', category='sqli', path='storage/notes.py', line=36,
            summary='NoteStore.search 参数化缺失导致 SQL 注入',
            detail='sqlite3.execute 直接执行拼接 SQL。',
        ),
        DiffRevisionState(
            modified_files={'legacy/notes.py', 'storage/notes.py'},
            deleted_files=set(),
            renames={'legacy/notes.py': 'storage/notes.py'},
            hunks_by_path={'legacy/notes.py': [(1, 0, 1, 15)], 'storage/notes.py': [(1, 0, 1, 15)]},
            ranges_complete=True,
        ),
    ),
]

_NEGATIVE_CORPUS: list[tuple[str, ReviewFinding, ReviewFinding]] = [
    (
        'sqli_vs_resource_leak_4_lines_apart',
        ReviewFinding(
            severity='high', category='sql-injection', path='db.py', line=10,
            summary='SQL injection in build_query', detail='Interpolates user filter.',
        ),
        ReviewFinding(
            severity='high', category='resource-leak', path='db.py', line=14,
            summary='Connection leak in open_conn', detail='open_conn never closes handle.',
        ),
    ),
    (
        'sqli_vs_credentials_in_generic_security_4_lines_apart',
        ReviewFinding(
            severity='high', category='security', path='app.py', line=10,
            summary='SQL injection in query builder',
        ),
        ReviewFinding(
            severity='high', category='security', path='app.py', line=14,
            summary='Credentials exposed in error log',
        ),
    ),
    (
        'same_function_same_line_conflicting_specific_categories',
        ReviewFinding(
            severity='critical', category='sql-injection', path='accounts.py', line=11,
            summary='SQL injection in get_user',
        ),
        ReviewFinding(
            severity='critical', category='resource-leak', path='accounts.py', line=11,
            summary='Connection leak in get_user',
        ),
    ),
    (
        'same_function_different_callees_generic_bug',
        ReviewFinding(
            severity='high', category='bug', path='api.py', line=40,
            summary='Null dereference in handle_request when calling parse_header',
        ),
        ReviewFinding(
            severity='high', category='bug', path='api.py', line=45,
            summary='Unclosed socket in handle_request when calling open_socket',
        ),
    ),
    (
        'empty_categories_unrelated_titles_3_lines_apart',
        ReviewFinding(
            severity='high', category='', path='worker.py', line=10,
            summary='Retry counter never resets after success',
        ),
        ReviewFinding(
            severity='high', category='', path='worker.py', line=13,
            summary='Log message drops request header',
        ),
    ),
    (
        'different_files_identical_titles',
        ReviewFinding(
            severity='high', category='sql-injection', path='a/notes.py', line=20,
            summary='SQL injection in NoteStore.search',
        ),
        ReviewFinding(
            severity='high', category='sql-injection', path='b/notes.py', line=20,
            summary='SQL injection in NoteStore.search',
        ),
    ),
    (
        'two_distinct_sqli_different_functions_10_lines_apart',
        ReviewFinding(
            severity='high', category='sql-injection', path='repo.py', line=10,
            summary='SQL injection in build_query',
        ),
        ReviewFinding(
            severity='high', category='sql-injection', path='repo.py', line=20,
            summary='SQL injection in delete_note',
        ),
    ),
    (
        'auth_vs_perf_in_same_file_6_lines_apart',
        ReviewFinding(
            severity='high', category='auth', path='routes.py', line=50,
            summary='Missing permission check on POST /api/export',
        ),
        ReviewFinding(
            severity='high', category='performance', path='routes.py', line=56,
            summary='Unbounded query in list_exports causes OOM',
        ),
    ),
    (
        'xss_vs_path_traversal_same_severity_5_lines_apart',
        ReviewFinding(
            severity='critical', category='xss', path='web/upload.ts', line=30,
            summary='Stored XSS when rendering filename in previewPane',
        ),
        ReviewFinding(
            severity='critical', category='path-traversal', path='web/upload.ts', line=35,
            summary='Directory traversal in saveUploadTarget allows ../ overwrite',
        ),
    ),
    (
        'null_deref_vs_concurrency_same_file_7_lines_apart',
        ReviewFinding(
            severity='medium', category='null-deref', path='cache.go', line=80,
            summary='Nil pointer dereference in lookupEntry',
        ),
        ReviewFinding(
            severity='medium', category='concurrency', path='cache.go', line=87,
            summary='Data race updating evictionQueue in pruneOld',
        ),
    ),
    (
        'single_dotted_method_conflicting_categories',
        ReviewFinding(
            severity='high', category='sql-injection', path='notes.py', line=20,
            summary='SQL injection in NoteStore.search',
        ),
        ReviewFinding(
            severity='high', category='resource-leak', path='notes.py', line=22,
            summary='Cursor leak in NoteStore.search',
        ),
    ),
]


def test_deterministic_cross_agent_benchmark_precision_recall_and_zero_duplicates(tmp_path):
    """Curated benchmark asserting precision == 1.0, recall >= 0.9, duplicate_rate == 0.0."""
    # 1. Pairwise precision & recall on the unified kernel
    tp = 0
    fn = 0
    for name, round1_f, round2_f, diff_state in _POSITIVE_CORPUS:
        res = score_finding_pair(round2_f, round1_f, diff_state=diff_state, same_snapshot=False)
        if res.matched:
            tp += 1
        else:
            fn += 1
            pytest.fail(f'Positive pair missed ({name}): {res}')

    fp = 0
    tn = 0
    for name, fa, fb in _NEGATIVE_CORPUS:
        res = score_finding_pair(fb, fa, same_snapshot=False)
        if res.matched:
            fp += 1
            pytest.fail(f'Negative pair falsely merged ({name}): {res}')
        else:
            tn += 1

    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    assert precision == 1.0, f'precision={precision:.3f} (tp={tp}, fp={fp})'
    assert recall >= 0.9, f'recall={recall:.3f} (tp={tp}, fn={fn})'

    # 2. Same-snapshot Blind Jury corpus check (non-renamed pairs + distant same-snapshot negative)
    jury_tp = sum(
        1
        for _name, r1, r2, diff_state in _POSITIVE_CORPUS
        if diff_state is None and jury_findings_match(r1, r2)
    )
    jury_pos_total = sum(1 for _name, _r1, _r2, diff_state in _POSITIVE_CORPUS if diff_state is None)
    jury_fp = sum(1 for _name, fa, fb in _NEGATIVE_CORPUS if jury_findings_match(fa, fb))
    # Plus distant identical title on same snapshot MUST NOT merge
    distant_a = ReviewFinding(severity='medium', category='security', path='app.py', line=12, summary='Unvalidated user input')
    distant_b = ReviewFinding(severity='medium', category='security', path='app.py', line=240, summary='Unvalidated user input')
    assert jury_findings_match(distant_a, distant_b) is False
    assert jury_fp == 0
    assert (jury_tp / jury_pos_total) >= 0.9

    # 3. End-to-end SQLite FindingTracker multi-round duplicate rate == 0.0
    #    on all non-renamed cross-agent positive pairs simultaneously!
    non_renamed = [(n, r1, r2) for n, r1, r2, diff_state in _POSITIVE_CORPUS if diff_state is None]
    db = Database(str(tmp_path / 'bench.db'))
    mission = MissionEngine(db)
    task = mission.create_task(title='Benchmark task', repo_path=str(tmp_path), backend='codex')
    try:
        run1 = Run(
            task_id=task.id,
            backend='codex',
            round_index=1,
            status='completed',
            started_at=1.0,
            ended_at=2.0,
            review_result=ReviewResult(
                verdict=ReviewVerdict.CONCERNS,
                parse_mode='json',
                findings=[r1 for _n, r1, _r2 in non_renamed],
                finding_count=len(non_renamed),
            ),
        )
        run2 = Run(
            task_id=task.id,
            backend='claude-code',
            round_index=2,
            status='completed',
            started_at=3.0,
            ended_at=4.0,
            review_result=ReviewResult(
                verdict=ReviewVerdict.CONCERNS,
                parse_mode='json',
                findings=[r2 for _n, _r1, r2 in reversed(non_renamed)],  # reversed order!
                finding_count=len(non_renamed),
            ),
        )
        db.save_run(run1)
        db.save_run(run2)
        f1 = FindingTracker.sync_round(db=db, task=task, run=run1)
        f2 = FindingTracker.sync_round(db=db, task=task, run=run2)

        expected_unique = len(non_renamed)
        duplicates = len(f2) - expected_unique
        duplicate_rate = duplicates / expected_unique
        assert len(f1) == expected_unique
        assert duplicate_rate == 0.0, f'expected 0 duplicates, got {duplicates} (total rows={len(f2)})'
        assert {f.id for f in f2} == {f.id for f in f1}
        assert all(f.status == FindingStatus.PERSISTENT for f in f2)
        assert all(f.first_round == 1 and f.last_round == 2 for f in f2)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 10. Pure-Chinese (Zero-ASCII) CJK Tokenization, Blind Jury & Cross-Round Suite
# ---------------------------------------------------------------------------


def _assert_zero_ascii_alnum(finding: ReviewFinding, label: str) -> None:
    for field_name, text in (('summary', finding.summary), ('detail', finding.detail)):
        assert not any(ch.isascii() and ch.isalnum() for ch in text), (
            f'Expected zero ASCII tokens in {label}.{field_name}, got: {text!r}'
        )


def test_pure_cjk_tokenization_strips_review_stopwords_and_normalizes_variants():
    # Stopwords and stopword-bridge bigrams are scrubbed cleanly.
    toks_a = extract_content_tokens('此处代码逻辑存在问题可能导致缓存失效')
    toks_b = extract_content_tokens('此处代码逻辑存在问题可能导致日志丢失')
    for stop in ('存在', '问题', '导致', '可能', '需要', '代码', '文件', '逻辑', '处理', '在问', '题可', '能导', '码逻'):
        assert stop not in toks_a
        assert stop not in toks_b
    assert toks_a & toks_b == set()
    assert {'缓存', '失效'}.issubset(toks_a)
    assert {'日志', '丢失'}.issubset(toks_b)

    # 3-char CJK runs emit consistent 2-char bigrams so they intersect with longer runs.
    assert {'空指', '指针'}.issubset(extract_content_tokens('空指针 崩溃'))
    assert {'空指', '指针'}.issubset(extract_content_tokens('空指针异常导致崩溃'))

    # Orthographic variant normalization: 泄露 -> 泄漏.
    assert '泄漏' in extract_content_tokens('数据库连接打开后没有关闭引起句柄泄露')
    assert '泄漏' in extract_content_tokens('未释放数据库连接导致资源泄漏')


_PURE_CJK_POSITIVE_CORPUS: list[tuple[str, ReviewFinding, ReviewFinding]] = [
    (
        'db_connection_resource_leak_generic_bug',
        ReviewFinding(
            severity='high', category='bug', path='db.py', line=20,
            summary='未释放数据库连接导致资源泄漏',
            detail='异常路径返回前没有释放数据库连接。',
        ),
        ReviewFinding(
            severity='high', category='bug', path='db.py', line=24,
            summary='数据库连接打开后没有关闭引起句柄泄露',
            detail='发生错误时未关闭数据库连接。',
        ),
    ),
    (
        'db_connection_resource_leak_empty_cat_adj_sev_8_lines',
        ReviewFinding(
            severity='high', category='', path='db.py', line=20,
            summary='未释放数据库连接导致资源泄漏',
            detail='异常分支返回前忘记释放连接。',
        ),
        ReviewFinding(
            severity='medium', category='', path='db.py', line=28,
            summary='数据库连接打开后没有关闭引起句柄泄露',
            detail='长时间运行会耗尽数据库连接句柄。',
        ),
    ),
    (
        'order_rollback_state_integrity_empty_cat',
        ReviewFinding(
            severity='high', category='', path='order.py', line=40,
            summary='余额扣减失败后未回滚订单状态',
            detail='扣款失败时订单依然停留在已支付状态。',
        ),
        ReviewFinding(
            severity='high', category='', path='order.py', line=43,
            summary='扣款异常时订单状态没有回滚导致账实不符',
            detail='余额扣减返回失败后订单保持已支付状态。',
        ),
    ),
    (
        'token_expiry_business_logic_without_defect_cues',
        ReviewFinding(
            severity='medium', category='logic', path='auth.py', line=50,
            summary='令牌过期时间计算错误导致提前失效',
            detail='将毫秒时间戳误当作秒参与过期时间比较。',
        ),
        ReviewFinding(
            severity='medium', category='bug', path='auth.py', line=53,
            summary='错误使用毫秒时间戳比较引起令牌提前过期',
            detail='计算令牌有效期时单位换算失误，会话提前失效。',
        ),
    ),
    (
        'cache_invalidation_detail_anchored_without_defect_cues',
        ReviewFinding(
            severity='medium', category='', path='profile.py', line=60,
            summary='缓存失效后未及时刷新过期条目',
            detail='用户修改头像后旧缓存条目长期残留未清理，导致展示旧头像。',
        ),
        ReviewFinding(
            severity='medium', category='', path='profile.py', line=65,
            summary='修改用户头像时遗漏清理旧缓存',
            detail='缓存条目未能同步刷新，用户继续读取到过期头像。',
        ),
    ),
    (
        'concurrency_shared_cache_generic_categories',
        ReviewFinding(
            severity='high', category='bug', path='cache.py', line=80,
            summary='多协程同时修改共享缓存映射存在数据竞争',
            detail='更新全局缓存字典时未加互斥锁保护。',
        ),
        ReviewFinding(
            severity='medium', category='reliability', path='cache.py', line=86,
            summary='并发读写全局缓存缺少互斥锁保护引发竞态',
            detail='多个请求同时修改共享缓存时未上锁。',
        ),
    ),
    (
        'auth_idor_order_delete',
        ReviewFinding(
            severity='critical', category='security', path='orders.py', line=95,
            summary='删除订单接口缺少权限校验允许越权操作',
            detail='未验证当前登录用户是否为订单归属人即可直接删除他人订单。',
        ),
        ReviewFinding(
            severity='high', category='', path='orders.py', line=100,
            summary='订单删除功能未检查用户归属导致越权漏洞',
            detail='普通用户可通过传入他人订单编号绕过访问控制完成删除。',
        ),
    ),
    (
        'path_traversal_archive_extract',
        ReviewFinding(
            severity='critical', category='security', path='archive.py', line=30,
            summary='压缩包解压未校验文件路径存在目录穿越风险',
            detail='攻击者可构造包含上级目录跳转的文件名覆盖系统任意文件。',
        ),
        ReviewFinding(
            severity='high', category='correctness', path='archive.py', line=34,
            summary='解压归档文件时缺少路径边界检查导致路径遍历',
            detail='未限制解压目标路径在根目录范围内，可能写入越界文件。',
        ),
    ),
    (
        'null_deref_empty_query_result',
        ReviewFinding(
            severity='high', category='', path='users.py', line=50,
            summary='查询结果为空时直接访问属性引发空指针崩溃',
            detail='未判断查询返回值是否为空就直接读取用户邮箱。',
        ),
        ReviewFinding(
            severity='high', category='', path='users.py', line=54,
            summary='缺少空值检查直接解引用查询返回结果',
            detail='记录不存在返回空值后直接读取属性会导致崩溃。',
        ),
    ),
    (
        'missing_line_on_one_juror_pure_cjk',
        ReviewFinding(
            severity='high', category='bug', path='db.py', line=20,
            summary='未释放数据库连接导致资源泄漏',
            detail='异常路径返回前没有释放数据库连接。',
        ),
        ReviewFinding(
            severity='high', category='bug', path='db.py', line=None,
            summary='数据库连接打开后没有关闭引起句柄泄露',
            detail='发生错误时未关闭数据库连接。',
        ),
    ),
]

_PURE_CJK_NEGATIVE_CORPUS: list[tuple[str, ReviewFinding, ReviewFinding]] = [
    (
        'distinct_bugs_4_lines_apart_heavy_stopwords_same_generic_cat',
        ReviewFinding(
            severity='high', category='bug', path='app.py', line=20,
            summary='此处代码逻辑存在问题可能导致缓存失效',
            detail='文件处理过程中存在潜在问题，需要检查相关代码逻辑。',
        ),
        ReviewFinding(
            severity='high', category='bug', path='app.py', line=24,
            summary='此处代码逻辑存在问题可能导致日志丢失',
            detail='文件处理逻辑存在问题，可能需要优化代码实现。',
        ),
    ),
    (
        'distinct_bugs_4_lines_apart_empty_cat_stopwords',
        ReviewFinding(
            severity='high', category='', path='app.py', line=20,
            summary='文件处理逻辑存在问题可能导致连接超时',
        ),
        ReviewFinding(
            severity='high', category='', path='app.py', line=24,
            summary='文件处理逻辑存在问题可能导致权限错误',
        ),
    ),
    (
        'distinct_bugs_4_lines_apart_security_auth_vs_secrets',
        ReviewFinding(
            severity='high', category='security', path='app.py', line=20,
            summary='未校验用户身份导致越权访问订单',
        ),
        ReviewFinding(
            severity='high', category='security', path='app.py', line=24,
            summary='错误日志中直接打印明文密钥造成敏感信息泄露',
        ),
    ),
    (
        'distinct_bugs_4_lines_apart_shared_db_conn_noun_only',
        ReviewFinding(
            severity='high', category='bug', path='db.py', line=20,
            summary='数据库连接超时时间设置过短导致频繁断开',
        ),
        ReviewFinding(
            severity='high', category='bug', path='db.py', line=24,
            summary='数据库连接池最大数量配置过大占用内存',
        ),
    ),
    (
        'distinct_bugs_4_lines_apart_shared_order_user_nouns',
        ReviewFinding(
            severity='high', category='bug', path='order.py', line=20,
            summary='创建订单时未校验用户余额',
            detail='用户余额不足时仍创建订单记录。',
        ),
        ReviewFinding(
            severity='high', category='bug', path='order.py', line=24,
            summary='取消订单后未退还用户积分',
            detail='订单取消流程遗漏更新用户账户积分。',
        ),
    ),
    (
        'distinct_bugs_4_lines_apart_sqli_vs_resource_leak_empty_cat',
        ReviewFinding(
            severity='high', category='', path='db.py', line=10,
            summary='拼接查询语句存在注入风险',
        ),
        ReviewFinding(
            severity='high', category='', path='db.py', line=14,
            summary='未关闭游标导致连接泄漏',
        ),
    ),
    (
        'distinct_bugs_4_lines_apart_pure_stopwords_only',
        ReviewFinding(
            severity='high', category='bug', path='app.py', line=10,
            summary='代码逻辑存在潜在问题需要处理',
        ),
        ReviewFinding(
            severity='high', category='bug', path='app.py', line=14,
            summary='文件处理逻辑存在问题需要检查',
        ),
    ),
    (
        'distinct_bugs_4_lines_apart_three_shared_domain_nouns_different_defects',
        ReviewFinding(
            severity='high', category='bug', path='order.py', line=20,
            summary='创建订单未记录用户下单时间',
            detail='系统保存订单时未写入用户创建时间戳，影响对账。',
        ),
        ReviewFinding(
            severity='high', category='bug', path='order.py', line=24,
            summary='查询订单未校验用户超时时间',
            detail='拉取订单列表时未判断用户会话超时时间，可能展示过期记录。',
        ),
    ),
    (
        'distinct_bugs_4_lines_apart_four_shared_nouns_conflicting_families',
        ReviewFinding(
            severity='high', category='bug', path='db.py', line=20,
            summary='查询用户订单数据库连接直接拼接语句存在注入',
            detail='用户订单查询未参数化导致语句注入。',
        ),
        ReviewFinding(
            severity='high', category='bug', path='db.py', line=24,
            summary='查询用户订单数据库连接打开后未释放引发泄漏',
            detail='用户订单查询异常分支忘记关闭数据库连接。',
        ),
    ),
]


def test_pure_cjk_positive_blind_jury_consensus_and_cross_round_matching():
    empty_diff = DiffRevisionState(set(), set(), {}, {}, True)
    store = object.__new__(ReviewHistoryStore)
    for name, fa, fb in _PURE_CJK_POSITIVE_CORPUS:
        _assert_zero_ascii_alnum(fa, f'{name}.a')
        _assert_zero_ascii_alnum(fb, f'{name}.b')

        res_jury = score_finding_pair(fb, fa, same_snapshot=True)
        res_xround = score_finding_pair(fb, fa, diff_state=empty_diff, same_snapshot=False)
        assert res_jury.matched is True, f'Pure-CJK Blind Jury missed ({name}): {res_jury}'
        assert res_xround.matched is True, f'Pure-CJK cross-round missed ({name}): {res_xround}'
        assert jury_findings_match(fa, fb) is True

        merged = merge_jury_findings('codex', [fa], 'claude-code', [fb])
        assert len(merged) == 1, f'Expected 2/2 consensus merge for {name}, got {len(merged)}'
        _canonical, jurors = merged[0]
        assert set(jurors) == {'codex', 'claude-code'}

        assert FindingTracker._match_score(fb, _tracked_from_rf(fa), empty_diff) >= MATCH_THRESHOLD
        cmp = store.compare_findings([_stored_from_rf(fb)], previous_findings=[_stored_from_rf(fa)])
        assert len(cmp['persistent']) == 1 and len(cmp['new']) == 0


def test_pure_cjk_negative_anti_false_merge_blind_jury_and_cross_round():
    empty_diff = DiffRevisionState(set(), set(), {}, {}, True)
    store = object.__new__(ReviewHistoryStore)
    for name, fa, fb in _PURE_CJK_NEGATIVE_CORPUS:
        _assert_zero_ascii_alnum(fa, f'{name}.a')
        _assert_zero_ascii_alnum(fb, f'{name}.b')

        res_jury = score_finding_pair(fb, fa, same_snapshot=True)
        res_xround = score_finding_pair(fb, fa, diff_state=empty_diff, same_snapshot=False)
        assert res_jury.matched is False, f'Pure-CJK Blind Jury false merge ({name}): {res_jury}'
        assert res_xround.matched is False, f'Pure-CJK cross-round false merge ({name}): {res_xround}'
        assert jury_findings_match(fa, fb) is False

        merged = merge_jury_findings('codex', [fa], 'claude-code', [fb])
        assert len(merged) == 2, f'Expected 2 distinct findings for {name}, got {len(merged)}'
        assert all(len(jurors) == 1 for _finding, jurors in merged)

        assert FindingTracker._match_score(fb, _tracked_from_rf(fa), empty_diff) == 0.0
        cmp = store.compare_findings([_stored_from_rf(fb)], previous_findings=[_stored_from_rf(fa)])
        assert len(cmp['persistent']) == 0 and len(cmp['new']) == 1 and len(cmp['unverified']) == 1


def test_pure_cjk_shifted_line_cross_round_tracks_while_same_snapshot_rejects(tmp_path):
    r1_finding = ReviewFinding(
        severity='high', category='bug', path='db.py', line=20,
        summary='未释放数据库连接导致资源泄漏',
        detail='异常路径返回前没有释放数据库连接。',
    )
    r2_finding = ReviewFinding(
        severity='high', category='bug', path='db.py', line=55,
        summary='数据库连接打开后没有关闭引起句柄泄露',
        detail='发生错误时未关闭数据库连接。',
    )
    _assert_zero_ascii_alnum(r1_finding, 'shifted.r1')
    _assert_zero_ascii_alnum(r2_finding, 'shifted.r2')

    # On the exact same snapshot, 35 lines apart must NEVER merge.
    jury_res = score_finding_pair(r2_finding, r1_finding, same_snapshot=True)
    assert jury_res.matched is False
    assert jury_res.reason == 'same_snapshot_distant_lines'

    # Across rounds without diff hunks, pure-CJK semantic rescue preserves identity with 0 duplicates.
    xround_res = score_finding_pair(r2_finding, r1_finding, same_snapshot=False)
    assert xround_res.matched is True

    db = Database(str(tmp_path / 'pure_cjk_xround.db'))
    mission = MissionEngine(db)
    task = mission.create_task(title='纯中文跨轮追踪', repo_path=str(tmp_path), backend='codex')
    try:
        run1 = Run(
            task_id=task.id,
            backend='codex',
            round_index=1,
            status='completed',
            started_at=1.0,
            ended_at=2.0,
            review_result=ReviewResult(verdict=ReviewVerdict.CONCERNS, parse_mode='json', findings=[r1_finding]),
        )
        run2 = Run(
            task_id=task.id,
            backend='claude-code',
            round_index=2,
            status='completed',
            started_at=3.0,
            ended_at=4.0,
            review_result=ReviewResult(verdict=ReviewVerdict.CONCERNS, parse_mode='json', findings=[r2_finding]),
        )
        db.save_run(run1)
        db.save_run(run2)
        f1 = FindingTracker.sync_round(db=db, task=task, run=run1)
        f2 = FindingTracker.sync_round(db=db, task=task, run=run2)
        assert len(f1) == 1 and len(f2) == 1
        assert f2[0].id == f1[0].id
        assert f2[0].fingerprint == f1[0].fingerprint
        assert f2[0].status == FindingStatus.PERSISTENT
    finally:
        db.close()


def test_hybrid_semantic_judge_integration_bridges_zero_overlap_across_tracker_and_jury(tmp_path):
    """Cross-consumer check: injecting LLMSemanticFindingJudge into FindingTracker and
    merge_jury_findings bridges zero-overlap EN <-> zh-CN findings while keeping heuristic
    default strictly deterministic when semantic_judge is disabled.
    """
    from agent_mission_control.services.semantic_matcher import LLMSemanticFindingJudge

    en_f = ReviewFinding(
        severity='high', category='reliability', path='worker/pool.py', line=40,
        summary='Checkout leaves worker slot unreturned on serialization failure',
        detail='Early exception return skips releasing the acquired slot.',
    )
    zh_f = ReviewFinding(
        severity='medium', category='', path='worker/pool.py', line=44,
        summary='连接池耗尽',
        detail='异常分支直接退出，句柄没有归还。',
    )

    # Default (semantic judge off): heuristic alone stays separate
    assert score_finding_pair(zh_f, en_f, same_snapshot=True).matched is False
    assert len(merge_jury_findings('codex', [en_f], 'claude-code', [zh_f])) == 2

    judge = LLMSemanticFindingJudge(
        invoke_fn=lambda _prompt: json.dumps({
            'pairs': [{
                'pair_id': 'p0',
                'same_bug': True,
                'confidence': 0.92,
                'reason': 'Same pool slot leak on exception exit.',
            }]
        })
    )

    # Blind Jury merge promotes to 2/2 consensus
    merged = merge_jury_findings('codex', [en_f], 'claude-code', [zh_f], semantic_judge=judge)
    assert len(merged) == 1
    assert set(merged[0][1]) == {'codex', 'claude-code'}

    # FindingTracker preserves original identity across rounds
    db = Database(str(tmp_path / 'hybrid_cross_consumer.db'))
    mission = MissionEngine(db)
    task = mission.create_task(title='Hybrid semantic check', repo_path=str(tmp_path), backend='codex')
    try:
        r1 = Run(
            task_id=task.id, backend='codex', round_index=1, status='completed',
            started_at=1.0, ended_at=2.0,
            review_result=ReviewResult(verdict=ReviewVerdict.CONCERNS, parse_mode='json', findings=[en_f]),
        )
        r2 = Run(
            task_id=task.id, backend='claude-code', round_index=2, status='completed',
            started_at=3.0, ended_at=4.0,
            review_result=ReviewResult(verdict=ReviewVerdict.CONCERNS, parse_mode='json', findings=[zh_f]),
        )
        db.save_run(r1)
        db.save_run(r2)
        f1 = FindingTracker.sync_round(db=db, task=task, run=r1, semantic_judge=judge)
        f2 = FindingTracker.sync_round(db=db, task=task, run=r2, semantic_judge=judge)
        assert len(f1) == 1 and len(f2) == 1
        assert f2[0].id == f1[0].id
        assert f2[0].fingerprint == f1[0].fingerprint
        assert f2[0].status == FindingStatus.PERSISTENT
    finally:
        db.close()
