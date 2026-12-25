# Mission Control 架构图与关键时序图

本文档给出 `mission-control`（Python 包名 `agent_mission_control`）当前主设计的正式架构与时序说明，重点涵盖：

1. 系统静态架构与多入口收敛（Agent Skill / CLI / MCP / Web Workbench / SDK / Git Hook / GitHub Actions）；
2. 模块职责分层、严格环境变量白名单与发布一致性门禁；
3. GitHub PR Review 主时序；
4. Local Snapshot Review、跨轮 `FindingTracker` 与可选 `LLMSemanticFindingJudge` 时序；
5. 按需开启（默认关闭）的 Cold Falsification 与 Same-Snapshot Blind Dual-Review Jury 时序；
6. Context Compilation、策略门禁（`--fail-on` / `.amcignore`）与边界收敛说明。

相关延伸文档：

- 30 用例 4 策略实测报告：[`../benchmarks/real_bug_eval/REPORT.md`](../benchmarks/real_bug_eval/REPORT.md)
- 本地快照与状态机设计细节：[`local-review-design.md`](local-review-design.md)
- GitHub Actions、SARIF、PR 置顶评论与 Git pre-push hook：[`github-actions.md`](github-actions.md)
- 历史里程碑归档快照：[`history/project-design-history.md`](history/project-design-history.md) · [`history/p3-findings-evaluation.md`](history/p3-findings-evaluation.md)

---

## 1. 系统静态架构

```mermaid
flowchart LR
    dev["Developer / Coding Agent"]
    skill["Agent Skill + CLI<br/>amc review / hook / stats"]
    mcp["MCP Server (stdio)<br/>7 tools via FastMCP"]
    web["Local Web Workbench<br/>React 19 + Vite (bundled)"]
    sdk["Python SDK<br/>ReviewEngine"]
    ci["GitHub Action<br/>action.yml / amc init --ci"]

    api["FastAPI (127.0.0.1)<br/>REST + EventBus SSE"]
    engine["Core Engine<br/>ExecutionService + MissionEngine"]
    bus["In-Process EventBus<br/>bounded queues + SQLite resync"]
    jury["Blind Jury & Cold Falsification (opt-in)<br/>blind_jury_service / verification_service"]
    tracker["FindingTracker + finding_matcher<br/>+ LLMSemanticFindingJudge (opt-in)"]
    policy["Gate Policy & Strict Env Allowlist<br/>gate_policy / command_guard"]
    compiler["Context Compiler<br/>patch + snippets + commits"]
    exporters["Exporters & Integrations<br/>SARIF 2.1.0 / PR Comment / Markdown"]

    db[("SQLite (amc.db, schema v4)<br/>tasks, runs, events, findings,<br/>finding_attestations, task_leases")]
    datadir["OS App Data Dir (AMC_DATA_DIR)<br/>runtime/ + wt/ + amc.lock"]
    adapters["Adapter Registry<br/>codex / claude-code / opencode / copilot / direct_api"]
    agents["Local Agent CLIs / LLM"]
    gitrepo["Local Git Repo<br/>(zero-touch GIT_INDEX_FILE snapshot)"]
    github["GitHub API"]

    dev --> skill
    dev --> mcp
    dev --> web
    dev --> sdk
    ci --> skill

    web --> api
    api --> engine
    api --> bus
    skill --> sdk
    sdk --> engine
    mcp --> engine

    engine --> bus
    engine --> db
    engine --> datadir
    engine --> compiler
    engine --> tracker
    engine --> jury
    engine --> adapters
    sdk --> policy
    sdk --> exporters

    jury --> db
    jury --> adapters
    tracker --> db
    tracker --> gitrepo
    compiler --> gitrepo
    compiler --> github
    exporters --> github
    adapters --> agents
```

### 设计要点

- **单一核心、多入口共享状态**：Agent Skill / CLI（`amc`）、MCP Server（7 个正交工具）、Local Web Workbench（内置静态 React 包，无需 Node.js）、Python SDK、Git pre-push hook 与 GitHub Action 全部汇聚到同一套核心编排层与同一个 SQLite 数据库。
- **跨进程一致性**：通过 OS 文件锁 `DataDirLock`（`amc.lock`）防止同一数据目录启动重复后端，通过 SQLite `task_leases` 协调 Web、MCP、CLI、SDK 跨进程并发任务与孤儿 worktree 清理。
- **平台标准数据目录**：SQLite（`amc.db`）、运行时产物（`runtime/`）与短路径隔离 worktree（`wt/<task_id>`）默认存放在操作系统应用数据目录（macOS `~/Library/Application Support/amc`、Linux `~/.local/share/amc`、Windows `%APPDATA%\amc`），可通过 `AMC_DATA_DIR` 覆盖，不污染被审查仓库。
- **零侵入快照与隔离 worktree**：本地审查使用临时 `GIT_INDEX_FILE` 生成父提交为 `HEAD` 的游离快照 commit，在 `wt/<task_id>` 中检出运行审查，同时显式检测并暴露未提交的子模块改动（`uncovered_submodules`）。

---

## 2. 模块职责分层

所有后端代码位于 `backend/agent_mission_control/`：

| 分层 | 主要位置 | 核心职责 |
|---|---|---|
| **Interface Layer** | `frontend/src/workbench/`, `backend/agent_mission_control/cli/`, `backend/agent_mission_control/sdk.py`, `backend/agent_mission_control/mcp_server.py` | 提供 Web Workbench、模块化 CLI（`cli/common.py`, `process.py`, `server.py`, `init_cmd.py`, `review.py`, `review_format.py`, `tools.py`）、`ReviewEngine` SDK、7 工具 FastMCP stdio 服务 |
| **API & Streaming Layer** | `backend/agent_mission_control/api/` (`app.py`, `routes_tasks.py`, `routes_control.py`, `routes_stream.py`, `routes_artifacts.py`, `routes_config.py`, `routes_stats.py`, `security.py`) | 仅监听 `127.0.0.1` 的 FastAPI 服务、精确 `Host`/`Origin` 校验、EventBus 实时 SSE（支持 `Last-Event-ID` 断点续传与跨进程 SQLite 追赶）、托管内置 `static/ui/` |
| **Orchestration & State Layer** | `backend/agent_mission_control/core/execution.py`, `mission_engine.py`, `worktree.py`, `event_bus.py`, `validation.py`, `recovery.py`, `round_plan.py`, `reviewer_selection.py` | 每任务互斥占位（启动/验证/冷证伪/盲审/删除共享）、多轮快照刷新、进程树清理、EventBus 实时事件分发、异常重启恢复 |
| **Matching & Tracking Layer** | `backend/agent_mission_control/core/finding_matcher.py`, `finding_tracker.py`, `services/semantic_matcher.py`, `services/review_result_service.py`, `services/review_history.py` | 确定性跨 Agent / 跨语言匹配内核（规范分类族、代码符号锚点、行距衰减）、可选且故障安全的 `LLMSemanticFindingJudge`（`services/semantic_matcher.py`，经 `matching.semantic_judge` / `AMC_SEMANTIC_MATCHER` 开启，单次批量随机 nonce 严格 JSON 判定 + 线程安全内容哈希 LRU 缓存，判定 I/O 期间释放 `db.locked()`）、SQLite 跨轮状态机（`new` / `persistent` / `unverified` / `likely_fixed` + 人工 `resolved` / `dismissed`） |
| **Verification & Jury Layer (opt-in)** | `backend/agent_mission_control/services/verification_service.py`, `blind_jury_service.py`, `core/verification_protocol.py` | **默认关闭、按需启用**：冻结同快照上的 1 轮跨模型 Cold Falsification 与双模型并行 Blind Dual-Review Jury（结合 `LLMSemanticFindingJudge` 弥合跨模型共识漂移），独立证据写入 `finding_attestations` |
| **Context & Policy Layer** | `backend/agent_mission_control/core/context_compiler.py`, `gate_policy.py`, `command_guard.py`, `path_filter.py`, `presets.py`, `config.py`, `backend_detector.py` | 自适应上下文编译、预设模板、路径过滤、`--fail-on`/`--fail-on-new` 与 `.amcignore`/`.amc.yaml` 抑制规则、**严格子进程环境变量白名单**（`command_guard.py`）与次级 PATH shim 护栏、非信任 PR 后端安全门禁、本机 CLI 动态能力发现 |
| **Integration & Export Layer** | `backend/agent_mission_control/adapters/`, `services/local_review_service.py`, `mcp_service.py`, `sarif_exporter.py`, `pr_comment_service.py`, `markdown_exporter.py`, `hook_service.py`, `ci_workflow.py`, `stats_service.py`, `editor_service.py` | 多 Agent CLI 适配（`codex`, `claude-code`, `opencode`, `copilot`）与 `direct_api_adapter.py`、SARIF 2.1.0、幂等 PR 置顶评论、Git pre-push hook、GitHub Actions 模板、统计分析 |
| **Persistence Layer** | `backend/agent_mission_control/core/db.py`, `core/paths.py`, `services/artifact_store.py` | 平台数据目录管理、`DataDirLock`、SQLite schema v4（`tasks`, `runs`, `events`, `task_event_seq`, `check_runs`, `findings`, `finding_sync_state`, `finding_attestations`, `task_leases`） |
| **Release Gate & Eval Layer** | `scripts/check_release_version.py`, `benchmarks/real_bug_eval/` | 纯标准库 CI/发版版本一致性检查脚本 `scripts/check_release_version.py`（校验 `pyproject.toml` 与 `frontend/package.json` 版本一致、`--tag` 对齐，并阻止 `services/ci_workflow.py` 与 `docs/github-actions.md` 中的生效 workflow 引用指向未发布版本或不存在的 git tag）以及 30 用例 4 策略实测基准套件 |

---

## 3. GitHub PR Review 主时序（Web Workbench + EventBus SSE）

```mermaid
sequenceDiagram
    autonumber
    participant U as Developer
    participant F as Web Workbench
    participant A as FastAPI + SSE
    participant B as EventBus
    participant E as ExecutionService
    participant G as GitHub API
    participant W as WorktreeManager
    participant C as ContextCompiler
    participant R as Agent Adapter / CLI
    participant T as FindingTracker
    participant D as SQLite + Runtime

    U->>F: Create PR task & Start round
    F->>A: POST /api/tasks & POST /api/tasks/{id}/start
    A->>E: start_task(task_id, settings)
    E->>D: Acquire task_lease & save Run
    E->>G: Refresh PR snapshot metadata & patch
    E->>W: Checkout isolated wt/{task_id}
    E->>C: compile_task(task)
    C->>W: Read candidate files & hunk snippets
    C-->>E: Compiled context + prompt
    E->>R: Untrusted PR gate + strict env allowlist + isolated CLI/HTTP
    loop Streaming output
        R-->>E: Output lines / structured events
        E->>D: Persist Event (monotonic seq)
        E->>B: publish(task_id, event)
        B-->>A: Wake subscriber (bounded buffer)
        A-->>F: SSE id:seq + JSON payload
    end
    E->>D: Persist ReviewResult
    E->>T: sync_task_findings (finding_matcher + opt-in semantic judge)
    T->>D: Upsert findings & finding_sync_state
    E->>D: Release task_lease
    F-->>U: Display verdict, tracked findings & diffs
```

### 关键边界

- **权威状态在 SQLite，EventBus 负责实时推送**：`api/routes_stream.py` 订阅 `EventBus` 后先补发 `list_events_after(last_sent_seq)`，再零轮询接收同进程新事件；订阅队列有界，溢出时自动按 `seq` 从 SQLite 重同步；同时以 `1.5s` 增量 `after_seq` 追赶跨进程写入（例如 MCP / CLI 运行任务被 Web 端实时观察）。
- **断线重连零丢漏**：每条 SSE 携带 `id: <seq>`，浏览器重连自动带回 `Last-Event-ID`。

---

## 4. Local Snapshot Review、跨轮追踪与策略门禁时序

适用于 `amc review`、Agent Skill、Git pre-push hook（`amc hook`）以及 Python SDK：

```mermaid
sequenceDiagram
    autonumber
    participant Dev as Developer / Skill / Hook
    participant CLI as amc review (cli/review.py)
    participant SDK as ReviewEngine (sdk.py)
    participant Snap as local_review_service.py
    participant E as ExecutionService
    participant R as Agent CLI (reviewer)
    participant T as FindingTracker + finding_matcher
    participant SJ as LLMSemanticFindingJudge (opt-in)
    participant P as gate_policy.py
    participant Out as JSON / SARIF / PR Comment

    Dev->>CLI: amc review --backend ... --fail-on high --format sarif -o ...
    CLI->>SDK: review(repo_path, ...)
    SDK->>Snap: capture_local_snapshot() + detect_dirty_submodules()
    Snap-->>SDK: snapshot_sha + patch + uncovered_submodules
    SDK->>E: Create/reuse local task & start round in wt/{task_id}
    E->>R: Execute reviewer CLI with strict env allowlist in worktree
    R-->>E: Structured JSON / Markdown review output
    E->>T: Match findings & diff prev_snapshot..curr_snapshot
    opt matching.semantic_judge / AMC_SEMANTIC_MATCHER enabled
        T->>SJ: Batched nonce-delimited semantic equivalence check (db lock released)
        SJ-->>T: Confirmed matches / vetoes (fail-safe fallback on error)
    end
    T-->>SDK: new / persistent / unverified / likely_fixed findings
    SDK->>P: evaluate_policy(--fail-on, --fail-on-new, .amcignore, .amc.yaml)
    P-->>SDK: gate_passed, blocking_findings, suppressed_findings
    SDK-->>CLI: ReviewReport
    CLI->>Out: Atomic write report / upsert sticky PR comment
    CLI-->>Dev: Exit 0 (pass), 1 (gate failed), or 2 (error)
```

### 关键设计说明

- **统一确定性内核 + 可选故障安全语义判定（`core/finding_matcher.py` + `services/semantic_matcher.py`）**：`FindingTracker`、`BlindJuryService` 与 `ReviewHistoryStore` 共用确定性匹配算法（规范分类同义词族、跨语言代码符号锚点、相邻严重度容差和行号衰减窗口）；当配置开启 `matching.semantic_judge: true` 或 `AMC_SEMANTIC_MATCHER=1` 时，`LLMSemanticFindingJudge` 以单次批量、随机 nonce 包裹（`<untrusted_finding_pairs nonce="...">`）的严格 JSON 请求对候选对做语义等价判断（支持 Direct API 或无工具/只读沙箱 CLI，配内容哈希线程安全 LRU 缓存），且 `FindingTracker` 在语义判定 I/O 期间释放 `db.locked()` 避免阻塞其他写入；任何超时、调用报错或格式异常均无感降级回确定性启发式匹配。
- **诚实跨轮状态**：两轮快照间代码未变动且未被提及的问题保持 `unverified`；仅当 `prev_round.review_revision..curr_round.review_revision` 证实对应位置（含重命名与 hunk 投影）发生变更时才转为 `likely_fixed`；系统永不自动标 `resolved`。
- **稳定抑制指纹**：`.amcignore`（支持路径 glob 与 `fp:<fingerprint>`）及 `.amc.yaml` 中的 `review.suppress` 优先匹配持久化指纹，确保切换 Agent 或语言后抑制规则不失效。

---

## 5. Blind Dual-Review Jury 与 Cold Falsification 时序（默认关闭，按需启用）

根据 30 用例实测数据（[`../benchmarks/real_bug_eval/REPORT.md`](../benchmarks/real_bug_eval/REPORT.md)），日常单模型审查加 `--fail-on high` 即可获得最佳性价比（中位 `17.4s`、`21.5k` 平均 Token）；Blind Jury（`2.3x` Token）与无差别 Cold Falsification（`5.1x` 中位延迟、`6.2x` Token）因此**默认保持关闭**，仅在高风险安全、并发或发版前改动上通过 CLI（`--jury` / `--verify-with auto`）、MCP（`run_blind_jury` / `verify_findings`）或 Web Workbench 按需触发：

```mermaid
sequenceDiagram
    autonumber
    participant Caller as CLI / MCP / Web
    participant Jury as BlindJuryService
    participant Ver as VerificationService
    participant A as Juror A (CLI 1)
    participant B as Juror B (CLI 2)
    participant M as finding_matcher + LLMSemanticFindingJudge
    participant DB as SQLite (findings + finding_attestations)

    Caller->>Jury: run_blind_jury(task_id, frozen snapshot)
    par Same frozen snapshot, independent detached worktrees
        Jury->>A: Blind review (no knowledge of B)
    and
        Jury->>B: Blind review (no knowledge of A)
    end
    A-->>Jury: Findings A
    B-->>Jury: Findings B
    Jury->>M: Merge A & B findings (deterministic + opt-in semantic judge)
    M->>DB: Persist consensus (2/2) + unique (1/2) findings
    Note over Jury,DB: 2/2 Consensus -> 2 independent_review attestations (0 extra tokens)
    opt 1/2 Disagreements (unless --no-falsify-disagreements)
        Jury->>Ver: 1-pass Cold Falsification by the other juror on same snapshot
        Ver->>DB: Persist confirmed / disputed / uncertain attestations
    end
    Jury-->>Caller: Consensus + falsification evidence (never auto-dismissed)
```

- **绝不伪造双模型**：`BlindJuryService` 强制要求本机存在 2 个不同的可用 CLI。
- **语义合并弥合共识漏并**：实测中确定性匹配曾因跨模型分类/措辞差异漏合并 `6/22` 个真实 2/2 共识缺陷；在 Blind Jury 场景启用 `LLMSemanticFindingJudge` 可在不改动确定性降级路径的前提下收回这部分真实 2/2 共识。
- **有界单轮冷证伪**：`VerificationService` 对同一冻结快照只执行 1 轮独立反证，仅将 `confirmed` / `disputed` / `uncertain` 证据写入 `finding_attestations`，绝不静默丢弃或自动 `dismiss` 原始 finding；遇瞬时 CLI/限流异常时故障安全降级为 `uncertain`。

---

## 6. MCP Server 共享状态链路

`amc mcp`（`backend/agent_mission_control/mcp_server.py` + `services/mcp_service.py`）通过 FastMCP stdio 提供 7 个正交工具：

- `check_agents`：零 LLM 静态检查本机 CLI、模型与推理档位；
- `start_review`：按 `exclude_agent` 自动选第二本地 CLI 启动新任务或下一轮；
- `wait_review`：有界长轮询（默认 25s，上限 45s，避开客户端 60s 超时）返回进度或结构化 findings；
- `verify_findings`：在冻结快照上对未关闭 findings 按需运行 1 轮跨模型冷证伪；
- `run_blind_jury`：在冻结快照上按需运行双 CLI 并行盲审 + 1/2 分歧定向冷证伪；
- `update_finding`：记录人工处置（`resolve` / `dismiss` / `reopen`）；
- `abort_review`：取消进行中的审查、冷证伪或盲审。

因为 `McpReviewService.from_shared_paths()` 与 `amc start`、`amc review` 共享同一 `amc.db` 与 `task_leases`，你可以随时打开本地 Web Workbench 查看 MCP 发起的任务进度、Diff、2/2 共识与证伪证据。

---

## 7. Context Compilation 结构

```mermaid
flowchart TD
    source["Task Source"]
    pr["PR snapshot (GitHub API)"]
    diff["Local snapshot diff (merge-base..snapshot)"]
    filter["Path filter (--include / --exclude)"]
    files["Changed files"]
    search["Keyword extraction"]
    candidates["Candidate file scoring"]
    snippets["Hunk-local snippets"]
    commits["Recent commits"]
    preset["Preset & custom focus"]
    render["Adaptive budget Markdown / JSON context"]
    prompt["Structured Review Prompt"]

    source --> pr
    source --> diff
    pr --> filter
    diff --> filter
    filter --> files
    files --> search
    search --> candidates
    files --> snippets
    files --> commits
    candidates --> render
    snippets --> render
    commits --> render
    preset --> render
    render --> prompt
```

---

## 8. 组件职责边界

### 适配器安全隔离矩阵与非信任 PR 门禁

Mission Control 对不同后端的隔离层级保持透明，并在远端 GitHub PR（`pull_request`）场景下跨 CLI、Web、MCP、Cold Falsification 与 Blind Jury 统一强制执行**非信任 PR 安全门禁**：

| 后端 | 隔离配置与加固机制 | 非信任 PR 默认策略 |
|---|---|---|
| **Codex CLI** (`codex`) | OS 级只读沙箱（`--sandbox read-only`），非信任仓库禁用项目配置，严格环境变量白名单 | **默认放行**（安全） |
| **Claude Code** (`claude-code`) | 只读工具锁定（`--permission-mode dontAsk`、`--tools Read,Grep,Glob`、`--allowedTools Read,Grep,Glob`、`--disallowedTools Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch`），禁用项目配置/Hook/MCP/斜杠命令（`--setting-sources user --strict-mcp-config --disable-slash-commands`），严格环境变量白名单（不启用跳过权限校验模式） | **默认放行**（安全） |
| **OpenCode** (`opencode`) | `OPENCODE_DISABLE_PROJECT_CONFIG=true` + 严格环境变量白名单；无 OS 沙箱（已冻结） | **默认拦截**（需显式 `--allow-unsafe-pr-backend` / `AMC_ALLOW_UNSAFE_PR_BACKEND=1`） |
| **Copilot CLI** (`copilot`) | `--deny-tool=shell --deny-tool=write`（绝不启用全工具自动放行）+ 严格环境变量白名单；无法跨版本保证禁用全部项目级配置（已冻结） | **默认拦截**（需显式 `--allow-unsafe-pr-backend` / `AMC_ALLOW_UNSAFE_PR_BACKEND=1`） |
| **Direct API** (`direct_api`) | 纯 HTTP（`DirectAPIAdapter`），零本地子进程执行 | **默认放行**（安全） |

- **严格环境变量白名单（`core/command_guard.py`）**：启动任意 CLI 子进程前，不再依赖有限黑名单，而是按**严格白名单**构造子进程环境——仅透传必要的 OS/运行时变量（`PATH`、`HOME`、`TMPDIR`、区域/终端/XDG、Windows 运行时变量）、代理与 TLS 证书配置（`HTTP_PROXY`/`HTTPS_PROXY`/`SSL_CERT_FILE` 等）以及**当前激活后端自身**的鉴权/配置变量。所有未知宿主、云厂商、数据库、CI 与企业内部自定义密钥均默认丢弃；同时通过显式注入拦截规则阻断加载器/运行时/Shell/Git 注入变量（`LD_*`、`DYLD_*`、`NODE_OPTIONS`、`PYTHON*`、`BASH_ENV`、`BASH_FUNC_*`、`GIT_SSH_COMMAND`、`GIT_DIR`/`GIT_INDEX_FILE` 等），即便经由 `extra_env` 传入亦会被过滤。
- **PATH shim 定位**：`command_guard.py` 的 PATH shim 仅作为次级纵深防线，**不是** OS 级沙箱，无法阻断绝对路径调用或进程内能力。
- **本地未提交改动（`local_diff`）**：对开发者自己的本地仓库，所有后端仍可正常运行；`amc doctor` 会直接展示每个适配器的隔离级别与非信任 PR 放行状态。

### 框架负责

- 零侵入本地快照（含未提交子模块显式提示）与隔离 worktree 生命周期管理；
- 多轮任务编排、跨进程 SQLite 租约与进程树清理；
- 上下文编译、现有预设聚焦、路径范围过滤与策略门禁（`--fail-on` / `.amcignore`）；
- 现有 Agent CLI 适配、严格子进程环境变量白名单、非信任 PR 安全门禁、动态能力探测与非 LLM 静态预检（`amc doctor`）；
- 跨轮 `FindingTracker`、统一确定性 `finding_matcher`（含纯中文/跨语言匹配）、可选故障安全 `LLMSemanticFindingJudge`（`services/semantic_matcher.py`）以及按需启用的 Cold Falsification 与 Blind Dual-Review Jury；
- 实时 EventBus SSE、SARIF 2.1.0 导出、幂等 PR 置顶评论、Git pre-push hook、统计分析与发布版本一致性校验（`scripts/check_release_version.py`）。

### 框架不负责（范围冻结与非目标）

- 替代底层模型的推理能力或绕过账号订阅/额度限制；
- 自动修改业务代码或自动合并 PR；
- 默认开启 Blind Jury 或 Cold Falsification（两者按实测成本保持默认关闭，仅按需启用），也不继续扩张次级入口或无 OS 沙箱后端功能；
- 新增更多审查预设（presets）或更多 Coding Agent 后端；
- 为所有后端提供统一的强 OS 级容器沙箱（仅 Codex CLI 原生启用 `--sandbox read-only`，Claude Code 依赖只读工具与项目配置锁定，Direct API 为纯 HTTP 零子进程，OpenCode/Copilot 无 OS 沙箱且在非信任 PR 上默认拦截；PATH shim 仅作次级护栏而非沙箱）；
- 充当云端托管的多租户 SaaS 平台。

---

## 9. 推荐阅读路径

1. [`../README.md`](../README.md)（或 [`../README.zh-CN.md`](../README.zh-CN.md)）— 30 秒上手、实测结论与范围收敛全景
2. [`../benchmarks/real_bug_eval/REPORT.md`](../benchmarks/real_bug_eval/REPORT.md) — 30 用例 4 策略实测数据与逐例明细
3. [`local-review-design.md`](local-review-design.md) — 快照一致性、取消竞态与跨轮状态机深度解析
4. [`github-actions.md`](github-actions.md) — CI 集成、策略门禁与 Git pre-push hook
5. 核心源码与门禁入口：
   - `backend/agent_mission_control/cli/`
   - `backend/agent_mission_control/sdk.py`
   - `backend/agent_mission_control/mcp_server.py`
   - `backend/agent_mission_control/core/execution.py`
   - `backend/agent_mission_control/core/finding_matcher.py`
   - `backend/agent_mission_control/core/finding_tracker.py`
   - `backend/agent_mission_control/services/semantic_matcher.py`
   - `backend/agent_mission_control/core/command_guard.py`
   - `backend/agent_mission_control/core/gate_policy.py`
   - `backend/agent_mission_control/core/event_bus.py`
   - `scripts/check_release_version.py`
6. 历史归档（仅供回溯）：[`history/project-design-history.md`](history/project-design-history.md) · [`history/p3-findings-evaluation.md`](history/p3-findings-evaluation.md)
