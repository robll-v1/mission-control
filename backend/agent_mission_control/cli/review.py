"""Standalone SDK-backed review command (`amc review`)."""
from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

from . import common, review_format


def _cmd_review_impl(args: argparse.Namespace) -> None:
    """Run a code review (SDK-based, no server needed)."""
    # Save user's working directory BEFORE chdir
    user_cwd = os.getcwd()
    output_format = args.format
    raw_output = getattr(args, 'output', None)
    common._REVIEW_OUTPUT_PATH = None
    common._REVIEW_OUTPUT_PATH = (
        Path(raw_output).expanduser()
        if Path(raw_output).expanduser().is_absolute()
        else Path(user_cwd) / Path(raw_output).expanduser()
    ) if raw_output else None
    raw_repo = args.repo or user_cwd
    repo_path_obj = Path(raw_repo).expanduser()
    if getattr(args, 'list_presets', False):
        if not repo_path_obj.exists():
            common._review_error(
                f'Repository path does not exist: {repo_path_obj}',
                code='repo_not_found',
                output_format=output_format,
                hints=['Pass an existing repository with --repo PATH, or run amc review from inside one.'],
            )
        if not repo_path_obj.is_dir():
            common._review_error(
                f'Repository path is not a directory: {repo_path_obj}',
                code='repo_not_a_directory',
                output_format=output_format,
                hints=['--repo must point to a directory containing the repository.'],
            )
        if output_format == 'sarif':
            common._review_error(
                '--list-presets does not support --format sarif.',
                code='unsupported_format',
                output_format=output_format,
                hints=['Use --format markdown (default) or --format json with --list-presets.'],
            )
        from agent_mission_control.core.presets import load_presets
        presets = load_presets(str(repo_path_obj.resolve()))
        rows = [presets[name] for name in sorted(presets)]
        if output_format == 'json':
            common._print_json([
                {'name': item.name, 'description': item.description, 'focus': item.focus,
                 'include_paths': list(item.include_paths), 'exclude_paths': list(item.exclude_paths), 'source': item.source}
                for item in rows
            ])
        else:
            table_lines = ['NAME           SOURCE   DESCRIPTION']
            table_lines.extend(f'{item.name:<14} {item.source:<8} {item.description}' for item in rows)
            table_text = '\n'.join(table_lines) + '\n'
            if common._REVIEW_OUTPUT_PATH is not None:
                common._write_review_output(table_text, 'markdown')
            else:
                sys.stdout.write(table_text)
        return
    if args.rounds < 1:
        common._review_error(
            f'--rounds must be a positive integer: got {args.rounds}.',
            code='invalid_rounds',
            output_format=output_format,
            hints=['Use --rounds 1 or greater.'],
        )
    if args.timeout < 1:
        common._review_error(
            f'--timeout must be a positive integer of seconds: got {args.timeout}.',
            code='invalid_timeout',
            output_format=output_format,
            hints=['Use --timeout 1 or greater.'],
        )
    if not repo_path_obj.exists():
        common._review_error(
            f'Repository path does not exist: {repo_path_obj}',
            code='repo_not_found',
            output_format=output_format,
            hints=['Pass an existing repository with --repo PATH, or run amc review from inside one.'],
        )
    if not repo_path_obj.is_dir():
        common._review_error(
            f'Repository path is not a directory: {repo_path_obj}',
            code='repo_not_a_directory',
            output_format=output_format,
            hints=['--repo must point to a directory containing the repository.'],
        )
    repo_path = str(repo_path_obj.resolve())
    if getattr(args, 'preset', None):
        from agent_mission_control.core.presets import resolve_preset
        try:
            resolve_preset(args.preset, repo_path=repo_path)
        except ValueError as exc:
            common._review_error(str(exc), code='unknown_preset', output_format=output_format)
    pr_url = args.pr_url if args.pr_url else None

    if pr_url:
        from agent_mission_control.core.github_ingest import is_github_pr_url
        if not is_github_pr_url(pr_url):
            common._review_error(
                f'Invalid GitHub pull request URL: {pr_url}',
                code='invalid_pr_url',
                output_format=output_format,
                hints=['Expected https://github.com/<owner>/<repo>/pull/<number>.'],
            )

    backend_cmds = common._backend_executables()
    supported = ', '.join(sorted(backend_cmds)) or '(none)'
    requested_backend = args.backend
    if requested_backend and requested_backend not in backend_cmds:
        common._review_error(
            f'Unknown backend "{requested_backend}".',
            code='unknown_backend',
            output_format=output_format,
            hints=[f'Supported backends: {supported}.'],
        )

    from agent_mission_control.core.config import resolve_backend_config
    backend_name = resolve_backend_config(repo_path, backend=requested_backend)['backend']
    if backend_name not in backend_cmds:
        common._review_error(
            f'Configured backend "{backend_name}" is not supported.',
            code='unknown_backend',
            output_format=output_format,
            hints=[f'Supported backends: {supported}.'],
        )

    # ── Preflight checks (local-diff mode) ────────────────────────────
    base = args.base if getattr(args, 'base', None) else None
    if not pr_url:
        try:
            git_check = common.run_text(['git', 'rev-parse', '--is-inside-work-tree'], cwd=repo_path)
        except FileNotFoundError:
            common._review_error(
                'git is not installed or is not available on PATH.',
                code='git_unavailable',
                output_format=output_format,
                hints=['Install git and make sure `git` is available on PATH.'],
            )
        except OSError as exc:
            common._review_error(
                f'Could not run git in {repo_path}: {exc}',
                code='git_unavailable',
                output_format=output_format,
                hints=['Check that the repository path is readable and git can run.'],
            )
        # A bare repository answers returncode 0 with "false"; require "true".
        if git_check.returncode != 0 or (git_check.stdout or '').strip() != 'true':
            common._review_error(
                f'Not a git working tree: {repo_path}',
                code='not_a_git_repo',
                output_format=output_format,
                hints=[
                    'amc review needs a git repository to compute local changes.',
                    'Run from inside a repository, or pass --repo PATH.',
                ],
            )

        head_check = common.run_text(['git', 'rev-parse', '--verify', 'HEAD'], cwd=repo_path)
        if head_check.returncode != 0:
            common._review_error(
                f'Repository has no commits yet: {repo_path}',
                code='no_commits',
                output_format=output_format,
                hints=['Create an initial commit before running amc review.'],
            )

        if not base:
            for candidate in ['main', 'master', 'develop']:
                check = common.run_text(['git', 'rev-parse', '--verify', candidate], cwd=repo_path)
                if check.returncode == 0:
                    base = candidate
                    break

        if base:
            committed = common.run_text(['git', 'diff', '--quiet', f'{base}...HEAD'], cwd=repo_path)
            staged = common.run_text(['git', 'diff', '--cached', '--quiet'], cwd=repo_path)
            # Ignore dirty submodule working trees here because parent snapshots cannot
            # include uncommitted submodule edits; detect_dirty_submodules() below warns explicitly.
            unstaged = common.run_text(['git', 'diff', '--quiet', '--ignore-submodules=dirty'], cwd=repo_path)
            untracked = common.run_text(['git', 'ls-files', '--others', '--exclude-standard'], cwd=repo_path)
            if committed.returncode == 0 and staged.returncode == 0 and unstaged.returncode == 0 \
                    and not (untracked.stdout or '').strip():
                from agent_mission_control.services.local_review_service import detect_dirty_submodules

                dirty_subs = detect_dirty_submodules(repo_path)
                message = f'No changes detected against {base}.'
                if dirty_subs:
                    message += (
                        f' Note: uncommitted changes inside submodule(s) ({", ".join(dirty_subs)}) '
                        'are not covered by parent snapshots.'
                    )
                common._eprint(f'{common._SYM_WARN} {message}')
                if dirty_subs:
                    common._eprint(f'    Uncovered submodules: {", ".join(dirty_subs)} (commit inside submodule or review it directly).')
                else:
                    common._eprint('    Nothing to review; make a commit, stage changes, or add an untracked file, then re-run.')
                if output_format == 'json':
                    common._print_json(common._no_changes_payload(base, message, uncovered_submodules=dirty_subs))
                elif output_format == 'sarif':
                    from agent_mission_control.services.sarif_exporter import no_changes_to_sarif

                    common._print_json(
                        no_changes_to_sarif(
                            base=base,
                            message=message,
                            uncovered_submodules=dirty_subs,
                        )
                    )
                elif common._REVIEW_OUTPUT_PATH is not None:
                    common._write_review_output(f'# No changes\n\n{message}\n', 'markdown')
                sys.exit(0)

    is_jury = bool(getattr(args, 'jury', False))
    post_comment = bool(getattr(args, 'post_comment', False))
    dry_run = bool(getattr(args, 'dry_run', False))
    if dry_run and not post_comment:
        common._review_error(
            '--dry-run can only be used together with --post-comment.',
            code='conflicting_flags',
            output_format=output_format,
            hints=['Pass --post-comment --dry-run with a GitHub PR URL to preview the comment without posting.'],
        )
    if post_comment:
        if not pr_url:
            common._review_error(
                '--post-comment requires a GitHub PR URL.',
                code='invalid_argument',
                output_format=output_format,
                hints=['Usage: amc review https://github.com/<owner>/<repo>/pull/<number> --post-comment'],
            )
        from agent_mission_control.services.pr_comment_service import parse_github_pr_url

        try:
            parse_github_pr_url(pr_url)
        except ValueError as exc:
            common._review_error(
                str(exc),
                code='invalid_pr_url',
                output_format=output_format,
                hints=['Use the canonical URL form: https://github.com/<owner>/<repo>/pull/<number>'],
            )
        if not dry_run and not shutil.which('gh'):
            common._review_error(
                'GitHub CLI (`gh`) was not found on PATH; required for --post-comment.',
                code='gh_unavailable',
                output_format=output_format,
                hints=[
                    'Install GitHub CLI (`gh`) and run `gh auth login`, or pass --dry-run to preview the comment locally.',
                ],
            )
    if is_jury and (getattr(args, 'verify_with', None) or '').strip():
        common._review_error(
            'Cannot combine --jury and --verify-with: --jury already runs targeted Cold Falsification on 1/2 disagreements.',
            code='conflicting_flags',
            output_format=output_format,
            hints=[
                'Use --jury alone (or with --no-falsify-disagreements), or use --backend <cli> --verify-with auto.',
            ],
        )

    # ── Backend preflight ─────────────────────────────────────────────
    if is_jury:
        raw_jb_preflight = (getattr(args, 'jury_backends', None) or '').strip()
        requested_jurors = [b.strip() for b in raw_jb_preflight.split(',') if b.strip()] if raw_jb_preflight else []
        if requested_jurors:
            missing_jurors = [
                name for name in requested_jurors
                if name not in backend_cmds or not shutil.which(backend_cmds[name])
            ]
            if missing_jurors:
                detected = [name for name, cmd in backend_cmds.items() if shutil.which(cmd)]
                common._review_error(
                    f'Requested blind-jury backend(s) unavailable: {", ".join(missing_jurors)}.',
                    code='backend_unavailable',
                    output_format=output_format,
                    hints=[
                        f'Detected backends: {", ".join(detected) or "none"}.',
                        'Pass two installed CLIs to --jury-backends A,B.',
                    ],
                )
        else:
            detected = [name for name, cmd in backend_cmds.items() if shutil.which(cmd)]
            if len(detected) < 2:
                common._review_error(
                    f'Blind dual-review jury requires at least 2 distinct installed CLIs; found {len(detected)} ({", ".join(detected) or "none"}).',
                    code='backend_unavailable',
                    output_format=output_format,
                    hints=['Install a second supported agent CLI, or run a standard single-agent review without --jury.'],
                )
    else:
        required_cmd = backend_cmds[backend_name]
        if not shutil.which(required_cmd):
            detected = [name for name, cmd in backend_cmds.items() if shutil.which(cmd)]
            hints = [
                f'Install {common._BACKEND_DESC.get(backend_name, backend_name)} so `{required_cmd}` is on PATH, '
                'or choose another backend with --backend.',
            ]
            if detected:
                hints.append(f'Detected backends: {", ".join(detected)}.')
            else:
                hints.append('No supported agent CLI is currently detected on PATH.')
            common._review_error(
                f'Backend "{backend_name}" is not installed: `{required_cmd}` was not found on PATH.',
                code='backend_unavailable',
                output_format=output_format,
                hints=hints,
            )

    allow_unsafe_flag = bool(getattr(args, 'allow_unsafe_pr_backend', False))
    allow_unsafe_override: bool | None = True if allow_unsafe_flag else None

    # ── Run review ────────────────────────────────────────────────────
    root = common._root_dir()
    if not common._is_packaged_mode(root):
        try:
            os.chdir(root)
        except OSError as exc:
            common._review_error(
                f'Could not switch to the project root {root}: {exc}',
                code='chdir_failed',
                output_format=output_format,
            )

    from agent_mission_control.sdk import ReviewEngine

    max_rounds = args.rounds
    timeout = args.timeout
    model = args.model if getattr(args, 'model', None) else None
    reasoning = args.reasoning if getattr(args, 'reasoning', None) else None

    common._eprint('Starting review...')
    if pr_url:
        common._eprint(f'   PR: {pr_url}')
    else:
        base_label = base or 'auto-detect'
        mode_label = 'blind dual-review jury' if is_jury else f'local diff (base: {base_label})'
        common._eprint(f'   Mode: {mode_label}')
    common._eprint(f'   Repo: {repo_path}')
    if not is_jury:
        common._eprint(f'   Backend: {backend_name}')
        common._eprint(f'   Max rounds: {max_rounds}')

    try:
        engine = ReviewEngine(language='en', backend=backend_name, model=model, reasoning=reasoning)
        if allow_unsafe_flag and getattr(engine, '_execution', None) is not None:
            try:
                engine._execution.allow_unsafe_pr_backend = True
            except AttributeError:
                pass
        if not is_jury:
            if engine.model:
                common._eprint(f'   Model: {engine.model}')
            if engine.reasoning:
                common._eprint(f'   Reasoning: {engine.reasoning}')

        if is_jury:
            from agent_mission_control.adapters import AVAILABLE_BACKENDS, get_adapter
            from agent_mission_control.core.gate_policy import evaluate_policy, load_effective_fail_on, load_suppression_rules
            from agent_mission_control.services.blind_jury_service import BlindJuryService

            raw_jb = (getattr(args, 'jury_backends', None) or '').strip()
            jury_backends = [b.strip() for b in raw_jb.split(',') if b.strip()] if raw_jb else None
            falsify = not bool(getattr(args, 'no_falsify_disagreements', False))
            task = engine.create_task(
                repo_path,
                pr_url=pr_url,
                base=base,
                review_focus=args.focus or '',
                include_paths=getattr(args, 'include_paths', None),
                exclude_paths=getattr(args, 'exclude_paths', None),
                preset=getattr(args, 'preset', None),
            )
            adapters_map = {name: get_adapter(name) for name in AVAILABLE_BACKENDS}
            mission_obj = getattr(engine, '_engine', None) or getattr(engine, '_mission')
            jury_svc = BlindJuryService(
                db=engine._db,
                mission=mission_obj,
                worktrees=engine._worktrees,
                artifacts=engine._artifacts,
                contexts=engine._contexts,
                adapters=adapters_map,
                execution=engine._execution,
                adapter_factory=lambda name, *, model=None, variant=None, reasoning=None: get_adapter(
                    name, model=model, variant=variant, reasoning=reasoning,
                ),
                allow_unsafe_pr_backend=allow_unsafe_override,
            )
            common._eprint('Running same-snapshot Blind Dual-Review Jury...')
            jury_res = jury_svc.run_jury_sync(
                task.id,
                backends=jury_backends,
                falsify_disagreements=falsify,
                timeout_sec=timeout,
                allow_unsafe_pr_backend=allow_unsafe_override,
            )
            jury_res['excluded_files'] = list(getattr(engine, '_last_excluded_files', []))
            jury_policy = evaluate_policy(
                jury_res.get('findings') or [],
                fail_on=load_effective_fail_on(repo_path, cli_fail_on=getattr(args, 'fail_on', None)),
                fail_on_new=bool(getattr(args, 'fail_on_new', False)),
                suppression_rules=load_suppression_rules(repo_path),
                verdict=jury_res.get('verdict'),
                has_error=not jury_res.get('ok') or bool(jury_res.get('error')),
            )
            jury_res['policy'] = jury_policy.to_dict()
            jury_res['passed'] = jury_policy.gate_passed
            pr_comment_result: dict | None = None
            if post_comment and jury_res.get('ok'):
                from agent_mission_control.services.pr_comment_service import publish_pr_comment, render_review_comment

                try:
                    comment_body = render_review_comment(jury_res, pr_url=pr_url)
                    pr_comment_result = publish_pr_comment(pr_url, comment_body, dry_run=dry_run)
                except Exception as exc:
                    common._review_error(
                        f'Failed to publish PR comment: {exc}',
                        code='pr_comment_failed',
                        output_format=output_format,
                    )
                jury_res['pr_comment'] = pr_comment_result
                if dry_run:
                    common._eprint(f'Dry run: rendered sticky PR comment for {pr_url} ({len(comment_body)} chars); not posted.')
                else:
                    common._eprint(f'{common._SYM_OK} PR comment {pr_comment_result["action"]}: {pr_comment_result.get("comment_url") or pr_url}')
            if output_format == 'json':
                common._print_json(jury_res)
            elif output_format == 'sarif':
                from agent_mission_control.services.sarif_exporter import jury_result_to_sarif

                sarif = jury_result_to_sarif(jury_res, repo_root=repo_path)
                if jury_res.get('excluded_files') and sarif.get('runs'):
                    sarif['runs'][0].setdefault('properties', {})['excluded_files'] = jury_res['excluded_files']
                common._print_json(sarif)
            else:
                from contextlib import redirect_stdout
                from io import StringIO
                buffer = StringIO()
                with redirect_stdout(buffer):
                    marker = common._SYM_OK if jury_res.get('passed') else common._SYM_FAIL
                    print(f'{marker} Blind Jury Verdict: {jury_res.get("verdict", "failed")}')
                    print(f'   Jurors: {", ".join(jury_res.get("jurors") or [])}')
                    if jury_res.get('summary'):
                        print(f'   {jury_res["summary"]}')
                    review_format._print_policy_summary(jury_res['policy'])
                    if jury_res.get('excluded_files'):
                        print(f'   Excluded {len(jury_res["excluded_files"])} file(s) by scope filter')
                    uncovered_jury_subs = jury_res.get('uncovered_submodules') or []
                    if uncovered_jury_subs:
                        print(
                            f'{common._SYM_WARN} Uncovered submodule(s) (uncommitted changes excluded from parent snapshot): '
                            f'{", ".join(uncovered_jury_subs)}'
                        )
                    if jury_res.get('error'):
                        print(f'{common._SYM_WARN} Error: {jury_res["error"]}')
                    if dry_run and pr_comment_result and pr_comment_result.get('body'):
                        print('\n--- PR Comment Preview (dry-run) ---')
                        print(pr_comment_result['body'])
                if common._REVIEW_OUTPUT_PATH is not None:
                    common._write_review_output(buffer.getvalue(), 'markdown')
                else:
                    sys.stdout.write(buffer.getvalue())
            if not jury_res.get('ok'):
                sys.exit(2)
            if args.exit_code and not jury_policy.gate_passed:
                sys.exit(1)
            sys.exit(0)

        report = engine.review(
            repo_path,
            pr_url=pr_url,
            base=base,
            review_focus=args.focus or '',
            max_rounds=max_rounds,
            timeout_sec=timeout,
            incremental=not getattr(args, 'no_incremental', False),
            include_paths=getattr(args, 'include_paths', None),
            exclude_paths=getattr(args, 'exclude_paths', None),
            preset=getattr(args, 'preset', None),
            fail_on=getattr(args, 'fail_on', None),
            fail_on_new=bool(getattr(args, 'fail_on_new', False)),
        )
    except KeyboardInterrupt:
        common._eprint(f'\n{common._SYM_FAIL} Review interrupted.')
        sys.exit(130)
    except Exception as exc:
        from agent_mission_control.core.config import UnsafePRBackendError

        if isinstance(exc, UnsafePRBackendError):
            common._review_error(
                str(exc),
                code='unsafe_pr_backend',
                output_format=output_format,
                hints=[
                    'Use a PR-safe backend (--backend codex, --backend claude-code, or direct-api),',
                    'or pass --allow-unsafe-pr-backend / set AMC_ALLOW_UNSAFE_PR_BACKEND=1 to override.',
                ],
            )
        if os.environ.get('AMC_DEBUG'):
            import traceback
            traceback.print_exc()
        common._review_error(
            f'Review could not run: {exc.__class__.__name__}: {exc}',
            code='unexpected_error',
            output_format=output_format,
            hints=['Re-run with AMC_DEBUG=1 for a traceback if the problem persists.'],
            recoverable=True,
        )

    verification_result: dict | None = None
    verify_with = (getattr(args, 'verify_with', None) or '').strip() or None
    if (
        verify_with
        and report.error is None
        and report.task_id
        and report.finding_count > 0
    ):
        from agent_mission_control.adapters import AVAILABLE_BACKENDS, get_adapter
        from agent_mission_control.services.verification_service import VerificationService

        common._eprint(f'Running Cold Falsification verification (verifier: {verify_with})...')
        try:
            adapters_map = {name: get_adapter(name) for name in AVAILABLE_BACKENDS}
            mission_obj = getattr(engine, '_engine', None) or getattr(engine, '_mission')
            verifier = VerificationService(
                db=engine._db,
                mission=mission_obj,
                worktrees=engine._worktrees,
                artifacts=engine._artifacts,
                adapters=adapters_map,
                execution=engine._execution,
                adapter_factory=lambda name, *, model=None, variant=None, reasoning=None: get_adapter(
                    name, model=model, variant=variant, reasoning=reasoning,
                ),
                allow_unsafe_pr_backend=allow_unsafe_override,
            )
            verification_result = verifier.run_verification_sync(
                report.task_id,
                backend=verify_with,
                timeout_sec=timeout,
                allow_unsafe_pr_backend=allow_unsafe_override,
            )
        except Exception as exc:
            verification_result = {
                'ok': False,
                'verifier_backend': verify_with,
                'error': str(exc),
            }

    tracked_findings_cache = None
    if getattr(report, 'task_id', None) and hasattr(engine, 'get_tracked_findings') and (output_format == 'sarif' or post_comment):
        try:
            tracked_findings_cache = engine.get_tracked_findings(report.task_id)
        except Exception as exc:
            label = 'for SARIF metadata' if output_format == 'sarif' else 'for PR comment metadata'
            common._eprint(f'{common._SYM_WARN} Could not load tracked findings {label}: {exc}')
            tracked_findings_cache = None

    verdict = str(getattr(report.verdict, 'value', report.verdict))
    pr_comment_result: dict | None = None
    if post_comment and report.error is None and verdict != 'failed':
        from agent_mission_control.services.pr_comment_service import publish_pr_comment, render_review_comment

        try:
            comment_body = render_review_comment(
                report,
                verification=verification_result,
                tracked_findings=tracked_findings_cache,
                pr_url=pr_url,
            )
            pr_comment_result = publish_pr_comment(pr_url, comment_body, dry_run=dry_run)
        except Exception as exc:
            common._review_error(
                f'Failed to publish PR comment: {exc}',
                code='pr_comment_failed',
                output_format=output_format,
            )
        if dry_run:
            common._eprint(f'Dry run: rendered sticky PR comment for {pr_url} ({len(comment_body)} chars); not posted.')
        else:
            common._eprint(f'{common._SYM_OK} PR comment {pr_comment_result["action"]}: {pr_comment_result.get("comment_url") or pr_url}')

    if output_format == 'json':
        payload = review_format._report_to_json(report, verification=verification_result)
        if pr_comment_result is not None:
            payload['pr_comment'] = pr_comment_result
        common._print_json(payload)
    elif output_format == 'sarif':
        from agent_mission_control.services.sarif_exporter import report_to_sarif

        sarif = report_to_sarif(
            report,
            verification=verification_result,
            tracked_findings=tracked_findings_cache,
            repo_root=repo_path,
        )
        if getattr(report, 'excluded_files', None) and sarif.get('runs'):
            sarif['runs'][0].setdefault('properties', {})['excluded_files'] = report.excluded_files
        common._print_json(sarif)
    else:
        if common._REVIEW_OUTPUT_PATH is not None:
            from contextlib import redirect_stdout
            from io import StringIO
            buffer = StringIO()
            with redirect_stdout(buffer):
                review_format._print_review_markdown(report, verification=verification_result)
                if dry_run and pr_comment_result and pr_comment_result.get('body'):
                    print('\n--- PR Comment Preview (dry-run) ---')
                    print(pr_comment_result['body'])
            common._write_review_output(buffer.getvalue(), 'markdown')
        else:
            review_format._print_review_markdown(report, verification=verification_result)
            if dry_run and pr_comment_result and pr_comment_result.get('body'):
                print('\n--- PR Comment Preview (dry-run) ---')
                print(pr_comment_result['body'])

    if report.error is not None:
        common._eprint(f'{common._SYM_FAIL} Review failed: {report.error.get("message", "unknown error")}')
        sys.exit(2)
    if verdict == 'failed':
        common._eprint(f'{common._SYM_FAIL} Review failed: the backend did not produce a usable review result.')
        sys.exit(2)
    if args.exit_code and not report.passed:
        sys.exit(1)
    sys.exit(0)


def cmd_review(args: argparse.Namespace) -> None:
    """Run review and clear per-invocation output routing even on exit paths."""
    try:
        _cmd_review_impl(args)
    finally:
        common._REVIEW_OUTPUT_PATH = None
