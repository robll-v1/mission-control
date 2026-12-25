from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agent_mission_control.services.ci_workflow import (
    CI_WORKFLOW,
    render_ci_workflow,
    write_ci_workflow,
)
from agent_mission_control.services.hook_service import (
    HOOK_BEGIN_MARKER,
    HOOK_END_MARKER,
    get_hook_status,
    install_pre_push_hook,
    uninstall_pre_push_hook,
)
from agent_mission_control.services.pr_comment_service import STICKY_MARKER, publish_pr_comment


@pytest.fixture(autouse=True)
def isolated_git_config(monkeypatch):
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', os.devnull)
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')


def _git(repo: Path, *args: str) -> None:
    subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True)


def test_fresh_install_options_status_and_skip(tmp_path):
    subprocess.run(['git', 'init', '--quiet', str(tmp_path)], check=True, capture_output=True)
    preset = "review 'quoted' ; touch unwanted"
    base = 'main; touch unwanted'
    result = install_pre_push_hook(
        tmp_path, backend='codex', preset=preset, base=base, timeout=123,
    )
    hook = Path(result['hook_path'])
    assert hook.is_file()
    if os.name == 'posix':
        assert stat.S_IMODE(hook.stat().st_mode) == 0o755
        subprocess.run(['sh', '-n', str(hook)], check=True)
        completed = subprocess.run(
            [str(hook)], env={**os.environ, 'AMC_SKIP_HOOK': '1'},
            cwd=tmp_path, capture_output=True, text=True, check=True,
        )
        assert 'AMC_SKIP_HOOK=1' in completed.stderr
    text = hook.read_text(encoding='utf-8')
    assert HOOK_BEGIN_MARKER in text and HOOK_END_MARKER in text
    assert f'--preset {shlex.quote(preset)}' in text
    assert f'--base {shlex.quote(base)}' in text
    assert not (tmp_path / 'unwanted').exists()
    status = get_hook_status(tmp_path)
    assert status == result
    assert status['installed'] is True


def test_reinstall_is_idempotent_and_preserves_chained_hook(git_repo):
    hooks = git_repo / '.git' / 'hooks'
    hook = hooks / 'pre-push'
    hook.write_bytes(b'#!/bin/sh\nprintf original\n')
    original = hook.read_bytes()
    install_pre_push_hook(git_repo, base='main')
    previous = hooks / 'pre-push.amc-prev'
    assert previous.read_bytes() == original
    install_pre_push_hook(git_repo, preset='security', jury=True)
    assert previous.read_bytes() == original
    status = get_hook_status(git_repo)
    assert status['chained_previous'] is True
    assert status['options']['preset'] == 'security'
    assert status['options']['jury'] is True


def test_uninstall_restores_original_bytes_and_refuses_unrelated(git_repo):
    hooks = git_repo / '.git' / 'hooks'
    hook = hooks / 'pre-push'
    original = b'#!/bin/sh\r\n# custom \xff\r\n'
    hook.write_bytes(original)
    if os.name == 'posix':
        hook.chmod(0o751)
    install_pre_push_hook(git_repo)
    result = uninstall_pre_push_hook(git_repo)
    assert result['restored_previous'] is True
    assert hook.read_bytes() == original
    assert not (hooks / 'pre-push.amc-prev').exists()
    if os.name == 'posix':
        assert stat.S_IMODE(hook.stat().st_mode) == 0o751

    hook.write_bytes(b'#!/bin/sh\necho unrelated\n')
    with pytest.raises(ValueError, match='unrelated'):
        uninstall_pre_push_hook(git_repo)
    assert hook.read_bytes() == b'#!/bin/sh\necho unrelated\n'


def test_custom_relative_hooks_path_from_subdirectory(git_repo):
    custom = 'tools/custom hooks'
    _git(git_repo, 'config', 'core.hooksPath', custom)
    subdir = git_repo / 'project'
    subdir.mkdir()
    assert not get_hook_status(subdir)['installed']
    assert not uninstall_pre_push_hook(subdir)['installed']
    result = install_pre_push_hook(subdir)
    assert Path(result['hook_path']).parent == git_repo.resolve() / custom
    assert result['custom_hooks_path'] == custom
    assert get_hook_status(git_repo)['installed']


def test_existing_backup_is_preserved(git_repo):
    hooks = git_repo / '.git' / 'hooks'
    hook = hooks / 'pre-push'
    previous = hooks / 'pre-push.amc-prev'
    hook.write_bytes(b'original')
    previous.write_bytes(b'backup')
    with pytest.raises(ValueError, match='Backup already exists'):
        install_pre_push_hook(git_repo)
    assert hook.read_bytes() == b'original'
    assert previous.read_bytes() == b'backup'


@pytest.mark.skipif(os.name != 'posix', reason='Symlinks can require elevated privileges on Windows')
@pytest.mark.parametrize('linked_path', ['hooks directory', 'pre-push', 'pre-push.amc-prev'])
def test_symlinked_hook_paths_are_refused(git_repo, tmp_path, linked_path):
    hooks = git_repo / 'custom hooks'
    _git(git_repo, 'config', 'core.hooksPath', hooks.name)
    target = tmp_path / 'target'
    if linked_path == 'hooks directory':
        target.mkdir()
        hooks.symlink_to(target, target_is_directory=True)
    else:
        hooks.mkdir()
        (hooks / linked_path).symlink_to(target)
    for operation in (install_pre_push_hook, get_hook_status, uninstall_pre_push_hook):
        with pytest.raises(ValueError, match='symlinked'):
            operation(git_repo)
    if target.is_dir():
        assert list(target.iterdir()) == []
    else:
        assert not target.exists()


@pytest.mark.skipif(os.name != 'posix', reason='Shell hook execution requires POSIX')
def test_chained_hook_receives_stdin_args_and_propagates_failure(git_repo, tmp_path):
    hooks = git_repo / '.git' / 'hooks'
    hooks.mkdir(exist_ok=True)
    trace = tmp_path / 'trace'
    previous = hooks / 'pre-push'
    previous.write_text(
        '#!/bin/sh\nprintf "previous:%s:%s\\n" "$1" "$2" >> "$TRACE"\n'
        'cat >> "$TRACE"\nexit 7\n'
    )
    previous.chmod(0o755)
    install_pre_push_hook(git_repo)
    result = subprocess.run(
        [str(hooks / 'pre-push'), 'origin', 'url'],
        input='refs/heads/a sha refs/heads/b sha\n', text=True,
        env={**os.environ, 'TRACE': str(trace), 'AMC_SKIP_HOOK': '0'},
    )
    assert result.returncode == 7
    assert trace.read_text() == 'previous:origin:url\nrefs/heads/a sha refs/heads/b sha\n'


def test_cli_hook_json_commands(git_repo, isolated_config, monkeypatch, capsys):
    from agent_mission_control import cli

    monkeypatch.setattr(sys, 'argv', ['amc', 'hook', 'install', '--repo', str(git_repo),
                                      '--preset', 'security', '--json'])
    cli.main()
    installed = json.loads(capsys.readouterr().out)
    assert installed['installed'] is True
    assert installed['options']['preset'] == 'security'

    monkeypatch.setattr(sys, 'argv', ['amc', 'hook', 'status', '--repo', str(git_repo), '--json'])
    cli.main()
    assert json.loads(capsys.readouterr().out)['installed'] is True

    monkeypatch.setattr(sys, 'argv', ['amc', 'hook', 'uninstall', '--repo', str(git_repo), '--json'])
    cli.main()
    assert json.loads(capsys.readouterr().out)['installed'] is False


def test_init_ci_generation_force_and_yaml(tmp_path, isolated_config, monkeypatch):
    from agent_mission_control import cli
    from agent_mission_control.api.app import app

    assert app.title == 'Agent Mission Control'
    assert CI_WORKFLOW == render_ci_workflow()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr('builtins.input', lambda *_: pytest.fail('CI init prompted for input'))
    target = tmp_path / '.github/workflows/amc-review.yml'
    monkeypatch.setattr(sys, 'argv', ['amc', 'init', '--ci'])
    cli.main()
    raw_yaml = target.read_text(encoding='utf-8')
    document = yaml.safe_load(raw_yaml)
    assert 'pull_request' in document['on']
    steps = document['jobs']['review']['steps']
    amc_step = next(step for step in steps if step.get('id') == 'amc')
    assert amc_step['uses'] == 'robll-v1/mission-control@main'
    assert amc_step['with']['version'] == 'latest'
    assert 'pin' in raw_yaml.lower() and '@v0.6.0' in raw_yaml
    assert any('upload-sarif' in step.get('uses', '') for step in steps)
    target.write_text('name: Existing workflow\n', encoding='utf-8')
    with pytest.raises(SystemExit) as exited:
        cli.main()
    assert exited.value.code == 1
    assert target.read_text(encoding='utf-8') == 'name: Existing workflow\n'
    monkeypatch.setattr(sys, 'argv', ['amc', 'init', '--ci', '--force'])
    cli.main()
    assert yaml.safe_load(target.read_text(encoding='utf-8')) == document
    monkeypatch.setattr(sys, 'argv', ['amc', 'init', '--ci', '--ci-output', 'other/review.yaml'])
    cli.main()
    assert yaml.safe_load((tmp_path / 'other/review.yaml').read_text(encoding='utf-8')) == document


def test_render_and_write_ci_workflow_pinning_and_validation(tmp_path):
    pinned_path = tmp_path / '.github/workflows/pinned.yml'
    write_ci_workflow(pinned_path, action_ref='v0.6.0', package_version='0.6.0')
    parsed = yaml.safe_load(pinned_path.read_text(encoding='utf-8'))
    amc_step = next(step for step in parsed['jobs']['review']['steps'] if step.get('id') == 'amc')
    assert amc_step['uses'] == 'robll-v1/mission-control@v0.6.0'
    assert amc_step['with']['version'] == '0.6.0'

    sha = 'ff1b116000000000000000000000000000000000'
    sha_doc = yaml.safe_load(render_ci_workflow(action_ref=sha, package_version='latest'))
    sha_step = next(step for step in sha_doc['jobs']['review']['steps'] if step.get('id') == 'amc')
    assert sha_step['uses'] == f'robll-v1/mission-control@{sha}'
    assert sha_step['with']['version'] == 'latest'

    bad_target = tmp_path / 'should-not-exist/workflow.yml'
    for bad_ref in ('', 'main\n', ' main', 'main\nrun: evil', 'v0.6.0 # comment', '../escape', 'main//bad', 'main/'):
        with pytest.raises(ValueError, match='Invalid GitHub Action ref'):
            write_ci_workflow(bad_target, action_ref=bad_ref)
    for bad_ver in ('', 'latest\n', ' 0.6.0', 'latest\nrun: evil', '0.6.0; id', 'v0.6.0'):
        with pytest.raises(ValueError, match='Invalid AMC package version'):
            write_ci_workflow(bad_target, package_version=bad_ver)
    assert not bad_target.parent.exists()


def test_action_yaml_and_run_script_interpolation():
    action = yaml.safe_load((Path(__file__).parents[2] / 'action.yml').read_text())
    assert action['runs']['using'] == 'composite'
    assert set(action['outputs']) == {'report-path', 'exit-code'}
    for step in action['runs']['steps']:
        script = step.get('run', '')
        assert '${{ inputs.' not in script
        if script and os.name == 'posix':
            subprocess.run(['bash', '-n'], input=script, text=True, check=True)


def test_sticky_comment_finds_github_app_authored_comment():
    calls = []

    def github_api(argv, **kwargs):
        calls.append(argv)
        if argv[2] == '--paginate':
            payload = [[
                {'id': 5, 'node_id': 'owned', 'body': STICKY_MARKER, 'user': {'login': 'github-actions[bot]'}},
                {'id': 7, 'node_id': 'other', 'body': STICKY_MARKER, 'user': {'login': 'someone-else'}},
            ]]
        elif argv[2] == 'user':
            return subprocess.CompletedProcess(argv, 1, stdout='')
        elif argv[2] == 'graphql':
            request = json.loads(kwargs['input'])
            assert request['variables'] == {'ids': ['owned', 'other']}
            assert 'viewerDidAuthor' in request['query']
            payload = {'data': {'nodes': [
                {'id': 'owned', 'viewerDidAuthor': True},
                {'id': 'other', 'viewerDidAuthor': False},
            ]}}
        else:
            payload = {'id': 5}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload))

    result = publish_pr_comment('https://github.com/example/repo/pull/1', 'new review', run_cmd_fn=github_api)
    assert result['action'] == 'updated'
    assert calls[-1] == ['gh', 'api', '--method', 'PATCH', 'repos/example/repo/issues/comments/5', '--input', '-']
