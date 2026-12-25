import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { labelFor, type Messages } from '../i18n'
import {
  buildSaveConfigPayload,
  resolveReasoningOptions,
  type BackendCapability,
  type CheckAgentResponse,
  type EffectiveSettingsResponse,
  type SavedConfig,
} from '../runSettings'
import { AgentSettingsCard } from './AgentSettingsCard'
import { api } from './api'
import { ChevronLeftIcon, InfoIcon, WarningIcon } from './Icons'
import {
  buildAgentCardRows,
  buildInitialAgentDrafts,
  diffSettingsDraft,
  displayNameFor,
  KNOWN_AGENTS,
  patchAgentDraft,
  type AgentDraftMap,
} from './settingsDraft'
import type { StorageInfo } from './types'

type Section = 'model' | 'storage' | 'about'

type Props = {
  repoPaths: string[]
  t: Messages
  onBack: () => void
  onSaved?: (config: SavedConfig) => void
}

export function WorkbenchSettings({ repoPaths, t, onBack, onSaved }: Props) {
  const [section, setSection] = useState<Section>('model')
  const [backends, setBackends] = useState<BackendCapability[]>([])
  const [saved, setSaved] = useState<SavedConfig | null>(null)
  const [effective, setEffective] = useState<EffectiveSettingsResponse | null>(null)
  const [storage, setStorage] = useState<StorageInfo | null>(null)
  const [selectedRepo, setSelectedRepo] = useState(repoPaths[0] ?? '')
  const [defaultAgent, setDefaultAgent] = useState('')
  const [draftByAgent, setDraftByAgent] = useState<AgentDraftMap>({})
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState(false)
  const [saving, setSaving] = useState(false)
  const [checkingAgent, setCheckingAgent] = useState<string | null>(null)
  const [checkResults, setCheckResults] = useState<Record<string, CheckAgentResponse>>({})
  const [banner, setBanner] = useState<{ tone: 'info' | 'error'; text: string } | null>(null)
  const checkSeqRef = useRef(0)

  const loadAll = useCallback(async () => {
    setLoading(true)
    setLoadError(false)
    try {
      const [detectData, currentData] = await Promise.all([
        api<{ backends: BackendCapability[] }>('/api/config/detect'),
        api<{ config: SavedConfig }>('/api/config/current'),
      ])
      const detected = detectData.backends ?? []
      setBackends(detected)
      setSaved(currentData.config)
      const initial = buildInitialAgentDrafts(detected, currentData.config)
      setDefaultAgent(initial.defaultAgent)
      setDraftByAgent(initial.draftByAgent)
    } catch {
      setLoadError(true)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadAll()
  }, [loadAll])

  useEffect(() => {
    let cancelled = false
    api<StorageInfo>('/api/config/storage')
      .then((data) => {
        if (!cancelled) setStorage(data)
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [])

  useEffect(() => {
    if (loadError) return
    let cancelled = false
    const params = new URLSearchParams()
    if (selectedRepo) params.set('repo_path', selectedRepo)
    api<EffectiveSettingsResponse>(`/api/config/effective?${params.toString()}`)
      .then((data) => {
        if (!cancelled) setEffective(data)
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [selectedRepo, saved, loadError])

  const detectedByName = useMemo(() => {
    const map = new Map<string, BackendCapability>()
    for (const b of backends) map.set(b.name, b)
    return map
  }, [backends])

  const cardRows = useMemo(() => buildAgentCardRows(backends), [backends])
  const draftDiff = useMemo(
    () => diffSettingsDraft(saved, defaultAgent, draftByAgent, backends),
    [saved, defaultAgent, draftByAgent, backends],
  )

  const updateAgentDraft = (agentName: string, patch: Partial<{ model: string; reasoning: string }>) => {
    setDraftByAgent((prev) => patchAgentDraft(prev, agentName, patch, detectedByName.get(agentName)))
  }

  const handleDiscard = () => {
    if (!saved) return
    const reset = buildInitialAgentDrafts(backends, saved)
    setDefaultAgent(reset.defaultAgent)
    setDraftByAgent(reset.draftByAgent)
    setBanner(null)
  }

  const handleSave = async () => {
    if (!draftDiff.selectedIsInstalled || saving) return
    setSaving(true)
    setBanner(null)
    try {
      const { activeDraft, reasoningOptions } = draftDiff
      const payload = buildSaveConfigPayload(
        defaultAgent,
        activeDraft.model,
        activeDraft.reasoning,
        reasoningOptions.supported,
      )
      await api('/api/config/save', {
        method: 'POST',
        body: JSON.stringify(payload),
      })
      const curData = await api<{ config: SavedConfig }>('/api/config/current').catch(() => null)
      if (curData) {
        setSaved(curData.config)
        onSaved?.(curData.config)
      }
      const modelLabel = activeDraft.model || t.settings.agentDefault
      const suffix =
        reasoningOptions.supported && activeDraft.reasoning
          ? `${modelLabel} · ${activeDraft.reasoning}`
          : modelLabel
      setBanner({
        tone: 'info',
        text: t.settings.saved(displayNameFor(defaultAgent), suffix),
      })
    } catch (err) {
      setBanner({
        tone: 'error',
        text: err instanceof Error && err.message ? err.message : t.settings.saveFailed,
      })
    } finally {
      setSaving(false)
    }
  }

  const handleCheckAgent = async (cap: BackendCapability) => {
    const seq = ++checkSeqRef.current
    setCheckingAgent(cap.name)
    const draft = draftByAgent[cap.name] ?? { model: '', reasoning: '' }
    const opts = resolveReasoningOptions(cap, draft.model)
    try {
      const data = await api<CheckAgentResponse>('/api/config/check-agent', {
        method: 'POST',
        body: JSON.stringify({
          backend: cap.name,
          model: draft.model || null,
          reasoning: opts.supported ? draft.reasoning || null : null,
        }),
      })
      if (checkSeqRef.current !== seq) return
      setCheckResults((prev) => ({ ...prev, [cap.name]: data }))
    } catch {
      if (checkSeqRef.current === seq) {
        setBanner({ tone: 'error', text: t.settings.checkError })
      }
    } finally {
      if (checkSeqRef.current === seq) setCheckingAgent(null)
    }
  }

  const effectiveAgent = effective?.settings.agent || effective?.backend || ''
  const effectiveModel = effective?.settings.model ?? effective?.model ?? null
  const effectiveReasoning = effective?.settings.reasoning ?? effective?.reasoning ?? null
  const effectiveSources = effective?.sources ?? effective?.settings.sources ?? {}

  return (
    <div className="wb-settings-shell">
      <aside className="wb-settings-nav">
        <button type="button" className="wb-back-link" onClick={onBack}>
          <ChevronLeftIcon size={14} />
          <span>{t.settings.backToReviews}</span>
        </button>

        <div className="wb-cap wb-settings-nav-label">{t.settings.eyebrow}</div>
        <nav className="wb-settings-links" aria-label={t.settings.eyebrow}>
          <button
            type="button"
            className={section === 'model' ? 'active' : ''}
            onClick={() => setSection('model')}
          >
            {t.workbench.settingsNavModel}
          </button>
          <button
            type="button"
            className={section === 'storage' ? 'active' : ''}
            onClick={() => setSection('storage')}
          >
            {t.workbench.settingsNavStorage}
          </button>
          <button
            type="button"
            className={section === 'about' ? 'active' : ''}
            onClick={() => setSection('about')}
          >
            {t.workbench.settingsNavAbout}
          </button>
        </nav>

        <div className="wb-settings-nav-footer">
          <span className="wb-xs wb-t3">
            <span className="wb-mono">{storage?.config_path || '~/.config/amc/config.yaml'}</span>
          </span>
        </div>
      </aside>

      <div className="wb-settings-main">
        <div className="wb-settings-content">
          {banner && (
            <div
              role={banner.tone === 'error' ? 'alert' : 'status'}
              className={`wb-alert ${banner.tone === 'error' ? 'wb-alert-error' : 'wb-alert-info'}`}
            >
              {banner.text}
            </div>
          )}

          {section === 'model' && (
            <>
              <div className="wb-settings-heading">
                <h1>{t.settings.title}</h1>
                <p className="wb-t2">
                  {t.settings.ledeBeforeFile}
                  <code>.amc.yaml</code>
                  {t.settings.ledeAfterFile}
                </p>
              </div>

              {loadError ? (
                <div role="alert" className="wb-alert wb-alert-error">
                  <WarningIcon size={15} />
                  <span>{t.settings.loadFailed}</span>
                </div>
              ) : loading ? (
                <div className="wb-card wb-muted-card">{t.settings.detecting}</div>
              ) : backends.length === 0 ? (
                <div className="wb-card wb-empty-agents-card">
                  <h3>{t.workbench.noAgentsTitle}</h3>
                  <p className="wb-t2">{t.workbench.noAgentsBody}</p>
                  <div className="wb-install-list">
                    {KNOWN_AGENTS.map((a) => (
                      <div key={a.name} className="wb-install-row">
                        <span className="wb-b">{a.display}</span>
                        <code className="wb-mono">{a.install}</code>
                      </div>
                    ))}
                  </div>
                </div>
              ) : (
                <>
                  {draftDiff.savedBackendMissing && saved?.backend && (
                    <div role="alert" className="wb-alert wb-alert-warn">
                      <WarningIcon size={15} />
                      <span>{t.settings.savedAgentMissing(displayNameFor(saved.backend))}</span>
                    </div>
                  )}

                  <div className="wb-section-bar">
                    <span className="wb-cap">{t.workbench.agentsOnMachine}</span>
                    <button type="button" className="wb-text-btn" onClick={() => void loadAll()} disabled={loading}>
                      {t.workbench.detectAgain}
                    </button>
                  </div>

                  <div className="wb-agent-grid">
                    {cardRows.map(({ name, cap, install }) => (
                      <AgentSettingsCard
                        key={name}
                        name={name}
                        cap={cap}
                        install={install}
                        isDefault={defaultAgent === name}
                        isSavedCurrent={saved?.backend === name}
                        draft={draftByAgent[name] ?? { model: '', reasoning: '' }}
                        checking={checkingAgent === name}
                        check={checkResults[name]}
                        t={t}
                        onSelectDefault={setDefaultAgent}
                        onChangeModel={(agent, model) => {
                          setDefaultAgent(agent)
                          updateAgentDraft(agent, { model })
                        }}
                        onChangeReasoning={(agent, reasoning) => {
                          setDefaultAgent(agent)
                          updateAgentDraft(agent, { reasoning })
                        }}
                        onCheckAgent={(targetCap) => void handleCheckAgent(targetCap)}
                      />
                    ))}
                  </div>

                  <div className="wb-info-strip">
                    <InfoIcon size={15} />
                    <span>{t.settings.notCallable}</span>
                  </div>

                  <div className="wb-section-bar wb-mt-lg">
                    <div className="wb-section-bar-left">
                      <span className="wb-cap">{t.workbench.effectiveSettings}</span>
                      {repoPaths.length > 0 && (
                        <select
                          aria-label={t.workbench.effectiveSettings}
                          className="wb-select wb-select-xs wb-mono"
                          value={selectedRepo}
                          onChange={(e) => setSelectedRepo(e.target.value)}
                        >
                          <option value="">(global)</option>
                          {repoPaths.map((p) => (
                            <option key={p} value={p}>
                              {p}
                            </option>
                          ))}
                        </select>
                      )}
                    </div>
                    <span className="wb-xs wb-t3">{t.workbench.effectiveHierarchy}</span>
                  </div>

                  <div className="wb-card wb-kv-table">
                    <div className="wb-kv-row wb-kv-row-3">
                      <span className="wb-t2">{t.detail.agent}</span>
                      <span className="wb-b">
                        {defaultAgent || effectiveAgent || '—'}
                        {draftDiff.agentChanged && (
                          <span className="wb-pill wb-pill-warn wb-ml-sm">{t.workbench.unsaved}</span>
                        )}
                      </span>
                      <span className="wb-t2">
                        {effective ? labelFor(t.settings.sourceLayer, effectiveSources.agent || 'global') : '—'}
                      </span>
                    </div>
                    <div className="wb-kv-row wb-kv-row-3">
                      <span className="wb-t2">{t.detail.roundModel}</span>
                      <span className="wb-b">
                        {draftDiff.activeDraft.model || effectiveModel || t.settings.agentDefault}
                        {draftDiff.modelChanged && (
                          <span className="wb-pill wb-pill-warn wb-ml-sm">{t.workbench.unsaved}</span>
                        )}
                      </span>
                      <span className="wb-t2">
                        {effective ? labelFor(t.settings.sourceLayer, effectiveSources.model || 'global') : '—'}
                      </span>
                    </div>
                    <div className="wb-kv-row wb-kv-row-3">
                      <span className="wb-t2">{t.detail.roundReasoning}</span>
                      <span className="wb-b">
                        {draftDiff.activeDraft.reasoning || effectiveReasoning || t.settings.modelDefault}
                        {draftDiff.reasoningChanged && (
                          <span className="wb-pill wb-pill-warn wb-ml-sm">{t.workbench.unsaved}</span>
                        )}
                      </span>
                      <span className="wb-t2">
                        {effective ? labelFor(t.settings.sourceLayer, effectiveSources.reasoning || 'default') : '—'}
                      </span>
                    </div>
                    <div className="wb-kv-row wb-kv-row-3">
                      <span className="wb-t2">{t.workbench.outputLanguage}</span>
                      <span className="wb-b">English</span>
                      <span className="wb-t2">{t.workbench.builtInDefault}</span>
                    </div>
                    <div className="wb-kv-row wb-kv-row-3">
                      <span className="wb-t2">{t.workbench.idleTimeout}</span>
                      <span className="wb-b">180 s</span>
                      <span className="wb-t2">{t.workbench.builtInDefault}</span>
                    </div>
                  </div>
                </>
              )}
            </>
          )}

          {section === 'storage' && (
            <>
              <div className="wb-settings-heading">
                <h1>{t.workbench.storageTitle}</h1>
                <p className="wb-t2">{t.workbench.storageLede}</p>
              </div>
              <div className="wb-card wb-kv-table">
                <div className="wb-kv-row">
                  <span className="wb-t2">{t.workbench.storageDataDir}</span>
                  <span className="wb-mono">{storage?.data_dir || '—'}</span>
                </div>
                <div className="wb-kv-row">
                  <span className="wb-t2">{t.workbench.storageDbPath}</span>
                  <span className="wb-mono">{storage?.db_path || '—'}</span>
                </div>
                <div className="wb-kv-row">
                  <span className="wb-t2">{t.workbench.storageWorktrees}</span>
                  <span className="wb-mono">{storage?.worktrees_dir || '—'}</span>
                </div>
                <div className="wb-kv-row">
                  <span className="wb-t2">{t.workbench.storageConfigPath}</span>
                  <span className="wb-mono">{storage?.config_path || '—'}</span>
                </div>
                <div className="wb-kv-row">
                  <span className="wb-t2">{t.workbench.storageBundledUi}</span>
                  <span>{storage?.bundled_ui ? t.workbench.yes : t.workbench.no}</span>
                </div>
              </div>
            </>
          )}

          {section === 'about' && (
            <>
              <div className="wb-settings-heading">
                <h1>{t.workbench.aboutTitle}</h1>
                <p className="wb-t2">{t.workbench.aboutBody}</p>
              </div>
              <div className="wb-card wb-kv-table">
                <div className="wb-kv-row">
                  <span className="wb-t2">{t.workbench.aboutVersion}</span>
                  <span className="wb-mono">0.5.0</span>
                </div>
                <div className="wb-kv-row">
                  <span className="wb-t2">License</span>
                  <span>MIT</span>
                </div>
              </div>
            </>
          )}
        </div>

        {section === 'model' && !loadError && !loading && backends.length > 0 && draftDiff.isDirty && (
          <div className="wb-sticky-save-bar">
            <div className="wb-sticky-save-left">
              <span className="wb-dot warn" />
              <span className="wb-t2">{t.workbench.unsavedSummary(displayNameFor(defaultAgent))}</span>
            </div>
            <div className="wb-sticky-save-actions">
              <button type="button" className="wb-btn wb-btn-secondary" onClick={handleDiscard} disabled={saving}>
                {t.workbench.discard}
              </button>
              <button type="button" className="wb-btn wb-btn-primary" onClick={() => void handleSave()} disabled={saving}>
                {saving ? t.settings.saving : t.settings.save}
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
