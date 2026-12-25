from __future__ import annotations

import json
import os
import sys

import pytest

from agent_mission_control import cli
from agent_mission_control.core.finding_tracker import compute_fingerprint
from agent_mission_control.core.models import ReviewFinding, ReviewResult, ReviewVerdict, Task, TrackedFinding
from agent_mission_control.core.gate_policy import (
    SuppressionRule,
    evaluate_policy,
    load_effective_fail_on,
    load_suppression_rules,
    normalize_fail_on,
)
from agent_mission_control.sdk import ReviewEngine, ReviewReport
from agent_mission_control.services.review_history import StoredFinding
from agent_mission_control.services.sarif_exporter import jury_result_to_sarif, report_to_sarif


def _finding(severity="high", **kwargs):
    values = {"severity": severity, "path": "src/app.py", "category": "security",
              "summary": "Unsafe query construction"}
    values.update(kwargs)
    return values


@pytest.mark.parametrize(("value", "expected"), [(None, None), (" HIGH ", "high"), ("AnY", "any"), ("none", "none")])
def test_normalize_fail_on(value, expected):
    assert normalize_fail_on(value) == expected


def test_invalid_fail_on_lists_choices():
    with pytest.raises(ValueError) as exc:
        normalize_fail_on("urgent")
    assert all(value in str(exc.value) for value in ("critical", "high", "info", "any", "none"))


@pytest.mark.parametrize("invalid", [None, {}, "", {"path": 3}, {"path": "src/**", "severity": 4}])
def test_empty_and_invalid_rules_never_suppress_all(invalid):
    matchers = invalid if isinstance(invalid, dict) else {"summary_contains": invalid}
    rule = SuppressionRule(**matchers)
    result = evaluate_policy([_finding()], suppression_rules=[rule])
    assert result.to_dict()["suppressed_count"] == 0
    assert result.to_dict()["blocking_count"] == 1


@pytest.mark.parametrize(("matcher", "value"), [
    ("fingerprint", "fp-value"), ("path", "src/**"), ("category", "security"),
    ("severity", "high"), ("summary_contains", "query construction"),
])
def test_repo_yaml_suppression_matchers(tmp_path, isolated_config, matcher, value):
    repo = tmp_path / matcher
    repo.mkdir()
    (repo / ".amc.yaml").write_text(
        "review:\n  suppress:\n    - " + matcher + ": " + value + "\n      reason: accepted\n", encoding="utf-8"
    )
    finding = _finding(fingerprint="fp-value")
    rules = load_suppression_rules(str(repo))
    result = evaluate_policy([finding], suppression_rules=rules)
    assert result.to_dict()["suppressed_count"] == 1
    assert result.suppressed_findings[0]["reason"] == "accepted"


def test_malformed_yaml_rules_are_skipped_without_broadening_match(tmp_path, isolated_config):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".amc.yaml").write_text(
        "review:\n  suppress:\n    - {}\n    - path: src/**\n      severity: 4\n", encoding="utf-8"
    )
    result = evaluate_policy([_finding()], suppression_rules=load_suppression_rules(str(repo)))
    assert result.to_dict()["suppressed_count"] == 0


def test_global_repo_amcignore_sources_and_first_match(tmp_path, isolated_config):
    global_file = isolated_config / "amc" / "config.yaml"
    global_file.parent.mkdir(parents=True)
    global_file.write_text("review:\n  suppress:\n    - category: security\n      reason: global\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".amc.yaml").write_text("review:\n  suppress:\n    - path: src/**\n      reason: repo\n", encoding="utf-8")
    (repo / ".amcignore").write_text("# comment\nfp:abc123 # exact ID\ngenerated/** # vendor code\n", encoding="utf-8")
    rules = load_suppression_rules(str(repo))
    assert [rule.source for rule in rules] == ["global", "repo", "amcignore", "amcignore"]
    result = evaluate_policy([_finding(fingerprint="abc123")], suppression_rules=rules)
    assert result.suppressed_findings[0]["reason"] == "global"


def test_amcignore_path_reason_and_fingerprint(tmp_path, isolated_config):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".amcignore").write_text("fp:abc123 # fingerprint reason\ngenerated/** # vendor code\n", encoding="utf-8")
    rules = load_suppression_rules(str(repo))
    outcomes = evaluate_policy([_finding(fingerprint="abc123"), _finding(path="generated/x.py")], suppression_rules=rules)
    assert [item["reason"] for item in outcomes.suppressed_findings] == ["fingerprint reason", "vendor code"]


def test_fp_suppression_matches_persisted_fingerprint_and_recomputed_fallback(tmp_path, isolated_config):
    repo = tmp_path / "repo"
    repo.mkdir()
    tracked = TrackedFinding(
        task_id="t1",
        fingerprint="persisted-r1-fp",
        category="security",
        severity="high",
        path="src/notes.py",
        line=28,
        title="NoteStore.search 存在 SQL 注入风险",
    )
    recomputed = compute_fingerprint(tracked.path, tracked.category, tracked.title)
    assert recomputed != tracked.fingerprint

    # Matches persisted Round 1 fingerprint
    (repo / ".amcignore").write_text("fp:persisted-r1-fp # stable across language switch\n", encoding="utf-8")
    ev1 = evaluate_policy([tracked], fail_on="high", suppression_rules=load_suppression_rules(str(repo)))
    assert ev1.gate_passed is True
    assert ev1.suppressed_findings[0]["fingerprint"] == "persisted-r1-fp"

    # Also matches recomputed Round 2 fingerprint as fallback
    (repo / ".amcignore").write_text(f"fp:{recomputed} # recomputed fallback\n", encoding="utf-8")
    ev2 = evaluate_policy([tracked], fail_on="high", suppression_rules=load_suppression_rules(str(repo)))
    assert ev2.gate_passed is True
    assert ev2.suppressed_findings[0]["reason"] == "recomputed fallback"


def test_amcignore_rejects_symlink(tmp_path, isolated_config):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("src/**\n", encoding="utf-8")
    try:
        (repo / ".amcignore").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert not load_suppression_rules(str(repo))


def test_amcignore_rejects_oversized_file(tmp_path, isolated_config):
    (tmp_path / ".amcignore").write_bytes(b"src/**\n#" + b"x" * (256 * 1024))
    assert not load_suppression_rules(str(tmp_path))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs require POSIX")
def test_amcignore_rejects_fifo(tmp_path, isolated_config):
    os.mkfifo(tmp_path / ".amcignore")
    assert not load_suppression_rules(str(tmp_path))


@pytest.mark.parametrize(("severity", "expected"), [("medium", True), ("low", True), ("high", False), ("critical", False)])
def test_fail_on_high_threshold(severity, expected):
    result = evaluate_policy([_finding(severity)], fail_on="high")
    assert result.gate_passed is expected


def test_none_passes_findings_but_review_failure_still_fails():
    assert evaluate_policy([_finding()], fail_on="none").gate_passed
    failed = evaluate_policy([_finding()], fail_on="none", verdict="failed")
    assert not failed.gate_passed
    assert failed.gate_reason == "review_failed_or_inconclusive"
    assert failed.to_dict()["blocking_count"] == 0


def test_fail_on_new_ignores_persistent_and_unverified():
    findings = [_finding(fingerprint=fp, status=status) for fp, status in
                [("new", "new"), ("old", "persistent"), ("unknown", "unverified")]]
    result = evaluate_policy(findings, fail_on_new=True)
    assert [item["fingerprint"] for item in result.blocking_findings] == ["new"]


def test_fail_on_new_uses_supplied_statuses_and_defaults_to_new_without_history():
    finding = _finding(title="Query title", summary=None)
    fingerprint = compute_fingerprint(finding["path"], finding["category"], finding["title"])
    assert evaluate_policy([finding], fail_on_new=True).blocking_findings[0]["fingerprint"] == fingerprint
    assert evaluate_policy(
        [finding], fail_on_new=True, finding_statuses={fingerprint: "persistent"},
    ).gate_passed


def test_explicit_cli_threshold_overrides_untrusted_repo_none(tmp_path, isolated_config):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".amc.yaml").write_text("review:\n  fail_on: none\n", encoding="utf-8")
    assert load_effective_fail_on(str(repo)) == "none"
    assert load_effective_fail_on(str(repo), cli_fail_on="high") == "high"


def test_invalid_repo_threshold_falls_back_to_global(tmp_path, isolated_config):
    global_file = isolated_config / "amc" / "config.yaml"
    global_file.parent.mkdir(parents=True)
    global_file.write_text("review:\n  fail_on: medium\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".amc.yaml").write_text("review:\n  fail_on: urgent\n", encoding="utf-8")
    assert load_effective_fail_on(str(repo)) == "medium"


def test_sarif_has_policy_and_preserves_reviewer_suppression():
    finding = ReviewFinding(severity="high", path="src/app.py", category="security", summary="Unsafe query construction")
    fp = compute_fingerprint(finding.path, finding.category, finding.summary)
    policy = {"fail_on": "high", "suppressed_details": [{"fingerprint": fp, "reason": "accepted risk", "source": "repo"}]}
    report = ReviewReport(task_id="t", verdict=ReviewVerdict.CONCERNS, passed=False, findings=[finding], policy=policy)
    tracked = TrackedFinding(
        task_id="t", fingerprint=fp, severity="high", title=finding.summary, user_status="dismissed",
    )
    result = report_to_sarif(report, tracked_findings=[tracked])["runs"][0]
    assert result["properties"]["policy"] == policy
    assert result["results"][0]["suppressions"] == [
        {"kind": "external", "status": "accepted", "justification": "Dismissed by reviewer in Mission Control"},
        {"kind": "inSource", "status": "accepted", "justification": "accepted risk"},
    ]


def test_jury_sarif_matches_policy_using_title_and_severity():
    findings = [
        {"severity": severity, "path": "src/a.py", "category": "bug", "title": "Shared title"}
        for severity in ("medium", "high")
    ]
    policy = evaluate_policy(
        findings, suppression_rules=[SuppressionRule(severity="medium", reason="accepted medium")],
    ).to_dict()
    result = jury_result_to_sarif({"ok": True, "findings": findings, "policy": policy})["runs"][0]
    assert result["properties"]["policy"] == policy
    assert result["results"][0]["suppressions"][0]["justification"] == "accepted medium"
    assert "suppressions" not in result["results"][1]


def _mock_review_backend(monkeypatch, *, verdict, findings):
    def create_task(engine, repo_path, *, pr_url=None, **_kwargs):
        engine._last_excluded_files = []
        task = Task(
            title="Policy test", repo_path=repo_path, created_at=0, updated_at=0,
            source_type="pull_request" if pr_url else "local_diff", local_snapshot_sha="baseline",
        )
        engine._db.save_task(task)
        return task

    result = ReviewResult(verdict=verdict, findings=findings, finding_count=len(findings))
    monkeypatch.setattr(ReviewEngine, "create_task", create_task)
    monkeypatch.setattr(ReviewEngine, "start_review", lambda self, task_id: None)
    monkeypatch.setattr(ReviewEngine, "wait_for_completion", lambda self, task_id, **kw: self._db.get_task(task_id))
    monkeypatch.setattr(ReviewEngine, "get_result", lambda self, task_id: result)


def test_sdk_retains_suppressed_unverified_fingerprint_and_category(tmp_path, isolated_config, monkeypatch):
    _mock_review_backend(monkeypatch, verdict=ReviewVerdict.CLEAR, findings=[])
    path, category, summary = "src/a.py", "bug", "Earlier issue"
    fingerprint = compute_fingerprint(path, category, summary)
    prior = StoredFinding(
        severity="high", path=path, summary=summary, fingerprint=fingerprint, category=category,
    )
    monkeypatch.setattr(ReviewEngine, "_load_prior_local_state", lambda self, repo: ("baseline", [prior]))
    (tmp_path / ".amcignore").write_text(f"fp:{fingerprint} # accepted earlier issue\n", encoding="utf-8")
    engine = ReviewEngine()
    report = engine.review(str(tmp_path), review_focus="policy")
    assert report.passed
    assert report.unverified_findings == [prior]
    assert report.policy["suppressed_fingerprints"] == [fingerprint]
    assert report.policy["suppressed_details"][0]["category"] == category
    assert report.policy["suppressed_details"][0]["status"] == "unverified"
    tracked = engine.get_tracked_findings(report.task_id)
    assert [(finding.fingerprint, finding.category) for finding in tracked] == [(fingerprint, category)]


def test_sdk_fail_on_new_distinguishes_occurrences(tmp_path, isolated_config, monkeypatch):
    finding = ReviewFinding(severity="high", path="src/a.py", category="bug", summary="Repeated issue", line=10)
    second = finding.model_copy(update={"line": 20})
    _mock_review_backend(monkeypatch, verdict=ReviewVerdict.CONCERNS, findings=[finding, second])
    prior = StoredFinding(
        severity=finding.severity, path=finding.path, category=finding.category, summary=finding.summary, line=10,
    )
    monkeypatch.setattr(ReviewEngine, "_load_prior_local_state", lambda self, repo: ("baseline", [prior]))
    report = ReviewEngine().review(str(tmp_path), review_focus="policy", fail_on="high", fail_on_new=True)
    assert not report.passed
    assert report.policy["blocking_count"] == 1
    assert report.findings == [finding, second]


def test_unmatched_rule_preserves_legacy_concerns_verdict(tmp_path, isolated_config, monkeypatch):
    _mock_review_backend(monkeypatch, verdict=ReviewVerdict.CONCERNS, findings=[])
    (tmp_path / ".amcignore").write_text("ignored/**\n", encoding="utf-8")
    report = ReviewEngine().review(str(tmp_path), review_focus="policy", incremental=False)
    assert report.policy["gate_passed"]
    assert not report.passed


def test_sdk_error_still_reports_failed_gate_with_fail_on_none(tmp_path, isolated_config, monkeypatch):
    def fail_create(*args, **kwargs):
        raise RuntimeError("mock backend unavailable")

    monkeypatch.setattr(ReviewEngine, "create_task", fail_create)
    report = ReviewEngine().review(str(tmp_path), review_focus="policy", incremental=False, fail_on="none")
    assert not report.passed
    assert report.policy["gate_reason"] == "review_failed_or_inconclusive"


@pytest.mark.parametrize("jury", [False, True])
@pytest.mark.parametrize(("severity", "expected_code"), [("medium", 0), ("high", 1)])
def test_cli_fail_on_exit_code_for_standard_and_jury(tmp_path, isolated_config, monkeypatch, capsys, jury, severity, expected_code):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".amc.yaml").write_text("review:\n  fail_on: none\n", encoding="utf-8")
    monkeypatch.setattr("agent_mission_control.cli._backend_executables", lambda: {"codex": "codex", "claude-code": "claude"})
    monkeypatch.setattr("shutil.which", lambda _cmd: "/usr/bin/fake")
    finding = ReviewFinding(severity=severity, path="src/a.py", category="bug", summary="Finding")
    _mock_review_backend(monkeypatch, verdict=ReviewVerdict.CONCERNS, findings=[finding])

    if jury:
        class FakeJury:
            def __init__(self, **_kwargs):
                pass

            def run_jury_sync(self, *_args, **_kwargs):
                return {
                    "ok": True, "passed": False, "verdict": "concerns",
                    "findings": [{"severity": severity, "path": "src/a.py", "category": "bug", "title": "Finding"}],
                }

        monkeypatch.setattr("agent_mission_control.services.blind_jury_service.BlindJuryService", FakeJury)
    argv = [
        "amc", "review", "https://github.com/example/project/pull/1", "--repo", str(tmp_path),
        "--backend", "codex", "--format", "json", "--exit-code", "--fail-on", "high",
    ]
    if jury:
        argv.extend(["--jury", "--jury-backends", "codex,claude-code"])
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == expected_code
    payload = json.loads(capsys.readouterr().out)
    assert payload["policy"]["gate_passed"] is (expected_code == 0)
    assert payload["passed"] is (expected_code == 0)
    assert len(payload["findings"]) == 1
