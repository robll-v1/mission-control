"""Tests for `amc doctor` CLI static probe command."""
from __future__ import annotations

import argparse
import json
from types import SimpleNamespace

import pytest

from agent_mission_control import cli
from agent_mission_control.api import routes_config
from agent_mission_control.core.backend_detector import BackendDetector


def test_amc_doctor_json_outputs_valid_payload_and_exit_code(isolated_config, monkeypatch, capsys):
    fake_cap = SimpleNamespace(
        name='codex',
        version='0.169.0',
        models=['gpt-6.1-terra'],
        command='codex',
    )
    monkeypatch.setattr(BackendDetector, 'detect_all', classmethod(lambda cls: [fake_cap]))
    monkeypatch.setattr(
        routes_config,
        'check_agent',
        lambda req: routes_config.CheckAgentResponse(
            ok=True,
            backend=req.backend,
            executable='codex',
            command=['codex', '--version'],
            exit_code=0,
            message='codex 0.169.0',
            model=req.model,
            reasoning=req.reasoning,
        ),
    )

    args = argparse.Namespace(backend=None, model=None, reasoning=None, json=True)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_doctor(args)
    assert exc.value.code == 0

    data = json.loads(capsys.readouterr().out)
    assert data['ok'] is True
    assert data['checked'] == 1
    assert data['backends'][0]['backend'] == 'codex'
    assert data['backends'][0]['isolation_profile'] == 'sandbox_read_only'
    assert data['backends'][0]['supports_untrusted_pr'] is True


def test_amc_doctor_text_displays_honest_isolation_tiers(isolated_config, monkeypatch, capsys):
    fake_caps = [
        SimpleNamespace(name='codex', version='0.180.0', models=[], command='codex'),
        SimpleNamespace(name='claude-code', version='2.1.337', models=[], command='claude'),
        SimpleNamespace(name='opencode', version='2.4.5', models=[], command='opencode'),
        SimpleNamespace(name='copilot', version='1.0.0', models=[], command='gh'),
    ]
    monkeypatch.setattr(BackendDetector, 'detect_all', classmethod(lambda cls: fake_caps))
    monkeypatch.setattr(
        routes_config,
        'check_agent',
        lambda req: routes_config.CheckAgentResponse(
            ok=True,
            backend=req.backend,
            executable=req.backend,
            command=[req.backend, '--version'],
            exit_code=0,
            message='ok',
            model=req.model,
            reasoning=req.reasoning,
        ),
    )

    args = argparse.Namespace(backend=None, model=None, reasoning=None, json=False)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_doctor(args)
    assert exc.value.code == 0

    out = capsys.readouterr().out
    assert '[sandbox_read_only | untrusted-PR safe]' in out
    assert '[readonly_isolated_config | untrusted-PR safe]' in out
    assert '[project_config_disabled | local-diff only (opt-in for PR)]' in out
    assert '[deny_tools_only | local-diff only (opt-in for PR)]' in out


def test_amc_doctor_exits_nonzero_when_no_backends_detected(isolated_config, monkeypatch, capsys):
    monkeypatch.setattr(BackendDetector, 'detect_all', classmethod(lambda cls: []))
    args = argparse.Namespace(backend=None, model=None, reasoning=None, json=True)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_doctor(args)
    assert exc.value.code == 1
    data = json.loads(capsys.readouterr().out)
    assert data['ok'] is False
    assert data['checked'] == 0
