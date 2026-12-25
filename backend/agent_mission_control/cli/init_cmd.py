"""Interactive project/global configuration and CI workflow setup (`amc init`)."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import common


def _prompt_choice(question: str, choices: list[str], default: str | None = None) -> str:
    """Interactive single-choice prompt."""
    print(f'\n{question}')
    for i, c in enumerate(choices, 1):
        marker = ' (default)' if c == default else ''
        print(f'  {i}. {c}{marker}')
    while True:
        hint = f' [{default}]' if default else ''
        try:
            answer = input(f'  Choose [1-{len(choices)}]{hint}: ').strip()
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(1)
        if not answer and default:
            return default
        try:
            idx = int(answer)
            if 1 <= idx <= len(choices):
                return choices[idx - 1]
        except ValueError:
            if answer in choices:
                return answer
        print(f'  Please enter 1-{len(choices)}')


def _prompt_input(question: str, default: str = '') -> str:
    """Interactive text input prompt."""
    hint = f' [{default}]' if default else ''
    try:
        answer = input(f'{question}{hint}: ').strip()
    except (EOFError, KeyboardInterrupt):
        print()
        sys.exit(1)
    return answer or default


def cmd_init(args: argparse.Namespace) -> None:
    """Set up AMC config or generate a GitHub Actions workflow."""
    if getattr(args, 'ci', False):
        from agent_mission_control.services.ci_workflow import write_ci_workflow

        output_path = Path(args.ci_output).expanduser()
        if not output_path.is_absolute():
            output_path = Path.cwd() / output_path
        try:
            write_ci_workflow(output_path, force=args.force)
        except OSError as exc:
            common._fail(str(exc))
        print(f'Created GitHub Actions workflow at {output_path}')
        return

    is_global = getattr(args, 'global_config', False)

    if is_global:
        from agent_mission_control.core.config import _global_config_path
        config_path = _global_config_path()
        try:
            config_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            common._fail(f'Could not create config directory {config_path.parent}: {exc}')
        scope_label = 'Global'
    else:
        config_path = Path.cwd() / '.amc.yaml'
        scope_label = 'Project'

    print(f'Mission Control — {scope_label} Setup')
    print('=' * 42)

    if config_path.exists():
        try:
            overwrite = input(f'\n{common._SYM_WARN} {config_path.name} already exists. Overwrite? [y/N]: ').strip().lower()
        except (EOFError, KeyboardInterrupt):
            print('\nAborted.')
            return
        if overwrite != 'y':
            print('Aborted.')
            return

    # Step 1: Detect available backends
    available = common._detect_backends()
    print(f'\nDetected agent CLIs: {", ".join(available) if available else "none"}')

    if not available:
        common._eprint(f'\n{common._SYM_WARN} No supported agent CLI found on PATH.')
        common._eprint('   Install one of: opencode, claude, gh (copilot), codex')
        common._eprint('   Then re-run: amc init')
        sys.exit(1)

    # Step 2: Choose backend
    backend = _prompt_choice(
        'Which agent backend for code review?',
        available,
        default=available[0],
    )

    # Step 3: Model
    print('\nModel configuration:')
    print(f'   The model name is passed to {backend} via --model flag.')
    print('   Examples: gpt-5.4, claude-sonnet-4, glm-5.1, deepseek-r1')
    model = _prompt_input('   Model name (leave empty to use agent default)', '').strip()
    # Leave the model out when none was given, rather than writing model: ''.
    # A project file then inherits the global model instead of looking as if
    # it pinned "no model".
    backend_block = f'backend:\n  default: {backend}\n'
    if model:
        backend_block += f"  {backend}:\n    model: '{model}'\n"

    if is_global:
        # Global config: only backend + model preferences
        config_content = f"""# Mission Control global config
# Project-level .amc.yaml overrides these settings

{backend_block}"""
        try:
            config_path.write_text(config_content, encoding='utf-8')
        except OSError as exc:
            common._fail(f'Could not write {config_path}: {exc}')
        print(f'\n{common._SYM_OK} Created {config_path}')
        print('\nNote: this sets your default backend and model globally.')
        print('   Per-project .amc.yaml can override these.')
        print('   Run `amc init` (without --global) in a project to create project config.')
    else:
        # Project config: full settings
        default_branch = 'main'
        try:
            result = common.run_text(
                ['git', 'symbolic-ref', 'refs/remotes/origin/HEAD'],
                cwd=str(Path.cwd()),
            )
            if result.returncode == 0 and result.stdout:
                default_branch = result.stdout.strip().split('/')[-1]
        except Exception:
            pass
        base_branch = _prompt_input('\nBase branch for diff comparison', default_branch)

        config_content = f"""repo:
  path: .
  base_branch: {base_branch}

{backend_block}
context:
  adaptive_budget: true
  hunk_snippets_enabled: true
  include_recent_commits: 8
  candidate_files_limit: 12
  keywords_limit: 12
  top_level_entries_limit: 12
  include_top_level_entries: false
  hunk_snippet_file_limit: 3
  hunk_snippet_hunks_per_file: 1
  hunk_snippet_context_lines: 8

execution:
  idle_timeout_sec: 180

validation:
  default_mode: standard
  checks:
    build:
      command: ''
      required: false
      modes: ['standard', 'full']
    test:
      command: ''
      required: false
      modes: ['standard', 'full']
"""
        try:
            config_path.write_text(config_content, encoding='utf-8')
        except OSError as exc:
            common._fail(f'Could not write {config_path}: {exc}')
        print(f'\n{common._SYM_OK} Created {config_path}')

        # Show next steps
        print('\nSetup complete! Next steps:')
        print('   1. Make some code changes')
        review_cmd = 'amc review'
        if model:
            review_cmd += f' --model {model}'
        print(f'   2. Run: {review_cmd}')
        print('   3. Or configure MCP for your agent:')
        print('      {"mcpServers": {"mission-control": {"command": "amc", "args": ["mcp"]}}}')
    print()
