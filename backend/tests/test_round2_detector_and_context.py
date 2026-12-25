"""Regression tests for Codex Audit 2 fixes (ModelFilter namespaced IDs & diff truncation)."""
from __future__ import annotations

from agent_mission_control.core.backend_detector import ModelFilter
from agent_mission_control.core.context_compiler import ContextCompiler


def test_model_filter_prioritizes_provider_prefixed_models_and_excludes_leaf_previews():
    """Codex Audit 2 P2 repro: 105 filler IDs followed by openai/gpt-6 must keep openai/gpt-6."""
    filler = [f'vendor/model-{i:03d}' for i in range(105)]
    catalog = filler + [
        'openai/gpt-6.1-terra',
        'anthropic/claude-opus-4',
        'openai/gpt-5-preview',
        'acme/experimental-alpha',
        'old-vendor/gpt-4o',  # provider contains 'old', but leaf model 'gpt-4o' is valid & priority!
    ]
    filtered = ModelFilter.filter_models(catalog, max_models=50)
    assert len(filtered) == 50
    assert 'openai/gpt-6.1-terra' in filtered[:5]
    assert 'anthropic/claude-opus-4' in filtered[:5]
    assert 'old-vendor/gpt-4o' in filtered[:5]
    assert 'openai/gpt-5-preview' not in filtered
    assert 'acme/experimental-alpha' not in filtered


def test_context_compiler_keeps_midsize_diffs_untruncated_and_surfaces_omitted_hunks():
    """Codex Audit 2 P2 repro: diffs >1800 chars must not drop later hunks; huge diffs report omitted hunks."""
    padding = '\n'.join(f'+line_{i} = {i}  # padding text to exceed 1800 chars easily' for i in range(60))
    medium_diff = (
        'diff --git a/app.py b/app.py\n'
        '--- a/app.py\n'
        '+++ b/app.py\n'
        '@@ -1,2 +1,62 @@\n'
        f'{padding}\n'
        '@@ -200,1 +260,2 @@\n'
        '+dangerous_change()\n'
    )
    assert len(medium_diff) > 1800
    parsed = ContextCompiler._parse_unified_diff(medium_diff, ['app.py'])
    assert len(parsed) == 1
    assert parsed[0]['truncated'] is False
    assert 'dangerous_change()' in parsed[0]['patch']
    assert [h['new_start'] for h in parsed[0]['hunks']] == [1, 260]

    # When a file patch DOES exceed max_patch_chars, truncated metadata + omitted hunk lines are explicit
    parsed_tight = ContextCompiler._parse_unified_diff(medium_diff, ['app.py'], max_patch_chars=1000)
    assert parsed_tight[0]['truncated'] is True
    assert parsed_tight[0]['total_chars'] > 1000
    assert 'omitted hunks at lines: +260' in parsed_tight[0]['patch']
    assert [h['new_start'] for h in parsed_tight[0]['hunks']] == [1, 260]


def test_truncate_patch_reports_hunk_when_limit_splits_hunk_header():
    """Codex Round 2 self-review catch: a limit landing mid-@@ header must not drop that hunk from omitted notes."""
    patch = (
        'diff --git a/a.py b/a.py\n'
        '--- a/a.py\n'
        '+++ b/a.py\n'
        '@@ -1,1 +1,2 @@\n'
        '+ok()\n'
        '@@ -200,1 +260,2 @@\n'
        '+hidden_bug()\n'
    )
    second_hunk_idx = patch.index('@@ -200,1 +260,2 @@')
    # Place limit squarely in the middle of the second hunk header
    mid_header_limit = second_hunk_idx + 8
    truncated = ContextCompiler._truncate_patch(patch, limit=mid_header_limit)
    assert 'omitted hunks at lines: +260' in truncated
    assert '+hidden_bug()' not in truncated
