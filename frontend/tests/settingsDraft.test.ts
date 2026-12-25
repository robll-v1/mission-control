// Run with: npm test (from frontend/; Node >= 22.18 strips types natively)
import assert from 'node:assert/strict'
import { test } from 'node:test'

import type { BackendCapability, SavedConfig } from '../src/runSettings.ts'
import {
  buildAgentCardRows,
  buildInitialAgentDrafts,
  diffSettingsDraft,
  displayNameFor,
  patchAgentDraft,
} from '../src/workbench/settingsDraft.ts'

const CODEX: BackendCapability = {
  name: 'codex',
  version: '0.42.0',
  command: 'codex',
  models: ['gpt-5.3-codex', 'o3-mini'],
  model_count: 2,
  reasoning_supported: true,
  reasoning_levels: ['low', 'medium', 'high'],
  reasoning_default: 'medium',
  model_reasoning: {
    'gpt-5.3-codex': { levels: ['low', 'medium', 'high', 'xhigh'], default: 'high' },
    'o3-mini': { levels: ['low', 'medium'], default: 'medium' },
  },
}

const CLAUDE: BackendCapability = {
  name: 'claude-code',
  version: '1.2.0',
  command: 'claude',
  models: ['claude-sonnet-4-6'],
  model_count: 1,
  reasoning_supported: false,
  reasoning_levels: [],
}

const SAVED: SavedConfig = {
  backend: 'codex',
  model: 'gpt-5.3-codex',
  reasoning: 'high',
  variant: null,
  per_backend: {
    codex: { model: 'gpt-5.3-codex', reasoning: 'high', variant: null },
    'claude-code': { model: 'claude-sonnet-4-6', reasoning: null, variant: null },
  },
}

test('displayNameFor formats known agents and passes through custom names', () => {
  assert.equal(displayNameFor('codex'), 'Codex CLI')
  assert.equal(displayNameFor('claude-code'), 'Claude Code')
  assert.equal(displayNameFor('custom-cli'), 'custom-cli')
})

test('buildInitialAgentDrafts initializes defaultAgent and isolated per-agent drafts', () => {
  const init = buildInitialAgentDrafts([CODEX, CLAUDE], SAVED)
  assert.equal(init.defaultAgent, 'codex')
  assert.deepEqual(init.draftByAgent, {
    codex: { model: 'gpt-5.3-codex', reasoning: 'high' },
    'claude-code': { model: 'claude-sonnet-4-6', reasoning: '' },
  })

  // Falls back to first detected backend when saved backend is empty
  const noSavedBackend = buildInitialAgentDrafts([CLAUDE, CODEX], {
    backend: '',
    model: null,
    variant: null,
  })
  assert.equal(noSavedBackend.defaultAgent, 'claude-code')
})

test('patchAgentDraft resets incompatible reasoning when switching models and preserves compatible levels', () => {
  const initial = { codex: { model: 'gpt-5.3-codex', reasoning: 'xhigh' } }

  // Switching to o3-mini (only low/medium) clears incompatible xhigh reasoning
  const downgraded = patchAgentDraft(initial, 'codex', { model: 'o3-mini' }, CODEX)
  assert.deepEqual(downgraded.codex, { model: 'o3-mini', reasoning: '' })
  // Original object is not mutated
  assert.equal(initial.codex.reasoning, 'xhigh')

  // Compatible reasoning survives model switch
  const lowDraft = { codex: { model: 'gpt-5.3-codex', reasoning: 'low' } }
  const kept = patchAgentDraft(lowDraft, 'codex', { model: 'o3-mini' }, CODEX)
  assert.deepEqual(kept.codex, { model: 'o3-mini', reasoning: 'low' })

  // Switching model on an agent without reasoning support clears reasoning
  const unsupported = patchAgentDraft(
    { 'claude-code': { model: '', reasoning: 'high' } },
    'claude-code',
    { model: 'claude-sonnet-4-6' },
    CLAUDE,
  )
  assert.deepEqual(unsupported['claude-code'], { model: 'claude-sonnet-4-6', reasoning: '' })
})

test('buildAgentCardRows orders detected agents first and appends remaining known agents without duplicates', () => {
  const custom: BackendCapability = {
    name: 'my-agent',
    version: '0.1',
    command: 'my-agent',
    models: [],
    model_count: 0,
  }
  const rows = buildAgentCardRows([CLAUDE, custom])
  assert.deepEqual(
    rows.map((r) => [r.name, Boolean(r.cap)]),
    [
      ['claude-code', true],
      ['my-agent', true],
      ['codex', false],
      ['opencode', false],
      ['copilot', false],
    ],
  )
  assert.ok(rows.find((r) => r.name === 'codex')?.install?.includes('@openai/codex'))
})

test('diffSettingsDraft detects clean, dirty, unsupported reasoning, and missing backend states', () => {
  const { defaultAgent, draftByAgent } = buildInitialAgentDrafts([CODEX, CLAUDE], SAVED)

  // Unmodified draft is clean
  const clean = diffSettingsDraft(SAVED, defaultAgent, draftByAgent, [CODEX, CLAUDE])
  assert.equal(clean.isDirty, false)
  assert.equal(clean.agentChanged, false)
  assert.equal(clean.modelChanged, false)
  assert.equal(clean.reasoningChanged, false)
  assert.equal(clean.selectedIsInstalled, true)
  assert.equal(clean.savedBackendMissing, false)

  // Changing reasoning marks dirty
  const reasoningEdit = diffSettingsDraft(
    SAVED,
    'codex',
    { ...draftByAgent, codex: { model: 'gpt-5.3-codex', reasoning: 'xhigh' } },
    [CODEX, CLAUDE],
  )
  assert.equal(reasoningEdit.isDirty, true)
  assert.equal(reasoningEdit.reasoningChanged, true)
  assert.equal(reasoningEdit.modelChanged, false)

  // Changing default agent marks dirty
  const agentEdit = diffSettingsDraft(SAVED, 'claude-code', draftByAgent, [CODEX, CLAUDE])
  assert.equal(agentEdit.isDirty, true)
  assert.equal(agentEdit.agentChanged, true)
  assert.equal(agentEdit.reasoningChanged, false)

  // Reasoning difference is ignored when selected agent does not support reasoning
  const claudeSaved: SavedConfig = {
    backend: 'claude-code',
    model: 'claude-sonnet-4-6',
    reasoning: null,
    variant: null,
  }
  const unsupportedReasoning = diffSettingsDraft(
    claudeSaved,
    'claude-code',
    { 'claude-code': { model: 'claude-sonnet-4-6', reasoning: 'high' } },
    [CLAUDE],
  )
  assert.equal(unsupportedReasoning.reasoningChanged, false)
  assert.equal(unsupportedReasoning.isDirty, false)

  // Saved backend missing from detected list flags warning & disables save while unselected
  const missingSaved = diffSettingsDraft(SAVED, 'codex', {}, [CLAUDE])
  assert.equal(missingSaved.savedBackendMissing, true)
  assert.equal(missingSaved.selectedIsInstalled, false)
  assert.equal(missingSaved.isDirty, false)

  // Null saved config stays clean
  const noSaved = diffSettingsDraft(null, 'codex', draftByAgent, [CODEX])
  assert.equal(noSaved.isDirty, false)
})
