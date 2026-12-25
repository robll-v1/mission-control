"""Utility CLI commands (`doctor`, `mcp`, `stats`, `hook`)."""
from __future__ import annotations

import argparse
import json
import sys

from agent_mission_control.core.paths import get_db_path, maybe_import_legacy_db

from . import common


# ── doctor command ────────────────────────────────────────────────────

def _adapter_isolation_info(backend_name: str) -> dict[str, object]:
    """Return honest isolation tier metadata for a backend without running subprocesses."""
    from agent_mission_control.adapters import get_adapter
    from agent_mission_control.adapters.direct_api_adapter import DirectAPIAdapter

    normalized = (backend_name or '').strip().lower()
    if normalized in ('direct_api', 'direct-api'):
        return {
            'isolation_profile': DirectAPIAdapter.isolation_profile,
            'supports_untrusted_pr': DirectAPIAdapter.supports_untrusted_pr,
        }
    try:
        adapter = get_adapter(backend_name)
    except KeyError:
        return {
            'isolation_profile': 'unknown',
            'supports_untrusted_pr': False,
        }
    return {
        'isolation_profile': str(getattr(adapter, 'isolation_profile', 'unisolated')),
        'supports_untrusted_pr': bool(getattr(adapter, 'supports_untrusted_pr', False)),
    }


def cmd_doctor(args: argparse.Namespace) -> None:
    """Run non-LLM static probes against installed (or specified) agent CLIs."""
    from fastapi import HTTPException
    from agent_mission_control.api.routes_config import CheckAgentRequest, check_agent
    from agent_mission_control.core.backend_detector import BackendDetector
    from agent_mission_control.core.config import resolve_backend_config

    target_backend = (getattr(args, 'backend', None) or '').strip() or None
    model = (getattr(args, 'model', None) or '').strip() or None
    reasoning = (getattr(args, 'reasoning', None) or '').strip() or None
    as_json = bool(getattr(args, 'json', False))

    checks: list[dict[str, object]] = []
    if target_backend:
        targets = [(target_backend, model, reasoning)]
    else:
        detected = BackendDetector.detect_all()
        targets = []
        for cap in detected:
            cfg = resolve_backend_config('.', backend=cap.name)
            targets.append((cap.name, model or cfg.get('model'), reasoning or cfg.get('reasoning')))

    for name, b_model, b_reasoning in targets:
        isolation = _adapter_isolation_info(name)
        try:
            res = check_agent(CheckAgentRequest(backend=name, model=b_model, reasoning=b_reasoning))
            checks.append({**res.model_dump(), **isolation})
        except HTTPException as exc:
            checks.append({
                'ok': False,
                'backend': name,
                'executable': '',
                'command': [],
                'exit_code': None,
                'message': str(exc.detail),
                'model': b_model,
                'reasoning': b_reasoning,
                **isolation,
            })

    overall_ok = bool(checks) and all(bool(item.get('ok')) for item in checks)
    payload = {
        'ok': overall_ok,
        'checked': len(checks),
        'backends': checks,
    }

    if as_json:
        common._print_json(payload)
    else:
        if not checks:
            print('No supported agent CLI detected on PATH (codex, claude, opencode, gh copilot).')
        else:
            for item in checks:
                mark = common._SYM_OK if item.get('ok') else common._SYM_FAIL
                bname = item.get('backend', '')
                bmodel = item.get('model') or 'CLI default'
                breason = item.get('reasoning') or 'Model default'
                iso_profile = item.get('isolation_profile') or 'unknown'
                pr_label = (
                    'untrusted-PR safe'
                    if item.get('supports_untrusted_pr')
                    else 'local-diff only (opt-in for PR)'
                )
                msg = item.get('message', '')
                print(f'{mark} {bname} ({bmodel} · {breason}) [{iso_profile} | {pr_label}]: {msg}')

    sys.exit(0 if overall_ok else 1)


# ── mcp command ───────────────────────────────────────────────────────

def cmd_mcp(args: argparse.Namespace) -> None:
    """Start MCP server (stdio mode)."""
    print('[amc mcp] Starting Mission Control MCP server (stdio)...', file=sys.stderr, flush=True)
    from agent_mission_control.mcp_server import serve
    serve()


def cmd_stats(args: argparse.Namespace) -> None:
    """Show persisted review analytics from the shared local database."""
    from agent_mission_control.core.db import Database
    from agent_mission_control.services.stats_service import compute_review_stats, render_stats_markdown

    maybe_import_legacy_db()
    db = Database(str(get_db_path()))
    try:
        repo_path = getattr(args, 'repo', None)
        if getattr(args, 'here', False):
            repo_path = '.'
        stats = compute_review_stats(db, repo_path=repo_path)
    finally:
        db.close()
    if getattr(args, 'json', False):
        common._print_json(stats)
    else:
        print(render_stats_markdown(stats), end='')


# ── hook command ──────────────────────────────────────────────────────

def cmd_hook(args: argparse.Namespace) -> None:
    from agent_mission_control.services import hook_service

    try:
        repo = args.repo
        if args.hook_action == 'install':
            result = hook_service.install_pre_push_hook(
                repo, backend=args.backend, preset=args.preset, jury=args.jury,
                verify_with=args.verify_with, base=args.base, timeout=args.timeout,
            )
        elif args.hook_action == 'uninstall':
            result = hook_service.uninstall_pre_push_hook(repo)
        else:
            result = hook_service.get_hook_status(repo)
    except (OSError, ValueError) as exc:
        if args.json:
            common._print_json({'ok': False, 'error': str(exc)})
            sys.exit(1)
        common._fail(str(exc))
    if args.json:
        common._print_json(result)
        return
    state = 'installed' if result.get('installed') else 'not installed'
    if args.hook_action == 'uninstall' and result.get('restored_previous'):
        state = 'previous hook restored'
    print(f'AMC pre-push hook {state}: {result["hook_path"]}')
    if result.get('chained_previous'):
        print('Chains the saved pre-push.amc-prev hook.')
    if result.get('options'):
        print(f'Options: {json.dumps(result["options"], ensure_ascii=False)}')
