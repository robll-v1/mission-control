# 为什么「把 git diff 丢给模型」不够

> 设计笔记：本地快照、隔离 worktree、跨轮 Finding 状态机与并发不变量说明。
> 适用代码基线：`backend/agent_mission_control/`（含 P3 SQLite `FindingTracker`、P4 `EventBus` SSE、P5 平台数据目录与跨进程租约、以及统一 `finding_matcher`）。

## 起点：一个最小实现能跑，但结论不可信

最小实现通常只有三行：读 `git diff`，拼进 prompt，打印模型输出。它能给出结论，但结论所描述的那个版本，可能在任何时刻都没有存在过。

设想一个例子（用于说明设计问题）：某文件先被 `git add` 成 A，随后又被改成 B。`git diff` 只显示 B 相对 A，`git diff --cached` 只显示 A 相对 `HEAD`，两段拼起来，就会出现一个从未存在过的中间态。

## 输入不是一个 diff，而是三份现实

`git diff` 只看未暂存；`git diff --cached` 只看已暂存；未跟踪文件两者都不包含。把三段拼起来听上去可行，但拼接顺序本身就会造出上面那个中间态。

就算 patch 拼对了还有第二个问题：agent 在一个目录里工作，会自己打开文件。patch 说第 40 行是 `x`，文件里是 `y`，结论就会漂。这不是模型不聪明，是两份输入不一致。

此外还有时间：patch 是 T0 的快照，文件是 T1 的状态，中间你可能一直在敲键盘。

## 冻结输入：临时 index → 快照 commit → 隔离 worktree

解决办法不是更小心地拼字符串，而是**把工作区变成一个真实的 commit**，让 patch 和文件天然同源（`backend/agent_mission_control/services/local_review_service.py` 中的 `capture_local_snapshot`）：

1. 用 `mkstemp` 造一个临时文件，设成子进程的 `GIT_INDEX_FILE`；
2. 先检查索引无未解决冲突，再把仓库**真实 index** 复制过去（没有真实 index 时才 `read-tree HEAD` 兜底）；
3. 排除 `.amc/reviews` 与运行期生成路径（数据库、artifacts、worktrees），避免把框架自己的产物审进去；
4. 在这个临时 index 上 `add -A` → `write-tree` → `commit-tree`，**父提交是当前 `HEAD`**；
5. 用 `merge-base(base, HEAD)..snapshot` 生成统一 patch（`--binary --find-renames`，并关闭 `core.quotepath`）；
6. 同时通过 `detect_dirty_submodules` 检测已初始化的 git submodule 内是否存在未提交改动，并将其显式记录为 `uncovered_submodules`。

关键在第 2 步和第 4 步：所有对 index 的写操作都发生在临时文件上，`git commit-tree` 也不移动任何 ref。用户的 index、`HEAD` 和工作区全程不变——`backend/tests/test_local_snapshot.py` 直接断言 `write-tree` 和 `diff --cached --binary` 在快照前后完全一致。

父提交选 `HEAD` 是刻意的：本地 diff 与 PR 语义同构，`ContextCompiler.compile_task` 不用写两套解析。

然后是隔离 worktree：`backend/agent_mission_control/core/worktree.py` 中的 `_resolve_revision` 对本地任务只认 `task.local_snapshot_sha`，`ensure_worktree` 发现 revision 不符会先清理再重建到平台数据目录下的短路径 `<AMC_DATA_DIR>/wt/<task_id>`（规避 Windows 260 字符路径上限）。agent 的 `cwd` 因此是**那个快照 commit 的检出**，它读到的 patch 和能 `cat` 的文件必然一致。

每轮开始前还会重拍快照（`backend/agent_mission_control/core/execution.py` 中的 `_refresh_local_snapshot`）：改完代码再点第二轮，审的是最新工作区；而针对同一轮结果做 **Cold Falsification** 或 **Blind Dual-Review Jury** 时则严格复用**同一个冻结快照**，确保两个模型看到逐字节一致的代码。

**取舍**：快照 commit 是游离对象，不进任何分支，靠 git 自身对象存活期。它保证的是**快照生成之后**三者一致——快照内容、由它 diff 出的 patch、agent 在 worktree 里打开的文件指向同一个 commit；但它不是文件系统事务：`add -A` 经 `write-tree` 到 `commit-tree` 这段时间若有人并发写文件，读到的内容可能新旧混杂。另外父仓库快照只记录 submodule 的 gitlink commit SHA，子模块内部的未提交改动不会进入父快照，但会被显式标为 `uncovered_submodules` 提示用户先在子模块内提交或直接针对子模块路径审查。

## Task / Run / ReviewResult / TrackedFinding：四个层次

第二层设计是把「审查」拆成生命周期不同的四个对象（`backend/agent_mission_control/core/models.py` 与 `core/db.py`）：

- **Task** 是审查对象：来源（PR / local）、base、快照 sha、改动文件列表、`uncovered_submodules`。它是稳定的，重试十次也只有一个 Task。
- **Run** 是一次执行：`round_index`、backend/model/reasoning、状态、`review_revision`、耗时、metrics、后端 session id。每跑一轮就多一条。
- **ReviewResult** 是单轮原始解析结论：verdict、该轮解析出的 findings、`parse_mode`（JSON 优先 / Markdown 兜底）、`source_event_seq`。`ReviewResultService.latest_result()` 对应最新一轮产出结构化结论的原始快照。
- **TrackedFinding**（SQLite `findings` 表）是**跨轮一等公民**：聚合同一 Task 所有轮次的问题状态（`new` / `persistent` / `unverified` / `likely_fixed` + 人工 `resolved` / `dismissed`）、位置变更记录（`location_changed`、`previous_path`、`previous_line`）与独立证伪/盲审证据（`finding_attestations`）。

拆开的收益非常直接：重试能保留上一轮失败原因，取消能精确定位到「第几轮」，崩溃恢复只修运行态不动历史结论，而 **Web Workbench、CLI、SDK 与 MCP 全部共享同一套 SQLite `TrackedFinding` 跨轮状态**，不再出现多端语义分裂。

## 取消与跨进程租约：为什么必须跨「读—改—写」同步

取消看起来只是 `kill` 一下，实际是个并发正确性问题：HTTP/MCP 线程调 `abort_task`，worker 线程在进程退出后写结果，甚至多进程同时操作同一 `amc.db`。

如果只做「读 `task.status` → 判断 → 写入」，中间窗口足够让收尾逻辑把 `ABORTED` 覆盖成 `FAILED`，或者让一次已完成的审查被迟到的取消标成中止。

现在的做法是**先声明意图与清理权，再终止进程**：

1. **每任务互斥占位 + SQLite 跨进程租约（`task_leases`）**：启动审查、运行校验、Cold Falsification、Blind Jury 与删除任务共享同一个 per-task 独占槽位和跨进程 SQLite 租约，避免并发 `start_task`、`DELETE` 或重启时的孤儿 worktree 清理踩踏进行中的任务。
2. **覆盖准备阶段与运行阶段的原子取消**：`abort_task`（`backend/agent_mission_control/core/execution.py`）在 `self._lock` 与 `db.locked()` 内同时检查活跃状态并置 `active.cancel_requested = True`、写入 `TaskStatus.ABORTED` 与 `control.accepted` 事件（记录当前 `phase`）。若子进程尚未拉起（preflight / prepare 阶段），启动线程在推进状态和启动子进程前检查 `cancel_requested` 并安全退出；若子进程已运行，则在发布 `ABORTED` 前先通过 `mark_termination_requested(process)` 声明清理权，随后终止整个进程树（防止快速退出的父进程留下孤儿孙进程）。
3. **双保险兜底**：worker 的 `_persist_round_result` 在同一把 `db.locked()`（`RLock`，`backend/agent_mission_control/core/db.py`）里读状态决定落库；`MissionEngine.set_stage` 拒绝把 `ABORTED` 改写为其他状态（除非开启新一轮）；被取消的 run 在提取结论时强制 `inconclusive`，避免半截输出里的一句「未发现明显问题」被误判成 `clear`。

## 跨轮增量追踪：没被提到，绝不等于已修复

跨轮审查最容易犯的错，是把「这一轮模型没再提」当成「已经修好」。

现在所有入口统一通过 SQLite `FindingTracker`（`backend/agent_mission_control/core/finding_tracker.py`）与共享匹配内核 `finding_matcher.py`（由 `FindingTracker`、`BlindJuryService` 与 `ReviewHistoryStore` 共同复用）驱动状态转移：

1. **跨 Agent / 跨语言匹配（`core/finding_matcher.py`）**：主指纹基于规范化 `path + category + title`，当跨轮切换 Agent（如 Codex → Claude Code）或切换语言（EN → zh-CN）时，通过规范分类同义词族、提取自 `title` 与 `detail` 的代码符号锚点、相邻严重度容差、git 重命名追踪及有界行距衰减窗口进行匹配，并在严格反误合并约束下拒绝把同文件相邻无关缺陷混成一条。
2. **基于快照间真实 diff 的 `likely_fixed`**：当上一轮的 finding 在新一轮未被提及，系统严格比较 `prev_round.review_revision..curr_round.review_revision`（绝不拿 `HEAD` 充数）调用 `diff_modified_ranges`：
   - 若对应文件/行区（含重命名与 hunk 投影）**确有代码变更** → 记为 **`likely_fixed`**（表示「代码已改且新轮未复现」，仍**绝不自动标 `resolved`**）；
   - 若对应位置**没有任何代码变更** → 保持 **`unverified`**；
   - 若空输出 / `failed` / `inconclusive` / `aborted` 轮次 → 绝不降级已有 finding 状态；
   - 若后续轮次把修复代码又改回原样 → 从 `likely_fixed` 回落并重新追踪。
3. **幂等同步与人工终态**：`finding_sync_state` 记录 `last_synced_round`，防止重复同步把 `new` 误升为 `persistent`；人工可将 finding 标为 `resolved`（若后续轮次再次报出则自动重开为 `persistent` 并置 `reopened=True`）或 `dismissed`（若再次报出则保持 `dismissed` 并置 `mentioned_after_dismiss=True`），两者均可 Undo 恢复到系统状态。
4. **策略门禁与抑制联动**：`core/gate_policy.py` 支持 `--fail-on`、`--fail-on-new` 及 `.amcignore`（路径 glob 与 `fp:<fingerprint>`），且优先匹配持久化指纹，确保切换审查 Agent 后抑制不失效。

## 整体数据流

```mermaid
flowchart TD
    A["工作区：已暂存 / 未暂存 / 未跟踪"] --> B["复制真实 index 到临时 GIT_INDEX_FILE"]
    B --> C["add -A → write-tree → commit-tree (parent = HEAD)"]
    C --> D["snapshot_sha + uncovered_submodules 检测"]
    D --> E["隔离 worktree: AMC_DATA_DIR/wt/{task_id}"]
    D --> F["diff merge-base..snapshot 生成 patch"]
    E --> G["ContextCompiler: patch + 候选文件 + hunk snippets"]
    F --> G
    G --> H["Agent CLI 在 worktree 内执行"]
    H --> I["事件写 SQLite + EventBus 实时推送 SSE"]
    I --> J{"这一轮被取消了吗？"}
    J -- "是" --> K["run=aborted, verdict=inconclusive"]
    J -- "否" --> L["ReviewResult 落库 → FindingTracker + finding_matcher"]
    L --> M["diff prev_snapshot..curr_snapshot"]
    M --> N["new / persistent / unverified / likely_fixed"]
    N --> O["可选: Cold Falsification / Blind Jury / gate_policy"]
```

## 边界：它不是什么

- **各后端隔离层级不同，PATH shim 绝非系统级沙箱。** `backend/agent_mission_control/core/command_guard.py` 的 PATH shim 仅作为次级纵深防线，无法阻止显式绝对路径调用或进程内能力。目前仅 **Codex CLI** 启用 OS 级 `--sandbox read-only`（非信任仓库禁用项目配置，UI 也仅在 Codex 轮次展示沙箱标签）；**Claude Code** 启用只读工具锁定（`--permission-mode dontAsk`、`--tools Read,Grep,Glob`、`--allowedTools Read,Grep,Glob`、`--disallowedTools Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch`）与项目配置/Hook/MCP/斜杠命令隔离（`--setting-sources user --strict-mcp-config --disable-slash-commands`，不启用跳过权限校验模式）；**Direct API** 为纯 HTTP 调用、零本地子进程执行；而 **OpenCode**（`OPENCODE_DISABLE_PROJECT_CONFIG=true`，无 OS 沙箱）与 **Copilot CLI**（`--deny-tool=shell --deny-tool=write`，无法跨版本保证禁用全部项目级配置）在非信任 GitHub PR 上默认被安全门禁拦截，仅在显式指定 `--allow-unsafe-pr-backend` / `AMC_ALLOW_UNSAFE_PR_BACKEND=1` 时放行（本地 diff 仍可正常运行）。所有 CLI 子进程启动前都会执行环境变量脱敏，剥离无关宿主云/数据库/包仓库令牌、跨供应商 LLM 密钥与加载器/Shell/Git 注入变量。
- **不是离线推理。** 框架本身不托管模型，底层 Agent CLI 仍需连接其服务商，断网无法推理。
- **不保证账号与额度可用。** 模型列表和推理档位来自本机缓存、`--help` 或配置文件；只有真实发起请求才证明账号有权限与额度。
- **父仓库快照不含子模块未提交改动。** 快照仅记录 submodule gitlink，但 `detect_dirty_submodules` 会在 CLI、JSON、SARIF、MCP 与 Web 工作台横幅显式标出 `uncovered_submodules`，不再静默遗漏。
- **EventBus SSE 的跨进程折中。** 同进程（Web 发起的审查）由 `core/event_bus.py` 零延迟直推、O(1) 有界缓冲并在溢出时按 `seq` 从 SQLite 补齐；跨进程（如在 Web 中观看 MCP 或 CLI 发起的任务）通过 `api/routes_stream.py` 每 `1.5s` 执行一次轻量索引查询 `list_events_after(after_seq)` 增量追赶（而非旧版的全表轮询），配合 `15s` keepalive 保活。
- **本地回环边界与 Windows 覆盖。** Web 服务默认绑定 `127.0.0.1` 并做精确 `Host`/`Origin` 校验，编辑器打开仅放行白名单原生可执行文件（Windows 强制绝对路径 `.exe`）；Windows 进程组隔离（`CREATE_NEW_PROCESS_GROUP`）与短路径 worktree 主要由 CI 与单元测试覆盖。

## 证据清单

| 不变量 / 结论 | 回归测试 |
|---|---|
| 快照不碰真实 index / `HEAD`，含重命名、空格与中文路径，且 worktree 与 patch 一致 | `backend/tests/test_local_snapshot.py` |
| 子模块未提交改动显式标为 `uncovered_submodules` | `backend/tests/test_dirty_submodules.py` |
| 并发 `start_task` / `validate` / `DELETE` 共享互斥槽位，不竞态 | `backend/tests/test_execution_concurrency.py` |
| 取消在运行中与 preflight/prepare 阶段均生效，且取消结果强制 `inconclusive` | `backend/tests/test_abort_semantics.py`、`backend/tests/test_preflight_cancellation.py` |
| 取消与超时完整清理子进程树 | `backend/tests/test_process_tree_cleanup.py` |
| SQLite `FindingTracker` 跨轮状态、`likely_fixed`、重开/忽略与幂等同步 | `backend/tests/test_p3_findings.py` |
| 跨 Agent、跨语言与纯中文（零 ASCII）问题匹配及双模型盲审共识基准 | [`backend/tests/test_cross_agent_finding_matcher.py`](../backend/tests/test_cross_agent_finding_matcher.py) |
| EventBus 实时推送、慢消费者有界缓冲溢出重同步与 `Last-Event-ID` | `backend/tests/test_p4_event_bus.py` |
| 跨进程 SQLite `task_leases` 保护并发会话与孤儿 worktree 清理 | `backend/tests/test_cross_process_task_lease.py` |
| PR 历史不污染本地增量，完整重审与 SDK 契约 | `backend/tests/test_sdk_and_db.py` |

## 一句话总结

这个项目真正解决的问题不是「调模型审代码」，而是**让被审的工作区、模型读到的 patch、跨模型证伪的冻结快照，以及写进 SQLite 的跨轮结论，始终指向同一个可复现的状态**。输入一致性与状态机正确性，比 prompt 技巧难得多，也更值得守住。

---

延伸阅读：[架构与时序图](architecture-and-sequence-diagrams.md) &middot; [GitHub Actions 与 Git Hooks](github-actions.md) &middot; [历史设计里程碑](history/project-design-history.md)
