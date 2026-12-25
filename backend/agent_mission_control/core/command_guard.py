from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

from agent_mission_control.core.reviewer_selection import normalize_agent_name


BLOCKED_MARKER = 'Mission Control policy blocked command during static review.'
BLOCKED_COMMANDS = (
    'go',
    'make',
    'docker',
    'docker-compose',
    'podman',
    'npm',
    'pnpm',
    'yarn',
    'npx',
    'pytest',
    'python',
    'python3',
    'pip',
    'pip3',
    'uv',
    'uvx',
    'uvicorn',
    'cargo',
    'mvn',
    'gradle',
    'java',
    'gh',
    'curl',
    'wget',
    'nohup',
)
# Kept exported for backward compatibility; runtime inspection uses the
# shell-aware parser in `forbidden_command_reason`.
BLOCKED_PATTERN = re.compile(
    r'(^|\s)(go\s+(test|run|build|install)\b|make\b|docker\b|docker-compose\b|podman\b|npm\b|pnpm\b|yarn\b|npx\b|pytest\b|python3?\b|pip3?\b|uvx?\b|uvicorn\b|cargo\b|mvn\b|gradle\b|java\b|gh\b|curl\b|wget\b|nohup\b)',
    re.IGNORECASE,
)

_BLOCKED_REASON = 'runtime/build/test command is blocked in static review mode'

_ENV_ASSIGNMENT_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=.*$', re.DOTALL)
_REDIR_TOKEN_RE = re.compile(r'^(?:\d+|&)?(?:>>?|<<?|<&|>&|<>|&>>?)')
_EXE_EXT_RE = re.compile(r'\.(?:exe|cmd|bat|ps1|com)$', re.IGNORECASE)

_ALWAYS_BLOCKED_EXES = frozenset({
    'make',
    'gmake',
    'cmake',
    'ninja',
    'bazel',
    'docker',
    'docker-compose',
    'podman',
    'npm',
    'pnpm',
    'yarn',
    'npx',
    'pnpx',
    'bun',
    'bunx',
    'deno',
    'uvicorn',
    'cargo',
    'mvn',
    'mvnw',
    'gradle',
    'gradlew',
    'java',
    'javac',
    'gh',
    'curl',
    'wget',
    'nohup',
    'pipx',
    'poetry',
    'pipenv',
    'pdm',
    'hatch',
    'tox',
    'nox',
    'uvx',
})

_VERSIONED_BLOCKED_EXE_PATTERNS = (
    re.compile(r'^python(?:\d+(?:\.\d+)*)?$'),
    re.compile(r'^pypy(?:\d+(?:\.\d+)*)?$'),
    re.compile(r'^py\.?test(?:-\d+(?:\.\d+)*)?$'),
    re.compile(r'^pip(?:\d+(?:\.\d+)*)?$'),
)

_GO_BLOCKED_SUBCOMMANDS = frozenset({
    'test', 'run', 'build', 'install', 'generate', 'get', 'vet', 'mod', 'tool',
})
_GO_VALUE_FLAGS = frozenset({'-c'})  # lowercased `-C`

_UV_BLOCKED_SUBCOMMANDS = frozenset({
    'run', 'pip', 'sync', 'add', 'remove', 'tool', 'venv', 'build', 'publish',
    'python', 'lock', 'init', 'export', 'tree',
})
_UV_VALUE_FLAGS = frozenset({
    '--directory', '--project', '--python', '--config-file', '--cache-dir',
    '--index-url', '--default-index', '--find-links', '--color', '-p',
})

_SHELL_EXES = frozenset({
    'bash', 'sh', 'zsh', 'dash', 'ash', 'ksh', 'fish', 'cmd', 'powershell', 'pwsh',
})
_SHELL_KEYWORDS = frozenset({
    '!', 'if', 'then', 'elif', 'else', 'fi', 'do', 'done', 'while', 'until',
    'time', '{', '}', '(', ')',
})

_ENV_VALUE_FLAGS = frozenset({'-u', '--unset', '-c', '--chdir'})
_SUDO_VALUE_FLAGS = frozenset({'-u', '-g', '-p', '-r', '-t', '-c', '-h', '-a'})
_NICE_VALUE_FLAGS = frozenset({'-n', '--adjustment'})
_TIMEOUT_VALUE_FLAGS = frozenset({'-k', '--kill-after', '-s', '--signal'})
_XARGS_VALUE_FLAGS = frozenset({'-a', '-d', '-e', '-i', '-l', '-n', '-p', '-s', '-j'})
_STDBUF_VALUE_FLAGS = frozenset({'-i', '-o', '-e'})

# ── Subprocess Environment Hardening ─────────────────────────────────────────
# Dynamic-linker, runtime, shell-startup, and git/ssh hook injection variables
# that must never be inherited by — or injected via `extra_env` into — untrusted
# review agent subprocesses.
_INJECTION_ENV_EXACT = frozenset({
    'LD_PRELOAD',
    'LD_LIBRARY_PATH',
    'LD_AUDIT',
    'LD_DEBUG',
    'LD_CONFIG',
    'DYLD_INSERT_LIBRARIES',
    'DYLD_LIBRARY_PATH',
    'DYLD_FRAMEWORK_PATH',
    'DYLD_FALLBACK_LIBRARY_PATH',
    'DYLD_FALLBACK_FRAMEWORK_PATH',
    'NODE_OPTIONS',
    'NODE_PATH',
    'PYTHONSTARTUP',
    'PYTHONPATH',
    'PYTHONHOME',
    'PYTHONUSERBASE',
    'PYTHONINSPECT',
    'PYTHONBREAKPOINT',
    'PERL5OPT',
    'PERL5LIB',
    'RUBYOPT',
    'RUBYLIB',
    'JAVA_TOOL_OPTIONS',
    '_JAVA_OPTIONS',
    'MAVEN_OPTS',
    'GRADLE_OPTS',
    'BASH_ENV',
    'ENV',
    'ZDOTDIR',
    'PROMPT_COMMAND',
    'CDPATH',
    'FPATH',
    'IFS',
    'GLOBIGNORE',
    'GIT_SSH_COMMAND',
    'GIT_SSH',
    'GIT_PROXY_COMMAND',
    'GIT_ASKPASS',
    'SSH_ASKPASS',
    'SSH_AUTH_SOCK',
    'GIT_CONFIG_PARAMETERS',
    'GIT_CONFIG_COUNT',
    'GIT_CONFIG_GLOBAL',
    'GIT_CONFIG_SYSTEM',
    'GIT_EXEC_PATH',
    'GIT_TEMPLATE_DIR',
    'GIT_EXTERNAL_DIFF',
    'GIT_PAGER',
    'GIT_EDITOR',
    'GIT_DIR',
    'GIT_WORK_TREE',
    'GIT_INDEX_FILE',
    'GIT_OBJECT_DIRECTORY',
    'GIT_ALTERNATE_OBJECT_DIRECTORIES',
})

_INJECTION_ENV_PREFIXES = (
    'LD_',
    'DYLD_',
    'BASH_FUNC_',
    'GIT_CONFIG_KEY_',
    'GIT_CONFIG_VALUE_',
)

# Strict allowlist: when `scrub_secrets=True` (default), review subprocesses ONLY
# receive explicitly permitted OS/runtime/proxy/TLS variables plus the active
# backend's own auth/config variables. Arbitrary unknown corporate/user secrets
# (e.g. MY_COMPANY_API_SECRET, INTERNAL_PROD_DB_PASS, CUSTOM_JWT_KEY) are
# dropped by default rather than relying on a finite secret blocklist.
_CORE_ALLOWED_ENV_EXACT = frozenset({
    'PATH',
    'HOME',
    'USER',
    'LOGNAME',
    'SHELL',
    'TMPDIR',
    'TEMP',
    'TMP',
    'LANG',
    'LANGUAGE',
    'TZ',
    'TERM',
    'COLORTERM',
    'NO_COLOR',
    'FORCE_COLOR',
    'CI',
    'XDG_CONFIG_HOME',
    'XDG_DATA_HOME',
    'XDG_CACHE_HOME',
    'XDG_STATE_HOME',
    'XDG_RUNTIME_DIR',
})

_CORE_ALLOWED_ENV_PREFIXES = (
    'LC_',
)

_WINDOWS_ALLOWED_ENV_EXACT = frozenset({
    'SYSTEMROOT',
    'SYSTEMDRIVE',
    'WINDIR',
    'COMSPEC',
    'PATHEXT',
    'APPDATA',
    'LOCALAPPDATA',
    'USERPROFILE',
    'HOMEDRIVE',
    'HOMEPATH',
    'PROGRAMDATA',
    'PROGRAMFILES',
    'PROGRAMFILES(X86)',
    'COMMONPROGRAMFILES',
    'COMMONPROGRAMFILES(X86)',
    'OS',
    'NUMBER_OF_PROCESSORS',
    'PROCESSOR_ARCHITECTURE',
    'USERNAME',
    'USERDOMAIN',
})

_PROXY_TLS_ALLOWED_ENV_EXACT = frozenset({
    'HTTP_PROXY',
    'HTTPS_PROXY',
    'ALL_PROXY',
    'NO_PROXY',
    'SSL_CERT_FILE',
    'SSL_CERT_DIR',
    'REQUESTS_CA_BUNDLE',
    'CURL_CA_BUNDLE',
    'NODE_EXTRA_CA_CERTS',
    'NODE_USE_SYSTEM_CA',
})

_BASE_ALLOWED_ENV_EXACT = (
    _CORE_ALLOWED_ENV_EXACT
    | _WINDOWS_ALLOWED_ENV_EXACT
    | _PROXY_TLS_ALLOWED_ENV_EXACT
)

_BASE_ALLOWED_ENV_PREFIXES = _CORE_ALLOWED_ENV_PREFIXES

# Backend-scoped auth/config allowlists: only the active backend's explicit
# variables are forwarded; unspecified (`None`) or unknown backends receive
# core OS + Windows runtime + proxy/TLS variables only.
_BACKEND_ALLOWED_ENV: dict[str, tuple[frozenset[str], tuple[str, ...]]] = {
    'codex': (
        frozenset({
            'OPENAI_API_KEY',
            'OPENAI_BASE_URL',
            'OPENAI_ORG_ID',
            'OPENAI_PROJECT',
        }),
        ('CODEX_',),
    ),
    'claude-code': (
        frozenset({
            'ANTHROPIC_API_KEY',
            'ANTHROPIC_BASE_URL',
            'ANTHROPIC_AUTH_TOKEN',
            'ANTHROPIC_MODEL',
            'ANTHROPIC_CUSTOM_HEADERS',
            'CLAUDE_CONFIG_DIR',
            'CLAUDE_API_KEY',
        }),
        ('ANTHROPIC_DEFAULT_', 'CLAUDE_CODE_'),
    ),
    'opencode': (
        frozenset(),
        ('OPENCODE_',),
    ),
    'copilot': (
        frozenset({
            'GH_TOKEN',
            'GITHUB_TOKEN',
            'GH_HOST',
            'GH_CONFIG_DIR',
        }),
        ('COPILOT_',),
    ),
}


def _matches_prefix(upper: str, prefixes: tuple[str, ...]) -> bool:
    return any(len(upper) > len(prefix) and upper.startswith(prefix) for prefix in prefixes)


def _is_injection_env_var(key: str) -> bool:
    upper = key.upper()
    if upper in _INJECTION_ENV_EXACT:
        return True
    return _matches_prefix(upper, _INJECTION_ENV_PREFIXES)


def _is_allowed_env_var(key: str, *, active_backend: str | None) -> bool:
    if _is_injection_env_var(key):
        return False
    upper = key.upper()
    if upper in _BASE_ALLOWED_ENV_EXACT or _matches_prefix(upper, _BASE_ALLOWED_ENV_PREFIXES):
        return True
    if active_backend is not None:
        backend_spec = _BACKEND_ALLOWED_ENV.get(active_backend)
        if backend_spec is not None:
            exact_names, prefixes = backend_spec
            if upper in exact_names or _matches_prefix(upper, prefixes):
                return True
    return False


def scrub_subprocess_env(
    base_env: Mapping[str, str] | None = None,
    *,
    backend: str | None = None,
    scrub_secrets: bool = True,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a sanitized subprocess environment built from a strict allowlist.

    When ``scrub_secrets=True`` (the default), constructs the child environment
    strictly from explicit allowlists of essential OS/POSIX/Windows runtime,
    network proxy/TLS CA, and active-backend auth/config variables so arbitrary
    unknown host secrets (cloud, database, SaaS, corporate tokens, or sibling
    provider keys) are never inherited. Loader, shell-startup, and git/SSH
    injection variables are rejected unconditionally, including from
    ``extra_env``.
    """
    source = os.environ if base_env is None else base_env
    active_backend = normalize_agent_name(backend)
    env: dict[str, str] = {}
    for raw_k, raw_v in source.items():
        key = str(raw_k)
        val = str(raw_v)
        if not key or '=' in key or '\x00' in key or '\x00' in val:
            continue
        if scrub_secrets:
            if not _is_allowed_env_var(key, active_backend=active_backend):
                continue
        elif _is_injection_env_var(key):
            continue
        env[key] = val

    if extra_env:
        for raw_key, raw_val in extra_env.items():
            key = str(raw_key)
            val = str(raw_val)
            if not key or '=' in key or '\x00' in key or '\x00' in val:
                continue
            if _is_injection_env_var(key):
                continue
            if sys.platform == 'win32':
                for existing in [k for k in env if k.upper() == key.upper() and k != key]:
                    env.pop(existing, None)
            env[key] = val
    return env


def prepare_static_review_env(
    runtime_root: str | os.PathLike[str],
    base_env: Mapping[str, str] | None = None,
    *,
    backend: str | None = None,
    scrub_secrets: bool = True,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Scrub host secrets/injection vars and prepend no-op shims for static review.

    This is a defense-in-depth guard-rail alongside CLI read-only sandboxing:
    anything invoking an absolute path (``/usr/bin/python``, ``C:\\Python\\python.exe``)
    bypasses PATH shims, so strict backend isolation remains primary.

    On Windows a bare extensionless file is never executable — command lookup
    only considers the suffixes in ``PATHEXT`` — so a ``.cmd`` shim is written
    alongside the POSIX one. Without it the policy silently does nothing there.
    """
    env = scrub_subprocess_env(
        base_env,
        backend=backend,
        scrub_secrets=scrub_secrets,
        extra_env=extra_env,
    )
    bin_dir = Path(runtime_root)
    if not bin_dir.is_absolute():
        bin_dir = bin_dir.resolve()
    bin_dir = bin_dir / 'review_policy_bin'
    bin_dir.mkdir(parents=True, exist_ok=True)
    for command in BLOCKED_COMMANDS:
        path = bin_dir / command
        path.write_text(
            '#!/usr/bin/env bash\n'
            f'echo "{BLOCKED_MARKER}" >&2\n'
            'echo "Command: $0 $*" >&2\n'
            'exit 97\n',
            encoding='utf-8',
        )
        path.chmod(0o755)
        if sys.platform == 'win32':
            (bin_dir / f'{command}.cmd').write_text(
                '@echo off\r\n'
                f'echo {BLOCKED_MARKER} 1>&2\r\n'
                f'echo Command: {command} %* 1>&2\r\n'
                'exit /b 97\r\n',
                encoding='utf-8',
            )
    legacy_node = bin_dir / 'node'
    if legacy_node.exists():
        legacy_node.unlink()
    existing_path = env.get('PATH')
    if existing_path is None:
        for alt_key in list(env.keys()):
            if alt_key.upper() == 'PATH':
                existing_path = env.pop(alt_key)
                break
    env['PATH'] = f'{bin_dir}{os.pathsep}{existing_path or ""}'
    env['AMC_STATIC_REVIEW'] = '1'
    return env


def _normalize_executable(raw: str) -> str:
    """Return lowercase basename with Windows executable suffix stripped."""
    cleaned = raw.strip().strip('"').strip("'")
    if not cleaned:
        return ''
    leaf = re.split(r'[/\\]', cleaned)[-1]
    leaf = _EXE_EXT_RE.sub('', leaf)
    return leaf.lower()


def _normalize_executable_candidates(raw: str) -> list[str]:
    """Return normalized executable names handling Windows paths and POSIX backslash escapes."""
    cleaned = raw.strip().strip('"').strip("'")
    if not cleaned:
        return []
    candidates: list[str] = []
    primary = _normalize_executable(cleaned)
    if primary:
        candidates.append(primary)
    if '\\' in cleaned:
        # Also catch POSIX mid-word backslash obfuscation like `py\thon3` or `/usr/bin/py\test`.
        posix_leaf = cleaned.rsplit('/', 1)[-1].replace('\\', '')
        posix_norm = _EXE_EXT_RE.sub('', posix_leaf).lower()
        if posix_norm and posix_norm not in candidates:
            candidates.append(posix_norm)
    return candidates


def _extract_dollar_subst(text: str, start: int) -> tuple[str, int]:
    """Extract inner command from `$(...)` starting at index of `$`."""
    i = start + 2  # skip "$("
    n = len(text)
    depth = 1
    in_single = False
    in_double = False
    buf: list[str] = []
    while i < n and depth > 0:
        ch = text[i]
        if in_single:
            if ch == "'":
                in_single = False
            buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == '\\' and i + 1 < n:
                buf.append(ch)
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            buf.append(ch)
            i += 1
            continue
        if ch == '\\' and i + 1 < n:
            buf.append(ch)
            buf.append(text[i + 1])
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == '(':
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ')':
            depth -= 1
            if depth == 0:
                i += 1
                break
            buf.append(ch)
            i += 1
            continue
        buf.append(ch)
        i += 1
    return ''.join(buf), i


def _extract_backtick_subst(text: str, start: int) -> tuple[str, int]:
    """Extract inner command from `` `...` `` starting at opening backtick."""
    i = start + 1
    n = len(text)
    buf: list[str] = []
    while i < n:
        ch = text[i]
        if ch == '\\' and i + 1 < n and text[i + 1] in ('`', '\\', '$'):
            buf.append(text[i + 1])
            i += 2
            continue
        if ch == '`':
            i += 1
            break
        buf.append(ch)
        i += 1
    return ''.join(buf), i


def _split_shell_segments(command: str) -> tuple[list[list[str]], list[str]]:
    """Split a shell command into simple-command argv segments plus embedded subshells.

    Respects single/double quoting and backslash escaping without raising on
    malformed quotes. Captures `$(...)` and backtick command substitutions in
    unquoted or double-quoted contexts (never inside single quotes).
    """
    segments: list[list[str]] = []
    substitutions: list[str] = []
    current_tokens: list[str] = []
    token_buf: list[str] = []
    has_token = False

    def flush_token() -> None:
        nonlocal has_token
        if has_token or token_buf:
            current_tokens.append(''.join(token_buf))
            token_buf.clear()
            has_token = False

    def flush_segment() -> None:
        flush_token()
        if current_tokens:
            segments.append(list(current_tokens))
            current_tokens.clear()

    i = 0
    n = len(command)
    in_single = False
    in_double = False

    while i < n:
        ch = command[i]

        if in_single:
            if ch == "'":
                in_single = False
            else:
                token_buf.append(ch)
            i += 1
            continue

        if in_double:
            if ch == '\\' and i + 1 < n and command[i + 1] in ('"', '\\', '$', '`', '\n'):
                if command[i + 1] != '\n':
                    token_buf.append(command[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
                i += 1
                continue
            if ch == '$' and i + 1 < n and command[i + 1] == '(':
                inner, next_i = _extract_dollar_subst(command, i)
                if inner.strip():
                    substitutions.append(inner)
                token_buf.append('$(' + inner + ')')
                i = next_i
                continue
            if ch == '`':
                inner, next_i = _extract_backtick_subst(command, i)
                if inner.strip():
                    substitutions.append(inner)
                token_buf.append('`' + inner + '`')
                i = next_i
                continue
            token_buf.append(ch)
            i += 1
            continue

        # Unquoted context
        if ch == '#':
            # Shell comment starts only at the start of a token
            if not has_token and not token_buf:
                while i < n and command[i] != '\n':
                    i += 1
                continue
            token_buf.append(ch)
            has_token = True
            i += 1
            continue

        if ch == '\\' and i + 1 < n:
            nxt = command[i + 1]
            if nxt == '\n':
                i += 2
                continue
            if nxt in (' ', '\t', '"', "'", ';', '&', '|', '(', ')', '$', '`', '<', '>', '#'):
                token_buf.append(nxt)
                has_token = True
                i += 2
                continue
            # Preserve backslash for Windows paths (e.g. `C:\Python313\python.exe`)
            # while still handling POSIX backslash obfuscation during normalization.
            token_buf.append(ch)
            has_token = True
            i += 1
            continue

        if ch == "'":
            in_single = True
            has_token = True
            i += 1
            continue

        if ch == '"':
            in_double = True
            has_token = True
            i += 1
            continue

        if ch == '$' and i + 1 < n and command[i + 1] == '(':
            inner, next_i = _extract_dollar_subst(command, i)
            if inner.strip():
                substitutions.append(inner)
            token_buf.append('$(' + inner + ')')
            has_token = True
            i = next_i
            continue

        if ch == '`':
            inner, next_i = _extract_backtick_subst(command, i)
            if inner.strip():
                substitutions.append(inner)
            token_buf.append('`' + inner + '`')
            has_token = True
            i = next_i
            continue

        if ch in (' ', '\t', '\r'):
            flush_token()
            i += 1
            continue

        if ch in ('\n', ';'):
            flush_segment()
            i += 1
            continue

        if ch in ('&', '|'):
            # Keep fd redirections like `2>&1`, `>&2`, `&>/dev/null` attached
            if ch == '&' and token_buf and token_buf[-1] in ('>', '<'):
                token_buf.append(ch)
                has_token = True
                i += 1
                continue
            if ch == '&' and not has_token and not token_buf and i + 1 < n and command[i + 1] == '>':
                token_buf.append('&>')
                has_token = True
                i += 2
                continue
            flush_segment()
            if i + 1 < n and (command[i + 1] == ch or (ch == '|' and command[i + 1] == '&')):
                i += 2
            else:
                i += 1
            continue

        if ch in ('(', ')'):
            flush_segment()
            i += 1
            continue

        token_buf.append(ch)
        has_token = True
        i += 1

    flush_segment()
    return segments, substitutions


def _strip_redirections(tokens: list[str]) -> list[str]:
    """Remove shell I/O redirection tokens and their target paths."""
    cleaned: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        m = _REDIR_TOKEN_RE.match(tok)
        if m:
            # If the redirection operator stands alone (e.g. `>`, `2>`, `>>`),
            # skip the following filename argument too.
            if m.end() == len(tok):
                i += 2
            else:
                i += 1
            continue
        cleaned.append(tok)
        i += 1
    return cleaned


def _extract_shell_script(args: list[str]) -> str | None:
    """Return the script string passed to `<shell> -c/-lc/... <script>` if any."""
    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        low = tok.lower()
        if low in ('/c', '/k', '-command', '-c'):
            return args[i + 1] if i + 1 < n else None
        if tok.startswith('-') and not tok.startswith('--') and len(tok) > 1:
            flags = tok[1:]
            if 'c' in flags and all(ch.isalpha() for ch in flags):
                return args[i + 1] if i + 1 < n else None
            i += 1
            continue
        if tok == '--':
            break
        break
    return None


def _subcommand_after_flags(args: list[str], value_flags: frozenset[str]) -> str | None:
    """Return the first non-flag subcommand token (lowercased), skipping global flags."""
    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok == '--':
            return args[i + 1].lower() if i + 1 < n else None
        if tok.startswith('-'):
            low = tok.lower()
            if '=' in low:
                i += 1
                continue
            if low in value_flags:
                i += 2
                continue
            i += 1
            continue
        return tok.lower()
    return None


def _is_blocked_executable(exe: str, args: list[str]) -> bool:
    if not exe:
        return False
    if exe in _ALWAYS_BLOCKED_EXES:
        return True
    for pat in _VERSIONED_BLOCKED_EXE_PATTERNS:
        if pat.fullmatch(exe):
            return True
    if exe == 'go':
        sub = _subcommand_after_flags(args, _GO_VALUE_FLAGS)
        return sub in _GO_BLOCKED_SUBCOMMANDS
    if exe == 'uv':
        sub = _subcommand_after_flags(args, _UV_VALUE_FLAGS)
        return sub in _UV_BLOCKED_SUBCOMMANDS
    return False


def _skip_wrapper_flags(
    rest: list[str],
    value_flags: frozenset[str],
    *,
    skip_env_assignments: bool = False,
    skip_positional: int = 0,
) -> list[str]:
    """Strip flags (and optional env assignments / leading positional args) from a launcher wrapper."""
    idx = 0
    while idx < len(rest):
        tok = rest[idx]
        low = tok.lower()
        if tok == '--':
            idx += 1
            break
        if low in value_flags:
            idx += 2
            continue
        if tok.startswith('-'):
            idx += 1
            continue
        if skip_env_assignments and _ENV_ASSIGNMENT_RE.match(tok):
            idx += 1
            continue
        break
    idx = min(len(rest), idx + skip_positional)
    return rest[idx:]


_SIMPLE_WRAPPERS: dict[str, tuple[frozenset[str], bool, int]] = {
    'exec': (frozenset({'-a'}), False, 0),
    'sudo': (_SUDO_VALUE_FLAGS, True, 0),
    'nice': (_NICE_VALUE_FLAGS, False, 0),
    'timeout': (_TIMEOUT_VALUE_FLAGS, False, 1),
    'stdbuf': (_STDBUF_VALUE_FLAGS, False, 0),
    'xargs': (_XARGS_VALUE_FLAGS, False, 0),
}


def _inspect_segment(tokens: list[str], *, depth: int) -> str | None:
    if depth > 5 or not tokens:
        return None

    args = _strip_redirections(tokens)
    while args:
        head = args[0]
        if head in _SHELL_KEYWORDS:
            args = args[1:]
            continue
        if _ENV_ASSIGNMENT_RE.match(head):
            args = args[1:]
            continue

        candidates = _normalize_executable_candidates(head)
        if not candidates:
            return None
        rest = args[1:]

        if 'env' in candidates:
            idx = 0
            while idx < len(rest):
                tok = rest[idx]
                low = tok.lower()
                if tok == '--':
                    idx += 1
                    break
                if low in ('-s', '--split-string') and idx + 1 < len(rest):
                    reason = _forbidden_command_reason(rest[idx + 1], depth=depth + 1)
                    if reason:
                        return reason
                    idx += 2
                    continue
                if low.startswith('--split-string='):
                    reason = _forbidden_command_reason(tok.split('=', 1)[1], depth=depth + 1)
                    if reason:
                        return reason
                    idx += 1
                    continue
                if tok.startswith('-S') and len(tok) > 2:
                    reason = _forbidden_command_reason(tok[2:], depth=depth + 1)
                    if reason:
                        return reason
                    idx += 1
                    continue
                if low in _ENV_VALUE_FLAGS:
                    idx += 2
                    continue
                if tok.startswith('-'):
                    idx += 1
                    continue
                if _ENV_ASSIGNMENT_RE.match(tok):
                    idx += 1
                    continue
                break
            args = rest[idx:]
            continue

        if 'command' in candidates:
            idx = 0
            lookup_only = False
            while idx < len(rest):
                tok = rest[idx]
                if tok == '--':
                    idx += 1
                    break
                if tok.startswith('-') and len(tok) > 1:
                    if 'v' in tok[1:] or 'V' in tok[1:]:
                        lookup_only = True
                    idx += 1
                    continue
                break
            if lookup_only:
                return None
            args = rest[idx:]
            continue

        wrapper_key = next((cand for cand in candidates if cand in _SIMPLE_WRAPPERS), None)
        if wrapper_key is not None:
            value_flags, skip_env, skip_pos = _SIMPLE_WRAPPERS[wrapper_key]
            args = _skip_wrapper_flags(
                rest,
                value_flags,
                skip_env_assignments=skip_env,
                skip_positional=skip_pos,
            )
            continue

        if 'eval' in candidates:
            if rest:
                return _forbidden_command_reason(' '.join(rest), depth=depth + 1)
            return None

        if any(cand in _SHELL_EXES for cand in candidates):
            script = _extract_shell_script(rest)
            if script is not None:
                return _forbidden_command_reason(script, depth=depth + 1)
            return None

        if any(_is_blocked_executable(cand, rest) for cand in candidates):
            return _BLOCKED_REASON
        return None

    return None


def _forbidden_command_reason(command: str, *, depth: int) -> str | None:
    if depth > 5 or not command or not command.strip():
        return None
    segments, substitutions = _split_shell_segments(command)
    for segment in segments:
        reason = _inspect_segment(segment, depth=depth)
        if reason:
            return reason
    for sub in substitutions:
        reason = _forbidden_command_reason(sub, depth=depth + 1)
        if reason:
            return reason
    return None


def forbidden_command_reason(command: str) -> str | None:
    """Return a policy reason if ``command`` invokes a blocked runtime/build/test tool."""
    if not isinstance(command, str) or not command.strip():
        return None
    return _forbidden_command_reason(command, depth=0)
