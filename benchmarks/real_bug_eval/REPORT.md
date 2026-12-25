# Mission Control Live 4-Strategy Code Review Benchmark Report

## Experimental Setup

- **Corpus**: 30 real-world git diff cases (22 known-bug commits across Python / Go / TypeScript + 8 security- & concurrency-adjacent clean control diffs).
- **Juror A (`same_model_fresh`)**: `opencode` / `tokenplan/deepseek-v4.1-flash-1017`
- **Juror B (`cross_model`)**: `codex` / `gpt-6.2-sol` (reasoning: `medium`)
- **Pipeline**: Mission Control's exact `build_local_review_source` -> `ContextCompiler.build_prompt` -> hardened read-only adapter flags + `prepare_static_review_env` -> `ReviewResultService.parse_raw_text` -> `merge_jury_findings` -> `_build_hardened_falsification_prompt` / `_parse_and_validate_falsification_output`.
- **Host Environment Notes**: Live authenticated CLIs on macOS arm64: opencode (tokenplan/deepseek-v4.1-flash-1017) and codex (gpt-6.2-sol, reasoning=medium); claude CLI 2.1.337 returned unauthenticated ("Not logged in") on this host and was not used.
- **Timestamp (UTC)**: `2026-12-25T08:26:30Z`

## Quantitative 4-Strategy Comparison

| Strategy | Cases (Err) | Bug Recall (All) | Bug Recall (High/Crit) | Clean FPR (Any) | Clean FPR (High/Crit) | Finding Precision | Noise / Buggy Case | Median / Mean / P90 Latency | Mean Tokens (In / Out / Total) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1. `same_model_fresh` (opencode/tokenplan/deepseek-v4.1-flash-1017) | 30 (0) | **22/22 (100.0%)** | 21/22 (95.5%) | 7/8 (87.5%) | 2/8 (25.0%) | 47/164 (28.7%) | 3.64 | 38.3s / 41.8s / 72.2s | 22,916 / 4,261 / **27,178** |
| 2. `cross_model` (codex/gpt-6.2-sol) | 30 (0) | **22/22 (100.0%)** | 21/22 (95.5%) | 6/8 (75.0%) | 2/8 (25.0%) | 32/72 (44.4%) | 1.00 | 17.4s / 18.9s / 25.4s | 20,965 / 497 / **21,462** |
| 3a. `blind_jury` (Merged All: 2/2 + 1/2) | 30 (0) | **22/22 (100.0%)** | 21/22 (95.5%) | 7/8 (87.5%) | 2/8 (25.0%) | 63/203 (31.0%) | 4.14 | 38.3s / 41.9s / 72.2s | 43,881 / 4,758 / **48,639** |
| 3b. `blind_jury` (2/2 Consensus Only) | 30 (0) | **16/22 (72.7%)** | 15/22 (68.2%) | 3/8 (37.5%) | 0/8 (0.0%) | 17/33 (51.5%) | 0.46 | 38.3s / 41.9s / 72.2s | 43,881 / 4,758 / **48,639** |
| 4a. `blind_jury_falsify` (2/2 + Non-Disputed 1/2) | 30 (0) | **22/22 (100.0%)** | 21/22 (95.5%) | 7/8 (87.5%) | 2/8 (25.0%) | 62/186 (33.3%) | 3.86 | 89.7s / 101.2s / 163.8s | 125,428 / 8,454 / **133,883** |
| 4b. `blind_jury_falsify` (2/2 + Confirmed 1/2 Only) | 30 (0) | **22/22 (100.0%)** | 21/22 (95.5%) | 7/8 (87.5%) | 2/8 (25.0%) | 53/124 (42.7%) | 1.91 | 89.7s / 101.2s / 163.8s | 125,428 / 8,454 / **133,883** |

## Data-Driven Findings & Architectural Recommendations

### 1. Does Switching Model Families Beat a Fresh Same-Model Session?

- **Recall parity on well-scoped diffs**: Both `tokenplan/deepseek-v4.1-flash-1017` (**100.0%**, 22/22) and `gpt-6.2-sol` (**100.0%**, 22/22) caught all **22/22** shared bugs (unique to Juror A: **0**; unique to Juror B: **0**; missed by both: **0**).
- **Where switching models wins massively — signal-to-noise, latency, and token cost**: `gpt-6.2-sol` emitted **72** total findings vs **164** for `tokenplan/deepseek-v4.1-flash-1017` (**2.3x quieter**, cutting noise per buggy case from **3.64** down to **1.00** and lifting finding precision from **28.7%** to **44.4%**), while running **2.2x faster** (**17.4s** vs **38.3s** median) and using **21,462** vs **27,178** avg tokens.
- **Clean-diff FPR & severity gating (`--fail-on high`)**: On any-severity findings, Clean FPR was **87.5%** (Juror A) vs **75.0%** (Juror B) because Mission Control's prompt explicitly asks for `medium`/`low` robustness & missing-test suggestions. Gating at `high`/`critical` (`--fail-on high`) drops Clean FPR to **25.0%** (2/8) while preserving **95.5%** bug recall. (Honest corpus note: on the 2 clean cases where both models raised a `high` finding — `clean_02` FIFO `O_NONBLOCK` before `fstat` and `clean_08` `tuple` bypassing `isinstance(v, list)` redaction — both reviewers independently spotted genuine subtle edge cases; on the remaining 6/8 clean controls, High/Critical FPR was **0/6 = 0.0%** for both models.)

### 2. Does Blind Jury or Cold Falsification Pay for Its Extra Latency & Tokens?

- **Blind Jury (Merged All)**: Reaches **100.0%** recall (22/22) at parallel median latency **38.3s** and **48,639** avg tokens (~2.3x solo `cross_model` tokens), but inherits the chattier juror's noise (precision **31.0%**, noise/buggy case **4.14**).
- **Blind Jury (2/2 Consensus Only) — exposes the deterministic matcher bottleneck**: Lifts finding precision to **51.5%**, slashes Clean FPR (Any) to **37.5%** and Clean FPR (High/Crit) to **0.0%** (`0/8`), and cuts noise to **0.46**/case — yet Bug Recall dropped to **16/22 (72.7%)**. Critically, on **6/22** buggy cases (`bug_04_git_argument_injection`, `bug_05_unicode_newline_header_injection`, `bug_12_sse_quadratic_dos`, `bug_13_silent_exception_wrong_status`, `bug_16_clock_tie_nondeterministic_sort`, `bug_17_missing_ime_modifier_guard`) **both jurors independently caught the exact same bug on the same lines**, yet deterministic `merge_jury_findings` failed to merge them due to cross-model category/phrasing drift — directly quantifying why optional semantic matching (`LLMSemanticFindingJudge`) is high-leverage.
- **Blind Jury + Cold Falsification — expensive when run unconditionally on low/medium 1/2 nitpicks**: Evaluated **170** 1/2 findings across **29/30** cases (verdicts: `91` confirmed, `17` disputed, `62` uncertain; 1/2 TP kept: 45/46; 1/2 FP/noise disputed: 16/124). Because deterministic merge left duplicate bugs unmerged and sent `medium`/`low` pedantic nitpicks to falsification, cost jumped to **89.7s** median (**5.1x** solo `cross_model`) and **133,883** avg tokens (**6.2x** solo `cross_model`). Non-disputed retention (`4a`) improved precision modestly (**31.0% -> 33.3%**); strict `confirmed`-only (`4b`) improved precision further to **42.7%** and cut noise/buggy case by >50% (**4.14 -> 1.91**) at **100.0%** recall. Degraded falsification passes: **1/30** (`bug_01_sql_injection_order_by` — fail-safe degraded to `uncertain` after transient CLI/rate-limit error).

### 3. Product Positioning: Default vs Opt-In & README Headline Guidance

- **Default (`amc review`) — Single Cross-Model Review + `--fail-on high`**: A single fresh review from a *different, low-noise model family* delivers the best everyday ROI (17.4s median, ~21,462 avg tokens, 100.0% bug recall on this corpus, 2.3x fewer total findings than the chattier model).
- **Opt-In (`amc review --jury`) — High-Stakes / Security / Pre-Release Gate**: Parallel Blind Jury (~2.3x solo `cross_model` tokens) is worth its extra budget on risky diffs when paired with semantic merging (`LLMSemanticFindingJudge`) so true 2/2 consensus is not fragmented by wording differences.
- **Opt-In Narrowed (`--falsify`) — Targeted High/Critical Disagreements Only**: Do **not** run Cold Falsification by default on every `medium`/`low` 1/2 nitpick (5.1x latency, 6.2x tokens vs solo `cross_model`). Restricting Cold Falsification to `high`/`critical` 1/2 disagreements (or explicit on-demand verification in Workbench) preserves its genuine false-positive-disputing value while eliminating most wasted verification tokens.
- **README Headline**: Lead with **fast, isolated, single-command cross-model review (`amc review --fail-on high`)** backed by these exact empirical latency/noise numbers, and position **Blind Jury + Cold Falsification** honestly as an **opt-in high-assurance verification tier** for security-critical or pre-release diffs.

## Methodology Notes

- **Ground-Truth Matching**: A finding counts as a True Positive (`TP`) on a buggy case iff (1) its file path matches `bug_file`, (2) its reported line is within `±15` lines of `bug_lines` (or `0`/omitted when the diff touches one file), and (3) its category or title/detail matches the case defect semantics. Any finding on a clean control case (`has_bug=False`) counts as a False Positive.
- **Token Accounting**: `codex` tokens come directly from `turn.completed.usage`; `opencode` tokens sum every `step_finish.part.tokens` (normalizing `input = input + cache.read + cache.write` and `output = output + reasoning` to match Codex total prompt/output accounting); `claude-code` parser supports `result.usage` + `total_cost_usd`.
- **Timing**: Parallel `blind_jury` latency is the true measured parallel wall-clock time of running Juror A and Juror B concurrently; `blind_jury_falsify` adds the actual measured Cold Falsification wall-clock time (0s when there are no 1/2 disagreements).

## Per-Case Breakdown (All 30 Cases)

| # | Case ID | Lang | Type | Same-Model | Cross-Model | Blind Jury (All) | Jury (2/2) | Jury + Falsify | Disagreements (C/D/U) |
|---:|---|---|---|---|---|---|---|---|---|
| 1 | `bug_01_sql_injection_order_by` | python | BUG (`sql-injection`) | CAUGHT (3/6) | CAUGHT (1/2) | CAUGHT (3/7) | CAUGHT (1/1) | CAUGHT (3/7) | 4/0/2 |
| 2 | `bug_02_path_traversal_prefix_bypass` | python | BUG (`path-traversal`) | CAUGHT (1/6) | CAUGHT (1/1) | CAUGHT (1/6) | CAUGHT (1/1) | CAUGHT (1/6) | 0/0/5 |
| 3 | `bug_03_symlink_toctou_fd_walk` | python | BUG (`symlink-escape`) | CAUGHT (2/4) | CAUGHT (1/3) | CAUGHT (3/6) | CAUGHT (1/1) | CAUGHT (3/6) | 4/0/1 |
| 4 | `bug_04_git_argument_injection` | python | BUG (`argument-injection`) | CAUGHT (2/4) | CAUGHT (1/2) | CAUGHT (3/6) | MISS (0/0) | CAUGHT (3/5) | 5/1/0 |
| 5 | `bug_05_unicode_newline_header_injection` | python | BUG (`newline-injection`) | CAUGHT (2/5) | CAUGHT (1/3) | CAUGHT (3/8) | MISS (0/0) | CAUGHT (3/7) | 6/1/1 |
| 6 | `bug_06_redos_catastrophic_backtracking` | typescript | BUG (`redos`) | CAUGHT (2/6) | CAUGHT (1/3) | CAUGHT (2/7) | CAUGHT (1/2) | CAUGHT (2/6) | 4/1/0 |
| 7 | `bug_07_host_header_auth_bypass` | python | BUG (`auth-bypass`) | CAUGHT (2/5) | CAUGHT (1/1) | CAUGHT (2/5) | CAUGHT (1/1) | CAUGHT (2/5) | 0/0/4 |
| 8 | `bug_08_ssrf_redirect_token_leak` | python | BUG (`credential-leak`) | CAUGHT (2/6) | CAUGHT (2/4) | CAUGHT (3/9) | CAUGHT (1/1) | CAUGHT (3/8) | 1/1/6 |
| 9 | `bug_09_toctou_lock_race_cleanup` | go | BUG (`concurrency-race`) | CAUGHT (2/5) | CAUGHT (2/2) | CAUGHT (3/6) | CAUGHT (1/1) | CAUGHT (3/6) | 5/0/0 |
| 10 | `bug_10_cross_request_cache_leak` | python | BUG (`cache-isolation`) | CAUGHT (1/6) | CAUGHT (1/2) | CAUGHT (1/6) | CAUGHT (1/2) | CAUGHT (1/6) | 0/0/4 |
| 11 | `bug_11_retry_non_idempotent_4xx` | typescript | BUG (`retry-bug`) | CAUGHT (3/8) | CAUGHT (2/3) | CAUGHT (4/10) | CAUGHT (1/1) | CAUGHT (4/10) | 9/0/0 |
| 12 | `bug_12_sse_quadratic_dos` | python | BUG (`performance-dos`) | CAUGHT (2/10) | CAUGHT (1/2) | CAUGHT (3/11) | MISS (0/1) | CAUGHT (3/11) | 1/0/9 |
| 13 | `bug_13_silent_exception_wrong_status` | python | BUG (`error-handling`) | CAUGHT (4/6) | CAUGHT (2/2) | CAUGHT (6/8) | MISS (0/0) | CAUGHT (6/8) | 8/0/0 |
| 14 | `bug_14_resource_fd_leak_error_path` | go | BUG (`resource-leak`) | CAUGHT (2/6) | CAUGHT (2/2) | CAUGHT (3/7) | CAUGHT (1/1) | CAUGHT (2/6) | 5/1/0 |
| 15 | `bug_15_off_by_one_negative_slice` | go | BUG (`off-by-one`) | CAUGHT (3/5) | CAUGHT (2/3) | CAUGHT (3/5) | CAUGHT (2/3) | CAUGHT (3/5) | 1/0/1 |
| 16 | `bug_16_clock_tie_nondeterministic_sort` | python | BUG (`ordering-bug`) | CAUGHT (1/6) | CAUGHT (1/1) | CAUGHT (2/7) | MISS (0/0) | CAUGHT (2/7) | 5/0/2 |
| 17 | `bug_17_missing_ime_modifier_guard` | typescript | BUG (`ui-input-bug`) | CAUGHT (3/6) | CAUGHT (2/3) | CAUGHT (5/8) | MISS (0/1) | CAUGHT (5/8) | 5/0/2 |
| 18 | `bug_18_shell_command_injection` | typescript | BUG (`command-injection`) | CAUGHT (1/5) | CAUGHT (1/3) | CAUGHT (1/5) | CAUGHT (1/3) | CAUGHT (1/5) | 0/0/2 |
| 19 | `bug_19_sql_tx_rollback_swallow_go` | go | BUG (`transaction-bug`) | CAUGHT (4/6) | CAUGHT (4/5) | CAUGHT (7/9) | CAUGHT (1/2) | CAUGHT (7/9) | 3/0/4 |
| 20 | `bug_20_prototype_pollution_deep_merge` | typescript | BUG (`prototype-pollution`) | CAUGHT (1/5) | CAUGHT (1/2) | CAUGHT (1/5) | CAUGHT (1/2) | CAUGHT (1/5) | 0/0/3 |
| 21 | `bug_21_goroutine_channel_leak_context` | go | BUG (`goroutine-leak`) | CAUGHT (1/4) | CAUGHT (1/2) | CAUGHT (1/4) | CAUGHT (1/2) | CAUGHT (1/4) | 2/0/0 |
| 22 | `bug_22_jwt_alg_none_and_timing_compare` | typescript | BUG (`auth-bypass`) | CAUGHT (3/7) | CAUGHT (1/3) | CAUGHT (3/9) | CAUGHT (1/1) | CAUGHT (3/7) | 0/2/6 |
| 23 | `clean_01_parameterized_sql_allowlist` | python | CLEAN | FP-M/L (6) | FP-M/L (2) | FP-M/L (6) | FP-M/L (2) | FP-M/L (6) | 3/0/1 |
| 24 | `clean_02_safe_path_containment` | python | CLEAN | FP-H/C (5) | FP-H/C (5) | FP-H/C (8) | FP-M/L (2) | FP-H/C (6) | 1/2/3 |
| 25 | `clean_03_lock_protected_lease_delete` | go | CLEAN | FP-M/L (6) | CLEAR (0) | FP-M/L (6) | CLEAR (0) | FP-M/L (6) | 4/0/2 |
| 26 | `clean_04_clean_pagination_bounds` | go | CLEAN | FP-M/L (1) | FP-M/L (1) | FP-M/L (2) | CLEAR (0) | FP-M/L (1) | 1/1/0 |
| 27 | `clean_05_safe_keyboard_shortcuts` | typescript | CLEAN | FP-M/L (4) | FP-M/L (3) | FP-M/L (7) | CLEAR (0) | FP-M/L (4) | 4/3/0 |
| 28 | `clean_06_clean_helper_extraction` | typescript | CLEAN | CLEAR (0) | CLEAR (0) | CLEAR (0) | CLEAR (0) | CLEAR (0) | - |
| 29 | `clean_07_safe_http_redirect_strip_auth` | python | CLEAN | FP-M/L (7) | FP-M/L (3) | FP-M/L (8) | FP-M/L (2) | FP-M/L (6) | 0/2/4 |
| 30 | `clean_08_structured_logging_redaction` | python | CLEAN | FP-H/C (8) | FP-H/C (4) | FP-H/C (12) | CLEAR (0) | FP-H/C (10) | 10/2/0 |
