"""Deterministic repository-relative path and diff filtering for reviews."""
from __future__ import annotations

import ast
import re
from typing import Sequence


def normalize_path(path: str) -> str:
    """Normalize a repository path to a POSIX relative spelling."""
    raw = str(path)
    if '\x00' in raw:
        return ''
    value = raw.replace('\\', '/')
    trailing_slash = value.endswith('/')
    value = re.sub(r'/+', '/', value).lstrip('/')
    parts: list[str] = []
    for part in value.split('/'):
        if not part or part == '.':
            continue
        if part == '..':
            if parts and parts[-1] != '..':
                parts.pop()
            else:
                parts.append('..')
        else:
            parts.append(part)
    if not parts:
        return ''
    normalized = '/'.join(parts)
    if trailing_slash and normalized != '..' and not normalized.endswith('/..'):
        normalized += '/'
    return normalized


def _collapse_glob_wildcards(pattern: str) -> str:
    """Collapse redundant globstar/wildcard runs to prevent catastrophic regex backtracking."""
    pattern = re.sub(r'\*{3,}', '**', pattern)
    pattern = re.sub(r'(?:^|(?<=/))(?:\*\*/)+', '**/', pattern)
    pattern = re.sub(r'(?:^|(?<=/))\*\*/\*\*(?=$|/)', '**', pattern)
    return pattern


def _glob_regex(pattern: str) -> re.Pattern[str]:
    pattern = _collapse_glob_wildcards(normalize_path(pattern))
    directory = pattern.endswith('/')
    pattern = pattern.rstrip('/')
    out = ['^']
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == '*':
            if i + 1 < len(pattern) and pattern[i + 1] == '*':
                i += 2
                if i < len(pattern) and pattern[i] == '/':
                    out.append('(?:.*/)?')
                    i += 1
                else:
                    out.append('.*')
                continue
            out.append('[^/]*')
        elif ch == '?':
            out.append('[^/]')
        elif ch == '[':
            end = i + 1
            if end < len(pattern) and pattern[end] in ('!', '^'):
                end += 1
            if end < len(pattern) and pattern[end] == ']':
                end += 1
            while end < len(pattern) and pattern[end] != ']':
                end += 1
            if end >= len(pattern):
                out.append(re.escape(ch))
            else:
                body = pattern[i + 1:end]
                neg = ''
                if body and body[0] in ('!', '^'):
                    neg = '^'
                    body = body[1:]
                # Escape backslashes and keep negated single-segment classes from matching '/'
                body = body.replace('\\', r'\\')
                if neg == '^' and '/' not in body:
                    body = f'{body}/'
                out.append(f'[{neg}{body}]')
                i = end
        else:
            out.append(re.escape(ch))
        i += 1
    if directory:
        out.append(r'(?:/.*)?')
    out.append('$')
    return re.compile(''.join(out))


def _matches(path: str, pattern: str) -> bool:
    normalized = normalize_path(pattern)
    if not normalized:
        return False
    if '/' not in normalized and any(ch in normalized for ch in '*?['):
        return bool(_glob_regex(normalized).match(path.rsplit('/', 1)[-1]))
    # A plain directory spelling denotes the directory and all descendants.
    if not any(ch in normalized for ch in '*?['):
        trimmed = normalized.rstrip('/')
        if '/' not in trimmed and not normalized.endswith('/'):
            return path.rsplit('/', 1)[-1] == trimmed or path.startswith(trimmed + '/')
        if normalized.endswith('/') or trimmed:
            return path == trimmed or path.startswith(trimmed + '/')
    return bool(_glob_regex(normalized).match(path))


def filter_review_paths(
    paths: Sequence[str], *, include_patterns: Sequence[str] = (), exclude_patterns: Sequence[str] = (),
) -> tuple[list[str], list[str]]:
    """Filter paths, with include selection first and excludes taking precedence."""
    includes = tuple(p for p in include_patterns if p)
    excludes = tuple(p for p in exclude_patterns if p)
    kept: list[str] = []
    excluded: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        path = normalize_path(raw)
        if not path or path in seen:
            continue
        seen.add(path)
        allowed = (not includes or any(_matches(path, p) for p in includes)) and not any(
            _matches(path, p) for p in excludes
        )
        (kept if allowed else excluded).append(path)
    return kept, excluded


def _unquote_git_token(token: str) -> str:
    if token.startswith('"') and token.endswith('"') and len(token) >= 2:
        try:
            decoded = ast.literal_eval(token)
            if isinstance(decoded, str):
                # Git C-quotes UTF-8 byte escapes (for example \303\251). Python's
                # string literal decoder maps those bytes directly to Latin-1 codepoints.
                if any(ord(c) > 127 for c in decoded):
                    try:
                        return decoded.encode('latin-1').decode('utf-8', errors='replace')
                    except UnicodeEncodeError:
                        return decoded
                return decoded
        except (SyntaxError, ValueError):
            return token[1:-1]
    return token


def _git_path(token: str, *, strip_prefix: str = '') -> str:
    unquoted = _unquote_git_token(token)
    if strip_prefix and unquoted.startswith(strip_prefix):
        unquoted = unquoted[len(strip_prefix):]
    return normalize_path(unquoted)


def filter_unified_diff(diff_text: str, allowed_paths: set[str]) -> str:
    """Keep diff sections with either side of the file pair in allowed_paths."""
    allowed = {p for p in (normalize_path(path) for path in allowed_paths) if p}
    lines = diff_text.splitlines(keepends=True)
    sections: list[list[str]] = []
    preamble: list[str] = []
    for line in lines:
        if line.startswith('diff --git '):
            sections.append([line])
        elif sections:
            sections[-1].append(line)
        else:
            preamble.append(line)
    result: list[str] = []
    for section in sections:
        header = section[0].rstrip('\r\n')[len('diff --git '):]
        # Git quotes paths containing whitespace/special bytes, so shlex handles
        # normal headers; quoted paths are C escapes decoded by _unquote_git_token.
        import shlex
        try:
            sides = shlex.split(header, posix=False)
        except ValueError:
            sides = []
        pairs: list[tuple[str, str]] = []
        if len(sides) == 2:
            pairs.append((
                _git_path(sides[0], strip_prefix='a/'),
                _git_path(sides[1], strip_prefix='b/'),
            ))
        else:
            # Git may leave spaces unquoted in this summary header. Try every
            # plausible a/... b/... boundary; a match against allowed paths
            # selects the unambiguous spelling (including names containing " b/").
            if header.startswith('a/'):
                for boundary in [m.start() for m in re.finditer(r' b/', header)]:
                    pairs.append((
                        normalize_path(header[2:boundary]),
                        normalize_path(header[boundary + 3:]),
                    ))
            # Also inspect explicit rename/file header lines for quoted/apostrophe names,
            # stopping strictly before hunk bodies so patch content cannot spoof headers.
            meta_paths: list[str] = []
            for meta in section[1:12]:
                stripped = meta.rstrip('\r\n')
                if stripped.startswith('@@ ') or stripped.startswith('Binary files '):
                    break
                if stripped.startswith('rename from '):
                    meta_paths.append(_git_path(stripped[len('rename from '):]))
                elif stripped.startswith('rename to '):
                    meta_paths.append(_git_path(stripped[len('rename to '):]))
                elif stripped.startswith('--- ') and stripped != '--- /dev/null':
                    meta_paths.append(_git_path(stripped[4:], strip_prefix='a/'))
                elif stripped.startswith('+++ '):
                    if stripped != '+++ /dev/null':
                        meta_paths.append(_git_path(stripped[4:], strip_prefix='b/'))
                    break
            for path in meta_paths:
                if path:
                    pairs.append((path, path))
        if any(old in allowed or new in allowed for old, new in pairs):
            result.extend(section)
    return ''.join(result)
