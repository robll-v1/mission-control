"""Unit and CLI tests for scripts/check_release_version.py and CI/release wiring."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / 'scripts' / 'check_release_version.py'


def _load_checker_module() -> ModuleType:
    module_name = 'amc_check_release_version_under_test'
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


checker = _load_checker_module()


def _make_fake_repo(
    root: Path,
    *,
    pyproject_version: str = '0.5.0',
    frontend_version: str = '0.5.0',
    ci_workflow_py: str | None = None,
    github_actions_md: str | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / 'pyproject.toml').write_text(
        f"[project]\nname = 'agent-mission-control'\nversion = '{pyproject_version}'\n",
        encoding='utf-8',
    )
    fe_dir = root / 'frontend'
    fe_dir.mkdir(parents=True, exist_ok=True)
    (fe_dir / 'package.json').write_text(
        json.dumps({'name': 'agent-mission-control-frontend', 'version': frontend_version}),
        encoding='utf-8',
    )
    services_dir = root / 'backend' / 'agent_mission_control' / 'services'
    services_dir.mkdir(parents=True, exist_ok=True)
    if ci_workflow_py is None:
        ci_workflow_py = (
            "def render_ci_workflow(*, action_ref: str = 'main', package_version: str = 'latest') -> str:\n"
            "    ref = action_ref\n"
            "    version = package_version\n"
            "    return f'''steps:\n"
            "      # Example once released: @v0.6.0 with version: '0.6.0'\n"
            "      - uses: robll-v1/mission-control@{ref}\n"
            "        with:\n"
            "          version: '{version}'\n"
            "'''\n"
        )
    (services_dir / 'ci_workflow.py').write_text(ci_workflow_py, encoding='utf-8')

    docs_dir = root / 'docs'
    docs_dir.mkdir(parents=True, exist_ok=True)
    if github_actions_md is None:
        github_actions_md = (
            "# GitHub Actions\n\n"
            "Once `v0.6.0` is tagged, pin `uses: robll-v1/mission-control@v0.6.0` and\n"
            "`version: '0.6.0'`.\n\n"
            "```yaml\n"
            "steps:\n"
            "  - uses: actions/checkout@v6\n"
            "  - uses: robll-v1/mission-control@main # Pin @v0.6.0 once released\n"
            "    with:\n"
            "      version: 'latest' # Pin '0.6.0' once published\n"
            "```\n"
        )
    (docs_dir / 'github-actions.md').write_text(github_actions_md, encoding='utf-8')
    return root


def _init_git_repo_with_tags(repo: Path, tags: list[str]) -> None:
    def _git(*args: str) -> None:
        proc = subprocess.run(
            ['git', *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f'git {args} failed: {proc.stderr}'

    _git('init', '-q')
    _git('config', 'user.name', 'Test User')
    _git('config', 'user.email', 'test@example.com')
    _git('add', '.')
    _git('commit', '-q', '-m', 'init')
    for tag in tags:
        _git('tag', tag)


def test_real_repository_passes_release_version_gate():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert 'passed' in proc.stdout.lower()

    pyproject_version, _, err = checker._load_pyproject_version(REPO_ROOT)
    assert err is None and pyproject_version is not None
    proc_tag = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), '--tag', f'v{pyproject_version}', '--check-git-tags'],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_tag.returncode == 0, proc_tag.stderr


def test_version_parser_and_numeric_comparison():
    pairs = [
        ('0.5.0', '0.6.0', -1),
        ('0.9.0', '0.10.0', -1),
        ('0.6.0rc1', '0.5.0', 1),
        ('0.6.0rc1', '0.6.0', -1),
        ('0.6.0-alpha.1', '0.6.0-beta.1', -1),
        ('0.6.0-beta.1', '0.6.0-rc.1', -1),
        ('0.6.0.dev1', '0.6.0a1', -1),
        ('0.6.0', '0.6.0.post1', -1),
        ('0.5.0', '0.5.0', 0),
        ('0.6', '0.5.9', 1),
    ]
    for left, right, expected in pairs:
        p_left = checker.parse_version(left)
        p_right = checker.parse_version(right)
        assert p_left is not None and p_right is not None
        assert checker.compare_versions(p_left, p_right) == expected

    assert checker.parse_version('v0.5.0') is None
    assert checker.parse_version('latest') is None
    assert checker.parse_version('') is None


def test_pyproject_and_frontend_version_mismatch_fails(tmp_path: Path):
    repo = _make_fake_repo(tmp_path, pyproject_version='0.5.0', frontend_version='0.6.0')
    errors = checker.check_release_version(repo)
    assert len(errors) == 1
    assert 'pyproject.toml (0.5.0) != frontend/package.json (0.6.0)' in errors[0]


def test_missing_or_invalid_version_files_fail_closed(tmp_path: Path):
    errors = checker.check_release_version(tmp_path)
    assert any('Missing pyproject.toml' in e for e in errors)
    assert any('Missing frontend/package.json' in e for e in errors)
    assert any('ci_workflow.py' in e for e in errors)
    assert any('docs/github-actions.md' in e for e in errors)


def test_tag_mismatch_and_invalid_tag_format_fail(tmp_path: Path):
    repo = _make_fake_repo(tmp_path, pyproject_version='0.5.0', frontend_version='0.5.0')
    assert checker.check_release_version(repo, tag='v0.5.0') == []

    mismatch = checker.check_release_version(repo, tag='v0.6.0')
    assert any('Tag v0.6.0 (version 0.6.0) does not match pyproject.toml version (0.5.0)' in e for e in mismatch)

    for bad_tag in ('0.5.0', 'v', 'vnotaversion', '', ' v0.5.0 '):
        errs = checker.check_release_version(repo, tag=bad_tag)
        assert any('Invalid --tag value' in e for e in errs), f'expected failure for {bad_tag!r}'


def test_ci_workflow_py_catches_hardcoded_newer_refs_and_default_args(tmp_path: Path):
    # 1. Hardcoded YAML ref & version newer than pyproject.toml
    repo_hardcoded = _make_fake_repo(
        tmp_path / 'hardcoded',
        pyproject_version='0.5.0',
        frontend_version='0.5.0',
        ci_workflow_py=(
            "CI_WORKFLOW = '''\n"
            "steps:\n"
            "  - uses: robll-v1/mission-control@v0.6.0\n"
            "    with:\n"
            "      version: '0.6.0'\n"
            "'''\n"
        ),
    )
    errs = checker.check_release_version(repo_hardcoded)
    assert any('@v0.6.0' in e and 'newer than pyproject.toml version 0.5.0' in e for e in errs)
    assert any("version '0.6.0'" in e and 'newer than pyproject.toml version 0.5.0' in e for e in errs)

    # 2. Default parameter args in render_ci_workflow / write_ci_workflow (including constant indirection)
    repo_defaults = _make_fake_repo(
        tmp_path / 'defaults',
        pyproject_version='0.5.0',
        frontend_version='0.5.0',
        ci_workflow_py=(
            "DEFAULT_REF = 'v0.10.0'\n"
            "def render_ci_workflow(*, action_ref: str = DEFAULT_REF, package_version: str = '0.6.0') -> str:\n"
            "    return f'uses: robll-v1/mission-control@{action_ref}\\nversion: \"{package_version}\"\\n'\n"
        ),
    )
    errs_defaults = checker.check_release_version(repo_defaults)
    assert any('@v0.10.0' in e for e in errs_defaults)
    assert any("version '0.6.0'" in e for e in errs_defaults)

    # 3. Call-site pinned default in CI_WORKFLOW = render_ci_workflow(...)
    repo_call = _make_fake_repo(
        tmp_path / 'call',
        pyproject_version='0.5.0',
        frontend_version='0.5.0',
        ci_workflow_py=(
            "def render_ci_workflow(*, action_ref: str = 'main', package_version: str = 'latest') -> str:\n"
            "    return ''\n"
            "CI_WORKFLOW = render_ci_workflow(action_ref='v0.6.0rc1', package_version='v0.5.0')\n"
        ),
    )
    errs_call = checker.check_release_version(repo_call)
    assert any('@v0.6.0rc1' in e and 'newer' in e for e in errs_call)
    assert any("invalid active workflow package version 'v0.5.0'" in e for e in errs_call)


def test_docs_github_actions_md_active_yaml_vs_comments_prose_and_other_actions(tmp_path: Path):
    # Active broken ref & version inside fenced YAML MUST fail
    repo_bad = _make_fake_repo(
        tmp_path / 'bad_docs',
        pyproject_version='0.5.0',
        frontend_version='0.5.0',
        github_actions_md=(
            "```yaml\n"
            "steps:\n"
            "  - uses: actions/checkout@v6\n"
            "  - uses: robll-v1/mission-control@v0.6.0\n"
            "    with:\n"
            "      version: \"0.6.0\"\n"
            "```\n"
        ),
    )
    errs = checker.check_release_version(repo_bad)
    assert any('docs/github-actions.md' in e and '@v0.6.0' in e for e in errs)
    assert any('docs/github-actions.md' in e and "version '0.6.0'" in e for e in errs)

    # Non-AMC action `version:`, HTML comments, shell fences, SHA pins, and YAML comments MUST NOT false-fail
    repo_clean = _make_fake_repo(
        tmp_path / 'clean_docs',
        pyproject_version='0.5.0',
        frontend_version='0.5.0',
        github_actions_md=(
            "Once `v0.6.0` ships, use `uses: robll-v1/mission-control@v0.6.0` and `version: '0.6.0'`.\n\n"
            "<!--\n"
            "uses: robll-v1/mission-control@v9.9.9\n"
            "version: '9.9.9'\n"
            "-->\n\n"
            "```sh\n"
            "echo \"version: '9.9.9'\"\n"
            "```\n\n"
            "```yaml\n"
            "steps:\n"
            "  - name: Setup Go\n"
            "    with:\n"
            "      version: '1.23.4'\n"
            "    uses: actions/setup-go@v5\n"
            "  - uses: robll-v1/mission-control@0123456789abcdef0123456789abcdef01234567 # Pin @v0.6.0 later\n"
            "    with:\n"
            "      version: 'latest' # Pin '0.6.0' later\n"
            "```\n"
        ),
    )
    assert checker.check_release_version(repo_clean) == []


def test_release_tag_mode_rejects_stale_fixed_versions_and_accepts_matching_or_floating(tmp_path: Path):
    # On --tag v0.6.0, pinning stale @v0.5.0 or version: '0.5.0' MUST fail
    repo_stale = _make_fake_repo(
        tmp_path / 'stale',
        pyproject_version='0.6.0',
        frontend_version='0.6.0',
        github_actions_md=(
            "```yaml\n"
            "steps:\n"
            "  - uses: robll-v1/mission-control@v0.5.0\n"
            "    with:\n"
            "      version: '0.5.0'\n"
            "```\n"
        ),
    )
    # Without --tag, an older published version <= pyproject.toml is allowed on regular CI
    assert checker.check_release_version(repo_stale) == []
    # With --tag v0.6.0, stale fixed version MUST fail!
    errs_tag = checker.check_release_version(repo_stale, tag='v0.6.0')
    assert any('@v0.5.0' in e and 'does not match release tag v0.6.0' in e for e in errs_tag)
    assert any("version '0.5.0'" in e and 'does not match release tag v0.6.0' in e for e in errs_tag)

    # On --tag v0.6.0, matching @v0.6.0 + version: '0.6.0' PASSES (even before tag exists in git_tags)
    repo_exact = _make_fake_repo(
        tmp_path / 'exact',
        pyproject_version='0.6.0',
        frontend_version='0.6.0',
        github_actions_md=(
            "```yaml\n"
            "steps:\n"
            "  - uses: robll-v1/mission-control@v0.6.0\n"
            "    with:\n"
            "      version: '0.6.0'\n"
            "```\n"
        ),
    )
    assert checker.check_release_version(
        repo_exact,
        tag='v0.6.0',
        check_git_tags=True,
        git_tags={'v0.5.0'},
    ) == []


def test_check_git_tags_cli_with_real_git_repo_and_non_git_failure(tmp_path: Path):
    repo_ok = _make_fake_repo(
        tmp_path / 'git_ok',
        pyproject_version='0.5.0',
        frontend_version='0.5.0',
        github_actions_md=(
            "```yaml\n"
            "steps:\n"
            "  - uses: robll-v1/mission-control@v0.5.0\n"
            "    with:\n"
            "      version: '0.5.0'\n"
            "```\n"
        ),
    )
    _init_git_repo_with_tags(repo_ok, ['v0.4.0', 'v0.5.0'])

    proc_pass = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), '--root', str(repo_ok), '--check-git-tags'],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_pass.returncode == 0, proc_pass.stderr

    # Pinning @v0.4.9 (<= 0.5.0, but tag does not exist in git tag -l) MUST fail with --check-git-tags
    repo_missing_tag = _make_fake_repo(
        tmp_path / 'git_missing_tag',
        pyproject_version='0.5.0',
        frontend_version='0.5.0',
        github_actions_md=(
            "```yaml\n"
            "steps:\n"
            "  - uses: robll-v1/mission-control@v0.4.9\n"
            "    with:\n"
            "      version: '0.4.9'\n"
            "```\n"
        ),
    )
    _init_git_repo_with_tags(repo_missing_tag, ['v0.4.0', 'v0.5.0'])

    proc_fail = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), '--root', str(repo_missing_tag), '--check-git-tags'],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_fail.returncode == 1
    assert 'does not exist in git tags' in proc_fail.stderr

    # Non-git directory with --check-git-tags fails closed
    non_git = _make_fake_repo(tmp_path / 'non_git', pyproject_version='0.5.0', frontend_version='0.5.0')
    errs_non_git = checker.check_release_version(non_git, check_git_tags=True)
    assert any('git tag -l failed' in e for e in errs_non_git)


def test_ci_and_release_workflows_wire_version_consistency_gate():
    ci_data = yaml.safe_load((REPO_ROOT / '.github' / 'workflows' / 'ci.yml').read_text(encoding='utf-8'))
    ci_runs = [step.get('run', '') for step in ci_data['jobs']['backend']['steps']]
    assert any('python scripts/check_release_version.py' in run for run in ci_runs)

    release_data = yaml.safe_load((REPO_ROOT / '.github' / 'workflows' / 'release.yml').read_text(encoding='utf-8'))
    build_steps = release_data['jobs']['build-and-verify']['steps']
    checkout_step = build_steps[0]
    assert checkout_step['uses'] == 'actions/checkout@v4'
    assert checkout_step.get('with', {}).get('fetch-tags') is True
    release_runs = [step.get('run', '') for step in build_steps]
    assert any(
        'python scripts/check_release_version.py --tag "$GITHUB_REF_NAME" --check-git-tags' in run
        for run in release_runs
    )


def test_shallower_yaml_list_before_steps_does_not_merge_step_scopes(tmp_path: Path):
    # Regression 1a (false negative): shallower `branches:\n  - main` followed by
    # AMC step with `version: '0.6.0'` AND a later non-AMC step must STILL catch `'0.6.0'`.
    repo_fn = _make_fake_repo(
        tmp_path / 'shallow_list_fn',
        pyproject_version='0.5.0',
        frontend_version='0.5.0',
        github_actions_md=(
            "```yaml\n"
            "on:\n"
            "  push:\n"
            "    branches:\n"
            "    - main\n"
            "jobs:\n"
            "  review:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: robll-v1/mission-control@main\n"
            "        with:\n"
            "          version: '0.6.0'\n"
            "      - uses: github/codeql-action/upload-sarif@v4\n"
            "```\n"
        ),
    )
    errs_fn = checker.check_release_version(repo_fn)
    assert any("version '0.6.0'" in e and 'newer than pyproject.toml version 0.5.0' in e for e in errs_fn)

    # Regression 1b (false positive): shallower `branches:\n  - main` followed by
    # non-AMC step (`actions/setup-go@v5` with `version: '1.23'`) and then AMC step
    # (`version: 'latest'`) must NOT falsely attribute `'1.23'` to AMC.
    repo_fp = _make_fake_repo(
        tmp_path / 'shallow_list_fp',
        pyproject_version='0.5.0',
        frontend_version='0.5.0',
        github_actions_md=(
            "```yaml\n"
            "on:\n"
            "  push:\n"
            "    branches:\n"
            "    - main\n"
            "jobs:\n"
            "  review:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/setup-go@v5\n"
            "        with:\n"
            "          items:\n"
            "            - go1.23\n"
            "          version: '1.23'\n"
            "      - uses: robll-v1/mission-control@main\n"
            "        with:\n"
            "          version: 'latest'\n"
            "```\n"
        ),
    )
    assert checker.check_release_version(repo_fp) == []


def test_bare_numeric_and_uppercase_v_action_refs_fail_even_without_tag(tmp_path: Path):
    for bad_ref, expected_snippet in (
        ('0.6.0', 'missing leading "v"'),
        ('0.5.0', 'missing leading "v"'),
        ('0.6.0-rc.1', 'missing leading "v"'),
        ('V0.6.0', 'uppercase "V"'),
    ):
        repo = _make_fake_repo(
            tmp_path / f'bad_ref_{bad_ref.replace(".", "_")}',
            pyproject_version='0.5.0',
            frontend_version='0.5.0',
            github_actions_md=(
                "```yaml\n"
                "steps:\n"
                f"  - uses: robll-v1/mission-control@{bad_ref}\n"
                "    with:\n"
                "      version: 'latest'\n"
                "```\n"
            ),
        )
        errs = checker.check_release_version(repo)
        assert any(bad_ref in e and expected_snippet in e for e in errs), (
            f'expected {expected_snippet!r} error for ref {bad_ref!r}, got {errs!r}'
        )
