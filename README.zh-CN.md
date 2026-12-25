<h1 align="center">Mission Control</h1>

<p align="center">
  <strong>零侵入本地快照、严格严重度门禁与诚实跨轮追踪——面向 <code>git push</code> 前的本地代码审查。</strong>
</p>

<p align="center">
  用你本机已有的 Coding Agent CLI（Codex、Claude Code、OpenCode 或 Copilot）隔离审查未提交改动或 GitHub PR。我们的 30 用例真实实测表明，切换模型并不会比单模型新会话把召回率神奇地翻倍（<code>22/22</code> 对 <code>22/22</code>）——真正经数据验证的价值在于零侵入本地快照、严格严重度门禁（<code>--fail-on high</code>）、诚实的 SQLite 跨轮状态追踪（<code>Unverified</code> / <code>Likely fixed</code>，永不自动标 <code>Resolved</code>）、可选的故障安全 LLM 语义匹配，以及自由选用更安静、更快的审查 CLI（需要时亦可跨模型复核）。
</p>

<p align="center">
  <a href="#快速开始"><strong>快速开始</strong></a> &nbsp;&middot;&nbsp;
  <a href="#更多集成方式"><strong>更多集成</strong></a> &nbsp;&middot;&nbsp;
  <a href="#为什么不直接让当前-agent-自审"><strong>为什么用它</strong></a> &nbsp;&middot;&nbsp;
  <a href="#30-用例实测基准"><strong>实测基准</strong></a> &nbsp;&middot;&nbsp;
  <a href="#工作台预览"><strong>工作台</strong></a> &nbsp;&middot;&nbsp;
  <a href="#明确边界"><strong>能力边界</strong></a> &nbsp;&middot;&nbsp;
  <a href="./README.md"><strong>English</strong></a>
</p>

<p align="center">
  <a href="https://github.com/robll-v1/mission-control/actions/workflows/ci.yml"><img src="https://github.com/robll-v1/mission-control/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="https://pypi.org/project/agent-mission-control/"><img src="https://img.shields.io/pypi/v/agent-mission-control?style=flat-square&color=2F55D4" alt="PyPI" /></a>
  <a href="https://www.python.org"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square" alt="Python 3.11+" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-22663E?style=flat-square" alt="MIT License" /></a>
  <a href="#支持的-agent"><img src="https://img.shields.io/badge/agents-Codex_%7C_Claude_Code_%7C_OpenCode_%7C_Copilot-2F55D4?style=flat-square" alt="支持 Codex、Claude Code、OpenCode 与 Copilot" /></a>
</p>

<p align="center">
  <img src="docs/screenshots/hero-explainer.png" alt="Mission Control 工作流：在常用 Agent 中编码，基于零侵入本地快照在隔离 CLI 中审查未提交改动，并跨轮追踪 Likely fixed 与 Persistent 问题" width="960" />
</p>

---

## 快速开始

**30 秒跑通** `git push` 前带 `high`/`critical` 门禁的隔离本地审查——直接通过 **Agent Skill** 嵌进现有编码 Agent，或在终端用 **零克隆 CLI**（`uvx`）一行执行。

### 1. 在你的编码 Agent 中调用（Agent Skill）

```bash
npx skills add robll-v1/mission-control -g
```

装完后，在 `git push` 之前直接对你的编码 Agent 说：

```text
用 mission-control 对我当前未提交改动做一次本地审查，修掉确认的 high/critical 问题后再复审第 2 轮。
```

内置 Skill（[`skills/mission-control/SKILL.md`](skills/mission-control/SKILL.md)）会选用本机已装的审查 CLI（可用时优先避开当前宿主），调用 `amc review --format json`（未全局安装 `amc` 时自动走 `uvx`），并把每个问题跨轮追踪到验证闭环。

### 2. 在终端直接运行（`uvx` 零克隆 CLI）

```bash
# 推荐日常默认：单个强审查模型 + 严格严重度门禁（无需克隆或全局安装）
uvx agent-mission-control review --backend codex --fail-on high --format json --exit-code
```

希望常驻安装到本机：

```bash
pipx install agent-mission-control   # 或：pip install agent-mission-control
amc review --fail-on high --exit-code  # 审查本地未提交改动（或直接传入 GitHub PR URL）
amc doctor                           # 不调用大模型的静态探针，检查本机 CLI、推理档位与隔离级别
```

<details>
<summary>30 秒合成演示仓库体验 / 从源码安装</summary>

```bash
# 生成含合成 SQL 注入的极简演示仓库（详见 examples/first-review/README.md）
python3 examples/first-review/make_demo_repo.py /tmp/amc-demo-notes
amc review --repo /tmp/amc-demo-notes --fail-on high --format json --exit-code

# 应用修复（保持未提交）并跑第 2 轮复审
python3 examples/first-review/make_demo_repo.py /tmp/amc-demo-notes --apply-fix
amc review --repo /tmp/amc-demo-notes --backend codex --fail-on high --format json --exit-code
```

贡献者从源码安装：

```bash
git clone https://github.com/robll-v1/mission-control.git
cd mission-control
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q
cd frontend && npm ci && npx tsc --noEmit && npm test && npm run build
```

</details>

---

## 更多集成方式

所有入口共享同一个本地 SQLite 数据库与跨进程任务租约——你在 CLI、MCP 或 pre-push hook 发起的审查，随时可在 Web 工作台直接查看。

| 集成方式 | 入口 / 命令 | 适用场景 |
|---|---|---|
| **MCP Server** | `claude mcp add mission-control -- uvx agent-mission-control mcp` | 在 Claude Code、Cursor、Windsurf、Claude Desktop 中通过 7 个原生工具编排审查 |
| **本地 Web 工作台** | `uvx agent-mission-control start`（或 `amc start`） | 可视化多轮分诊、统一 Diff、按需开启的冷证伪/双模型盲审、导出 Markdown/SARIF（无需 Node.js） |
| **Git pre-push Hook** | `amc hook install --backend codex --base main` | `git push` 前自动触发本地审查门禁，并安全串联已有 hook（`pre-push.amc-prev`） |
| **GitHub Actions 与策略门禁** | `amc init --ci` / `--fail-on high` / `.amcignore` | PR 自动审查、SARIF 代码扫描注解、幂等置顶评论、严重度门禁与持久化抑制（[指南](docs/github-actions.md)） |
| **Python SDK** | `from agent_mission_control.sdk import ReviewEngine` | 程序化编排自定义审查流水线与脚本集成 |

<details>
<summary><strong>MCP Server</strong> — 7 个正交工具，与工作台共享 SQLite</summary>

```bash
# Claude Code 一行接入
claude mcp add mission-control -- uvx agent-mission-control mcp
```

或添加到 `.mcp.json` / Cursor MCP 配置：

```json
{
  "mcpServers": {
    "mission-control": {
      "command": "uvx",
      "args": ["agent-mission-control", "mcp"]
    }
  }
}
```

提供 7 个工具（`check_agents`、`start_review`、`wait_review`、`verify_findings`、`run_blind_jury`、`update_finding`、`abort_review`），驱动本机 CLI 并与 `amc start` 共享同一个 SQLite 数据库——随时打开 Web 工作台即可查看 MCP 发起的任务、Diff、按需运行的 2/2 盲审共识与跨模型冷证伪证据。

</details>

<details>
<summary><strong>本地 Web 工作台与多轮统计</strong> — 内置 React 静态包，无需 Node.js</summary>

```bash
uvx agent-mission-control start     # 在 http://127.0.0.1:8000 启动工作台（amc stop 停止）
uvx agent-mission-control stats --here
```

- 可视化浏览多轮卡片、内联代码片段、统一 Diff 与按需运行的冷证伪 / 双模型盲审证据。
- 直接从工作台导出 Markdown 或 SARIF 2.1.0 报告。
- `amc stats [--here] [--json]` 汇总 SQLite 中的轮次、问题分布、冷证伪率与 2/2 盲审共识。

</details>

<details>
<summary><strong>Git pre-push Hook（<code>amc hook</code>）与 GitHub Actions（<code>amc init --ci</code>）</strong></summary>

```bash
# 本地 pre-push hook（原有 hook 自动保留为 pre-push.amc-prev 并优先执行；单次跳过可用 AMC_SKIP_HOOK=1 git push）
amc hook install --backend codex --base main --timeout 600
amc hook status --json
amc hook uninstall

# 一键生成 .github/workflows/amc-review.yml（复用 Action + SARIF 代码扫描 + PR 置顶评论）
amc init --ci
```

完整权限配置、Action 参数、SARIF 上传与 PR 置顶评论说明见 [`docs/github-actions.md`](docs/github-actions.md)。

</details>

<details>
<summary><strong>策略门禁（<code>--fail-on</code>、<code>--fail-on-new</code>）、<code>.amcignore</code> 抑制与高风险按需模式</strong></summary>

```bash
# 推荐日常门禁：仅拦截 high/critical（或仅新增）问题
amc review --fail-on high --fail-on-new --exit-code

# 按需开启（默认关闭），仅用于高风险/安全改动：同快照双模型盲审 + 预设
amc review --jury --preset security --format json --exit-code

# 按需开启（默认关闭）：用第二个本机 CLI 做 1 轮跨模型冷证伪
amc review --backend codex --verify-with auto --format json --exit-code

# 路径范围过滤 + 原子导出 SARIF 2.1.0，或向 GitHub PR 发布幂等置顶评论
amc review --fail-on high --include 'src/**' --exclude 'dist/**' --format sarif -o amc.sarif.json --exit-code
amc review https://github.com/owner/repo/pull/123 --fail-on high --post-comment --dry-run
```

可在仓库根目录通过 `.amcignore`（支持路径 glob 与持久化 `fp:<fingerprint>`，行尾可加 `# reason` 注释）或在 `.amc.yaml` 的 `review.suppress` / `review.fail_on` 中配置持久化抑制与门禁阈值：

```text
# 构建产物
dist/**
# 已在 SEC-42 中确认接受的风险
fp:9f2c8b14a7d3e012 # 已与安全团队评审确认
```

</details>

<details>
<summary><strong>Python SDK、配置分层（<code>.amc.yaml</code>）、存储路径与架构文档</strong></summary>

```python
from agent_mission_control.sdk import ReviewEngine

engine = ReviewEngine(language="en", backend="codex", reasoning="high")
report = engine.review("/path/to/repo")
for f in report.findings:
    print(f"[{f.severity}] {f.path}:{f.line} — {f.summary}")
```

配置优先级：`命令行参数（--model / --reasoning）> 环境变量（AMC_MODEL / AMC_REASONING）> 仓库 .amc.yaml > 全局 ~/.config/amc/config.yaml > Agent 默认`。

```yaml
repo:
  base_branch: main

backend:
  default: codex
  codex:
    model: gpt-6.2-sol
    reasoning: medium

review:
  fail_on: high

matching:
  semantic_judge: false   # 设为 true（或 AMC_SEMANTIC_MATCHER=1）启用故障安全 LLM 语义去重

validation:
  default_mode: standard
  checks:
    tests:
      command: pytest -q
      modes: [standard, full]
      required: true
```

全局配置位于 `~/.config/amc/config.yaml`（遵循 `XDG_CONFIG_HOME`）。SQLite 数据库（`amc.db`）、产物（`runtime/`）与短路径隔离 worktree（`wt/<task_id>`）保存在系统应用数据目录（macOS `~/Library/Application Support/amc`、Linux `~/.local/share/amc`、Windows `%APPDATA%\amc`），可通过 `AMC_DATA_DIR` 覆盖。

延伸阅读：[30 用例实测报告](benchmarks/real_bug_eval/REPORT.md) &middot; [架构与时序图](docs/architecture-and-sequence-diagrams.md) &middot; [本地快照设计](docs/local-review-design.md) &middot; [GitHub Actions 与 Hooks](docs/github-actions.md) &middot; [项目设计历程（归档）](docs/history/project-design-history.md)

</details>

---

## 为什么不直接让当前 Agent 自审？

| 在聊天框里喊一句「帮我 review 一下」的痛点 | Mission Control 的解法 |
|---|---|
| **审查对象和磁盘不一致，或污染 git 状态。** 只看暂存 diff 会漏掉未跟踪文件与未暂存修改，临时脚本还可能改动工作区。 | **零侵入本地快照。** 复制真实 index 到临时 `GIT_INDEX_FILE` 生成父提交为 `HEAD` 的游离快照（并将脏子模块显式标出为 `uncovered_submodules`），在隔离 worktree 中运行审查，绝不碰你的工作区。 |
| **跨轮丢账、假修复。** 第二轮模型漏提了某个老问题，人就误以为已经修好。 | **SQLite 诚实跨轮状态机。** 漏提只记为 `Unverified`，仅当两轮快照间该处代码确有变动才标 `Likely fixed`，系统永不自动标 `Resolved`。 |
| **聊天式自审噪音大、无隔离、难门禁。** 临时会话继承宿主全部环境变量密钥，输出大量琐碎建议，且受限于当前模型的啰嗦程度。 | **严格环境变量白名单、只读隔离与 `--fail-on high`。** 子进程仅继承显式放行的 OS/运行时/代理/TLS 与当前后端鉴权变量（默认丢弃所有未知宿主/企业密钥），按后端实施只读/沙箱锁定，并允许自由选用更安静、更快的审查 CLI（需要时可跨模型复核）。 |
| **跨轮换词与跨语言漂移打散追踪。** 改写措辞、中英切换或纯中文描述会导致重复开单或共识分裂。 | **统一确定性匹配 + 可选 `LLMSemanticFindingJudge`。** 默认离线可用；开启 `matching.semantic_judge`（`AMC_SEMANTIC_MATCHER=1`）后，每轮以单次批量、故障安全的 LLM 语义等价判定弥合跨语言与纯中文表述漂移。 |

---

## 30 用例实测基准

我们使用 Mission Control 真实生产管线，在 **30 个真实 git diff 用例**（**22** 个跨 Python / Go / TypeScript 的已知缺陷提交 + **8** 个安全/并发邻近的干净对照 diff；**0** 次审查报错）上，对本机已认证 CLI `opencode/deepseek-v4.1-flash-1017`（`tokenplan/deepseek-v4.1-flash-1017`）与 `codex/gpt-6.2-sol`（`reasoning=medium`）实测了 **4 种审查策略**。完整实验方法、判定口径与逐例明细见 [`benchmarks/real_bug_eval/REPORT.md`](benchmarks/real_bug_eval/REPORT.md)。

> **环境与审计说明**：评测主机上的 `claude` CLI 未登录认证，未参与本次实测；冷证伪阶段有 `1/30` 例（`bug_01_sql_injection_order_by`）遇到瞬时 CLI/限流错误，按故障安全策略干净降级为 `uncertain`。

| 策略 | 召回率（全部） | 召回率（High/Crit） | 干净对照组误报率（任意 / High+Crit） | 精确率 | 噪声 / 缺陷例 | 中位延迟 | 平均 Token |
|---|---:|---:|---:|---:|---:|---:|---:|
| `same_model_fresh`（`opencode/deepseek-v4.1-flash-1017`） | **22/22 (100.0%)** | 21/22 (95.5%) | 7/8 (87.5%) / 2/8 (25.0%) | 28.7% (47/164) | 3.64 | 38.3s | 27.2k (27,178) |
| **`cross_model`（`codex/gpt-6.2-sol`，推荐默认）** | **22/22 (100.0%)** | 21/22 (95.5%) | 6/8 (75.0%) / 2/8 (25.0%) | **44.4% (32/72)** | **1.00** | **17.4s** | **21.5k (21,462)** |
| `blind_jury`（全量合并：2/2 + 1/2） | **22/22 (100.0%)** | 21/22 (95.5%) | 7/8 (87.5%) / 2/8 (25.0%) | 31.0% (63/203) | 4.14 | 38.3s | 48.6k (48,639, 2.3x) |
| `blind_jury`（仅 2/2 共识） | 16/22 (72.7%) | 15/22 (68.2%) | 3/8 (37.5%) / **0/8 (0.0%)** | **51.5% (17/33)** | **0.46** | 38.3s | 48.6k (48,639, 2.3x) |
| `blind_jury_falsify`（2/2 + 未被反驳的 1/2） | **22/22 (100.0%)** | 21/22 (95.5%) | 7/8 (87.5%) / 2/8 (25.0%) | 33.3% (62/186) | 3.86 | 89.7s (5.1x) | 133.9k (133,883, 6.2x) |
| `blind_jury_falsify`（2/2 + 仅经证实的 1/2） | **22/22 (100.0%)** | 21/22 (95.5%) | 7/8 (87.5%) / 2/8 (25.0%) | 42.7% (53/124) | 1.91 | 89.7s (5.1x) | 133.9k (133,883, 6.2x) |

### 三条实测结论

1. **日常默认 = 单个强审查模型 + `--fail-on high`**：两模型召回率均为 `22/22`（`100.0%`），换模型并未提高召回；选用更克制的审查 CLI（`codex/gpt-6.2-sol`）的决定性优势在信噪比（每缺陷例噪声 `1.00` 对 `3.64`、精确率 `44.4%` 对 `28.7%`）、延迟（中位 `17.4s` 对 `38.3s`）和 Token（`21.5k` 对 `27.2k`）。叠加 `--fail-on high` 后，干净对照组误报率从 `75.0%` 降至 `25.0%`（其余 6 个严格干净用例上为 `0/6`），同时保留 `95.5%` 缺陷召回。
2. **双模型盲审（`--jury`）与冷证伪（`--verify-with`）默认保持关闭**：盲审带来 **2.3x** Token 开销（`48.6k`），无差别冷证伪更飙升至 **5.1x** 中位延迟（`89.7s`）与 **6.2x** Token（`133.9k`），且并未高于单模型 `100.0%` 召回。两者仅作为高风险安全/并发/发版前改动的**按需开关**。
3. **确定性字符串匹配漏合并了 `6/22` 个真实 2/2 共识**：在 6 个缺陷用例上，两个模型在同一代码行独立抓出了同一个 Bug，却因跨模型分类与措辞差异被拆成 `1/2`（导致 2/2 共识召回从 `22/22` 掉到 `16/22`）——这直接催生了新的故障安全 `LLMSemanticFindingJudge`（通过 `matching.semantic_judge: true` 或 `AMC_SEMANTIC_MATCHER=1` 开启）。

<details>
<summary><strong>自举实战案例（PR #35）</strong> — 在 Mission Control 自身合入前抓出的 4 个 P1 缺陷</summary>

在开发 Mission Control 自身的 [PR #35](https://github.com/robll-v1/mission-control/pull/35)（P6 工作台）时，对未提交改动运行本地审查在合入前直接抓出了 **4 个真实 P1 级安全与并发缺陷**：

| 类别 | 合入前抓出的真实问题 | 对应修复与测试验证 |
|---|---|---|
| **并发竞态** | `DELETE /api/tasks/{id}` 检查活跃状态后即放锁，与并发 `start_task` 及后台 `ValidationService` 存在竞态。 | 统一按 task ID 的互斥占位（启动/验证/删除共享）并补齐屏障式并发回归测试。 |
| **Git 安全** | 仓库预检触发的 `git status` 可能执行仓库内配置的 `core.fsmonitor` 外部命令并写索引锁。 | 强制追加 `--no-optional-locks` 并禁用 `core.fsmonitor`、`core.hooksPath`、`diff.external` 与 LFS 过滤器。 |
| **Windows 安全** | 白名单编辑器名（`code`）在 Windows 上会解析为 `code.cmd`，导致 `cmd.exe` 解析来自仓库的文件名。 | Windows 强制要求绝对路径原生 `.exe`，macOS 强制 `open -t`，全平台 `shell=False`。 |
| **状态诚实** | 运行进度条把所有后端都标成「只读沙箱」，而实际仅 Codex 启用了 `--sandbox read-only`。 | 仅当当前轮后端为 Codex 时展示沙箱标识，并在准备阶段记录真实待启动配置。 |

如需可复现的离线跨 Agent、跨语言及纯中文（零 ASCII 标识符）问题匹配测试套件，请参阅 [`backend/tests/test_cross_agent_finding_matcher.py`](backend/tests/test_cross_agent_finding_matcher.py)。

</details>

---

## 范围与非目标（做减法 / 明确不做）

我们主动收敛功能边界，把精力聚焦在经实测验证最有价值的核心能力上：

- **持续打磨的核心能力**：
  - 零侵入本地快照（`GIT_INDEX_FILE` + 隔离 worktree + 显式 `uncovered_submodules` 提示）
  - SQLite 跨轮问题追踪（`New` / `Persistent` / `Unverified` / `Likely fixed` + 人工 `Resolved` / `Dismissed`，配跨进程任务租约）
  - 故障安全 LLM 语义等价判定器（`LLMSemanticFindingJudge`，经 `matching.semantic_judge` / `AMC_SEMANTIC_MATCHER` 开启）
  - 严格只读适配器锁定 + 严格子进程环境变量白名单隔离
- **冻结 / 仅按需开启**：
  - **双模型盲审（`--jury`）与冷证伪（`--verify-with`）**：鉴于实测 2.3x–6.2x 的 Token/延迟成本，默认保持关闭，仅在高风险改动上按需启用。
  - **次级入口与无 OS 沙箱后端**：进入冻结状态（仅做必要维护修复、不再扩张功能；OpenCode 与 Copilot 在非信任 PR 上继续默认拦截）。
- **明确不做**：
  - 不再新增审查预设（presets）
  - 不再接入更多 Coding Agent 后端
  - 不做云端托管或多租户 SaaS 版本

---

## 工作台预览

<p align="center">
  <img src="docs/screenshots/workbench-hero.png" alt="Mission Control 工作台全貌：多轮卡片、跨轮 Finding 状态、内联代码片段与一键操作" width="920" />
</p>

| 每轮自由切换 Agent、模型与推理强度 | 精确快照与 Diff 视图 | 本机动态检测与静态自检 |
|---|---|---|
| <img src="docs/screenshots/workbench-popover.png" alt="RunRoundPopover：按轮切换 Agent、模型、推理强度、输出语言、附言与关注点" /> | <img src="docs/screenshots/workbench-changes.png" alt="Changes 标签页展示 notes.py 参数化查询修复的统一 Diff" /> | <img src="docs/screenshots/workbench-settings.png" alt="模型选择页展示本机检测到的 CLI、各模型推理档位及 Check agent 静态检查" /> |
| 同一审查内，任意一轮都可单独改 Agent、模型、推理档位、输出语言、附言或关注点，无需重建任务。 | 查看已暂存、未暂存与未跟踪文件的真实统一 Diff，并可直接通过受控白名单在编辑器打开 `file:line`。 | 从本机缓存、CLI 帮助和配置文件动态读取模型与推理档位，绝不写死；内置不消耗额度的 `Check agent` 静态检查。 |

---

## 支持的 Agent

| Agent | 入口 / CLI | 模型发现与推理强度（Reasoning） | 隔离机制与环境加固 | 非信任 PR 默认策略 |
|---|---|---|---|---|
| **Codex CLI** (`codex`) | `codex` | 本机 `~/.codex/models_cache.json` / 配置；按模型传 `-c model_reasoning_effort=...` | OS 级只读沙箱（`--sandbox read-only`），非信任仓库禁用项目配置，严格环境变量白名单 | **默认放行**（安全） |
| **Claude Code** (`claude-code`) | `claude` | 本机 CLI / 配置；从 `claude --help` 解析 `--effort ...` | 只读工具锁定（`--permission-mode dontAsk`、`--tools Read,Grep,Glob`、`--allowedTools Read,Grep,Glob`、`--disallowedTools Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch`），禁用项目配置/Hook/MCP/斜杠命令（`--setting-sources user --strict-mcp-config --disable-slash-commands`），严格环境变量白名单（不启用跳过权限校验模式） | **默认放行**（安全） |
| **OpenCode** (`opencode`) | `opencode` | 本机 CLI / catalog 缓存；兼容历史 `provider/model#variant` 别名 | `OPENCODE_DISABLE_PROJECT_CONFIG=true` + 严格环境变量白名单；无 OS 沙箱（已冻结） | **默认拦截**（需显式 `--allow-unsafe-pr-backend`） |
| **Copilot CLI** (`copilot`) | `gh copilot` | Agent 默认 / 配置；CLI 未暴露推理强度参数 | `--deny-tool=shell --deny-tool=write`（绝不启用全工具自动放行）+ 严格环境变量白名单；无法跨版本保证禁用全部项目级配置（已冻结） | **默认拦截**（需显式 `--allow-unsafe-pr-backend`） |
| **Direct API** (`direct_api`) | 纯 HTTP（`backend.direct_api`） | 配置文件指定端点与模型（`responses` 或 `chat` SSE） | 纯 HTTP 调用，零本地子进程执行 | **默认放行**（安全） |

推理强度默认始终为 **`Model default`**（`null`，不向 CLI 传参）；切换 Agent 时不会把上一个 Agent 的模型或档位串给下一个 Agent。本地未提交改动（`local_diff`）仍可在所有后端正常运行；针对远端 GitHub PR 审查默认启用上述非信任 PR 安全门禁，仅在显式传入 `--allow-unsafe-pr-backend`（或设置 `AMC_ALLOW_UNSAFE_PR_BACKEND=1`）时允许未达隔离标准的后端。可执行 `amc doctor` 查看各已安装适配器的隔离级别与非信任 PR 安全状态。

---

## 与同类工具对比

| | Mission Control | [CodeRabbit](https://www.coderabbit.ai) | [GitHub Copilot Review](https://docs.github.com/en/copilot) | [PR-Agent](https://github.com/The-PR-Agent/pr-agent) |
|---|---|---|---|---|
| **运行位置** | 100% 运行在你本机 | 云端托管（PR Bot + CLI） | GitHub / VS Code | 自托管，偏 CI 场景 |
| **模型与 Agent** | 复用本机现有 CLI；支持每轮切换 | 平台选定 | 平台选定 | 自备 API Key |
| **额外费用** | 除现有 Agent 外无任何额外订阅 | 订阅制 | Copilot 套餐 | 按 API 用量计费 |
| **未提交本地改动** | 支持（暂存/未暂存/未跟踪快照） | 支持（CLI） | 支持（VS Code） | 偏 PR 审查 |
| **跨轮问题状态** | `New / Persistent / Unverified / Likely fixed` + 人工 `Resolved / Dismissed` | PR 评论串 | PR 评论串 | PR 评论 |
| **协议** | MIT 开源 | 闭源 | 闭源 | 开源 |

<sub>整理自公开文档，如有出入欢迎提交 PR 修正。</sub>

---

## 明确边界

- **列出模型不等于账号一定可调用**：模型与推理档位来自本机缓存、帮助信息或配置文件，只有真实调用才能验证账号权限与额度。
- **各后端隔离层级不同，且 PATH shim 绝非系统沙箱**：仅 **Codex CLI** 运行在 OS 级只读沙箱中（`--sandbox read-only`，非信任仓库禁用项目配置）；**Claude Code** 通过只读工具锁定（`--permission-mode dontAsk`、`--tools Read,Grep,Glob`、`--allowedTools Read,Grep,Glob`、`--disallowedTools Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch`）并禁用项目配置/Hook/MCP/斜杠命令（`--setting-sources user --strict-mcp-config --disable-slash-commands`，不启用跳过权限校验模式）实现隔离；**Direct API** 为纯 HTTP 调用、零本地子进程执行。**OpenCode**（`OPENCODE_DISABLE_PROJECT_CONFIG=true`，无 OS 沙箱）与 **Copilot CLI**（`--deny-tool=shell --deny-tool=write`，无法跨版本保证禁用全部项目级配置）在非信任 GitHub PR 上跨 CLI、Web、MCP、冷证伪与双模型盲审**默认拦截**，除非显式通过 `--allow-unsafe-pr-backend` / `AMC_ALLOW_UNSAFE_PR_BACKEND=1` 放行。PATH shim（`backend/agent_mission_control/core/command_guard.py`）仅作为次级纵深防御护栏，**不是**安全沙箱（界面也仅在当前轮使用 Codex 时展示沙箱标签）。
- **子进程环境变量采用严格白名单过滤**：不再依赖有限黑名单，Mission Control 启动任意审查 CLI 子进程时按**严格白名单**构建环境（`backend/agent_mission_control/core/command_guard.py`），仅放行必要的 OS/运行时变量（`PATH`、`HOME`、`TMPDIR`、区域/终端/XDG、Windows 运行时变量）、代理与 TLS 证书配置（`HTTP_PROXY`/`HTTPS_PROXY`/`SSL_CERT_FILE` 等）以及**当前激活后端自身**的鉴权/配置变量。所有未知的宿主、云厂商、数据库、CI 与企业自定义密钥均默认丢弃，同时通过显式拦截规则禁止加载器/运行时/Shell/Git 注入变量（`LD_*`、`DYLD_*`、`NODE_OPTIONS`、`PYTHON*`、`BASH_ENV`、`BASH_FUNC_*`、`GIT_SSH_COMMAND`、`GIT_DIR`/`GIT_INDEX_FILE` 等），即便经由 `extra_env` 传入也会被阻断。
- **LLM 语义匹配为按需开启且 100% 故障安全**：`LLMSemanticFindingJudge`（`matching.semantic_judge: true` 或 `AMC_SEMANTIC_MATCHER=1`）默认关闭，保证离线/零额外 Token 为基线；开启后每轮/每次盲审合并仅发出单次批量、随机 nonce 边界的严格 JSON 判定请求，遇超时、网络/CLI 错误或格式异常时自动无感降级回确定性启发式匹配。
- **未再提及不等于已修复**：后续轮次未再报出的问题只记为 `Unverified`（或在对应位置代码发生变动时标为 `Likely fixed`），系统绝不会自动标为 `Resolved`。
- **子模块未提交改动显式标为未覆盖**：父仓库快照仅覆盖父仓库内的已暂存、未暂存与未跟踪文件；若检测到 git submodule 内有未提交改动，会在 CLI、JSON、SARIF、MCP 与 Web 工作台横幅中显式标出 `uncovered_submodules`，提示先在子模块内提交或直接针对子模块路径审查。
- **跨进程 SQLite 租约保护共享状态**：Web、MCP、CLI 与 SDK 进程通过 SQLite 任务租约协同，确保并发会话或服务重启恢复时不会误中断进行中的审查，也不会误删其他进程的隔离 worktree。
- **严格本地回环安全**：Web 服务默认仅监听 `127.0.0.1` 并校验精确 `Host`/`Origin`；`Open in editor` 仅允许白名单原生可执行文件打开仓库根目录内的常规文件；仓库预检禁用 `core.fsmonitor` 等仓库配置外部命令并关闭可选索引锁写入。

## 许可证

[MIT](LICENSE)
