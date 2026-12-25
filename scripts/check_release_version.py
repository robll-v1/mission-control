#!/usr/bin/env python3
"""Verify release and CI workflow version consistency across the repository.

Checks:
1. ``pyproject.toml`` ``[project].version`` matches ``frontend/package.json`` ``version``.
2. When ``--tag vX.Y.Z`` is supplied, ``X.Y.Z`` matches ``pyproject.toml`` version.
3. Active (non-comment) GitHub Actions workflow references in
   ``backend/agent_mission_control/services/ci_workflow.py`` and
   ``docs/github-actions.md`` (``robll-v1/mission-control@v<ver>`` and
   ``version: '<ver>'``, plus default ``action_ref`` / ``package_version``
   arguments in ``ci_workflow.py``) never point to a version newer than
   ``pyproject.toml``; when ``--tag vX.Y.Z`` is supplied, active fixed version
   references must match ``X.Y.Z`` (``main`` / ``latest`` remain valid).
4. When ``--check-git-tags`` is enabled, any active pinned ``@vX.Y.Z`` workflow
   reference must either match ``--tag`` or exist in ``git tag -l``.

Uses only Python 3.11+ standard library modules so it can run in CI and release
workflows before installing package dependencies.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_ACTION_REPO = 'robll-v1/mission-control'

_VERSION_RE = re.compile(
    r'^(?P<release>\d+(?:\.\d+)*)'
    r'(?:[-.]?(?P<pre_kind>a|alpha|b|beta|rc|pre|preview)(?:[-.]?(?P<pre_num>\d+))?)?'
    r'(?:\.?post[-.]?(?P<post_num>\d+))?'
    r'(?:[-.]?dev[-.]?(?P<dev_num>\d+))?'
    r'(?:\+[A-Za-z0-9.-]+)?$',
    re.IGNORECASE,
)

_PRE_KIND_RANK = {
    'a': 1,
    'alpha': 1,
    'b': 2,
    'beta': 2,
    'rc': 3,
    'pre': 3,
    'preview': 3,
}

_SHA_RE = re.compile(r'^[0-9a-fA-F]{40}$')
_TEMPLATE_PLACEHOLDER_RE = re.compile(r'^\{[A-Za-z_][A-Za-z0-9_]*\}$')

_FENCE_OPEN_RE = re.compile(r'^\s*(?P<fence>`{3,}|~{3,})(?P<info>.*)$')
_YAML_USES_RE = re.compile(
    r'^(?P<indent>\s*)(?P<dash>-\s+)?uses\s*:\s*(?P<quote>[\'"]?)(?P<action>[^\s@\'"]+)@(?P<ref>[^\s\'"]+)(?P=quote)\s*$'
)
_YAML_VERSION_RE = re.compile(
    r'^(?P<indent>\s*)(?P<dash>-\s+)?version\s*:\s*(?P<quote>[\'"]?)(?P<ver>[^\s\'"]+)(?P=quote)\s*$'
)
_YAML_LIST_ITEM_RE = re.compile(r'^(?P<indent>\s*)-\s+')


@dataclass(frozen=True)
class ParsedVersion:
    raw: str
    release: tuple[int, ...]
    stage: int
    pre_num: int
    post_num: int
    dev_flag: int
    dev_num: int


@dataclass(frozen=True)
class WorkflowRef:
    file_label: str
    line_no: int
    kind: str  # 'action_ref' or 'package_version'
    value: str


def parse_version(raw: str) -> ParsedVersion | None:
    """Parse a SemVer / PEP 440 version string into a comparable key."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    match = _VERSION_RE.fullmatch(text)
    if not match:
        return None
    release = tuple(int(part) for part in match.group('release').split('.'))
    pre_kind = match.group('pre_kind')
    pre_num = int(match.group('pre_num')) if match.group('pre_num') is not None else 0
    post_num = int(match.group('post_num')) if match.group('post_num') is not None else 0
    dev_num = int(match.group('dev_num')) if match.group('dev_num') is not None else 0
    has_post = match.group('post_num') is not None
    has_dev = match.group('dev_num') is not None

    if pre_kind is not None:
        stage = _PRE_KIND_RANK[pre_kind.lower()]
    elif has_post:
        stage = 5
    elif has_dev:
        stage = 0
    else:
        stage = 4

    # dev releases sort before non-dev releases within the same pre/post stage
    dev_flag = 0 if has_dev else 1
    return ParsedVersion(
        raw=text,
        release=release,
        stage=stage,
        pre_num=pre_num,
        post_num=post_num,
        dev_flag=dev_flag,
        dev_num=dev_num,
    )


def compare_versions(left: ParsedVersion, right: ParsedVersion) -> int:
    """Return -1 if left < right, 0 if equal, 1 if left > right."""
    max_len = max(len(left.release), len(right.release))
    l_rel = left.release + (0,) * (max_len - len(left.release))
    r_rel = right.release + (0,) * (max_len - len(right.release))
    l_key = (l_rel, left.stage, left.pre_num, left.post_num, left.dev_flag, left.dev_num)
    r_key = (r_rel, right.stage, right.pre_num, right.post_num, right.dev_flag, right.dev_num)
    if l_key < r_key:
        return -1
    if l_key > r_key:
        return 1
    return 0


def _strip_yaml_comment(line: str) -> str:
    """Strip YAML `# ...` comments outside single/double quotes."""
    in_single = False
    in_double = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and line[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == '\\' and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == '#' and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
        i += 1
    return line.rstrip()


def _is_amc_action(action_name: str) -> bool:
    return action_name == _ACTION_REPO or action_name.startswith(f'{_ACTION_REPO}/')


@dataclass
class _YamlStepGroup:
    indent: int
    action: str | None = None
    versions: list[tuple[int, str]] | None = None

    def __post_init__(self) -> None:
        if self.versions is None:
            self.versions = []


def _scan_yaml_lines(
    lines: list[tuple[int, str]],
    *,
    file_label: str,
) -> list[WorkflowRef]:
    """Extract active AMC ``uses:`` and ``version:`` refs from YAML lines.

    Tracks YAML list-item scopes with an indentation stack so earlier shallower
    lists (e.g. ``on.push.branches``) never merge subsequent ``steps:`` entries
    into one group, nested lists inside a step do not detach sibling keys, and
    ``version:`` inputs belonging to non-AMC actions are ignored regardless of
    key ordering within a step.
    """
    stack: list[_YamlStepGroup] = [_YamlStepGroup(indent=-1)]
    completed: list[_YamlStepGroup] = []
    refs: list[WorkflowRef] = []

    for line_no, raw_line in lines:
        cleaned = _strip_yaml_comment(raw_line)
        if not cleaned.strip():
            continue

        line_indent = len(cleaned) - len(cleaned.lstrip(' \t'))
        list_match = _YAML_LIST_ITEM_RE.match(cleaned)
        if list_match:
            item_indent = len(list_match.group('indent'))
            while len(stack) > 1 and stack[-1].indent >= item_indent:
                completed.append(stack.pop())
            stack.append(_YamlStepGroup(indent=item_indent))
        else:
            while len(stack) > 1 and stack[-1].indent >= line_indent:
                completed.append(stack.pop())

        current = stack[-1]
        uses_match = _YAML_USES_RE.match(cleaned)
        if uses_match:
            action = uses_match.group('action')
            ref = uses_match.group('ref')
            # Separate adjacent non-list `uses:` directives if concatenated in root scope.
            if current.action is not None:
                completed.append(stack.pop())
                current = _YamlStepGroup(indent=current.indent)
                stack.append(current)
            current.action = action
            if _is_amc_action(action) and not _TEMPLATE_PLACEHOLDER_RE.fullmatch(ref):
                refs.append(
                    WorkflowRef(
                        file_label=file_label,
                        line_no=line_no,
                        kind='action_ref',
                        value=ref,
                    )
                )
            continue

        version_match = _YAML_VERSION_RE.match(cleaned)
        if version_match:
            ver = version_match.group('ver')
            if not _TEMPLATE_PLACEHOLDER_RE.fullmatch(ver):
                assert current.versions is not None
                current.versions.append((line_no, ver))

    completed.extend(reversed(stack))
    for group in completed:
        if group.action is None or _is_amc_action(group.action):
            assert group.versions is not None
            for line_no, ver in group.versions:
                refs.append(
                    WorkflowRef(
                        file_label=file_label,
                        line_no=line_no,
                        kind='package_version',
                        value=ver,
                    )
                )

    refs.sort(key=lambda r: (r.line_no, r.kind, r.value))
    return refs


def _extract_ci_workflow_py_refs(path: Path, *, file_label: str) -> tuple[list[WorkflowRef], list[str]]:
    """Inspect ``ci_workflow.py`` for active YAML lines and default ref/version args."""
    errors: list[str] = []
    if not path.is_file():
        return [], [f'Missing workflow generator file: {file_label}']
    content = path.read_text(encoding='utf-8')
    numbered_lines = list(enumerate(content.splitlines(), start=1))
    refs = _scan_yaml_lines(numbered_lines, file_label=file_label)

    try:
        tree = ast.parse(content, filename=str(path))
    except SyntaxError as exc:
        return refs, [f'Failed to parse {file_label}: {exc}']

    module_str_constants: dict[str, tuple[str, int]] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    module_str_constants[target.id] = (stmt.value.value, getattr(stmt, 'lineno', 1))
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            module_str_constants[stmt.target.id] = (stmt.value.value, getattr(stmt, 'lineno', 1))

    def _record_str_literal(node: ast.AST | None, kind: str) -> None:
        raw_val: str | None = None
        line_no = getattr(node, 'lineno', 1) if node is not None else 1
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            raw_val = node.value
        elif isinstance(node, ast.Name) and node.id in module_str_constants:
            raw_val, line_no = module_str_constants[node.id]
        if raw_val is not None:
            val = raw_val.strip()
            if val and not _TEMPLATE_PLACEHOLDER_RE.fullmatch(val):
                refs.append(
                    WorkflowRef(
                        file_label=file_label,
                        line_no=line_no,
                        kind=kind,
                        value=val,
                    )
                )

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # Positional/keyword arguments with defaults
            pos_args = node.args.posonlyargs + node.args.args
            pos_defaults = node.args.defaults
            offset = len(pos_args) - len(pos_defaults)
            for idx, default_node in enumerate(pos_defaults):
                arg_name = pos_args[offset + idx].arg
                if arg_name == 'action_ref':
                    _record_str_literal(default_node, 'action_ref')
                elif arg_name == 'package_version':
                    _record_str_literal(default_node, 'package_version')
            # Keyword-only arguments with defaults
            for kw_arg, default_node in zip(node.args.kwonlyargs, node.args.kw_defaults):
                if default_node is None:
                    continue
                if kw_arg.arg == 'action_ref':
                    _record_str_literal(default_node, 'action_ref')
                elif kw_arg.arg == 'package_version':
                    _record_str_literal(default_node, 'package_version')
        elif isinstance(node, ast.Call):
            func_name = ''
            if isinstance(node.func, ast.Name):
                func_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                func_name = node.func.attr
            if func_name in {'render_ci_workflow', 'write_ci_workflow'}:
                for kw in node.keywords:
                    if kw.arg == 'action_ref':
                        _record_str_literal(kw.value, 'action_ref')
                    elif kw.arg == 'package_version':
                        _record_str_literal(kw.value, 'package_version')

    return refs, errors


def _extract_markdown_workflow_refs(path: Path, *, file_label: str) -> tuple[list[WorkflowRef], list[str]]:
    """Inspect ``docs/github-actions.md`` for active YAML workflow refs."""
    if not path.is_file():
        return [], [f'Missing GitHub Actions documentation file: {file_label}']

    content = path.read_text(encoding='utf-8')
    raw_lines = content.splitlines()

    refs: list[WorkflowRef] = []
    in_fence = False
    fence_char = ''
    fence_len = 0
    fence_is_yaml = False
    fence_block: list[tuple[int, str]] = []
    in_html_comment = False
    outside_yaml_lines: list[tuple[int, str]] = []

    for line_no, raw_line in enumerate(raw_lines, start=1):
        if in_fence:
            stripped = raw_line.strip()
            if (
                stripped
                and len(stripped) >= fence_len
                and set(stripped) == {fence_char}
            ):
                if fence_is_yaml and fence_block:
                    refs.extend(_scan_yaml_lines(fence_block, file_label=file_label))
                in_fence = False
                fence_char = ''
                fence_len = 0
                fence_is_yaml = False
                fence_block = []
                continue
            if fence_is_yaml:
                fence_block.append((line_no, raw_line))
            continue

        if in_html_comment:
            if '-->' in raw_line:
                in_html_comment = False
            continue
        stripped = raw_line.strip()
        if stripped.startswith('<!--'):
            if '-->' not in stripped[4:]:
                in_html_comment = True
            continue

        open_match = _FENCE_OPEN_RE.match(raw_line)
        if open_match:
            fence = open_match.group('fence')
            info = open_match.group('info').strip().split()[0].lower() if open_match.group('info').strip() else ''
            in_fence = True
            fence_char = fence[0]
            fence_len = len(fence)
            fence_is_yaml = info in {'', 'yaml', 'yml'}
            fence_block = []
            continue

        # Outside fenced code blocks, ignore Markdown prose and inline backticks,
        # while still catching un-fenced raw YAML workflow lines if present.
        cleaned = _strip_yaml_comment(raw_line)
        if _YAML_USES_RE.match(cleaned) or _YAML_VERSION_RE.match(cleaned):
            outside_yaml_lines.append((line_no, raw_line))

    if in_fence and fence_is_yaml and fence_block:
        refs.extend(_scan_yaml_lines(fence_block, file_label=file_label))
    if outside_yaml_lines:
        refs.extend(_scan_yaml_lines(outside_yaml_lines, file_label=file_label))

    return refs, []


def _list_git_tags(repo_root: Path) -> tuple[set[str] | None, str | None]:
    try:
        proc = subprocess.run(
            ['git', 'tag', '-l'],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            check=False,
        )
    except OSError as exc:
        return None, f'Failed to invoke git tag -l: {exc}'
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or '').strip()
        return None, f'git tag -l failed (exit {proc.returncode}): {detail}'
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}, None


def _load_pyproject_version(repo_root: Path) -> tuple[str | None, ParsedVersion | None, str | None]:
    path = repo_root / 'pyproject.toml'
    if not path.is_file():
        return None, None, 'Missing pyproject.toml'
    try:
        data = tomllib.loads(path.read_text(encoding='utf-8'))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return None, None, f'Failed to parse pyproject.toml: {exc}'
    project = data.get('project')
    version = project.get('version') if isinstance(project, dict) else None
    if not isinstance(version, str) or not version.strip():
        return None, None, 'pyproject.toml is missing [project].version'
    version = version.strip()
    parsed = parse_version(version)
    if parsed is None:
        return None, None, f'Invalid [project].version in pyproject.toml: {version!r}'
    return version, parsed, None


def _load_frontend_version(repo_root: Path) -> tuple[str | None, str | None]:
    path = repo_root / 'frontend' / 'package.json'
    if not path.is_file():
        return None, 'Missing frontend/package.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f'Failed to parse frontend/package.json: {exc}'
    version = data.get('version') if isinstance(data, dict) else None
    if not isinstance(version, str) or not version.strip():
        return None, 'frontend/package.json is missing "version"'
    version = version.strip()
    if parse_version(version) is None:
        return None, f'Invalid version in frontend/package.json: {version!r}'
    return version, None


def check_release_version(
    repo_root: Path = ROOT,
    *,
    tag: str | None = None,
    check_git_tags: bool = False,
    git_tags: set[str] | None = None,
) -> list[str]:
    """Run all release and CI workflow version consistency checks.

    Returns a list of error messages (empty list indicates all checks passed).
    """
    errors: list[str] = []

    pyproject_version, parsed_pyproject, pyproject_err = _load_pyproject_version(repo_root)
    if pyproject_err:
        errors.append(pyproject_err)

    frontend_version, frontend_err = _load_frontend_version(repo_root)
    if frontend_err:
        errors.append(frontend_err)

    if pyproject_version and frontend_version and pyproject_version != frontend_version:
        errors.append(
            f'Version mismatch: pyproject.toml ({pyproject_version}) != '
            f'frontend/package.json ({frontend_version})'
        )

    tag_clean: str | None = None
    tag_version: str | None = None
    if tag is not None:
        tag_clean = tag.strip()
        if tag != tag_clean or not tag_clean.startswith('v') or parse_version(tag_clean[1:]) is None:
            errors.append(
                f'Invalid --tag value {tag!r}: expected release tag of form vX.Y.Z'
            )
        else:
            tag_version = tag_clean[1:]
            if pyproject_version and tag_version != pyproject_version:
                errors.append(
                    f'Tag {tag_clean} (version {tag_version}) does not match '
                    f'pyproject.toml version ({pyproject_version})'
                )

    ci_py_rel = 'backend/agent_mission_control/services/ci_workflow.py'
    docs_md_rel = 'docs/github-actions.md'

    ci_refs, ci_errors = _extract_ci_workflow_py_refs(
        repo_root / 'backend' / 'agent_mission_control' / 'services' / 'ci_workflow.py',
        file_label=ci_py_rel,
    )
    errors.extend(ci_errors)

    doc_refs, doc_errors = _extract_markdown_workflow_refs(
        repo_root / 'docs' / 'github-actions.md',
        file_label=docs_md_rel,
    )
    errors.extend(doc_errors)

    all_refs = ci_refs + doc_refs

    resolved_git_tags: set[str] | None = git_tags
    if check_git_tags and resolved_git_tags is None:
        resolved_git_tags, git_err = _list_git_tags(repo_root)
        if git_err:
            errors.append(git_err)

    for ref in all_refs:
        loc = f'{ref.file_label}:{ref.line_no}'
        if ref.kind == 'action_ref':
            val = ref.value
            if val == 'main' or _SHA_RE.fullmatch(val):
                continue
            if val.startswith('v'):
                ver_str = val[1:]
                parsed_ref = parse_version(ver_str)
                if parsed_ref is None:
                    errors.append(
                        f'{loc}: invalid active workflow action ref "{_ACTION_REPO}@{val}"'
                    )
                    continue
                if parsed_pyproject is not None and compare_versions(parsed_ref, parsed_pyproject) > 0:
                    errors.append(
                        f'{loc}: active workflow action ref "{_ACTION_REPO}@{val}" is newer than '
                        f'pyproject.toml version {pyproject_version}'
                    )
                if tag_version is not None and ver_str != tag_version:
                    errors.append(
                        f'{loc}: active workflow action ref "{_ACTION_REPO}@{val}" does not match '
                        f'release tag {tag_clean} (expected "main" or "{tag_clean}")'
                    )
                if check_git_tags and resolved_git_tags is not None:
                    if val != tag_clean and val not in resolved_git_tags:
                        errors.append(
                            f'{loc}: pinned workflow action ref "{_ACTION_REPO}@{val}" does not '
                            f'exist in git tags (run `git tag -l`)'
                        )
            else:
                if parse_version(val) is not None:
                    errors.append(
                        f'{loc}: active workflow action ref "{_ACTION_REPO}@{val}" is a bare '
                        f'version missing leading "v" (expected "@v{val}", "@main", or a 40-char commit SHA)'
                    )
                elif val.startswith('V') and parse_version(val[1:]) is not None:
                    errors.append(
                        f'{loc}: active workflow action ref "{_ACTION_REPO}@{val}" uses uppercase "V" '
                        f'(expected "@v{val[1:]}", "@main", or a 40-char commit SHA)'
                    )
                elif tag_version is not None:
                    errors.append(
                        f'{loc}: active workflow action ref "{_ACTION_REPO}@{val}" is not '
                        f'"main", a full commit SHA, or release tag "{tag_clean}"'
                    )
        elif ref.kind == 'package_version':
            val = ref.value
            if val == 'latest':
                continue
            parsed_ver = parse_version(val)
            if parsed_ver is None:
                errors.append(
                    f'{loc}: invalid active workflow package version {val!r} '
                    f'(expected "latest" or a PyPI version without leading "v")'
                )
                continue
            if parsed_pyproject is not None and compare_versions(parsed_ver, parsed_pyproject) > 0:
                errors.append(
                    f'{loc}: active workflow package version {val!r} is newer than '
                    f'pyproject.toml version {pyproject_version}'
                )
            if tag_version is not None and val != tag_version:
                errors.append(
                    f'{loc}: active workflow package version {val!r} does not match '
                    f'release tag {tag_clean} (expected "latest" or {tag_version!r})'
                )

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Verify pyproject.toml, frontend/package.json, release tag, and CI workflow version consistency.',
    )
    parser.add_argument(
        '--root',
        type=Path,
        default=ROOT,
        help='Repository root directory (defaults to the repo containing this script).',
    )
    parser.add_argument(
        '--tag',
        default=None,
        help='Release git tag being built (e.g. v0.5.0).',
    )
    parser.add_argument(
        '--check-git-tags',
        action='store_true',
        help='Verify any active pinned @vX.Y.Z workflow ref matches --tag or exists in `git tag -l`.',
    )
    args = parser.parse_args(argv)

    errors = check_release_version(
        args.root,
        tag=args.tag,
        check_git_tags=args.check_git_tags,
    )
    if errors:
        print('Release version consistency check FAILED:', file=sys.stderr)
        for err in errors:
            print(f'  - {err}', file=sys.stderr)
        return 1

    pyproject_version, _, _ = _load_pyproject_version(args.root)
    tag_note = f' (tag {args.tag})' if args.tag else ''
    print(f'Release version consistency check passed: {pyproject_version}{tag_note}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
