"""Regression tests for v0.4.0 Round 1 (Codex Audit 4: P1 Blind Jury isolation + 5 P2s)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from agent_mission_control.adapters.base import AdapterEvent, RunnerAdapter
from agent_mission_control.adapters.claude_code_adapter import ClaudeCodeAdapter
from agent_mission_control.adapters.codex_adapter import CodexAdapter
from agent_mission_control.adapters.copilot_adapter import CopilotAdapter
from agent_mission_control.core.context_compiler import ContextCompiler
from agent_mission_control.core.db import Database
from agent_mission_control.core.execution import ExecutionService
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import (
    FindingStatus,
    ReviewResult,
    ReviewVerdict,
    Run,
    TaskStatus,
    TrackedFinding,
)
from agent_mission_control.core.proc import run_managed_line_process
from agent_mission_control.core.worktree import WorktreeManager
from agent_mission_control.services.artifact_store import ArtifactStore
from agent_mission_control.services.blind_jury_service import BlindJuryService
from agent_mission_control.services.local_review_service import build_local_review_source
from agent_mission_control.services.mcp_service import McpReviewService
from agent_mission_control.services.review_result_service import ReviewResultService
from agent_mission_control.services.verification_service import VerificationService


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == 'win32':
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class _RecordingAdapter(RunnerAdapter):
    def __init__(self, name: str, script: str, recorded: list[tuple[str, str | None, str]]):
        self.name = name
        self._script = script
        self._recorded = recorded
        self.model = None
        self.reasoning = None
        self.variant = None

    def executable_name(self) -> str:
        return 'python3'

    def make_command(self, *, task, prompt: str) -> list[str]:
        self._recorded.append((self.name, task.worktree_path, task.repo_path))
        return [sys.executable, '-c', self._script]

    def parse_stdout_line(self, line: str) -> list[AdapterEvent]:
        s = line.strip()
        if not s:
            return []
        try:
            obj = json.loads(s)
            if obj.get('type') == 'text':
                return [AdapterEvent(kind='agent.text', payload={'text': obj['text']})]
        except json.JSONDecodeError:
            pass
        return [AdapterEvent(kind='agent.text', payload={'text': s})]


def _make_local_task(git_repo: Path, tmp_path: Path, code: str = 'def f(x):\n    return eval(x)\n'):
    target = git_repo / 'vuln.py'
    target.write_text(code, encoding='utf-8')
    local = build_local_review_source(str(git_repo), base='main')
    db = Database(str(tmp_path / 'mission.db'))
    mission = MissionEngine(db)
    artifacts = ArtifactStore(str(tmp_path / 'runtime'))
    worktrees = WorktreeManager(str(tmp_path / 'runtime'), worktrees_root=str(tmp_path / 'wt'))
    contexts = ContextCompiler(artifacts)
    task = mission.create_task(
        title='Audit 4 test',
        repo_path=str(git_repo),
        source_type='local_diff',
        backend='codex',
        pr_base_ref=local.base_branch,
        review_paths=local.changed_files,
        local_head_sha=local.head_sha,
        local_snapshot_sha=local.snapshot_sha,
    )
    artifacts.write_text(task.id, 'context/local_diff.patch', local.diff_text)
    contexts.compile_task(task)
    mission.set_stage(task.id, status=TaskStatus.CONTEXT_READY, stage='review_ready')
    return db, mission, artifacts, worktrees, contexts, task, target


def test_blind_jury_passes_ephemeral_worktree_to_adapters_not_live_repo(
    git_repo: Path,
    tmp_path: Path,
    isolated_config,
):
    """Audit 4 P1 repro: Blind Jury must pass isolated ephemeral worktree to adapter.make_command."""
    db, mission, artifacts, worktrees, contexts, task, target = _make_local_task(git_repo, tmp_path)
    # Task has no worktree_path yet (exact MCP new-task jury scenario)
    assert task.worktree_path is None
    # Mutate live repo AFTER snapshot; jurors must NEVER be pointed at git_repo!
    target.write_text('def f(x):\n    return int(x)\n', encoding='utf-8')

    recorded: list[tuple[str, str | None, str]] = []
    juror_script = (
        'import json; from pathlib import Path; '
        "src = Path('vuln.py').read_text(encoding='utf-8'); "
        "assert 'eval(x)' in src, f'saw live repo instead of frozen snapshot: {src!r}'; "
        "payload = {'verdict': 'clear', 'summary': 'ok', 'findings': []}; "
        "print(json.dumps({'type': 'text', 'text': '```json\\n' + json.dumps(payload) + '\\n```'}), flush=True)"
    )
    adapters = {
        'codex': _RecordingAdapter('codex', juror_script, recorded),
        'claude-code': _RecordingAdapter('claude-code', juror_script, recorded),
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
    try:
        res = jury.run_jury_sync(task.id, backends=['codex', 'claude-code'], falsify_disagreements=False)
        assert res['ok'] is True
        assert res['verdict'] == 'clear'
        assert len(recorded) == 2
        live_resolved = str(git_repo.resolve())
        for _name, wt_arg, repo_arg in recorded:
            assert wt_arg is not None
            assert str(Path(wt_arg).resolve()) != live_resolved
            assert str(Path(repo_arg).resolve()) != live_resolved
            assert wt_arg == repo_arg
            assert '-jury-' in wt_arg

        # Also verify real adapters generate --cd / --add-dir pointing ONLY to the isolated path
        iso_task = task.model_copy(update={'worktree_path': '/tmp/isolated-wt', 'repo_path': '/tmp/isolated-wt'})
        codex_cmd = CodexAdapter().make_command(task=iso_task, prompt='hi')
        assert codex_cmd[codex_cmd.index('--cd') + 1] == '/tmp/isolated-wt'
        claude_cmd = ClaudeCodeAdapter().make_command(task=iso_task, prompt='hi')
        assert claude_cmd[claude_cmd.index('--add-dir') + 1] == '/tmp/isolated-wt'
        copilot_cmd = CopilotAdapter().make_command(task=iso_task, prompt='hi')
        assert copilot_cmd[copilot_cmd.index('--add-dir') + 1] == '/tmp/isolated-wt'
    finally:
        db.close()


def test_run_managed_line_process_enforces_timeout_when_child_inherits_stdout(tmp_path: Path):
    """Audit 4 P2 #2 repro: fast-exiting parent with stdout-inheriting child must still time out and kill tree."""
    pid_file = tmp_path / 'child.pid'
    spawner = tmp_path / 'parent.py'
    spawner.write_text(
        'import subprocess, sys\n'
        'from pathlib import Path\n'
        'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])\n'
        f'Path({str(pid_file)!r}).write_text(str(child.pid), encoding="utf-8")\n'
        'print("parent_line", flush=True)\n',
        encoding='utf-8',
    )
    seen_lines: list[str] = []
    timeout_sec = 2.0 if sys.platform == 'win32' else 0.8
    started = time.monotonic()
    stdout_text, _stderr, _rc, timed_out = run_managed_line_process(
        [sys.executable, str(spawner)],
        cwd=tmp_path,
        env=None,
        timeout_sec=timeout_sec,
        is_cancelled=lambda: False,
        on_stdout_line=seen_lines.append,
    )
    elapsed = time.monotonic() - started
    assert timed_out is True
    assert 'parent_line' in stdout_text
    assert any('parent_line' in ln for ln in seen_lines)
    assert elapsed < 10.0, f'process tree took too long ({elapsed:.2f}s) to time out'

    assert pid_file.exists()
    child_pid = int(pid_file.read_text(encoding='utf-8').strip())
    deadline = time.monotonic() + 2.0
    while _pid_is_alive(child_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    still_alive = _pid_is_alive(child_pid)
    if still_alive:
        try:
            if sys.platform == 'win32':
                subprocess.run(['taskkill', '/F', '/PID', str(child_pid)], check=False)
            else:
                os.kill(child_pid, 9)
        except OSError:
            pass
    assert not still_alive, f'stdout-inheriting child PID {child_pid} leaked after timeout'


def test_run_managed_line_process_keeps_draining_if_callback_raises(tmp_path: Path):
    """Codex Round 1 self-review catch: an exception in on_stdout_line must not abort stdout pipe draining."""
    calls: list[str] = []

    def _flaky_callback(line: str) -> None:
        calls.append(line.strip())
        if 'line1' in line:
            raise ValueError('bad parser line')

    stdout_text, _stderr, rc, timed_out = run_managed_line_process(
        [sys.executable, '-c', 'print("line1"); print("line2"); print("line3")'],
        cwd=tmp_path,
        env=None,
        timeout_sec=5.0,
        is_cancelled=lambda: False,
        on_stdout_line=_flaky_callback,
    )
    assert rc == 0
    assert timed_out is False
    assert 'line3' in stdout_text
    assert calls == ['line1', 'line2', 'line3']


def test_verification_uses_clean_ephemeral_worktree_ignoring_dirty_task_worktree(
    git_repo: Path,
    tmp_path: Path,
    isolated_config,
):
    """Audit 4 P2 #6 repro: dirty edits in task.worktree_path must NOT contaminate Cold Falsification."""
    db, mission, artifacts, worktrees, contexts, task, _target = _make_local_task(git_repo, tmp_path)
    # Prepare normal task worktree and intentionally dirty it!
    branch, wt_path, rev = worktrees.ensure_worktree(task)
    mission.update_task(task.id, branch_name=branch, worktree_path=wt_path)
    task = db.get_task(task.id)
    assert task is not None
    (Path(wt_path) / 'vuln.py').write_text('def f(x):\n    return int(x)  # DIRTY WORKTREE EDIT\n', encoding='utf-8')
    (Path(wt_path) / 'stray_untracked.txt').write_text('pollution', encoding='utf-8')

    finding = TrackedFinding(
        id='f_dirty',
        task_id=task.id,
        fingerprint='fp-dirty',
        severity='high',
        path='vuln.py',
        line=2,
        title='Unsafe eval',
        detail='eval(x) executes arbitrary code',
        created_at=time.time(),
        updated_at=time.time(),
    )
    db.save_findings([finding], task_id=task.id, synced_round=1)

    recorded: list[tuple[str, str | None, str]] = []
    verify_script = (
        'import json; from pathlib import Path; '
        "src = Path('vuln.py').read_text(encoding='utf-8'); "
        "assert 'eval(x)' in src, f'Verifier read dirty worktree instead of frozen snapshot: {src!r}'; "
        "assert not Path('stray_untracked.txt').exists(), 'Verifier saw stray untracked file from dirty worktree'; "
        "out = {'verifications': [{'finding_id': 'f_dirty', 'stance': 'confirmed', 'rationale': 'eval in frozen snapshot', 'evidence': 'vuln.py:2'}]}; "
        "print(json.dumps({'type': 'text', 'text': '```json\\n' + json.dumps(out) + '\\n```'}), flush=True)"
    )
    adapters = {
        'codex': _RecordingAdapter('codex', verify_script, recorded),
        'claude-code': _RecordingAdapter('claude-code', verify_script, recorded),
    }
    execution = ExecutionService(
        db=db, mission=mission, adapters=adapters, worktrees=worktrees, artifacts=artifacts, contexts=contexts,
    )
    verifier = VerificationService(
        db=db,
        mission=mission,
        worktrees=worktrees,
        artifacts=artifacts,
        adapters=adapters,
        execution=execution,
        detect_all_fn=lambda: [SimpleNamespace(name='codex'), SimpleNamespace(name='claude-code')],
    )
    try:
        res = verifier.run_verification_sync(task.id)
        assert res['ok'] is True
        assert res['review_revision'] == rev
        assert res['summary']['confirmed'] == 1
        assert len(recorded) == 1
        _name, wt_arg, repo_arg = recorded[0]
        assert wt_arg is not None
        assert wt_arg == repo_arg
        assert '-verify-' in wt_arg
        # Ephemeral verification worktree must be cleaned up afterwards
        assert not Path(wt_arg).exists()
    finally:
        db.close()


def test_backfill_task_preserves_newer_blind_jury_verdict_over_older_clear_run(git_repo: Path, tmp_path: Path):
    """Audit 4 P2 #5 repro: backfill_task must NOT clobber a newer Blind Jury verdict with an older Run."""
    db = Database(str(tmp_path / 'mission.db'))
    mission = MissionEngine(db)
    try:
        task = mission.create_task(title='Backfill order', repo_path=str(git_repo), source_type='local')
        run1 = Run(
            task_id=task.id,
            round_index=1,
            backend='codex',
            status='completed',
            started_at=time.time() - 20,
            ended_at=time.time() - 10,
            review_result=ReviewResult(
                verdict=ReviewVerdict.CLEAR,
                summary='Older normal round clear',
                findings=[],
                severity_counts={},
                finding_count=0,
                parse_mode='json',
            ),
        )
        db.save_run(run1)
        mission.append_event(task_id=task.id, run_id=run1.id, kind='agent.text', payload={'text': 'clear'})

        # Now a newer Blind Jury completes with INCONCLUSIVE (e.g. one juror failed)
        jury_result = ReviewResult(
            verdict=ReviewVerdict.INCONCLUSIVE,
            summary='Blind jury incomplete: claude-code failed',
            findings=[],
            severity_counts={},
            finding_count=0,
            parse_mode='json',
        )
        mission.update_task(task.id, latest_review_result=jury_result)
        mission.append_event(
            task_id=task.id,
            kind='jury.completed',
            payload={'jury_id': 'j1', 'jurors': ['codex', 'claude-code']},
        )

        after_backfill = ReviewResultService.backfill_task(db=db, task=db.get_task(task.id))
        assert after_backfill.latest_review_result is not None
        assert after_backfill.latest_review_result.verdict == ReviewVerdict.INCONCLUSIVE
        assert 'Blind jury incomplete' in after_backfill.latest_review_result.summary

        # A subsequent normal round AFTER jury.completed SHOULD supersede the jury verdict
        run2 = Run(
            task_id=task.id,
            round_index=2,
            backend='codex',
            status='completed',
            started_at=time.time(),
            ended_at=time.time() + 1,
            review_result=ReviewResult(
                verdict=ReviewVerdict.CONCERNS,
                summary='Round 2 found issue',
                findings=[],
                severity_counts={'high': 1},
                finding_count=1,
                parse_mode='json',
            ),
        )
        db.save_run(run2)
        mission.append_event(task_id=task.id, run_id=run2.id, kind='agent.text', payload={'text': 'concerns'})

        after_round2 = ReviewResultService.backfill_task(db=db, task=db.get_task(task.id))
        assert after_round2.latest_review_result is not None
        assert after_round2.latest_review_result.verdict == ReviewVerdict.CONCERNS
    finally:
        db.close()


def test_mcp_wait_review_surfaces_async_launch_error_and_pending_op_results(
    git_repo: Path,
    tmp_path: Path,
    isolated_config,
    monkeypatch,
):
    """Audit 4 P2 #3 & #4 repro: wait_review never hides launch failures behind stale CLEAR, and returns pending verify/jury results."""
    db, mission, artifacts, worktrees, contexts, task, _target = _make_local_task(git_repo, tmp_path)
    # Seed an earlier CLEAR round so task.status == WAITING_HUMAN with CLEAR verdict
    prior_run = Run(
        task_id=task.id,
        round_index=1,
        backend='codex',
        status='completed',
        started_at=time.time() - 10,
        ended_at=time.time() - 5,
        review_result=ReviewResult(
            verdict=ReviewVerdict.CLEAR,
            summary='Round 1 clear',
            findings=[],
            severity_counts={},
            finding_count=0,
            parse_mode='json',
        ),
    )
    db.save_run(prior_run)
    mission.update_task(task.id, latest_review_result=prior_run.review_result)
    mission.set_stage(task.id, status=TaskStatus.WAITING_HUMAN, stage='awaiting_next_round')

    failing_script = 'import sys, time; time.sleep(0.25); sys.exit(1)'
    recorded: list[tuple[str, str | None, str]] = []
    adapters = {
        'codex': _RecordingAdapter('codex', failing_script, recorded),
        'claude-code': _RecordingAdapter('claude-code', failing_script, recorded),
    }
    execution = ExecutionService(
        db=db, mission=mission, adapters=adapters, worktrees=worktrees, artifacts=artifacts, contexts=contexts,
    )
    mcp = McpReviewService(
        db=db,
        mission=mission,
        execution=execution,
        worktrees=worktrees,
        artifacts=artifacts,
        contexts=contexts,
        detect_all_fn=lambda: [SimpleNamespace(name='codex'), SimpleNamespace(name='claude-code')],
    )
    try:
        # 1. P2 #3: Delayed launch error (>150ms) on a previously-CLEAR task
        def _delayed_lease_conflict(*_args, **_kwargs):
            time.sleep(0.25)
            raise RuntimeError('a review round is already held by another process')

        monkeypatch.setattr(execution, 'start_task', _delayed_lease_conflict)
        started = mcp.start_review(task_id=task.id, backend='codex')
        assert started['ok'] is True  # returned after 150ms while launch thread still running

        waited = mcp.wait_review(task_id=task.id, wait_sec=5)
        assert waited['done'] is True
        assert waited['ok'] is False
        assert waited['verdict'] == 'failed'
        assert waited['passed'] is False
        assert 'held by another process' in (waited.get('error') or '')

        # 2. P2 #4a: Async verify_findings(wait_sec=0) -> wait_review returns real verification failure
        f1 = TrackedFinding(
            id='f_mcp_v',
            task_id=task.id,
            fingerprint='fp-mcp-v',
            severity='high',
            path='vuln.py',
            line=2,
            title='Unsafe eval',
            detail='eval(x)',
            status=FindingStatus.NEW,
            created_at=time.time(),
            updated_at=time.time(),
        )
        db.save_findings([f1], task_id=task.id, synced_round=1)
        v_start = mcp.verify_findings(task_id=task.id, wait_sec=0)
        assert v_start['done'] is False
        assert v_start['operation'] == 'verification'

        v_done = mcp.wait_review(task_id=task.id, wait_sec=10)
        assert v_done['done'] is True
        assert v_done['operation'] == 'verification'
        assert v_done['ok'] is False
        assert v_done.get('error')

        # 3. P2 #4b: Async run_blind_jury(wait_sec=0) -> wait_review returns real jury result (not old CLEAR!)
        j_start = mcp.run_blind_jury(task_id=task.id, backends=['codex', 'claude-code'], wait_sec=0)
        assert j_start['done'] is False
        assert j_start['operation'] == 'blind_jury'

        j_done = mcp.wait_review(task_id=task.id, wait_sec=10)
        assert j_done['done'] is True
        assert j_done['operation'] == 'blind_jury'
        assert j_done['ok'] is False
        assert 'Both jurors failed' in (j_done.get('error') or '')

        # 4. Evicted op IDs (e.g. >256 completed ops) must not spin wait_review forever
        mcp._pending_ops[task.id] = ('verification', 'ver_evicted_999')
        after_evict = mcp.wait_review(task_id=task.id, wait_sec=0.05)
        assert after_evict['done'] is True
        assert task.id not in mcp._pending_ops

        mcp._pending_ops[task.id] = ('blind_jury', 'jury_evicted_999')
        after_evict_jury = mcp.wait_review(task_id=task.id, wait_sec=0.05)
        assert after_evict_jury['done'] is True
        assert task.id not in mcp._pending_ops
    finally:
        db.close()
