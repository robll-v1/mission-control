# Frontend (Lean Workbench)

React 19 + TypeScript + Vite single-page **Workbench** for Mission Control.
Packaged wheels bundle the compiled frontend into
`backend/agent_mission_control/static/ui/` so end users can run `amc start`
without Node.js installed.

![Mission Control Workbench](../docs/screenshots/workbench-hero.png)

<details>
<summary>More workbench views (per-round switcher, unified diff, model selection)</summary>

![Per-round agent, model, and reasoning switcher](../docs/screenshots/workbench-popover.png)
![Unified diff view in the Changes tab](../docs/screenshots/workbench-changes.png)
![Dynamic local CLI & reasoning level detection](../docs/screenshots/workbench-settings.png)

</details>

## Features

- **Review sidebar**: lists local and GitHub PR tasks with repository and status
  filters; collapses into a drawer on narrow viewports.
- **Verdict & multi-round strip**: shows the latest verdict, severity counts,
  `uncovered_submodules` banner when applicable, per-round history cards, and
  export actions (Markdown & SARIF 2.1.0).
- **Per-round agent switcher (`RunRoundPopover`)**: change agent, model,
  reasoning effort, output language, round note, or focus override before any
  round without recreating the review.
- **5 detail tabs**:
  - **Findings**: cross-round tracked findings (`New`, `Persistent`,
    `Unverified`, `Likely fixed`, plus human `Resolved` / `Dismissed` / `Undo`),
    Cold Falsification and Blind Jury attestation badges, inline code snippets,
    and allowlisted `Open in editor`.
  - **Activity**: real-time SSE timeline streamed via `useTaskStream` with
    `Last-Event-ID` resume and overflow resync, plus `ProgressStepper` (scoping
    the read-only sandbox badge strictly to Codex).
  - **Changes**: unified diff viewer over the exact frozen snapshot.
  - **Checks**: validation check runs (`standard` / `full`).
  - **Artifacts**: raw compiled context, diffs, and exported summaries.
- **Model selection (`WorkbenchSettings`)**: dynamically reads locally detected
  CLIs, models, and per-model reasoning levels, with a non-LLM `Check agent`
  static probe.
- **Bilingual UI**: English by default, Simplified Chinese (`中文`) via the top
  bar (`EN` / `中文`).

## Source layout

```text
frontend/
  src/
    main.tsx                    # Mounts <WorkbenchApp /> and imports workbench.css
    i18n.ts                     # EN / zh-CN dictionary (typed against `en`)
    findings.ts                 # Finding filtering, counts, and optimistic state updates
    runSettings.ts              # Agent / model / reasoning draft & payload helpers
    eventStream.ts              # SSE cursor, deduplication, and overflow logic
    startTracker.ts             # Pending start-request tracking
    workbench/
      WorkbenchApp.tsx          # Top-level Workbench state and layout
      WorkbenchSidebar.tsx      # Review list and repo/status filters
      WorkbenchTabs.tsx         # Findings, Changes, Checks, and Artifacts tabs
      VerdictCard.tsx           # Verdict summary, Cold Falsification & Jury controls
      RoundsStrip.tsx           # Horizontal multi-round selector strip
      FindingCard.tsx           # Finding detail, attestations, and disposition controls
      ActivityFeed.tsx          # Live event log feed
      ProgressStepper.tsx       # Stage progress bar and Codex sandbox badge
      RunRoundPopover.tsx       # Per-round agent/model/reasoning/focus editor
      NewReviewModal.tsx        # Create local repo or GitHub PR review modal
      WorkbenchSettings.tsx     # Local agent capability viewer and Check agent probe
      useTaskStream.ts          # EventSource lifecycle + reconnect/resync hook
      api.ts                    # Typed REST API client & normalizers
      exportDownload.ts         # Markdown / SARIF download & clipboard helpers
      progress.ts               # Stage-to-step helpers
      types.ts                  # Workbench TypeScript types
      Icons.tsx                 # Inline SVG icon set
      workbench.css             # Light-first design tokens (--wb-*) and styles
  tests/
    *.test.ts                   # Pure-function unit tests run via `node --test`
```

## Design system

All Workbench styling and CSS custom properties live in
`src/workbench/workbench.css`. The Workbench uses a **light-first** palette
where chrome stays neutral and color is reserved for accent, verdict, and
severity semantics:

| Group | Tokens |
|---|---|
| Surfaces | `--wb-bg`, `--wb-surface`, `--wb-sidebar` |
| Borders | `--wb-border`, `--wb-border-strong` |
| Text | `--wb-t1`, `--wb-t2`, `--wb-t3` |
| Accent | `--wb-ac`, `--wb-ac-bg`, `--wb-ac-hover` |
| Severity & status | `--wb-crit` / `--wb-crit-bg`, `--wb-high` / `--wb-high-bg`, `--wb-med` / `--wb-med-bg`, `--wb-low` / `--wb-low-bg`, `--wb-ok` / `--wb-ok-bg` |
| Typography | `--wb-font`, `--wb-mono` |

Conventions:

- **System font stacks only** — zero webfont network requests so the local
  Workbench renders immediately offline.
- **Accessible focus & motion** — global `:focus-visible` outlines use
  `--wb-ac`, and `@media (prefers-reduced-motion: reduce)` disables animations
  and transitions.
- **Monospace identifiers** — file paths, line numbers, SHAs, and raw code/JSON
  blocks use `--wb-mono` with safe wrapping (`pre-wrap` / `break-word`).

## Interface text (`src/i18n.ts`)

All UI strings live in `src/i18n.ts` (`en` default and `zh-CN`). Because `en`
defines the `Messages` TypeScript shape, any missing or extra key in `zh-CN`
fails `npx tsc --noEmit` and is also verified at runtime by
`tests/i18n.test.ts`.

- The top-bar switch stores an explicit UI language choice in `localStorage`
  under `amc_ui_language`.
- Review output language (`'en' | 'zh'`, defaulting to `'en'`) is configured
  independently per round in `RunRoundPopover`; switching the interface
  language does not change the language the reviewer writes in.

## Development, testing & bundling

From the repository root:

```bash
# Start Vite dev server on http://127.0.0.1:5173 (proxies /api to :8000)
./scripts/dev-frontend.sh

# Build frontend/dist and sync bundled assets into backend/agent_mission_control/static/ui/
python3 scripts/build_frontend.py
```

From `frontend/`:

```bash
npm ci
npx tsc --noEmit   # TypeScript type check
npm test           # Unit tests (Node 22.18+, runs node --test "tests/**/*.test.ts")
npm run build      # Production Vite build into frontend/dist/
```
