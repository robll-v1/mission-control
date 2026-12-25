import type { Messages } from '../i18n'
import {
  resolveReasoningOptions,
  type BackendCapability,
  type CheckAgentResponse,
} from '../runSettings'
import { displayNameFor, type AgentDraft } from './settingsDraft'

type Props = {
  name: string
  cap: BackendCapability | undefined
  install?: string
  isDefault: boolean
  isSavedCurrent: boolean
  draft: AgentDraft
  checking: boolean
  check: CheckAgentResponse | undefined
  t: Messages
  onSelectDefault: (name: string) => void
  onChangeModel: (name: string, model: string) => void
  onChangeReasoning: (name: string, reasoning: string) => void
  onCheckAgent: (cap: BackendCapability) => void
}

function modelSourceText(t: Messages, source?: BackendCapability['models_source'], count = 0): string {
  switch (source) {
    case 'cli':
      return t.settings.modelSource.cli
    case 'catalog_cache':
      return t.settings.modelSource.catalog_cache
    case 'cache':
      return t.settings.modelSource.cache
    case 'config':
      return t.settings.modelSource.config
    default:
      return count > 0 ? t.settings.modelSource.unknown : t.settings.modelSource.unreadable
  }
}

function reasoningSourceText(t: Messages, source?: string): string {
  switch (source) {
    case 'cache':
      return t.settings.reasoningSource.cache
    case 'cli_help':
      return t.settings.reasoningSource.cli_help
    case 'config':
      return t.settings.reasoningSource.config
    case 'unsupported':
      return t.settings.reasoningSource.unsupported
    default:
      return t.settings.reasoningSource.unknown
  }
}

export function AgentSettingsCard({
  name,
  cap,
  install,
  isDefault,
  isSavedCurrent,
  draft,
  checking,
  check,
  t,
  onSelectDefault,
  onChangeModel,
  onChangeReasoning,
  onCheckAgent,
}: Props) {
  const available = Boolean(cap)
  const opts = resolveReasoningOptions(cap, draft.model)
  const customSavedModel = Boolean(draft.model && cap && !cap.models.includes(draft.model))

  return (
    <div className={`wb-agent-card ${isDefault ? 'selected' : ''} ${!available ? 'uninstalled' : ''}`}>
      <div className="wb-agent-card-top">
        <label className="wb-agent-radio">
          <input
            type="radio"
            name="default-agent"
            checked={isDefault}
            disabled={!available}
            onChange={() => onSelectDefault(name)}
          />
          <span className="wb-agent-name">{displayNameFor(name)}</span>
          {isSavedCurrent && <span className="wb-pill wb-pill-accent">{t.settings.current}</span>}
          {isDefault && !isSavedCurrent && (
            <span className="wb-pill wb-pill-warn">{t.workbench.unsaved}</span>
          )}
        </label>
        <span className="wb-agent-installed">
          <span className={`wb-dot ${available ? 'ok' : 'muted'}`} />
          {available ? t.workbench.installed : t.workbench.notInstalled}
        </span>
      </div>
      <div className="wb-mono wb-xs wb-t3 wb-agent-version">
        {cap ? cap.version || t.settings.versionUnknown : install || ''}
      </div>

      <div className="wb-agent-controls">
        <div className="wb-agent-control">
          <span className="wb-cap">{t.newReview.model}</span>
          <select
            aria-label={`${name} ${t.newReview.model}`}
            className="wb-select wb-select-sm"
            value={draft.model}
            disabled={!available}
            onChange={(e) => onChangeModel(name, e.target.value)}
          >
            <option value="">{t.settings.agentDefault}</option>
            {(cap?.models ?? []).map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
            {customSavedModel && (
              <option value={draft.model}>
                {draft.model} ({t.settings.customModelHint})
              </option>
            )}
          </select>
        </div>

        <div className="wb-agent-control">
          <span className="wb-cap">{t.newReview.reasoning}</span>
          {available && opts.supported ? (
            <select
              aria-label={`${name} ${t.newReview.reasoning}`}
              className="wb-select wb-select-sm"
              value={draft.reasoning}
              onChange={(e) => onChangeReasoning(name, e.target.value)}
            >
              <option value="">
                {opts.defaultLevel
                  ? t.settings.modelDefaultWithLevel(opts.defaultLevel)
                  : t.settings.modelDefault}
              </option>
              {opts.levels.map((lvl) => (
                <option key={lvl} value={lvl}>
                  {lvl}
                </option>
              ))}
            </select>
          ) : (
            <div className="wb-disabled-field">{t.workbench.notSupported}</div>
          )}
        </div>

        <div className="wb-agent-control wb-agent-check-col">
          <span className="wb-cap">&nbsp;</span>
          <button
            type="button"
            className="wb-btn wb-btn-secondary wb-btn-sm"
            disabled={!cap || checking}
            onClick={() => cap && onCheckAgent(cap)}
          >
            {checking ? t.settings.checkingAgent : t.settings.checkAgent}
          </button>
        </div>
      </div>

      {cap && (
        <div className="wb-xs wb-t3 wb-agent-foot">
          <span>{modelSourceText(t, cap.models_source, cap.model_count)}</span>
          {' · '}
          <span>
            {opts.supported && opts.levels.length > 0
              ? `${t.workbench.levelsCount(opts.levels.length, opts.defaultLevel)} · ${reasoningSourceText(t, cap.reasoning_source)}`
              : reasoningSourceText(t, cap.reasoning_source)}
          </span>
        </div>
      )}

      {check && (
        <div className={`wb-check-result ${check.ok ? 'ok' : 'error'}`}>
          <strong>{check.ok ? t.settings.checkPassed : t.settings.checkFailed}:</strong> {check.message}
        </div>
      )}
    </div>
  )
}
