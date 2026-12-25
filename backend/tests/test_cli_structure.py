"""Structural invariants for the modularized `agent_mission_control.cli` package.

Verifies:
1. Strictly acyclic internal import DAG with module-object sibling imports.
2. Accurate `_root_dir()` source-checkout depth resolution and packaged fallback.
3. Backwards-compatible `cli` facade attribute forwarding, monkeypatching, and undo.
"""
from __future__ import annotations

import ast
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import agent_mission_control.cli as cli
from agent_mission_control.cli import common, init_cmd, process, review, review_format, server, tools
from agent_mission_control.core.paths import get_data_dir

CLI_DIR = Path(cli.__file__).resolve().parent

EXPECTED_INTERNAL_DEPS: dict[str, set[str]] = {
    'common': set(),
    'process': {'common'},
    'server': {'common', 'process'},
    'init_cmd': {'common'},
    'review_format': {'common'},
    'review': {'common', 'review_format'},
    'tools': {'common'},
    '__init__': {'common', 'init_cmd', 'process', 'review', 'review_format', 'server', 'tools'},
    '__main__': {'__init__'},
}


def _collect_internal_imports(py_file: Path) -> tuple[set[str], list[str]]:
    """Return (internal_cli_module_deps, value_import_violations) for a file in cli/."""
    tree = ast.parse(py_file.read_text(encoding='utf-8'), filename=str(py_file))
    deps: set[str] = set()
    value_bindings: list[str] = []
    module_names = {p.stem for p in CLI_DIR.glob('*.py')}

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level == 1:
                if node.module is None:
                    for alias in node.names:
                        if alias.name in module_names:
                            deps.add(alias.name)
                        elif py_file.stem == '__main__' and alias.name == 'main':
                            deps.add('__init__')
                        else:
                            value_bindings.append(f'{py_file.name}: from . import {alias.name}')
                else:
                    target = node.module.split('.')[0]
                    if target in module_names:
                        deps.add(target)
                        value_bindings.append(
                            f'{py_file.name}: from .{node.module} import {", ".join(a.name for a in node.names)}'
                        )
            elif node.level == 0 and node.module and (
                node.module == 'agent_mission_control.cli'
                or node.module.startswith('agent_mission_control.cli.')
            ):
                parts = node.module.split('.')
                if len(parts) == 2:
                    deps.add('__init__')
                else:
                    deps.add(parts[2])
                    value_bindings.append(
                        f'{py_file.name}: from {node.module} import {", ".join(a.name for a in node.names)}'
                    )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'agent_mission_control.cli':
                    deps.add('__init__')
                elif alias.name.startswith('agent_mission_control.cli.'):
                    deps.add(alias.name.split('.')[2])

    return deps, value_bindings


def test_cli_package_import_graph_is_strictly_acyclic():
    assert not (CLI_DIR.parent / 'cli.py').exists()
    py_files = sorted(CLI_DIR.glob('*.py'))
    found_modules = {p.stem for p in py_files}
    assert found_modules == set(EXPECTED_INTERNAL_DEPS)

    graph: dict[str, set[str]] = {}
    violations: list[str] = []
    for py_file in py_files:
        deps, value_bindings = _collect_internal_imports(py_file)
        graph[py_file.stem] = deps
        violations.extend(value_bindings)

    # Submodules must import siblings as module objects (`from . import common`),
    # never binding mutable helpers by value (`from .common import _root_dir`).
    assert violations == []
    assert graph == EXPECTED_INTERNAL_DEPS

    # Explicit cycle detection via DFS 3-color traversal
    state: dict[str, int] = {node: 0 for node in graph}  # 0=unvisited, 1=visiting, 2=done

    def dfs(node: str, trail: list[str]) -> None:
        state[node] = 1
        for nxt in sorted(graph[node]):
            if state[nxt] == 1:
                pytest.fail(f'Circular import detected in cli package: {" -> ".join(trail + [nxt])}')
            if state[nxt] == 0:
                dfs(nxt, trail + [nxt])
        state[node] = 2

    for node in sorted(graph):
        if state[node] == 0:
            dfs(node, [node])


def test_root_dir_resolves_repo_root_from_nested_cli_package(monkeypatch):
    monkeypatch.delenv('AMC_ROOT', raising=False)
    repo_root = Path(__file__).resolve().parent.parent.parent
    assert (repo_root / 'pyproject.toml').is_file()

    resolved = cli._root_dir()
    assert resolved == repo_root
    assert cli._is_packaged_mode() is False
    assert cli._is_packaged_mode(resolved) is False


def test_root_dir_falls_back_to_data_dir_in_packaged_layout(tmp_path, monkeypatch):
    monkeypatch.delenv('AMC_ROOT', raising=False)
    fake_site_pkg = tmp_path / 'venv' / 'lib' / 'python3.13' / 'site-packages' / 'agent_mission_control' / 'cli'
    fake_site_pkg.mkdir(parents=True)
    fake_common_file = fake_site_pkg / 'common.py'
    fake_common_file.write_text('# simulated wheel install\n', encoding='utf-8')

    monkeypatch.setattr(common, '__file__', str(fake_common_file))
    resolved = cli._root_dir()
    assert resolved == get_data_dir()
    assert cli._is_packaged_mode(resolved) is True


def test_cli_facade_owns_complete_symbol_table_without_dict_shadowing():
    assert cli._SYMBOL_OWNERS
    cli_dict = object.__getattribute__(cli, '__dict__')

    for name, owner in cli._SYMBOL_OWNERS.items():
        assert hasattr(owner, name), f'Owner {owner.__name__} missing symbol {name}'
        assert name not in cli_dict, f'Facade __dict__ must not shadow forwarded symbol {name}'
        assert getattr(cli, name) is getattr(owner, name)

    exported = set(dir(cli))
    assert set(cli._SYMBOL_OWNERS).issubset(exported)
    assert 'main' in exported
    assert cli.os is os
    assert cli.signal is signal
    assert cli.subprocess is subprocess
    assert cli.time is time


def test_cli_facade_monkeypatch_and_undo_propagate_to_owning_submodules(tmp_path):
    mp = pytest.MonkeyPatch()

    orig_root_dir = common._root_dir
    orig_is_windows = common.IS_WINDOWS
    orig_health_timeout = common.HEALTH_TIMEOUT
    orig_run_text = common.run_text
    orig_review_output = common._REVIEW_OUTPUT_PATH
    orig_proc_id = process._process_identity
    orig_ensure_venv = server._ensure_venv
    orig_prompt_choice = init_cmd._prompt_choice
    orig_report_to_json = review_format._report_to_json
    orig_cmd_review = review.cmd_review
    orig_cmd_doctor = tools.cmd_doctor
    orig_backend_exes = common._backend_executables

    fake_root = tmp_path / 'fake-amc-root'
    fake_output = tmp_path / 'fake-review.json'
    fake_fn = lambda *_args, **_kwargs: 'patched'  # noqa: E731

    try:
        mp.setattr(cli, '_root_dir', lambda: fake_root)
        mp.setattr(cli, 'IS_WINDOWS', True)
        mp.setattr(cli, 'HEALTH_TIMEOUT', 7)
        mp.setattr(cli, 'run_text', fake_fn)
        mp.setattr(cli, '_REVIEW_OUTPUT_PATH', fake_output)
        mp.setattr(cli, '_process_identity', fake_fn)
        mp.setattr(cli, '_ensure_venv', fake_fn)
        mp.setattr(cli, '_prompt_choice', fake_fn)
        mp.setattr(cli, '_report_to_json', fake_fn)
        mp.setattr(cli, 'cmd_review', fake_fn)
        mp.setattr(cli, 'cmd_doctor', fake_fn)
        mp.setattr('agent_mission_control.cli._backend_executables', lambda: {'codex': 'codex'})

        # Changes via `cli` are visible directly in owning submodules and live-read back via `cli`
        assert common._root_dir() == fake_root
        assert common._is_packaged_mode() is True
        assert common.IS_WINDOWS is True
        assert common.HEALTH_TIMEOUT == 7
        assert common.run_text is fake_fn
        assert common._REVIEW_OUTPUT_PATH == fake_output
        assert cli._REVIEW_OUTPUT_PATH == fake_output
        assert process._process_identity is fake_fn
        assert server._ensure_venv is fake_fn
        assert init_cmd._prompt_choice is fake_fn
        assert review_format._report_to_json is fake_fn
        assert review.cmd_review is fake_fn
        assert tools.cmd_doctor is fake_fn
        assert common._backend_executables() == {'codex': 'codex'}

        # Direct mutation inside a submodule is immediately reflected via `cli`
        common._REVIEW_OUTPUT_PATH = None
        assert cli._REVIEW_OUTPUT_PATH is None
    finally:
        mp.undo()

    # Undo cleanly restores every single owning submodule attribute
    assert common._root_dir is orig_root_dir
    assert common.IS_WINDOWS is orig_is_windows
    assert common.HEALTH_TIMEOUT == orig_health_timeout
    assert common.run_text is orig_run_text
    assert common._REVIEW_OUTPUT_PATH == orig_review_output
    assert process._process_identity is orig_proc_id
    assert server._ensure_venv is orig_ensure_venv
    assert init_cmd._prompt_choice is orig_prompt_choice
    assert review_format._report_to_json is orig_report_to_json
    assert review.cmd_review is orig_cmd_review
    assert tools.cmd_doctor is orig_cmd_doctor
    assert common._backend_executables is orig_backend_exes

    # Second consecutive monkeypatch + undo cycle must still find and restore attributes
    # (regression guard for pytest 9's data-descriptor undo semantics).
    mp2 = pytest.MonkeyPatch()
    try:
        mp2.setattr(cli, '_USE_COLOR', False)
        mp2.setattr(cli, 'IS_WINDOWS', True)
        assert common._USE_COLOR is False
        assert common.IS_WINDOWS is True
    finally:
        mp2.undo()
    assert hasattr(common, '_USE_COLOR')
    assert common.IS_WINDOWS is orig_is_windows


def test_cli_unknown_attribute_raises_attribute_error():
    with pytest.raises(AttributeError):
        _ = cli._this_attribute_does_not_exist


def test_python_m_agent_mission_control_cli_help():
    result = subprocess.run(
        [sys.executable, '-m', 'agent_mission_control.cli', '--help'],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert 'usage: amc' in result.stdout
