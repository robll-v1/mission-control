// Run with: npm test (from frontend/; Node >= 22.18 strips types natively)
import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  buildSaveConfigPayload,
  buildStartRoundPayload,
  createRunDraft,
  formatRoundSettingsLabel,
  mergeEffectiveIntoDraft,
  normalizeReviewLang,
  resolveReasoningOptions,
  savedForAgent,
  selectDraftModel,
  switchDraftAgent,
  type BackendCapability,
  type SavedConfig,
} from '../src/runSettings.ts'

const CODEX: BackendCapability = {
  name: 'codex',
  version: 'codex-cli 0.169.0',
  models: ['gpt-6.2-sol', 'gpt-6-luna'],
  command: 'codex',
  model_count: 2,
  reasoning_supported: true,
  reasoning_levels: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'],
  reasoning_default: null,
  reasoning_source: 'cache',
  model_reasoning: {
    'gpt-6.2-sol': { levels: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'], default: 'low' },
    'gpt-6-luna': { levels: ['low', 'medium', 'high'], default: 'medium' },
  },
}

const CLAUDE: BackendCapability = {
  name: 'claude-code',
  version: '2.1.310 (Claude Code)',
  models: [],
  command: 'claude',
  model_count: 0,
  reasoning_supported: true,
  reasoning_levels: ['low', 'medium', 'high', 'xhigh', 'max'],
  reasoning_default: null,
  reasoning_source: 'cli_help',
}

const COPILOT: BackendCapability = {
  name: 'copilot',
  version: 'gh 2.60.0',
  models: [],
  command: 'gh',
  model_count: 0,
  reasoning_supported: false,
  reasoning_levels: [],
  reasoning_source: 'unsupported',
}

const BACKENDS = [CODEX, CLAUDE, COPILOT]

const SAVED: SavedConfig = {
  backend: 'codex',
  model: 'gpt-6.2-sol',
  reasoning: 'xhigh',
  variant: 'xhigh',
  per_backend: {
    codex: { model: 'gpt-6.2-sol', reasoning: 'xhigh', variant: 'xhigh' },
    'claude-code': { model: 'claude-opus-5.5', reasoning: 'max', variant: 'max' },
  },
}

test('resolveReasoningOptions prefers per-model cache levels and default', () => {
  const sol = resolveReasoningOptions(CODEX, 'gpt-6.2-sol')
  assert.deepEqual(sol, {
    supported: true,
    levels: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'],
    defaultLevel: 'low',
  })

  const luna = resolveReasoningOptions(CODEX, 'gpt-6-luna')
  assert.deepEqual(luna, {
    supported: true,
    levels: ['low', 'medium', 'high'],
    defaultLevel: 'medium',
  })

  // Falls back to agent-level levels when model is CLI default or unknown
  const codexDefault = resolveReasoningOptions(CODEX, '')
  assert.equal(codexDefault.supported, true)
  assert.equal(codexDefault.levels.includes('ultra'), true)
  assert.equal(codexDefault.defaultLevel, null)

  const claude = resolveReasoningOptions(CLAUDE, '')
  assert.deepEqual(claude, {
    supported: true,
    levels: ['low', 'medium', 'high', 'xhigh', 'max'],
    defaultLevel: null,
  })

  // Unsupported or missing cache hides reasoning options
  assert.deepEqual(resolveReasoningOptions(COPILOT, ''), {
    supported: false,
    levels: [],
    defaultLevel: null,
  })
  assert.deepEqual(resolveReasoningOptions(undefined, 'gpt-6.2-sol'), {
    supported: false,
    levels: [],
    defaultLevel: null,
  })
})

test('savedForAgent isolates saved model and reasoning per backend', () => {
  assert.deepEqual(savedForAgent(SAVED, 'codex'), { model: 'gpt-6.2-sol', reasoning: 'xhigh' })
  assert.deepEqual(savedForAgent(SAVED, 'claude-code'), { model: 'claude-opus-5.5', reasoning: 'max' })
  assert.deepEqual(savedForAgent(SAVED, 'copilot'), { model: '', reasoning: '' })
})

test('buildSaveConfigPayload sends explicit null when supported and omits reasoning when unsupported', () => {
  assert.deepEqual(buildSaveConfigPayload('codex', 'gpt-6.2-sol', 'xhigh', true), {
    backend: 'codex',
    model: 'gpt-6.2-sol',
    reasoning: 'xhigh',
  })
  const reset = buildSaveConfigPayload('codex', '', '', true)
  assert.deepEqual(reset, { backend: 'codex', model: null, reasoning: null })
  assert.ok(Object.prototype.hasOwnProperty.call(reset, 'reasoning'))
  assert.ok(Object.prototype.hasOwnProperty.call(reset, 'model'))

  // Unsupported backend (e.g. OpenCode with hidden legacy variant) must OMIT reasoning
  const opencodeSave = buildSaveConfigPayload('opencode', 'openai/gpt-6', '', false)
  assert.deepEqual(opencodeSave, { backend: 'opencode', model: 'openai/gpt-6' })
  assert.equal(Object.prototype.hasOwnProperty.call(opencodeSave, 'reasoning'), false)
})

test('createRunDraft preserves switched agent and explicit CLI/Model default from latestRound', () => {
  const draft = createRunDraft(
    { backend: 'codex', model: 'gpt-6.2-sol', reasoning: 'xhigh', language: 'en' },
    {
      backend: 'claude-code',
      model: null,
      reasoning: null,
      language: 'en',
      settings: {
        agent: 'claude-code',
        model: null,
        reasoning: null,
        language: 'en',
        sources: { agent: 'round', model: 'round', reasoning: 'round', language: 'round' },
      },
    },
    SAVED,
  )
  assert.equal(draft.agent, 'claude-code')
  assert.equal(draft.model, '')
  assert.equal(draft.reasoning, '')
  assert.deepEqual(buildStartRoundPayload(draft), {
    language: 'en',
    backend: 'claude-code',
    model: null,
    reasoning: null,
  })
})

test('switchDraftAgent clears previous agent model/reasoning and explicit flags', () => {
  const initial = createRunDraft(
    { backend: 'codex', model: 'gpt-6.2-sol', reasoning: 'xhigh', language: 'en' },
    undefined,
    SAVED,
  )
  assert.equal(initial.agent, 'codex')
  assert.equal(initial.model, 'gpt-6.2-sol')
  assert.equal(initial.reasoning, 'xhigh')

  // Unmodified draft omits backend/model/reasoning so backend inherits cleanly
  assert.deepEqual(buildStartRoundPayload(initial), { language: 'en' })

  // User edits model & reasoning on codex, then switches to claude-code
  const edited = {
    ...initial,
    model: 'gpt-6-luna',
    reasoning: 'high',
    explicit: { ...initial.explicit, model: true, reasoning: true },
  }
  const switched = switchDraftAgent(edited, 'claude-code', BACKENDS, SAVED)
  assert.equal(switched.agent, 'claude-code')
  assert.equal(switched.model, 'claude-opus-5.5')
  assert.equal(switched.reasoning, 'max')
  assert.deepEqual(switched.explicit, {
    agent: true,
    model: false,
    reasoning: false,
    language: false,
  })
  // Switching sends only backend + language so target agent resolves its own defaults
  assert.deepEqual(buildStartRoundPayload(switched), {
    language: 'en',
    backend: 'claude-code',
  })

  // Switching to Copilot clears reasoning completely
  const switchedCopilot = switchDraftAgent(edited, 'copilot', BACKENDS, SAVED)
  assert.equal(switchedCopilot.model, '')
  assert.equal(switchedCopilot.reasoning, '')
})

test('buildStartRoundPayload sends explicit null when user selects CLI/Model default', () => {
  const draft = createRunDraft({ backend: 'codex', model: 'gpt-6.2-sol', reasoning: 'xhigh' }, undefined, SAVED)
  const resetDraft = {
    ...draft,
    model: '',
    reasoning: '',
    note: 'Focus on error handling',
    language: 'zh' as const,
    explicit: { agent: false, model: true, reasoning: true, language: true },
  }
  assert.deepEqual(buildStartRoundPayload(resetDraft), {
    language: 'zh',
    model: null,
    reasoning: null,
    review_note: 'Focus on error handling',
  })
})

test('createRunDraft uses repo effective settings over global config for auto-created tasks', () => {
  const effectiveForRepo = {
    settings: {
      agent: 'codex',
      model: 'gpt-repo-only',
      reasoning: 'medium',
      language: 'en',
      sources: { agent: 'global', model: 'repo', reasoning: 'repo', language: 'default' },
    },
    backend: 'codex',
    model: 'gpt-repo-only',
    reasoning: 'medium',
    sources: { agent: 'global', model: 'repo', reasoning: 'repo', language: 'default' },
  }
  const draft = createRunDraft(
    { backend: 'codex', model: null, reasoning: null, language: 'en' },
    undefined,
    SAVED,
    effectiveForRepo,
  )
  assert.equal(draft.agent, 'codex')
  assert.equal(draft.model, 'gpt-repo-only')
  assert.equal(draft.reasoning, 'medium')
  // Still untouched so backend resolves from repo/env cleanly
  assert.deepEqual(buildStartRoundPayload(draft), { language: 'en' })

  // If user edited reasoning before /effective returned, merge updates untouched model while keeping edited reasoning
  const editedBeforeEffective = {
    ...createRunDraft({ backend: 'codex', model: null, reasoning: null, language: 'en' }, undefined, SAVED),
    reasoning: 'high',
    note: 'Keep my note',
    explicit: { agent: false, model: false, reasoning: true, language: false },
    userEdited: { agent: false, model: false, reasoning: true, language: false },
  }
  const merged = mergeEffectiveIntoDraft(
    editedBeforeEffective,
    { backend: 'codex', model: null, reasoning: null, language: 'en' },
    undefined,
    SAVED,
    effectiveForRepo,
  )
  assert.equal(merged.model, 'gpt-repo-only')
  assert.equal(merged.reasoning, 'high')
  assert.equal(merged.note, 'Keep my note')
  assert.deepEqual(buildStartRoundPayload(merged), {
    language: 'en',
    reasoning: 'high',
    review_note: 'Keep my note',
  })

  // Subsequent round with switched agent + CLI/Model default + late savedConfig must emit explicit nulls
  const switchedTask = { backend: 'codex', model: null, reasoning: null, language: 'en' }
  const priorSwitchedRound = { backend: 'claude-code', model: null, reasoning: null, language: 'en' }
  const beforeSaved = createRunDraft(switchedTask, priorSwitchedRound, null)
  const afterSaved = mergeEffectiveIntoDraft(beforeSaved, switchedTask, priorSwitchedRound, SAVED, null)
  assert.deepEqual(buildStartRoundPayload(afterSaved), {
    language: 'en',
    backend: 'claude-code',
    model: null,
    reasoning: null,
  })

  // Commutativity: saved-first vs effective-first converge to identical draft & payload
  const openTask = { backend: 'opencode', model: null, reasoning: null, language: 'en' }
  const openRound = {
    backend: 'opencode',
    model: null,
    reasoning: null,
    language: 'en',
    settings: { agent: 'opencode', model: null, reasoning: null, language: 'en', sources: { model: 'default', reasoning: 'default' } },
  }
  const openSaved: SavedConfig = { backend: 'opencode', model: null, reasoning: 'high', variant: 'high' }
  const openEffective = {
    settings: openRound.settings,
    backend: 'opencode',
    model: null,
    reasoning: null,
    sources: openRound.settings.sources,
  }
  const openInit = createRunDraft(openTask, openRound, null)
  const savedFirst = mergeEffectiveIntoDraft(
    mergeEffectiveIntoDraft(openInit, openTask, openRound, openSaved, null),
    openTask,
    openRound,
    openSaved,
    openEffective,
  )
  const effectiveFirst = mergeEffectiveIntoDraft(
    mergeEffectiveIntoDraft(openInit, openTask, openRound, null, openEffective),
    openTask,
    openRound,
    openSaved,
    openEffective,
  )
  assert.deepEqual(buildStartRoundPayload(savedFirst), buildStartRoundPayload(effectiveFirst))
})

test('selectDraftModel and late config never leak incompatible reasoning to Codex', () => {
  const task = { backend: 'codex', model: null, reasoning: null, language: 'en' }

  // Case 1: User switches to gpt-6-luna (max high) BEFORE savedConfig (xhigh) arrives
  const initialBeforeConfig = createRunDraft(task, undefined, null)
  const switchedBeforeConfig = selectDraftModel(initialBeforeConfig, 'gpt-6-luna', CODEX)
  const afterLateSaved = mergeEffectiveIntoDraft(
    switchedBeforeConfig,
    task,
    undefined,
    SAVED,
    null,
    BACKENDS,
  )
  assert.equal(afterLateSaved.model, 'gpt-6-luna')
  assert.equal(afterLateSaved.reasoning, '')
  assert.deepEqual(buildStartRoundPayload(afterLateSaved), {
    language: 'en',
    model: 'gpt-6-luna',
    reasoning: null,
  })

  // Case 2: savedConfig (xhigh) arrives FIRST, then user switches to gpt-6-luna, then effective (xhigh) arrives
  const effectiveXhigh = {
    settings: { agent: 'codex', model: 'gpt-6.2-sol', reasoning: 'xhigh', language: 'en' },
    backend: 'codex',
    model: 'gpt-6.2-sol',
    reasoning: 'xhigh',
    sources: { agent: 'global', model: 'global', reasoning: 'global', language: 'default' },
  }
  const initialAfterSaved = createRunDraft(task, undefined, SAVED)
  const switchedAfterSaved = selectDraftModel(initialAfterSaved, 'gpt-6-luna', CODEX)
  assert.equal(switchedAfterSaved.reasoning, '')
  assert.equal(switchedAfterSaved.explicit.reasoning, true)
  const afterLateEffectiveXhigh = mergeEffectiveIntoDraft(
    switchedAfterSaved,
    task,
    undefined,
    SAVED,
    effectiveXhigh,
    BACKENDS,
  )
  assert.deepEqual(afterLateEffectiveXhigh, afterLateSaved)
  assert.deepEqual(buildStartRoundPayload(afterLateEffectiveXhigh), {
    language: 'en',
    model: 'gpt-6-luna',
    reasoning: null,
  })

  // Case 3: Compatible repo effective reasoning ('medium') converges cleanly regardless of order
  const effectiveMedium = {
    settings: { agent: 'codex', model: 'gpt-6.2-sol', reasoning: 'medium', language: 'en' },
    backend: 'codex',
    model: 'gpt-6.2-sol',
    reasoning: 'medium',
    sources: { agent: 'global', model: 'global', reasoning: 'repo', language: 'default' },
  }
  const orderA = mergeEffectiveIntoDraft(afterLateSaved, task, undefined, SAVED, effectiveMedium, BACKENDS)
  const orderB = mergeEffectiveIntoDraft(switchedAfterSaved, task, undefined, SAVED, effectiveMedium, BACKENDS)
  assert.equal(orderA.reasoning, 'medium')
  assert.equal(orderA.explicit.reasoning, false)
  assert.deepEqual(orderA, orderB)

  // Case 4: OpenCode (reasoning unsupported) model edit + late savedConfig with legacy variant preserves variant
  const opencodeCap: BackendCapability = {
    name: 'opencode',
    version: '2.0.14',
    models: ['openai/gpt-5', 'anthropic/claude-sonnet'],
    command: 'opencode',
    model_count: 2,
    reasoning_supported: false,
    reasoning_levels: [],
  }
  const openTask = { backend: 'opencode', model: null, reasoning: null, language: 'en' }
  const openSaved: SavedConfig = {
    backend: 'opencode',
    model: 'openai/gpt-5',
    reasoning: null,
    variant: 'high',
  }
  const openEdited = selectDraftModel(createRunDraft(openTask, undefined, null), 'anthropic/claude-sonnet', opencodeCap)
  const openMerged = mergeEffectiveIntoDraft(openEdited, openTask, undefined, openSaved, null, [opencodeCap])
  assert.deepEqual(buildStartRoundPayload(openMerged), {
    language: 'en',
    model: 'anthropic/claude-sonnet',
  })

  // Case 5: Switch agent (opencode -> codex) THEN select gpt-6-luna BEFORE savedConfig (xhigh) arrives
  const switchedToCodex = switchDraftAgent(
    createRunDraft(openTask, undefined, null),
    'codex',
    [...BACKENDS, opencodeCap],
    null,
  )
  const switchedThenLuna = selectDraftModel(switchedToCodex, 'gpt-6-luna', CODEX)
  const agentSwitchedAfterSaved = mergeEffectiveIntoDraft(
    switchedThenLuna,
    openTask,
    undefined,
    SAVED,
    null,
    [...BACKENDS, opencodeCap],
  )
  assert.equal(agentSwitchedAfterSaved.agent, 'codex')
  assert.equal(agentSwitchedAfterSaved.model, 'gpt-6-luna')
  assert.equal(agentSwitchedAfterSaved.reasoning, '')
  assert.deepEqual(buildStartRoundPayload(agentSwitchedAfterSaved), {
    language: 'en',
    backend: 'codex',
    model: 'gpt-6-luna',
    reasoning: null,
  })

  // Case 6: Continuing round whose prior round inherited 'medium', while current savedConfig changed to 'xhigh'
  const priorMediumRound = {
    backend: 'codex',
    model: 'gpt-6.2-sol',
    reasoning: 'medium',
    language: 'en',
    settings: {
      agent: 'codex',
      model: 'gpt-6.2-sol',
      reasoning: 'medium',
      language: 'en',
      sources: { agent: 'global', model: 'global', reasoning: 'global', language: 'default' },
    },
  }
  const contBeforeSaved = selectDraftModel(createRunDraft(task, priorMediumRound, null), 'gpt-6-luna', CODEX)
  const contAfterSaved = mergeEffectiveIntoDraft(
    contBeforeSaved,
    task,
    priorMediumRound,
    SAVED,
    null,
    BACKENDS,
  )
  assert.equal(contAfterSaved.model, 'gpt-6-luna')
  assert.equal(contAfterSaved.reasoning, 'medium')
  assert.deepEqual(buildStartRoundPayload(contAfterSaved), {
    language: 'en',
    model: 'gpt-6-luna',
    reasoning: 'medium',
  })

  // Case 7: OpenCode continuation preserves prior round's explicit variant ('low' or null) under global variant 'high'
  const openExplicitLowRound = {
    backend: 'opencode',
    model: 'openai/gpt-5',
    reasoning: 'low',
    language: 'en',
    settings: {
      agent: 'opencode',
      model: 'openai/gpt-5',
      reasoning: 'low',
      language: 'en',
      sources: { agent: 'global', model: 'global', reasoning: 'round', language: 'default' },
    },
  }
  const openExplicitLowMerged = mergeEffectiveIntoDraft(
    createRunDraft(openTask, openExplicitLowRound, null),
    openTask,
    openExplicitLowRound,
    openSaved,
    null,
    [opencodeCap],
  )
  assert.deepEqual(buildStartRoundPayload(openExplicitLowMerged), {
    language: 'en',
    reasoning: 'low',
  })

  const openExplicitClearRound = {
    backend: 'opencode',
    model: 'openai/gpt-5',
    reasoning: null,
    language: 'en',
    settings: {
      agent: 'opencode',
      model: 'openai/gpt-5',
      reasoning: null,
      language: 'en',
      sources: { agent: 'global', model: 'global', reasoning: 'round', language: 'default' },
    },
  }
  const openExplicitClearMerged = mergeEffectiveIntoDraft(
    createRunDraft(openTask, openExplicitClearRound, null),
    openTask,
    openExplicitClearRound,
    openSaved,
    null,
    [opencodeCap],
  )
  assert.deepEqual(buildStartRoundPayload(openExplicitClearMerged), {
    language: 'en',
    reasoning: null,
  })
})

test('formatRoundSettingsLabel formats agent, model, and raw reasoning level', () => {
  const labels = { cliDefault: 'CLI default', modelDefault: 'Model default' }
  assert.equal(
    formatRoundSettingsLabel(
      { backend: 'codex', model: 'gpt-6.2-sol', reasoning: 'xhigh' },
      BACKENDS,
      labels,
    ),
    'codex · gpt-6.2-sol · xhigh',
  )
  assert.equal(
    formatRoundSettingsLabel(
      { backend: 'claude-code', model: null, reasoning: null },
      BACKENDS,
      labels,
    ),
    'claude-code · CLI default · Model default',
  )
  // Copilot hides Model default reasoning because it does not support reasoning
  assert.equal(
    formatRoundSettingsLabel(
      { backend: 'copilot', model: null, reasoning: null },
      BACKENDS,
      labels,
    ),
    'copilot · CLI default',
  )
  assert.equal(normalizeReviewLang('zh-CN'), 'zh')
  assert.equal(normalizeReviewLang('en-US'), 'en')
  assert.equal(normalizeReviewLang(null), 'en')
})

test('createRunDraft respects non-round sources on switched backends instead of locking repo models', () => {
  // Codex Audit 3 P2 repro:
  // Global saved config only configures codex, NOT claude-code.
  // Round 1 ran on claude-code with a repo-configured model (sources.model === 'repo').
  const savedCodexOnly: SavedConfig = {
    backend: 'codex',
    model: 'gpt-6.2-sol',
    reasoning: 'xhigh',
    variant: 'xhigh',
    per_backend: {
      codex: { model: 'gpt-6.2-sol', reasoning: 'xhigh', variant: 'xhigh' },
    },
  }
  const task = { backend: 'codex', model: null, reasoning: null, language: 'en' }
  const repoBackedClaudeRound = {
    backend: 'claude-code',
    model: 'claude-repo-model',
    reasoning: 'high',
    language: 'en',
    settings: {
      agent: 'claude-code',
      model: 'claude-repo-model',
      reasoning: 'high',
      language: 'en',
      sources: { agent: 'round', model: 'repo', reasoning: 'repo', language: 'default' },
    },
  }
  const draft = createRunDraft(task, repoBackedClaudeRound, savedCodexOnly, null)
  assert.equal(draft.agent, 'claude-code')
  assert.equal(draft.model, 'claude-repo-model')
  assert.equal(draft.reasoning, 'high')
  // Must NOT lock repo-sourced model/reasoning as explicit round overrides
  assert.equal(draft.explicit.model, false)
  assert.equal(draft.explicit.reasoning, false)
  assert.deepEqual(buildStartRoundPayload(draft), {
    language: 'en',
    backend: 'claude-code',
  })

  // Legacy round (no sources) on an agent absent from saved config must also not fabricate overrides
  const legacyRound = {
    backend: 'claude-code',
    model: 'claude-repo-model',
    reasoning: 'high',
    language: 'en',
  }
  const legacyDraft = createRunDraft(task, legacyRound, savedCodexOnly, null)
  assert.equal(legacyDraft.explicit.model, false)
  assert.equal(legacyDraft.explicit.reasoning, false)
})
