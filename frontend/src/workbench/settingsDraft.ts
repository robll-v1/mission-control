/**
 * Pure helpers for Settings draft management, agent card rows, and dirty diffing.
 *
 * Imports only pure types/functions (with explicit .ts extensions) so `node --test`
 * runs directly without a bundler.
 */
import {
  resolveReasoningOptions,
  savedForAgent,
  type BackendCapability,
  type ResolvedReasoningOptions,
  type SavedConfig,
} from '../runSettings.ts'

export type KnownAgentMeta = {
  name: string
  display: string
  install: string
}

export const KNOWN_AGENTS: readonly KnownAgentMeta[] = [
  { name: 'codex', display: 'Codex CLI', install: 'npm install -g @openai/codex' },
  { name: 'claude-code', display: 'Claude Code', install: 'npm install -g @anthropic-ai/claude-code' },
  { name: 'opencode', display: 'OpenCode', install: 'npm install -g opencode-ai' },
  { name: 'copilot', display: 'Copilot CLI', install: 'gh extension install github/gh-copilot' },
]

export type AgentDraft = {
  model: string
  reasoning: string
}

export type AgentDraftMap = Record<string, AgentDraft>

export type AgentCardRow = {
  name: string
  cap: BackendCapability | undefined
  install?: string
}

export type SettingsDraftDiff = {
  selectedIsInstalled: boolean
  savedBackendMissing: boolean
  activeDraft: AgentDraft
  savedDefaultDraft: AgentDraft
  reasoningOptions: ResolvedReasoningOptions
  agentChanged: boolean
  modelChanged: boolean
  reasoningChanged: boolean
  isDirty: boolean
}

export function displayNameFor(agent: string): string {
  const found = KNOWN_AGENTS.find((a) => a.name === agent)
  return found ? found.display : agent
}

export function buildInitialAgentDrafts(
  backends: readonly BackendCapability[],
  saved: SavedConfig | null,
): { defaultAgent: string; draftByAgent: AgentDraftMap } {
  const defaultAgent = saved?.backend || backends[0]?.name || ''
  const draftByAgent: AgentDraftMap = {}
  for (const backend of backends) {
    const s = savedForAgent(saved, backend.name)
    draftByAgent[backend.name] = { model: s.model, reasoning: s.reasoning }
  }
  return { defaultAgent, draftByAgent }
}

export function patchAgentDraft(
  draftByAgent: AgentDraftMap,
  agentName: string,
  patch: Partial<AgentDraft>,
  cap: BackendCapability | undefined,
): AgentDraftMap {
  const current = draftByAgent[agentName] ?? { model: '', reasoning: '' }
  const next: AgentDraft = { ...current, ...patch }
  if (patch.model !== undefined) {
    const opts = resolveReasoningOptions(cap, patch.model)
    if (
      next.reasoning &&
      (!opts.supported || (opts.levels.length > 0 && !opts.levels.includes(next.reasoning)))
    ) {
      next.reasoning = ''
    }
  }
  return { ...draftByAgent, [agentName]: next }
}

export function buildAgentCardRows(backends: readonly BackendCapability[]): AgentCardRow[] {
  const seen = new Set<string>()
  const rows: AgentCardRow[] = []
  for (const backend of backends) {
    seen.add(backend.name)
    const meta = KNOWN_AGENTS.find((a) => a.name === backend.name)
    rows.push({ name: backend.name, cap: backend, install: meta?.install })
  }
  for (const known of KNOWN_AGENTS) {
    if (!seen.has(known.name)) {
      rows.push({ name: known.name, cap: undefined, install: known.install })
    }
  }
  return rows
}

export function diffSettingsDraft(
  saved: SavedConfig | null,
  defaultAgent: string,
  draftByAgent: AgentDraftMap,
  backends: readonly BackendCapability[],
): SettingsDraftDiff {
  const detectedByName = new Map<string, BackendCapability>()
  for (const backend of backends) detectedByName.set(backend.name, backend)

  const cap = detectedByName.get(defaultAgent)
  const selectedIsInstalled = Boolean(defaultAgent && cap)
  const savedBackendMissing = Boolean(
    saved?.backend && backends.length > 0 && !detectedByName.has(saved.backend),
  )
  const activeDraft = draftByAgent[defaultAgent] ?? { model: '', reasoning: '' }
  const savedDefaultDraft = savedForAgent(saved, defaultAgent)
  const reasoningOptions = resolveReasoningOptions(cap, activeDraft.model)

  const agentChanged = Boolean(saved && defaultAgent !== (saved.backend || ''))
  const modelChanged = Boolean(saved && activeDraft.model !== savedDefaultDraft.model)
  const reasoningChanged = Boolean(
    saved && reasoningOptions.supported && activeDraft.reasoning !== savedDefaultDraft.reasoning,
  )
  const isDirty = Boolean(
    saved && selectedIsInstalled && (agentChanged || modelChanged || reasoningChanged),
  )

  return {
    selectedIsInstalled,
    savedBackendMissing,
    activeDraft,
    savedDefaultDraft,
    reasoningOptions,
    agentChanged,
    modelChanged,
    reasoningChanged,
    isDirty,
  }
}
