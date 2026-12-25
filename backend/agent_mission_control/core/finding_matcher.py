"""Unified cross-agent, cross-language finding matching kernel.

Single source of truth for finding identity, normalization, canonical category
mapping, language-invariant code-symbol anchor extraction, hunk/proximity
scoring, and 1-to-1 optimal pairing shared by:
- ``core.finding_tracker.FindingTracker`` (SQLite cross-round tracking)
- ``services.blind_jury_service.BlindJuryService`` (same-snapshot dual jury)
- ``services.review_history.ReviewHistoryStore`` & ``core.round_plan``

Zero database, subprocess, HTTP, or MCP dependencies.
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

MATCH_THRESHOLD = 0.60
EXACT_FAST_PATH_SCORE = 0.90
DEFAULT_PROXIMITY_WINDOW = 15
DEFAULT_SEMANTIC_PROMOTE_CONFIDENCE = 0.70
DEFAULT_SEMANTIC_VETO_CONFIDENCE = 0.75
DEFAULT_MAX_SEMANTIC_PAIRS = 40

SEVERITY_RANK: dict[str, int] = {
    'critical': 4,
    'high': 3,
    'medium': 2,
    'low': 1,
    'info': 0,
}

_NON_SLUG_RE = re.compile(r'[^a-z0-9]+')
_TITLE_PUNCT_RE = re.compile(r'[^\w\s]', re.UNICODE)
_WHITESPACE_RE = re.compile(r'\s+')

_BACKTICK_RE = re.compile(r'`([^`\n]{2,100})`')
_HTTP_ROUTE_RE = re.compile(
    r'(?<![A-Za-z0-9_])(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(/[A-Za-z0-9_./{}:-]+)',
    re.IGNORECASE,
)
_STANDALONE_ROUTE_RE = re.compile(
    r'(?<![A-Za-z0-9_.:])(/[a-zA-Z][a-zA-Z0-9_-]*(?:/[a-zA-Z0-9_.{}:-]+)+)'
)
_DOTTED_SYMBOL_RE = re.compile(
    r'(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*(?:(?:\.|::|->)[A-Za-z_][A-Za-z0-9_]*)+)(?![A-Za-z0-9_])'
)
_FUNC_CALL_RE = re.compile(
    r'(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]{2,})\s*\('
)
_SNAKE_CASE_RE = re.compile(
    r'(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9]*_[A-Za-z0-9_]+)(?![A-Za-z0-9_])'
)
_CAMEL_CASE_RE = re.compile(
    r'(?<![A-Za-z0-9_])([a-z][a-z0-9]*[A-Z][A-Za-z0-9]*|[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*)(?![A-Za-z0-9_])'
)
_ASCII_TOKEN_RE = re.compile(r'(?<![A-Za-z0-9_])[A-Za-z0-9_]{3,}(?![A-Za-z0-9_])')
_CJK_CHAR_RE = re.compile(r'[\u4e00-\u9fff]')
_CJK_RUN_RE = re.compile(r'[\u4e00-\u9fff]{2,}')
_CJK_BIGRAM_RE = re.compile(r'^[\u4e00-\u9fff]{2}$')
_ROUTE_PARAM_RE = re.compile(r'(?:\{[^}]+\}|<[^>]+>|:[A-Za-z_][A-Za-z0-9_]*)')
_PATH_LINE_SUFFIX_RE = re.compile(r':\d+(?:-\d+)?$')

# Interchangeable Simplified Chinese orthographic variants in review findings.
_CJK_VARIANT_MAP: tuple[tuple[str, str], ...] = (
    ('泄露', '泄漏'),
    ('登陆', '登录'),
    ('帐号', '账号'),
    ('帐户', '账户'),
    ('缺省', '默认'),
)

# High-frequency generic Chinese review boilerplate stripped before bigram
# extraction and CJK title similarity so unrelated pure-Chinese findings in the
# same file never falsely merge on shared review phrasing.
_CJK_STOPWORDS: frozenset[str] = frozenset({
    '存在', '问题', '导致', '可能', '需要', '代码', '文件', '逻辑', '处理',
    '引起', '造成', '引发', '属于', '进行', '使用', '通过', '采用', '调用',
    '执行', '实现', '完成', '直接', '相关', '对应', '当前', '此处', '这里',
    '这段', '这个', '这种', '以下', '如下', '上述', '其他', '另外', '时候',
    '情况', '场景', '过程', '流程', '操作', '方式', '方法', '函数', '接口',
    '功能', '模块', '内容', '检查', '避免', '防止', '确保', '保证', '建议',
    '应该', '应当', '必须', '务必', '潜在', '容易', '严重', '风险', '漏洞',
    '隐患', '缺陷', '警告', '提示', '错误', '异常', '故障', '没有', '未能',
    '无法', '不能',
})
_CJK_STOPWORD_RE = re.compile(
    '|'.join(re.escape(w) for w in sorted(_CJK_STOPWORDS, key=lambda w: (-len(w), w)))
)
# Unambiguous single-character Chinese grammatical particles used only as
# segment boundaries (avoiding characters that occur inside CS terms like 并发/请求/内存/过期).
_CJK_PARTICLE_RE = re.compile(r'[的了把被将且但也仍该此这那某]')

_FILE_EXTENSIONS = frozenset({
    'py', 'go', 'js', 'jsx', 'ts', 'tsx', 'rs', 'java', 'kt', 'rb', 'php',
    'c', 'cc', 'cpp', 'h', 'hpp', 'cs', 'swift', 'sh', 'bash', 'zsh', 'sql',
    'json', 'yaml', 'yml', 'toml', 'xml', 'html', 'css', 'scss', 'md', 'txt',
    'csv', 'ini', 'cfg', 'conf', 'lock', 'env', 'db', 'sqlite', 'log',
})

_NON_ROUTE_PREFIXES = ('/dev/', '/usr/', '/etc/', '/var/', '/tmp/', '/proc/', '/sys/', '/home/', '/users/')

_CONTENT_STOPWORDS = frozenset({
    'the', 'and', 'for', 'with', 'not', 'are', 'this', 'that', 'from', 'into',
    'can', 'via', 'use', 'using', 'may', 'when', 'where', 'without', 'should',
    'could', 'would', 'missing', 'potential', 'possible', 'issue', 'bug', 'error',
    'problem', 'warning', 'check', 'code', 'line', 'file', 'function', 'method',
    'still', 'remains', 'never', 'always', 'only', 'also', 'does', 'has', 'have',
    'been', 'being', 'will', 'than', 'then', 'there', 'here', 'just', 'make',
    'needs', 'needed', 'instead', 'cause', 'causes', 'causing', 'allows', 'allow',
    'leading', 'leads', 'calling', 'called', 'call', 'found', 'detected',
})

_GENERIC_SYMBOL_NOISE = frozenset({
    'self', 'cls', 'this', 'super', 'none', 'null', 'nil', 'true', 'false',
    'void', 'int', 'str', 'bool', 'float', 'bytes', 'dict', 'list', 'set',
    'tuple', 'any', 'object', 'string', 'number', 'boolean', 'array', 'error',
    'exception', 'result', 'value', 'data', 'item', 'items', 'args', 'kwargs',
    'param', 'params', 'input', 'output', 'config', 'options', 'state', 'status',
    'index', 'count', 'size', 'name', 'path', 'file', 'line', 'code', 'func',
    'function', 'method', 'class', 'type', 'return', 'import', 'from', 'with',
    'async', 'await', 'try', 'catch', 'finally', 'throw', 'raise', 'pass',
    'break', 'continue', 'if', 'else', 'for', 'while', 'def', 'var', 'let',
    'const', 'pub', 'fn', 'struct', 'enum', 'impl', 'get', 'set', 'new',
    'init', 'run', 'call', 'main', 'test', 'tmp', 'temp', 'ctx', 'req', 'res',
    'resp', 'err', 'ok', 'id', 'key', 'val', 'msg', 'text', 'body', 'head',
    'url', 'uri', 'http', 'https', 'json', 'yaml', 'utf', 'utf8', 'ascii',
    'user', 'query', 'table', 'select', 'insert', 'update', 'delete', 'where',
    'sql', 'xss', 'csrf', 'ssrf', 'rce', 'npe', 'api', 'db', 'os', 'io', 'fd',
})

_TECHNICAL_TOKENS = frozenset({
    'sqlite3', 'subprocess', 'pickle', 'eval', 'exec', 'mutex', 'rwlock',
    'goroutine', 'semaphore', 'symlink', 'popen', 'mkfifo', 'strcpy', 'memcpy',
    'malloc', 'snprintf', 'innerhtml', 'dangerouslysetinnerhtml', 'localstorage',
    'jwt', 'oauth', 'bcrypt', 'md5', 'sha1', 'cors', 'csp', 'graphql', 'redos',
    'toctou', 'f-string',
})

CANONICAL_CATEGORY_ALIASES: dict[str, tuple[str, ...]] = {
    'sql-injection': (
        'sql-injection', 'sqli', 'sql', 'injection', 'sql-query',
        'query-injection', 'unsanitized-sql', 'sql-safety',
    ),
    'null-deref': (
        'null-deref', 'null-check', 'none-deref', 'none-check',
        'null-pointer', 'null-pointer-dereference', 'npe', 'nullptr',
        'nil-deref', 'nil-check', 'nil-pointer', 'optional-deref',
        'undefined-deref', 'nullability', 'null-safety',
    ),
    'concurrency': (
        'race-condition', 'concurrency', 'data-race', 'deadlock',
        'thread-safety', 'locking', 'lock', 'lock-ordering',
        'synchronization', 'atomicity', 'toctou', 'race', 'async-race',
    ),
    'resource-leak': (
        'resource-leak', 'fd-leak', 'memory-leak', 'connection-leak',
        'conn-leak', 'handle-leak', 'file-leak', 'socket-leak',
        'goroutine-leak', 'leak', 'unclosed-resource', 'resource-management',
        'lifecycle',
    ),
    'error-handling': (
        'error-handling', 'exception-handling', 'swallowed-error',
        'unchecked-error', 'error-check', 'unhandled-error',
        'unhandled-exception', 'panic', 'crash', 'exception',
    ),
    'auth': (
        'auth', 'authorization', 'access-control', 'authz', 'authn',
        'authentication', 'auth-bypass', 'authentication-bypass',
        'authorization-bypass', 'privilege-escalation', 'idor',
        'permissions', 'permission', 'rbac', 'acl', 'session',
    ),
    'xss': (
        'xss', 'cross-site-scripting', 'html-injection',
        'script-injection', 'dom-xss', 'stored-xss', 'reflected-xss',
    ),
    'path-traversal': (
        'path-traversal', 'directory-traversal', 'zip-slip', 'lfi',
        'arbitrary-file-read', 'arbitrary-file-write', 'symlink-traversal',
        'symlink', 'file-traversal', 'path-injection',
    ),
    'command-injection': (
        'command-injection', 'shell-injection', 'rce',
        'os-command-injection', 'code-injection', 'eval-injection',
        'exec-injection', 'subprocess-injection', 'arbitrary-code-execution',
    ),
    'input-validation': (
        'input-validation', 'validation', 'sanitization', 'bounds',
        'bounds-check', 'buffer-overflow', 'out-of-bounds', 'off-by-one',
        'integer-overflow', 'type-validation', 'schema-validation',
        'boundary-check', 'overflow',
    ),
    'performance': (
        'perf', 'performance', 'n-plus-one', 'efficiency', 'complexity',
        'slow-query', 'unbounded-query', 'allocation', 'dos', 'redos',
        'algorithmic-complexity', 'latency', 'memory-usage',
    ),
    'secrets': (
        'secrets', 'secret-leak', 'credential-leak', 'hardcoded-secret',
        'secret-exposure', 'sensitive-data', 'info-leak',
        'information-disclosure', 'pii', 'logging-secrets', 'credentials',
    ),
    'ssrf': (
        'ssrf', 'server-side-request-forgery',
    ),
    'csrf': (
        'csrf', 'cross-site-request-forgery',
    ),
    'crypto': (
        'crypto', 'cryptography', 'weak-crypto', 'weak-hash',
        'insecure-random', 'tls', 'ssl', 'certificate',
    ),
    'deserialization': (
        'deserialization', 'insecure-deserialization', 'pickle', 'yaml-load',
    ),
    'state-integrity': (
        'state-machine', 'state', 'data-integrity', 'data-corruption',
        'data-loss', 'consistency', 'idempotency', 'transaction', 'txn',
    ),
    'api-contract': (
        'api', 'compatibility', 'breaking-change', 'contract',
        'serialization', 'schema', 'protocol',
    ),
    'style': (
        'style', 'lint', 'readability', 'maintainability', 'dead-code',
        'unused', 'cleanup', 'formatting', 'docs', 'documentation', 'naming',
    ),
}

_SLUG_TO_CANONICAL: dict[str, str] = {}
for _family, _aliases in CANONICAL_CATEGORY_ALIASES.items():
    for _alias in _aliases:
        _SLUG_TO_CANONICAL[_alias] = _family

_COMPOUND_ALIAS_ORDER: tuple[tuple[str, str], ...] = tuple(
    sorted(
        ((alias, family) for alias, family in _SLUG_TO_CANONICAL.items() if len(alias) >= 4),
        key=lambda item: (-len(item[0]), item[0]),
    )
)

GENERIC_UMBRELLA_FAMILIES: dict[str, frozenset[str]] = {
    'security': frozenset({
        'sql-injection', 'xss', 'auth', 'path-traversal', 'command-injection',
        'secrets', 'ssrf', 'csrf', 'crypto', 'deserialization', 'input-validation',
    }),
    'correctness': frozenset({
        'null-deref', 'concurrency', 'resource-leak', 'error-handling',
        'input-validation', 'state-integrity', 'api-contract',
    }),
    'reliability': frozenset({
        'null-deref', 'concurrency', 'resource-leak', 'error-handling',
        'state-integrity', 'performance',
    }),
    'bug': frozenset({
        'null-deref', 'concurrency', 'resource-leak', 'error-handling',
        'input-validation', 'state-integrity', 'api-contract', 'sql-injection',
        'xss', 'auth', 'path-traversal', 'command-injection',
    }),
    'logic': frozenset({
        'null-deref', 'input-validation', 'state-integrity', 'error-handling',
        'api-contract', 'concurrency',
    }),
    'safety': frozenset({
        'null-deref', 'concurrency', 'resource-leak', 'input-validation',
        'sql-injection', 'command-injection', 'path-traversal', 'xss', 'auth',
    }),
    'database': frozenset({
        'sql-injection', 'resource-leak', 'performance', 'state-integrity', 'concurrency',
    }),
}

WILDCARD_CATEGORIES: frozenset[str] = frozenset({
    '', 'general', 'other', 'issue', 'quality', 'defect', 'finding', 'warning',
    'code-review', 'review', 'misc', 'unknown', 'edge-case', 'regression',
})

# Bilingual (EN + zh-CN) defect concept cues used when explicit categories are
# generic (e.g. `security`, `bug`) or absent across agent / language switches.
_DEFECT_CONCEPT_CUES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('sql-injection', (
        'sql injection', 'sqli', 'sql注入', 'sql 注入', 'sql拼接', '拼接sql',
        '拼接 sql', 'f-string sql', 'unsanitized sql', 'parameterized query', '参数化查询',
        '查询注入', '语句注入', '拼接查询', '拼接语句', '未参数化',
    )),
    ('null-deref', (
        'null deref', 'null pointer', 'none deref', 'null check', 'missing null',
        'nil deref', 'nil pointer', 'attributeerror', 'nullpointer', 'dereference of none',
        '空指针', '未判空', '空值解引用', '可能为none', '可能为 none', '可能为空',
        '空值检查', '判空检查', '未检查为空', '未判断为空', '空引用', '空对象',
        '缺少判空', '缺少空值',
    )),
    ('concurrency', (
        'race condition', 'data race', 'deadlock', 'thread safe', 'thread-safe',
        'toctou', 'lock ordering', 'without lock', 'missing lock', 'concurrent access',
        'concurrent map', 'shared lock', '竞态', '数据竞争', '死锁', '并发冲突',
        '线程安全', '未加锁', '锁竞争', '并发读写', '未上锁', '缺少互斥锁',
        '缺少锁', '未持有锁', '并发修改', '并发写入', '并发访问', '竞争条件',
        '并发安全', '互斥锁',
    )),
    ('resource-leak', (
        'resource leak', 'memory leak', 'fd leak', 'file leak', 'connection leak',
        'conn leak', 'handle leak', 'socket leak', 'never closed', 'not closed',
        'unclosed', 'leak connection', '未关闭', '资源泄漏', '资源泄露',
        '连接泄漏', '连接泄露', '内存泄漏', '内存泄露', '句柄泄漏', '句柄泄露',
        '未释放', '没有关闭', '没有释放', '忘记关闭', '忘记释放', '句柄耗尽',
        '连接耗尽', '连接池耗尽', '文件描述符泄漏', '文件描述符泄露', '游标泄漏',
        '游标泄露', '连接未关', '资源未释放',
    )),
    ('error-handling', (
        'swallowed error', 'swallows error', 'silent failure', 'unchecked error',
        'unhandled exception', 'bare except', 'ignores error', 'ignored error',
        '吞掉异常', '忽略错误', '未处理异常', '异常处理不当', '忽略异常',
        '静默失败', '未捕获异常', '吞掉错误', '未检查错误', '吞没异常',
    )),
    ('auth', (
        'auth bypass', 'authorization', 'authentication', 'access control',
        'permission check', 'missing auth', 'unauthenticated', 'unauthorized',
        'privilege escalation', 'idor', '越权', '未鉴权', '权限绕过',
        '权限检查', '认证绕过', '访问控制', '缺少鉴权', '权限校验',
        '未校验权限', '未验证权限', '缺少权限', '未认证', '身份校验',
        '身份验证', '归属校验',
    )),
    ('xss', (
        'cross-site scripting', 'xss', 'html injection', 'script injection',
        '跨站脚本', 'html注入', '脚本注入', '未转义输出', '跨站攻击',
    )),
    ('path-traversal', (
        'path traversal', 'directory traversal', 'zip slip', 'symlink',
        'arbitrary file read', 'arbitrary file write', '路径遍历', '目录穿越', '符号链接',
        '路径穿越', '目录遍历', '越界文件', '任意文件读写', '任意文件覆盖',
        '任意文件读取', '任意文件写入',
    )),
    ('command-injection', (
        'command injection', 'shell injection', 'shell=true', 'os.system',
        'unsafe eval', 'arbitrary code execution', '命令注入', '代码注入',
        '任意命令执行', '任意代码执行', '系统命令注入',
    )),
    ('input-validation', (
        'input validation', 'off-by-one', 'off by one', 'out of bounds',
        'out-of-bounds', 'buffer overflow', 'integer overflow', 'unvalidated user input',
        '数组越界', '索引越界', '整数溢出', '未校验输入', '输入校验',
        '边界校验', '边界检查', '越界访问', '缓冲区溢出', '未校验参数',
        '参数校验', '边界条件', '越界读写', '算术溢出',
    )),
    ('performance', (
        'n+1', 'n-plus-one', 'unbounded query', 'quadratic', 'redos',
        'slow query', '性能退化', '慢查询', '全表扫描', '内存暴涨',
        '内存溢出', '缺少分页', '无界查询', '性能瓶颈', '循环查询',
    )),
    ('secrets', (
        'credential', 'hardcoded secret', 'api key', 'password exposed',
        'secret exposed', 'secrets exposed', 'error log', 'token leak',
        'sensitive data', '敏感信息', '密钥泄漏', '密钥泄露', '凭据暴露', '明文密码',
        '明文密钥', '硬编码密钥', '硬编码密码', '泄露密码', '泄漏密码',
        '凭据泄漏', '凭据泄露', '令牌泄漏', '令牌泄露',
    )),
    ('state-integrity', (
        'transaction rollback', 'data corruption', 'data inconsistency',
        '未回滚', '没有回滚', '回滚失败', '数据不一致', '状态不一致',
        '账实不符', '数据损坏', '状态损坏',
    )),
)


@dataclass
class DiffRevisionState:
    modified_files: set[str]
    deleted_files: set[str]
    renames: dict[str, str]  # old_path -> new_path
    hunks_by_path: dict[str, list[tuple[int, int, int, int]]]
    ranges_complete: bool


@dataclass(frozen=True)
class FindingDescriptor:
    """Normalized view of any finding representation."""
    path: str | None
    line: int | None
    category: str
    severity: str
    title: str
    detail: str = ''
    fingerprint: str = ''


@dataclass(frozen=True)
class CategoryMatch:
    relation: str  # exact | exact_via_inference | inferred_exact | umbrella | same_generic | neutral | inferred_conflict | conflict
    score: float
    conflict: bool
    canonical_a: str
    canonical_b: str


@dataclass(frozen=True)
class MatchResult:
    score: float
    matched: bool
    reason: str
    line_diff: int | None = None
    same_hunk: bool = False
    category_relation: str = 'neutral'
    shared_symbols: tuple[str, ...] = ()
    title_similarity: float = 0.0


@dataclass(frozen=True)
class SemanticPairCandidate:
    """Ambiguous same-file/renamed-file finding pair queued for semantic equivalence judgment."""
    pair_id: str
    existing: FindingDescriptor
    incoming: FindingDescriptor
    file_renamed: bool = False
    projected_line_diff: int | None = None
    heuristic_score: float = 0.0
    same_snapshot: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.existing, FindingDescriptor):
            object.__setattr__(self, 'existing', describe_finding(self.existing))
        if not isinstance(self.incoming, FindingDescriptor):
            object.__setattr__(self, 'incoming', describe_finding(self.incoming))


@dataclass(frozen=True)
class SemanticJudgment:
    """Structured equivalence verdict returned by a semantic finding judge."""
    pair_id: str
    same_bug: bool
    confidence: float
    reason: str = ''


@runtime_checkable
class SemanticFindingJudge(Protocol):
    """Protocol for batched LLM-backed (or test-double) finding equivalence judges."""

    def judge_pairs(
        self,
        candidates: Sequence[SemanticPairCandidate],
    ) -> Mapping[str, SemanticJudgment]:
        ...


# ---------------------------------------------------------------------------
# Normalization & fingerprinting primitives
# ---------------------------------------------------------------------------


def normalize_finding_path(path: str | None) -> str | None:
    if not path:
        return None
    cleaned = str(path).strip().strip('`').replace('\\', '/')
    while cleaned.startswith('./'):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip('/') if cleaned.startswith('/a/') or cleaned.startswith('/b/') else cleaned
    return cleaned or None


def normalize_category(category: str | None) -> str:
    if not category:
        return ''
    slug = _NON_SLUG_RE.sub('-', str(category).strip().lower()).strip('-')
    return slug[:64]


def normalize_title(title: str | None) -> str:
    if not title:
        return ''
    cleaned = _TITLE_PUNCT_RE.sub(' ', str(title).lower())
    cleaned = _WHITESPACE_RE.sub(' ', cleaned).strip()
    return cleaned[:80]


def normalize_line(line: int | None) -> int | None:
    if line is None or isinstance(line, bool):
        return None
    if 1 <= line <= 2_147_483_647:
        return int(line)
    return None


def normalize_severity(severity: str | None) -> str:
    val = str(severity or '').strip().lower()
    if val == 'warning':
        return 'medium'
    if val == 'error':
        return 'high'
    return val if val in SEVERITY_RANK else 'medium'


def compute_fingerprint(path: str | None, category: str | None, title: str | None) -> str:
    norm_path = normalize_finding_path(path) or ''
    norm_cat = normalize_category(category)
    norm_title = normalize_title(title)
    raw = f'{norm_path}|{norm_cat}|{norm_title}'
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]


def _get_attr(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def describe_finding(finding: Any) -> FindingDescriptor:
    if isinstance(finding, FindingDescriptor):
        return finding
    raw_title = _get_attr(finding, 'summary') or _get_attr(finding, 'title') or ''
    raw_detail = _get_attr(finding, 'detail') or ''
    raw_fp = str(_get_attr(finding, 'fingerprint') or '').strip()
    raw_path = _get_attr(finding, 'path')
    if raw_path is None:
        raw_path = _get_attr(finding, 'file_path')
    if raw_path is None:
        raw_path = _get_attr(finding, 'file')
    raw_line = _get_attr(finding, 'line')
    if raw_line is None:
        raw_line = _get_attr(finding, 'line_number')
    return FindingDescriptor(
        path=normalize_finding_path(raw_path),
        line=normalize_line(raw_line),
        category=normalize_category(_get_attr(finding, 'category')),
        severity=normalize_severity(_get_attr(finding, 'severity')),
        title=str(raw_title),
        detail=str(raw_detail),
        fingerprint=raw_fp,
    )


# ---------------------------------------------------------------------------
# Diff hunk & line projection helpers
# ---------------------------------------------------------------------------


def line_touches_hunks(line: int, hunks: Sequence[tuple[int, int, int, int]], *, window: int = 5) -> bool:
    for old_start, old_count, _new_start, _new_count in hunks:
        span_end = old_start + max(old_count, 1) - 1
        if old_start - window <= line <= span_end + window:
            return True
    return False


def same_hunk_pair(
    old_line: int | None,
    new_line: int | None,
    hunks: Sequence[tuple[int, int, int, int]],
    *,
    window: int = 5,
) -> bool:
    if old_line is None or new_line is None:
        return False
    for old_start, old_count, new_start, new_count in hunks:
        old_end = old_start + max(old_count, 1) - 1
        new_end = new_start + max(new_count, 1) - 1
        if (old_start - window <= old_line <= old_end + window) and (
            new_start - window <= new_line <= new_end + window
        ):
            return True
    return False


def project_old_line(old_line: int, hunks: Sequence[tuple[int, int, int, int]]) -> int:
    """Project a line from the old revision to its corresponding new line."""
    delta = 0
    for old_start, old_count, new_start, new_count in sorted(hunks):
        old_end = old_start + old_count
        if old_count == 0:
            if old_start < old_line:
                delta += new_count
            continue
        if old_line < old_start:
            break
        if old_line < old_end:
            return new_start + min(old_line - old_start, max(new_count - 1, 0))
        delta += new_count - old_count
    return max(1, old_line + delta)


# ---------------------------------------------------------------------------
# Canonical category taxonomy & defect inference
# ---------------------------------------------------------------------------


def canonical_category(category: str | None) -> str:
    """Map a free-form LLM category slug to its canonical family."""
    slug = normalize_category(category)
    if not slug:
        return ''
    if slug in _SLUG_TO_CANONICAL:
        return _SLUG_TO_CANONICAL[slug]
    if slug in GENERIC_UMBRELLA_FAMILIES or slug in WILDCARD_CATEGORIES:
        return slug
    padded = f'-{slug}-'
    for alias, family in _COMPOUND_ALIAS_ORDER:
        if f'-{alias}-' in padded:
            return family
    return slug


def is_generic_category(category: str | None) -> bool:
    canon = canonical_category(category)
    return canon in WILDCARD_CATEGORIES or canon in GENERIC_UMBRELLA_FAMILIES


def infer_defect_families(title: str, detail: str = '') -> frozenset[str]:
    """Infer canonical defect families from EN / zh-CN prose in title + detail."""
    haystack = f'{title or ""}\n{detail or ""}'.lower()
    if not haystack.strip():
        return frozenset()
    found: set[str] = set()
    for family, cues in _DEFECT_CONCEPT_CUES:
        for cue in cues:
            if cue in haystack:
                found.add(family)
                break
    return frozenset(found)


def compare_categories(
    cat_a: str | None,
    cat_b: str | None,
    *,
    inferred_a: frozenset[str] = frozenset(),
    inferred_b: frozenset[str] = frozenset(),
) -> CategoryMatch:
    """Compare two finding categories with synonym groups, umbrella awareness, and bounded conflict."""
    ca = canonical_category(cat_a)
    cb = canonical_category(cat_b)
    generic_a = ca in WILDCARD_CATEGORIES or ca in GENERIC_UMBRELLA_FAMILIES
    generic_b = cb in WILDCARD_CATEGORIES or cb in GENERIC_UMBRELLA_FAMILIES
    specific_a = bool(ca) and not generic_a
    specific_b = bool(cb) and not generic_b

    # 1. Both explicit specific and in the same canonical family.
    if specific_a and specific_b and ca == cb:
        return CategoryMatch('exact', 0.32, False, ca, cb)

    # 2. One is a domain umbrella (e.g. `security`) and the other is a member (e.g. `sql-injection`).
    if ca in GENERIC_UMBRELLA_FAMILIES and cb in GENERIC_UMBRELLA_FAMILIES[ca]:
        if cb in inferred_a:
            return CategoryMatch('exact_via_inference', 0.28, False, ca, cb)
        if inferred_a and not (inferred_a & {cb}):
            return CategoryMatch('inferred_conflict', -0.22, True, ca, cb)
        return CategoryMatch('umbrella', 0.16, False, ca, cb)

    if cb in GENERIC_UMBRELLA_FAMILIES and ca in GENERIC_UMBRELLA_FAMILIES[cb]:
        if ca in inferred_b:
            return CategoryMatch('exact_via_inference', 0.28, False, ca, cb)
        if inferred_b and not (inferred_b & {ca}):
            return CategoryMatch('inferred_conflict', -0.22, True, ca, cb)
        return CategoryMatch('umbrella', 0.16, False, ca, cb)

    # 3. Both explicit specific and DIFFERENT families -> bounded penalty (never unconditional veto).
    if specific_a and specific_b and ca != cb:
        return CategoryMatch('conflict', -0.16, True, ca, cb)

    # 4. At least one is generic/empty -> use inferred defect families when available.
    eff_a = {ca} if specific_a else set(inferred_a)
    eff_b = {cb} if specific_b else set(inferred_b)
    if eff_a and eff_b:
        if eff_a & eff_b:
            return CategoryMatch('inferred_exact', 0.26, False, ca, cb)
        return CategoryMatch('inferred_conflict', -0.18, True, ca, cb)

    if ca and ca == cb and ca in GENERIC_UMBRELLA_FAMILIES:
        return CategoryMatch('same_generic', 0.05, False, ca, cb)

    return CategoryMatch('neutral', 0.0, False, ca, cb)


# ---------------------------------------------------------------------------
# Language-invariant code-symbol & content-token extraction
# ---------------------------------------------------------------------------


def _excluded_path_names(path: str | None) -> set[str]:
    norm = normalize_finding_path(path)
    if not norm:
        return set()
    lower = norm.lower()
    base = lower.rsplit('/', 1)[-1]
    return {lower, base}


def _normalize_route(route: str) -> str:
    cleaned = route.strip().rstrip('.,;:)]\'"`')
    cleaned = _ROUTE_PARAM_RE.sub('{}', cleaned)
    if len(cleaned) > 1:
        cleaned = cleaned.rstrip('/')
    return cleaned.lower()


def _is_filename_like(token: str) -> bool:
    if '.' not in token:
        return False
    ext = token.rsplit('.', 1)[-1].lower()
    return ext in _FILE_EXTENSIONS


def extract_code_symbols(
    title: str,
    detail: str = '',
    *,
    path: str | None = None,
) -> tuple[frozenset[str], frozenset[str]]:
    """Extract language-invariant code anchors from both ``title`` and ``detail``.

    Returns ``(identifiers, technical_tokens)`` where ``identifiers`` are
    concrete symbols (routes, dotted chains, function calls, snake_case,
    camelCase, backticked code spans) and ``technical_tokens`` are specific
    language-invariant runtime/API keywords (e.g. ``sqlite3``, ``eval``).
    """
    text = f'{title or ""}\n{detail or ""}'
    if not text.strip():
        return frozenset(), frozenset()

    excluded_paths = _excluded_path_names(path)
    identifiers: set[str] = set()
    tech_tokens: set[str] = set()

    def _add_ident(raw: str) -> None:
        sym = raw.strip().strip('`').rstrip('()').lower()
        sym = _PATH_LINE_SUFFIX_RE.sub('', sym)
        if not sym or len(sym) < 3 or sym.isdigit():
            return
        if sym in excluded_paths or sym in _GENERIC_SYMBOL_NOISE:
            return
        if _is_filename_like(sym):
            return
        if not any(ch.isalpha() for ch in sym):
            return
        identifiers.add(sym)

    def _extract_from_text(chunk: str) -> None:
        # 1. HTTP method + route (e.g. "DELETE /api/tasks/{id}")
        for m in _HTTP_ROUTE_RE.finditer(chunk):
            method = m.group(1).lower()
            route = _normalize_route(m.group(2))
            if route and not any(route.startswith(p) for p in _NON_ROUTE_PREFIXES):
                identifiers.add(f'{method} {route}')
                identifiers.add(route)
                base_route = route
                while base_route.endswith('/{}'):
                    base_route = base_route[:-3]
                if base_route != route and base_route.count('/') >= 2:
                    identifiers.add(f'{method} {base_route}')
                    identifiers.add(base_route)

        # 2. Standalone multi-segment API routes (e.g. "/api/tasks")
        for m in _STANDALONE_ROUTE_RE.finditer(chunk):
            route = _normalize_route(m.group(1))
            if (
                route
                and route not in excluded_paths
                and not _is_filename_like(route)
                and not any(route.startswith(p) for p in _NON_ROUTE_PREFIXES)
            ):
                identifiers.add(route)
                base_route = route
                while base_route.endswith('/{}'):
                    base_route = base_route[:-3]
                if base_route != route and base_route.count('/') >= 2:
                    identifiers.add(base_route)

        # 3. Dotted / scoped symbol chains (e.g. "NoteStore.search", "sqlite3.execute", "self._mu")
        for m in _DOTTED_SYMBOL_RE.finditer(chunk):
            chain = m.group(1)
            parts = [p for p in re.split(r'\.|::|->', chain) if p]
            if not parts:
                continue
            if parts[-1].lower() in _FILE_EXTENSIONS:
                continue
            norm_chain = '.'.join(parts).lower()
            if norm_chain in excluded_paths:
                continue
            identifiers.add(norm_chain)
            if parts[0].lower() in {'self', 'this', 'cls'} and len(parts) >= 2:
                stripped = '.'.join(parts[1:]).lower()
                if stripped and len(stripped) >= 3 and stripped not in _GENERIC_SYMBOL_NOISE:
                    identifiers.add(stripped)
            for part in parts:
                low_part = part.lower()
                if low_part in _TECHNICAL_TOKENS:
                    tech_tokens.add(low_part)
                elif len(low_part) >= 3 and low_part not in _GENERIC_SYMBOL_NOISE:
                    identifiers.add(low_part)

        # 4. Function / method calls (e.g. "search(", "open_db(", "eval(")
        for m in _FUNC_CALL_RE.finditer(chunk):
            callee = m.group(1).lower()
            if callee in _TECHNICAL_TOKENS:
                tech_tokens.add(callee)
                identifiers.add(callee)
            else:
                _add_ident(callee)

        # 5. snake_case identifiers (ASCII lookarounds so adjacent CJK chars work!)
        for m in _SNAKE_CASE_RE.finditer(chunk):
            _add_ident(m.group(1))

        # 6. camelCase / PascalCase identifiers
        for m in _CAMEL_CASE_RE.finditer(chunk):
            _add_ident(m.group(1))

    # Extract from backticked spans explicitly first, then full text.
    for m in _BACKTICK_RE.finditer(text):
        span = m.group(1).strip()
        if not span:
            continue
        _extract_from_text(span)
        # Also treat single-token backticked code identifiers (e.g. `cursor`, `conn`, `lock`)
        # as concrete symbols when not generic noise or a filename.
        cleaned_span = _PATH_LINE_SUFFIX_RE.sub('', span.rstrip('()').strip())
        if ' ' not in cleaned_span and '/' not in cleaned_span and '\\' not in cleaned_span:
            low_span = cleaned_span.lower()
            if low_span in _TECHNICAL_TOKENS:
                tech_tokens.add(low_span)
                identifiers.add(low_span)
            else:
                _add_ident(cleaned_span)

    _extract_from_text(text)

    # 7. Language-invariant technical keywords present in text
    lowered = text.lower()
    for tok in _TECHNICAL_TOKENS:
        if tok == 'f-string':
            if 'f-string' in lowered:
                tech_tokens.add(tok)
        elif re.search(rf'(?<![a-z0-9_]){re.escape(tok)}(?![a-z0-9_])', lowered):
            tech_tokens.add(tok)

    return frozenset(identifiers), frozenset(tech_tokens)


def _independent_symbol_count(symbols: set[str] | frozenset[str]) -> int:
    """Count distinct symbol anchors without double-counting sub-parts of dotted/route chains."""
    if not symbols:
        return 0
    ordered = sorted(symbols, key=lambda s: (-len(s), s))
    roots: list[str] = []
    for sym in ordered:
        covered = False
        for root in roots:
            if sym == root:
                covered = True
                break
            # Sub-part of dotted chain (e.g. `notestore` or `search` inside `notestore.search`)
            if '.' in root and sym in root.split('.'):
                covered = True
                break
            # Stripped `self.`/`this.`/`cls.` suffix (e.g. `_mu` inside `self._mu`)
            if root.endswith('.' + sym):
                covered = True
                break
            # Route component (e.g. `/api/tasks` inside `delete /api/tasks` or `delete /api/tasks/{}`)
            if ' ' in root and (root.endswith(' ' + sym) or root.split(' ', 1)[1].startswith(sym + '/')):
                covered = True
                break
            if root.startswith(sym + '/'):
                covered = True
                break
        if not covered:
            roots.append(sym)
    return len(roots)


def _scrub_cjk_text(text: str) -> str:
    """Normalize common CJK orthographic variants and break runs at generic review stopwords."""
    if not text or not _CJK_CHAR_RE.search(text):
        return text
    cleaned = text
    for variant, canonical in _CJK_VARIANT_MAP:
        if variant in cleaned:
            cleaned = cleaned.replace(variant, canonical)
    cleaned = _CJK_STOPWORD_RE.sub(' ', cleaned)
    cleaned = _CJK_PARTICLE_RE.sub(' ', cleaned)
    return _WHITESPACE_RE.sub(' ', cleaned).strip()


def _normalize_cjk_prose(text: str) -> str:
    """Normalize full finding prose (title + detail) without the 80-char title cap."""
    if not text:
        return ''
    cleaned = _TITLE_PUNCT_RE.sub(' ', str(text).lower())
    return _scrub_cjk_text(_WHITESPACE_RE.sub(' ', cleaned).strip())


def _extract_cjk_bigrams(scrubbed_text: str) -> frozenset[str]:
    """Extract 2-char CJK bigrams from stopword-scrubbed text (including 2- and 3-char runs)."""
    if not scrubbed_text:
        return frozenset()
    bigrams: set[str] = set()
    for run in _CJK_RUN_RE.findall(scrubbed_text):
        for i in range(len(run) - 1):
            tok = run[i:i + 2]
            if tok not in _CJK_STOPWORDS:
                bigrams.add(tok)
    return frozenset(bigrams)


def _count_cjk_shared_runs(scrubbed_text: str, shared_cjk: set[str] | frozenset[str]) -> int:
    """Count distinct maximal contiguous spans of shared CJK bigrams in ``scrubbed_text``."""
    if not scrubbed_text or not shared_cjk:
        return 0
    spans: set[str] = set()
    for seg in _CJK_RUN_RE.findall(scrubbed_text):
        run_start: int | None = None
        for i in range(len(seg) - 1):
            if seg[i:i + 2] in shared_cjk:
                if run_start is None:
                    run_start = i
            elif run_start is not None:
                spans.add(seg[run_start:i + 1])
                run_start = None
        if run_start is not None:
            spans.add(seg[run_start:len(seg)])
    return len(spans)


def _effective_token_count(
    shared_tokens: set[str] | frozenset[str],
    scrubbed_a: str,
    scrubbed_b: str,
) -> int:
    """Count independent shared tokens, collapsing overlapping CJK bigrams within one word."""
    if not shared_tokens:
        return 0
    cjk_shared = {t for t in shared_tokens if _CJK_BIGRAM_RE.fullmatch(t)}
    ascii_count = len(shared_tokens) - len(cjk_shared)
    if not cjk_shared:
        return ascii_count
    cjk_runs = min(
        _count_cjk_shared_runs(scrubbed_a, cjk_shared),
        _count_cjk_shared_runs(scrubbed_b, cjk_shared),
    )
    return ascii_count + cjk_runs


def extract_content_tokens(text: str) -> frozenset[str]:
    """Extract normalized non-stopword content tokens (ASCII words + CJK bigrams)."""
    if not text:
        return frozenset()
    scrubbed = _scrub_cjk_text(normalize_title(text))
    tokens: set[str] = set()
    for tok in _ASCII_TOKEN_RE.findall(scrubbed):
        if tok not in _CONTENT_STOPWORDS and not tok.isdigit():
            tokens.add(tok)
    tokens.update(_extract_cjk_bigrams(scrubbed))
    return frozenset(tokens)


# ---------------------------------------------------------------------------
# Unified weighted matching kernel
# ---------------------------------------------------------------------------


def score_finding_pair(
    incoming: Any,
    existing: Any,
    *,
    diff_state: DiffRevisionState | None = None,
    same_snapshot: bool = False,
    max_proximity_window: int = DEFAULT_PROXIMITY_WINDOW,
) -> MatchResult:
    """Compute unified match confidence in ``[0.0, 1.0]`` between two findings.

    Parameters
    ----------
    incoming:
        Newer / second finding (e.g. Round N finding or Juror A finding).
    existing:
        Prior / reference finding (e.g. Round N-1 tracked finding or Juror B finding).
    diff_state:
        Optional git diff revision state between ``existing`` and ``incoming``
        revisions (renames + hunks for line projection).
    same_snapshot:
        Set ``True`` when both findings inspect the exact same frozen snapshot
        (e.g. Blind Dual-Review Jury) so distant line numbers never falsely merge.
    max_proximity_window:
        Maximum untouched-code line window for smooth proximity decay (default 15).
    """
    a = describe_finding(incoming)
    b = describe_finding(existing)

    renamed_to = diff_state.renames.get(b.path) if (diff_state is not None and b.path) else None
    same_file = bool(a.path and b.path and (a.path == b.path or a.path == renamed_to))
    both_pathless = not a.path and not b.path
    if not same_file and not both_pathless:
        return MatchResult(0.0, False, 'different_file')

    hunks = diff_state.hunks_by_path.get(b.path, []) if (diff_state is not None and b.path) else []
    projected_b_line = project_old_line(b.line, hunks) if (b.line is not None and hunks) else b.line
    line_diff = (
        abs(a.line - projected_b_line)
        if (a.line is not None and projected_b_line is not None)
        else None
    )
    in_same_hunk = same_hunk_pair(b.line, a.line, hunks) if hunks else False

    # Same-snapshot guard (Blind Jury): distinct locations (> window) never merge.
    if same_snapshot and line_diff is not None and line_diff > max_proximity_window:
        return MatchResult(0.0, False, 'same_snapshot_distant_lines', line_diff=line_diff)

    # Tier 1: Exact canonical identity (same file or git rename + category + title)
    # or identical persisted canonical fingerprint.
    fp_a = compute_fingerprint(a.path, a.category, a.title)
    fp_b = compute_fingerprint(b.path, b.category, b.title)
    renamed_fp_b = compute_fingerprint(renamed_to, b.category, b.title) if renamed_to else None
    persisted_fp_match = bool(
        a.fingerprint
        and b.fingerprint
        and '|' not in a.fingerprint
        and '|' not in b.fingerprint
        and a.fingerprint == b.fingerprint
    )
    if fp_a == fp_b or (renamed_fp_b is not None and fp_a == renamed_fp_b) or persisted_fp_match:
        exact_score = (1.0 - min(line_diff, 500) / 5000.0) if line_diff is not None else 0.98
        return MatchResult(
            score=round(exact_score, 6),
            matched=True,
            reason='exact_identity',
            line_diff=line_diff,
            same_hunk=in_same_hunk,
            category_relation='exact',
            title_similarity=1.0,
        )

    # Extract shared multi-signal features.
    title_a = _scrub_cjk_text(normalize_title(a.title))
    title_b = _scrub_cjk_text(normalize_title(b.title))
    title_sim = SequenceMatcher(None, title_a, title_b).ratio() if (title_a and title_b) else 0.0

    toks_a = extract_content_tokens(a.title)
    toks_b = extract_content_tokens(b.title)
    shared_toks = toks_a & toks_b
    min_toks = min(len(toks_a), len(toks_b))
    tok_overlap = (len(shared_toks) / min_toks) if min_toks > 0 else 0.0
    eff_shared_toks = _effective_token_count(shared_toks, title_a, title_b)

    idents_a, tech_a = extract_code_symbols(a.title, a.detail, path=a.path)
    idents_b, tech_b = extract_code_symbols(b.title, b.detail, path=b.path)
    all_syms_a = idents_a | tech_a
    all_syms_b = idents_b | tech_b
    shared_idents = idents_a & idents_b
    shared_syms = all_syms_a & all_syms_b

    # Pure-CJK lexical anchor features (title + detail) used when neither
    # finding carries ASCII code symbols. Using full prose (title + detail)
    # ensures distinct details disambiguate nearby findings in the same file
    # while still letting rich details rescue paraphrased titles.
    title_cjk_a = _extract_cjk_bigrams(title_a)
    title_cjk_b = _extract_cjk_bigrams(title_b)
    shared_title_cjk = title_cjk_a & title_cjk_b

    full_clean_a = _normalize_cjk_prose(f'{a.title}\n{a.detail}')
    full_clean_b = _normalize_cjk_prose(f'{b.title}\n{b.detail}')
    full_cjk_a = _extract_cjk_bigrams(full_clean_a)
    full_cjk_b = _extract_cjk_bigrams(full_clean_b)
    shared_full_cjk = full_cjk_a & full_cjk_b
    cjk_only_anchor_mode = bool(
        not all_syms_a and not all_syms_b and full_cjk_a and full_cjk_b
    )
    if cjk_only_anchor_mode and shared_full_cjk:
        cjk_jaccard = len(shared_full_cjk) / len(full_cjk_a | full_cjk_b)
        cjk_overlap = len(shared_full_cjk) / min(len(full_cjk_a), len(full_cjk_b))
        cjk_combined = 0.5 * cjk_jaccard + 0.5 * cjk_overlap
        indep_cjk_runs = min(
            _count_cjk_shared_runs(full_clean_a, shared_full_cjk),
            _count_cjk_shared_runs(full_clean_b, shared_full_cjk),
        )
    else:
        cjk_combined = 0.0
        indep_cjk_runs = 0
    if cjk_only_anchor_mode and shared_title_cjk and title_cjk_a and title_cjk_b:
        title_cjk_combined = (
            0.5 * (len(shared_title_cjk) / len(title_cjk_a | title_cjk_b))
            + 0.5 * (len(shared_title_cjk) / min(len(title_cjk_a), len(title_cjk_b)))
        )
        title_cjk_runs = min(
            _count_cjk_shared_runs(title_a, shared_title_cjk),
            _count_cjk_shared_runs(title_b, shared_title_cjk),
        )
    else:
        title_cjk_combined = 0.0
        title_cjk_runs = 0

    inferred_a = infer_defect_families(a.title, a.detail)
    inferred_b = infer_defect_families(b.title, b.detail)
    cat_match = compare_categories(
        a.category,
        b.category,
        inferred_a=inferred_a,
        inferred_b=inferred_b,
    )

    # Pathless fallback: require very high semantic or symbol agreement.
    if both_pathless:
        if cat_match.conflict:
            return MatchResult(0.0, False, 'pathless_conflict', category_relation=cat_match.relation, title_similarity=title_sim)
        sym_union = len(all_syms_a | all_syms_b)
        sym_min = min(len(all_syms_a), len(all_syms_b))
        sym_combined = (
            0.5 * (len(shared_syms) / sym_union) + 0.5 * (len(shared_syms) / sym_min)
            if (sym_union > 0 and sym_min > 0)
            else 0.0
        )
        pathless_score = max(
            title_sim if title_sim >= 0.75 else 0.0,
            tok_overlap if (eff_shared_toks >= 2 and tok_overlap >= 0.75) else 0.0,
            sym_combined if (len(shared_syms) >= 2 and sym_combined >= 0.75) else 0.0,
            cjk_combined if (cjk_only_anchor_mode and indep_cjk_runs >= 2 and cjk_combined >= 0.75) else 0.0,
        )
        matched = pathless_score >= 0.75
        return MatchResult(
            score=round(min(0.92, pathless_score), 6),
            matched=matched,
            reason='pathless_semantic' if matched else 'pathless_below_threshold',
            category_relation=cat_match.relation,
            shared_symbols=tuple(sorted(shared_syms)),
            title_similarity=title_sim,
        )

    # 1. Proximity / hunk score (smooth decay up to ±max_proximity_window, no ±5 cliff).
    decay_denom = float(max(max_proximity_window + 5, 1))
    if in_same_hunk:
        prox = max(0.85, (1.0 - (line_diff / decay_denom)) if line_diff is not None else 0.85)
    elif line_diff is not None:
        prox = max(0.0, 1.0 - (line_diff / decay_denom)) if line_diff <= max_proximity_window else 0.0
    else:
        prox = 0.55
    prox_score = 0.28 * prox

    # 2. Language-invariant code-symbol anchor score (with pure-CJK lexical anchor
    #    fallback when neither finding contains ASCII code identifiers).
    if all_syms_a and all_syms_b:
        sym_jaccard = len(shared_syms) / len(all_syms_a | all_syms_b)
        sym_overlap = len(shared_syms) / min(len(all_syms_a), len(all_syms_b))
        sym_combined = 0.5 * sym_jaccard + 0.5 * sym_overlap
    else:
        sym_jaccard = 0.0
        sym_overlap = 0.0
        sym_combined = 0.0

    indep_shared_syms = _independent_symbol_count(shared_syms)
    has_cjk_corr = False
    if indep_shared_syms >= 2:
        sym_score = 0.32 + 0.18 * sym_combined
    elif len(shared_syms) >= 1:
        sym_score = 0.18 + 0.14 * sym_combined
    elif idents_a and idents_b and not shared_idents:
        # Both findings point to concrete, disjoint code identifiers (e.g. build_query vs open_conn).
        sym_score = -0.18 if (line_diff is not None and line_diff >= 6) else -0.12
    elif cjk_only_anchor_mode and not cat_match.conflict:
        exact_cat_rel = cat_match.relation in {'exact', 'exact_via_inference', 'inferred_exact'}
        if indep_cjk_runs >= 4 and cjk_combined >= 0.20:
            sym_score = 0.26 + 0.18 * cjk_combined
            has_cjk_corr = True
        elif indep_cjk_runs >= 3 and (cjk_combined >= 0.24 or (cjk_combined >= 0.08 and exact_cat_rel)):
            sym_score = 0.18 + 0.16 * cjk_combined
            has_cjk_corr = True
        elif indep_cjk_runs >= 2 and cjk_combined >= 0.35:
            sym_score = 0.18 + 0.16 * cjk_combined
            has_cjk_corr = True
        elif indep_cjk_runs == 1 and cjk_combined >= 0.50:
            sym_score = 0.12 + 0.10 * cjk_combined
            has_cjk_corr = True
        else:
            sym_score = 0.0
    else:
        sym_score = 0.0

    # 3. Title & content-token semantic similarity score.
    # Strip shared code symbols when evaluating prose token agreement under
    # category conflict so two distinct bugs inside the same function (e.g.
    # "SQL injection in get_user" vs "Connection leak in get_user") cannot
    # inflate character SequenceMatcher via the shared suffix " in get_user".
    non_sym_toks_a = toks_a - shared_syms
    non_sym_toks_b = toks_b - shared_syms
    shared_non_sym_toks = non_sym_toks_a & non_sym_toks_b
    min_non_sym = min(len(non_sym_toks_a), len(non_sym_toks_b))
    non_sym_overlap = (len(shared_non_sym_toks) / min_non_sym) if min_non_sym > 0 else 0.0
    eff_shared_non_sym = _effective_token_count(shared_non_sym_toks, title_a, title_b)

    if cat_match.conflict:
        semantic_text = (
            non_sym_overlap * 0.85
            if eff_shared_non_sym >= 2
            else (non_sym_overlap * 0.50 if eff_shared_non_sym == 1 else min(title_sim, 0.15))
        )
    else:
        tok_signal = (
            0.85 * tok_overlap
            if eff_shared_toks >= 2
            else (0.55 * tok_overlap if (len(shared_toks) >= 1 and tok_overlap >= 0.45) else 0.0)
        )
        semantic_text = max(title_sim, tok_signal)
    text_score = 0.30 * semantic_text

    # 4. Severity calibration drift tolerance (adjacent severities incur mild delta, never veto).
    rank_diff = abs(SEVERITY_RANK.get(a.severity, 2) - SEVERITY_RANK.get(b.severity, 2))
    if rank_diff == 0:
        sev_score = 0.08
    elif rank_diff == 1:
        sev_score = 0.02
    elif rank_diff == 2:
        sev_score = -0.06
    else:
        sev_score = -0.14

    raw_score = prox_score + cat_match.score + sym_score + text_score + sev_score

    # Cross-round shifted-line semantic rescue (when edits shifted lines > window
    # without diff hunks, e.g. missing review_revision). Disabled on same_snapshot.
    exact_cat_rel = cat_match.relation in {'exact', 'exact_via_inference', 'inferred_exact'}
    if (
        not same_snapshot
        and not cat_match.conflict
        and rank_diff <= 1
        and (line_diff is None or line_diff > max_proximity_window)
        and (
            title_sim >= 0.65
            or (eff_shared_toks >= 2 and tok_overlap >= 0.65)
            or (len(shared_syms) >= 1 and sym_combined >= 0.55 and (title_sim >= 0.45 or exact_cat_rel))
            or (cjk_only_anchor_mode and indep_cjk_runs >= 2 and cjk_combined >= 0.35 and (title_sim >= 0.35 or exact_cat_rel))
            or (cjk_only_anchor_mode and exact_cat_rel and title_sim >= 0.45 and title_cjk_runs >= 2 and title_cjk_combined >= 0.35)
        )
    ):
        dist_penalty = min(line_diff, 500) / 5000.0 if line_diff is not None else 0.02
        shifted_score = 0.62 + 0.22 * max(title_sim, sym_combined, cjk_combined, title_cjk_combined) - (0.04 * rank_diff) - dist_penalty
        raw_score = max(raw_score, shifted_score)

    # Same-snapshot missing-line rescue (when at least one juror omitted line numbers).
    if (
        same_snapshot
        and line_diff is None
        and not cat_match.conflict
        and (
            title_sim >= 0.65
            or (eff_shared_toks >= 2 and tok_overlap >= 0.60)
            or (len(shared_syms) >= 2 and sym_combined >= 0.65)
            or (cjk_only_anchor_mode and indep_cjk_runs >= 2 and cjk_combined >= 0.35 and (title_sim >= 0.35 or exact_cat_rel))
            or (cjk_only_anchor_mode and exact_cat_rel and title_sim >= 0.45 and title_cjk_runs >= 2 and title_cjk_combined >= 0.35)
        )
    ):
        raw_score = max(raw_score, 0.65 + 0.20 * max(title_sim, tok_overlap, sym_combined, cjk_combined, title_cjk_combined))

    # Corroboration invariant: proximity + severity alone must NEVER merge
    # unrelated bugs in the same file.
    has_symbol_corr = len(shared_syms) >= 1
    has_cat_corr = cat_match.relation in {'exact', 'exact_via_inference', 'inferred_exact'}
    has_text_corr = (
        title_sim >= 0.45
        or eff_shared_toks >= 2
        or (len(shared_toks) >= 1 and tok_overlap >= 0.45)
    )
    has_corroboration = has_symbol_corr or has_cjk_corr or has_cat_corr or has_text_corr

    if not has_corroboration:
        final_score = min(max(0.0, raw_score), 0.45)
        return MatchResult(
            score=round(final_score, 6),
            matched=False,
            reason='uncorroborated_proximity',
            line_diff=line_diff,
            same_hunk=in_same_hunk,
            category_relation=cat_match.relation,
            shared_symbols=tuple(sorted(shared_syms)),
            title_similarity=title_sim,
        )

    # Under explicit/inferred category conflict, require close proximity / same hunk
    # and strong multi-symbol (2+ independent anchors) or non-symbol prose corroboration.
    if cat_match.conflict:
        close_enough = in_same_hunk or (line_diff is not None and line_diff <= 10)
        strong_override = (
            (indep_shared_syms >= 2 and sym_combined >= 0.50)
            or (eff_shared_non_sym >= 2 and non_sym_overlap >= 0.55)
        )
        if not (close_enough and strong_override):
            final_score = min(max(0.0, raw_score), 0.49)
            return MatchResult(
                score=round(final_score, 6),
                matched=False,
                reason='category_conflict',
                line_diff=line_diff,
                same_hunk=in_same_hunk,
                category_relation=cat_match.relation,
                shared_symbols=tuple(sorted(shared_syms)),
                title_similarity=title_sim,
            )

    # Bound non-exact score strictly below 0.96 so Tier 1 exact identity always ranks higher.
    final_score = max(0.0, min(0.95, raw_score))
    # Tiny line-distance tiebreak so closer lines win among otherwise equal matches.
    if line_diff is not None and final_score >= MATCH_THRESHOLD:
        final_score = max(MATCH_THRESHOLD, final_score - min(line_diff, 500) / 50000.0)
    matched = final_score >= MATCH_THRESHOLD
    reason = (
        'same_hunk_match'
        if (matched and in_same_hunk)
        else ('symbol_anchored_match' if (matched and has_symbol_corr) else ('semantic_match' if matched else 'below_threshold'))
    )
    return MatchResult(
        score=round(final_score, 6),
        matched=matched,
        reason=reason,
        line_diff=line_diff,
        same_hunk=in_same_hunk,
        category_relation=cat_match.relation,
        shared_symbols=tuple(sorted(shared_syms)),
        title_similarity=title_sim,
    )


def findings_match(
    incoming: Any,
    existing: Any,
    *,
    diff_state: DiffRevisionState | None = None,
    same_snapshot: bool = False,
    max_proximity_window: int = DEFAULT_PROXIMITY_WINDOW,
) -> bool:
    """Return True if two findings refer to the same underlying defect."""
    return score_finding_pair(
        incoming,
        existing,
        diff_state=diff_state,
        same_snapshot=same_snapshot,
        max_proximity_window=max_proximity_window,
    ).matched


def _safe_confidence_threshold(raw: Any, default: float) -> float:
    if isinstance(raw, bool):
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val):
        return default
    return max(0.0, min(1.0, val))


def _resolve_max_semantic_pairs(semantic_judge: Any, requested: int) -> int:
    judge_cap = getattr(semantic_judge, 'max_pairs', None)
    if not isinstance(judge_cap, bool) and isinstance(judge_cap, int) and judge_cap > 0:
        limit = min(requested, judge_cap)
    else:
        limit = requested
    return max(1, min(200, int(limit)))


def _is_ambiguous_semantic_candidate(
    res: MatchResult,
    *,
    file_renamed: bool,
    same_snapshot: bool,
    max_proximity_window: int,
) -> bool:
    """Return True when a same-file/renamed-file pair warrants batched semantic judgment."""
    if res.reason == 'different_file':
        return False
    # Any non-exact heuristic match is included so the semantic judge can veto false merges.
    if res.matched:
        return True
    if res.line_diff is None or res.same_hunk:
        return True
    if same_snapshot:
        same_snap_window = max(max_proximity_window * 2, 35)
        return res.line_diff <= same_snap_window
    cross_round_window = max(max_proximity_window * 10, 150)
    return file_renamed or res.line_diff <= cross_round_window or res.score >= 0.25


def _apply_semantic_judgment(
    res: MatchResult,
    judgment: Any,
    *,
    promote_threshold: float,
    veto_threshold: float,
) -> MatchResult:
    """Combine a heuristic MatchResult with a validated SemanticJudgment (fail-safe)."""
    if judgment is None:
        return res
    same_bug = getattr(judgment, 'same_bug', None)
    raw_conf = getattr(judgment, 'confidence', None)
    if not isinstance(same_bug, bool):
        return res
    if isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)):
        return res
    confidence = float(raw_conf)
    if not math.isfinite(confidence):
        return res
    confidence = max(0.0, min(1.0, confidence))

    if same_bug and confidence >= promote_threshold:
        span = max(1e-6, 1.0 - promote_threshold)
        norm_conf = max(0.0, min(1.0, (confidence - promote_threshold) / span))
        semantic_score = 0.72 + 0.20 * norm_conf + 0.02 * min(max(res.score, 0.0), 1.0)
        if res.line_diff is not None:
            semantic_score = max(0.72, semantic_score - min(res.line_diff, 500) / 50000.0)
        promoted_score = round(min(0.94, max(res.score, semantic_score)), 6)
        return MatchResult(
            score=promoted_score,
            matched=True,
            reason='semantic_judge_match',
            line_diff=res.line_diff,
            same_hunk=res.same_hunk,
            category_relation=res.category_relation,
            shared_symbols=res.shared_symbols,
            title_similarity=res.title_similarity,
        )

    if (not same_bug) and confidence >= veto_threshold:
        return MatchResult(
            score=0.0,
            matched=False,
            reason='semantic_judge_veto',
            line_diff=res.line_diff,
            same_hunk=res.same_hunk,
            category_relation=res.category_relation,
            shared_symbols=res.shared_symbols,
            title_similarity=res.title_similarity,
        )

    # Low-confidence judgment: conservatively keep deterministic heuristic verdict.
    return res


def match_finding_lists(
    incoming_list: Sequence[Any],
    existing_list: Sequence[Any],
    *,
    diff_state: DiffRevisionState | None = None,
    diff_state_for_pair: Callable[[int, int], DiffRevisionState | None] | None = None,
    same_snapshot: bool = False,
    max_proximity_window: int = DEFAULT_PROXIMITY_WINDOW,
    semantic_judge: SemanticFindingJudge | None = None,
    max_semantic_pairs: int = DEFAULT_MAX_SEMANTIC_PAIRS,
) -> list[tuple[int, int, MatchResult]]:
    """Globally optimal greedy 1-to-1 matching between two finding sequences.

    Sorts all matched ``(incoming_idx, existing_idx)`` candidate pairs by
    descending score (deterministic tiebreak by indices) so reordering findings
    within a round never swaps tracked identities.

    When ``semantic_judge`` is supplied, exact fingerprint matches (score >= 0.90)
    and unrelated-file pairs stay on 0ms deterministic fast paths (0 tokens),
    while all remaining ambiguous same-file / renamed-file pairs are evaluated in
    ONE batched ``semantic_judge.judge_pairs(...)`` call with 100% fail-safe
    fallback to the deterministic heuristic on error or timeout.
    """
    if not incoming_list or not existing_list:
        return []

    # Pure deterministic fast path when no semantic judge is configured.
    if semantic_judge is None:
        scored_pairs: list[tuple[float, int, int, MatchResult]] = []
        for inc_idx, inc in enumerate(incoming_list):
            for ext_idx, ext in enumerate(existing_list):
                pair_diff = diff_state_for_pair(inc_idx, ext_idx) if diff_state_for_pair is not None else diff_state
                res = score_finding_pair(
                    inc,
                    ext,
                    diff_state=pair_diff,
                    same_snapshot=same_snapshot,
                    max_proximity_window=max_proximity_window,
                )
                if res.matched:
                    scored_pairs.append((res.score, inc_idx, ext_idx, res))

        scored_pairs.sort(key=lambda item: (-item[0], item[1], item[2]))
        matched_inc: set[int] = set()
        matched_ext: set[int] = set()
        assignments: list[tuple[int, int, MatchResult]] = []
        for _score, inc_idx, ext_idx, res in scored_pairs:
            if inc_idx in matched_inc or ext_idx in matched_ext:
                continue
            matched_inc.add(inc_idx)
            matched_ext.add(ext_idx)
            assignments.append((inc_idx, ext_idx, res))
        return assignments

    # Hybrid path: deterministic fast paths + single batched semantic judge call.
    inc_descs = [describe_finding(inc) for inc in incoming_list]
    ext_descs = [describe_finding(ext) for ext in existing_list]

    exact_pairs: list[tuple[float, int, int, MatchResult]] = []
    pair_meta: dict[tuple[int, int], tuple[MatchResult, bool]] = {}

    for inc_idx, inc_desc in enumerate(inc_descs):
        for ext_idx, ext_desc in enumerate(ext_descs):
            pair_diff = diff_state_for_pair(inc_idx, ext_idx) if diff_state_for_pair is not None else diff_state
            res = score_finding_pair(
                inc_desc,
                ext_desc,
                diff_state=pair_diff,
                same_snapshot=same_snapshot,
                max_proximity_window=max_proximity_window,
            )
            if res.matched and res.reason == 'exact_identity' and res.score >= EXACT_FAST_PATH_SCORE:
                exact_pairs.append((res.score, inc_idx, ext_idx, res))
                continue
            if res.reason == 'different_file':
                continue
            renamed_to = pair_diff.renames.get(ext_desc.path) if (pair_diff is not None and ext_desc.path) else None
            file_renamed = bool(
                renamed_to and inc_desc.path and inc_desc.path == renamed_to and inc_desc.path != ext_desc.path
            )
            pair_meta[(inc_idx, ext_idx)] = (res, file_renamed)

    # 1. Lock 0ms exact fingerprint identity matches 1-to-1 first (0 LLM tokens).
    exact_pairs.sort(key=lambda item: (-item[0], item[1], item[2]))
    locked_inc: set[int] = set()
    locked_ext: set[int] = set()
    assignments = []
    for _score, inc_idx, ext_idx, res in exact_pairs:
        if inc_idx in locked_inc or ext_idx in locked_ext:
            continue
        locked_inc.add(inc_idx)
        locked_ext.add(ext_idx)
        assignments.append((inc_idx, ext_idx, res))

    # 2. Collect all remaining ambiguous same-file / renamed-file candidates.
    candidate_records: list[tuple[int, int, MatchResult, bool]] = []
    for (inc_idx, ext_idx), (res, file_renamed) in pair_meta.items():
        if inc_idx in locked_inc or ext_idx in locked_ext:
            continue
        if _is_ambiguous_semantic_candidate(
            res,
            file_renamed=file_renamed,
            same_snapshot=same_snapshot,
            max_proximity_window=max_proximity_window,
        ):
            candidate_records.append((inc_idx, ext_idx, res, file_renamed))

    # Prioritize heuristic matches (for veto check), then same-hunk / closest lines / highest score.
    cap = _resolve_max_semantic_pairs(semantic_judge, max_semantic_pairs)
    candidate_records.sort(
        key=lambda rec: (
            0 if rec[2].matched else 1,
            0 if rec[2].same_hunk else 1,
            rec[2].line_diff if rec[2].line_diff is not None else 10,
            -rec[2].score,
            rec[0],
            rec[1],
        )
    )
    selected_records = candidate_records[:cap]

    judgments_by_pair: dict[tuple[int, int], Any] = {}
    if selected_records:
        candidates: list[SemanticPairCandidate] = []
        id_to_pair: dict[str, tuple[int, int]] = {}
        for idx, (inc_idx, ext_idx, res, file_renamed) in enumerate(selected_records):
            pid = f'p{idx}'
            id_to_pair[pid] = (inc_idx, ext_idx)
            candidates.append(
                SemanticPairCandidate(
                    pair_id=pid,
                    existing=ext_descs[ext_idx],
                    incoming=inc_descs[inc_idx],
                    file_renamed=file_renamed,
                    projected_line_diff=res.line_diff,
                    heuristic_score=res.score,
                    same_snapshot=same_snapshot,
                )
            )
        try:
            raw_judgments = semantic_judge.judge_pairs(candidates)
            if isinstance(raw_judgments, Mapping):
                for pid, judgment in raw_judgments.items():
                    pair_key = id_to_pair.get(str(pid))
                    if pair_key is not None:
                        judgments_by_pair[pair_key] = judgment
        except Exception as exc:
            logger.warning(
                'Semantic finding judge failed (%s); falling back to deterministic heuristic matching',
                exc.__class__.__name__,
            )

    promote_threshold = _safe_confidence_threshold(
        getattr(semantic_judge, 'promote_confidence', DEFAULT_SEMANTIC_PROMOTE_CONFIDENCE),
        DEFAULT_SEMANTIC_PROMOTE_CONFIDENCE,
    )
    veto_threshold = _safe_confidence_threshold(
        getattr(semantic_judge, 'veto_confidence', DEFAULT_SEMANTIC_VETO_CONFIDENCE),
        DEFAULT_SEMANTIC_VETO_CONFIDENCE,
    )

    # 3. Combine heuristic scores with high-confidence semantic promotions and vetoes.
    remaining_scored: list[tuple[float, int, int, MatchResult]] = []
    for (inc_idx, ext_idx), (res, _file_renamed) in pair_meta.items():
        if inc_idx in locked_inc or ext_idx in locked_ext:
            continue
        judgment = judgments_by_pair.get((inc_idx, ext_idx))
        final_res = (
            _apply_semantic_judgment(
                res,
                judgment,
                promote_threshold=promote_threshold,
                veto_threshold=veto_threshold,
            )
            if judgment is not None
            else res
        )
        if final_res.matched:
            remaining_scored.append((final_res.score, inc_idx, ext_idx, final_res))

    remaining_scored.sort(key=lambda item: (-item[0], item[1], item[2]))
    for _score, inc_idx, ext_idx, res in remaining_scored:
        if inc_idx in locked_inc or ext_idx in locked_ext:
            continue
        locked_inc.add(inc_idx)
        locked_ext.add(ext_idx)
        assignments.append((inc_idx, ext_idx, res))

    assignments.sort(key=lambda item: (-item[2].score, item[0], item[1]))
    return assignments
