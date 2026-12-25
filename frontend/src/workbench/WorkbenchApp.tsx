import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  applyUpdatedFinding,
  computeFindingCounts,
  filterFindings,
  type FindingAction,
  type FindingFilter,
  type TrackedFinding,
} from '../findings'
import {
  errorMessage,
  messages,
  otherLanguage,
  readStoredLanguage,
  storeLanguage,
  type Language,
  type Localized,
  type ReviewLanguage,
} from '../i18n'
import {
  buildStartRoundPayload,
  createRunDraft,
  formatRoundSettingsLabel,
  mergeEffectiveIntoDraft,
  selectDraftModel,
  switchDraftAgent,
  type BackendCapability,
  type EffectiveSettingsResponse,
  type RunDraft,
  type SavedConfig,
} from '../runSettings'
import { StartTracker } from '../startTracker'
import { ActivityFeed } from './ActivityFeed'
import { api, repoBasename } from './api'
import { copyTextToClipboard, downloadTaskExport } from './exportDownload'
import {
  BrandMarkIcon,
  ChevronDownIcon,
  CloseIcon,
  LockIcon,
  MenuIcon,
  PlusIcon,
  SlidersIcon,
  TrashIcon,
  WarningIcon,
} from './Icons'
import { NewReviewModal } from './NewReviewModal'
import { hasReadOnlySandbox, ProgressStepper, type PendingRoundSpec } from './ProgressStepper'
import { RoundsStrip } from './RoundsStrip'
import { RunRoundPopover } from './RunRoundPopover'
import type { DiffResponse, ReviewRound, TaskDetail } from './types'
import { useTaskStream } from './useTaskStream'
import { VerdictCard } from './VerdictCard'
import { WorkbenchSettings } from './WorkbenchSettings'
import { WorkbenchSidebar, type SidebarFilter } from './WorkbenchSidebar'
import { ArtifactsTab, ChangesTab, ChecksTab, FindingsTab } from './WorkbenchTabs'

type TabKey = 'findings' | 'activity' | 'changes' | 'checks' | 'artifacts'
type Notice = { tone: 'error' | 'info'; text: Localized }

function isRoundActive(status?: string | null): boolean {
  return status === 'ingesting' || status === 'running'
}

export function WorkbenchApp() {
  const [language, setLanguage] = useState<Language>(() => readStoredLanguage())
  const t = messages[language]
  const languageOffer = otherLanguage(language)

  const [repoFilter, setRepoFilter] = useState('')
  const [statusFilter, setStatusFilter] = useState<SidebarFilter>('all')
  const [mobileNavOpen, setMobileNavOpen] = useState(false)
  const [showSettings, setShowSettings] = useState(false)
  const [showNewModal, setShowNewModal] = useState(false)
  const [showRunPopover, setShowRunPopover] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)

  const [backends, setBackends] = useState<BackendCapability[]>([])
  const [backendsLoaded, setBackendsLoaded] = useState(false)
  const [savedConfig, setSavedConfig] = useState<SavedConfig | null>(null)
  const [taskEffective, setTaskEffective] = useState<{ taskId: string; data: EffectiveSettingsResponse } | null>(null)
  const [runDraft, setRunDraft] = useState<RunDraft>(() => createRunDraft(null, undefined, null))
  const [focusOverride, setFocusOverride] = useState('')

  const [activeTab, setActiveTab] = useState<TabKey>('findings')
  const [findingFilter, setFindingFilter] = useState<FindingFilter>('open')
  const [severityFilter, setSeverityFilter] = useState('')
  const [updatingFindingIds, setUpdatingFindingIds] = useState<string[]>([])
  const [startingTaskIds, setStartingTaskIds] = useState<string[]>([])
  const [startingSpecByTask, setStartingSpecByTask] = useState<Record<string, PendingRoundSpec>>({})
  const [runningValidation, setRunningValidation] = useState(false)
  const [verifyingFindings, setVerifyingFindings] = useState(false)
  const [runningJury, setRunningJury] = useState(false)
  const [diffState, setDiffState] = useState<{ taskId: string; data: DiffResponse | null; loading: boolean }>({
    taskId: '',
    data: null,
    loading: false,
  })
  const [notice, setNotice] = useState<Notice | null>(null)

  const handleStreamError = useCallback((text: Localized) => {
    setNotice({ tone: 'error', text })
  }, [])

  const {
    tasks,
    selectedTaskId,
    activeDetail,
    selectedTask,
    setSelectedTaskId,
    setDetail,
    refreshTasks,
    loadTask,
    prependTask,
    removeTask,
  } = useTaskStream({ onError: handleStreamError })

  const startTrackerRef = useRef(new StartTracker())
  const findingSeqRef = useRef<Map<string, number>>(new Map())
  const configSeqRef = useRef(0)

  useEffect(() => {
    document.documentElement.lang = language
    document.documentElement.setAttribute('data-theme', 'light')
  }, [language])

  const chooseLanguage = (next: Language) => {
    setLanguage(next)
    storeLanguage(next)
  }

  const loadConfigMeta = useCallback(async () => {
    const seq = ++configSeqRef.current
    try {
      const [detectRes, currentRes] = await Promise.allSettled([
        api<{ backends: BackendCapability[] }>('/api/config/detect'),
        api<{ config: SavedConfig }>('/api/config/current'),
      ])
      if (configSeqRef.current !== seq) return
      if (detectRes.status === 'fulfilled') {
        setBackends(detectRes.value.backends || [])
      }
      if (currentRes.status === 'fulfilled') {
        setSavedConfig(currentRes.value.config)
      }
    } finally {
      if (configSeqRef.current === seq) setBackendsLoaded(true)
    }
  }, [])

  useEffect(() => {
    if (!showSettings) void loadConfigMeta()
  }, [showSettings, loadConfigMeta])

  const orderedRounds = useMemo(
    () => (activeDetail ? [...activeDetail.rounds].sort((a, b) => a.round_index - b.round_index) : []),
    [activeDetail],
  )
  const latestRound = orderedRounds.length ? orderedRounds[orderedRounds.length - 1] : undefined
  const latestResult = activeDetail?.latestReviewResult ?? selectedTask?.latest_review_result ?? null

  const recentRepos = useMemo(() => {
    const seen = new Set<string>()
    const out: string[] = []
    for (const item of tasks) {
      if (item.repo_path && !seen.has(item.repo_path)) {
        seen.add(item.repo_path)
        out.push(item.repo_path)
      }
    }
    return out
  }, [tasks])

  useEffect(() => {
    if (!selectedTask) {
      setTaskEffective(null)
      return
    }
    let cancelled = false
    const targetId = selectedTask.id
    const params = new URLSearchParams()
    if (selectedTask.repo_path) params.set('repo_path', selectedTask.repo_path)
    if (selectedTask.backend) params.set('backend', selectedTask.backend)
    api<EffectiveSettingsResponse>(`/api/config/effective?${params.toString()}`)
      .then((data) => {
        if (!cancelled) setTaskEffective({ taskId: targetId, data })
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [selectedTask?.id, selectedTask?.repo_path, selectedTask?.backend, savedConfig])

  const activeTaskEffective =
    selectedTask && taskEffective?.taskId === selectedTask.id ? taskEffective.data : null

  useEffect(() => {
    setRunDraft(createRunDraft(selectedTask, latestRound, savedConfig, activeTaskEffective))
    setFocusOverride('')
    setConfirmDelete(false)
    setShowRunPopover(false)
  }, [selectedTask?.id, latestRound?.id])

  useEffect(() => {
    if (!selectedTask) return
    setRunDraft((prev) =>
      mergeEffectiveIntoDraft(prev, selectedTask, latestRound, savedConfig, activeTaskEffective, backends),
    )
  }, [activeTaskEffective, savedConfig, backends, selectedTask?.id, latestRound?.id])

  useEffect(() => {
    if (!selectedTaskId) return
    setActiveTab('findings')
    setFindingFilter('open')
    setSeverityFilter('')
    setConfirmDelete(false)
  }, [selectedTaskId])

  useEffect(() => {
    if (activeTab !== 'changes' || !selectedTaskId) return
    let cancelled = false
    setDiffState({ taskId: selectedTaskId, data: null, loading: true })
    api<DiffResponse>(`/api/tasks/${selectedTaskId}/diff`)
      .then((data) => {
        if (!cancelled) setDiffState({ taskId: selectedTaskId, data, loading: false })
      })
      .catch(() => {
        if (!cancelled) setDiffState({ taskId: selectedTaskId, data: null, loading: false })
      })
    return () => {
      cancelled = true
    }
  }, [activeTab, selectedTaskId, latestRound?.id])

  const startRound = async (
    taskId: string,
    opts?: { forceModelDefault?: boolean; customDraft?: RunDraft; customFocus?: string },
  ) => {
    if (startTrackerRef.current.isPending(taskId)) return
    setNotice(null)
    const req = startTrackerRef.current.begin(taskId)
    setStartingTaskIds(startTrackerRef.current.pendingTaskIds())
    const draftToUse = opts?.customDraft ?? runDraft
    const payload: Record<string, string | null> = buildStartRoundPayload(draftToUse)
    const pendingSpec: PendingRoundSpec = {
      backend: draftToUse.agent || selectedTask?.backend || '',
      model: draftToUse.model || null,
      reasoning: opts?.forceModelDefault ? null : draftToUse.reasoning || null,
    }
    setStartingSpecByTask((prev) => ({ ...prev, [taskId]: pendingSpec }))
    if (opts?.forceModelDefault) {
      payload.reasoning = null
      setRunDraft((prev) => ({
        ...prev,
        reasoning: '',
        explicit: { ...prev.explicit, reasoning: true },
        userEdited: { ...prev.userEdited, reasoning: true },
      }))
    }
    const focusText = (opts?.customFocus ?? focusOverride).trim()
    if (focusText) payload.review_focus = focusText
    try {
      await api(`/api/tasks/${taskId}/start`, {
        method: 'POST',
        body: JSON.stringify(payload),
      })
      setRunDraft((prev) => ({ ...prev, note: '' }))
      setFocusOverride('')
      await Promise.all([loadTask(taskId, { silent: true }), refreshTasks({ silent: true })])
    } catch (err) {
      const aborted = await startTrackerRef.current.wasAborted(req)
      if (!aborted) {
        setNotice({ tone: 'error', text: errorMessage(err, (m) => m.errors.startRound) })
      }
      await Promise.all([loadTask(taskId, { silent: true }), refreshTasks({ silent: true })])
    } finally {
      startTrackerRef.current.end(req)
      setStartingTaskIds(startTrackerRef.current.pendingTaskIds())
      setStartingSpecByTask((prev) => {
        if (!(taskId in prev)) return prev
        const next = { ...prev }
        delete next[taskId]
        return next
      })
    }
  }

  const abortTask = async (taskId: string) => {
    setNotice(null)
    let resolveAccepted!: (accepted: boolean) => void
    const acceptedPromise = new Promise<boolean>((resolve) => {
      resolveAccepted = resolve
    })
    startTrackerRef.current.noteAbort(taskId, acceptedPromise)
    try {
      await api(`/api/tasks/${taskId}/abort`, { method: 'POST' })
      resolveAccepted(true)
      await Promise.all([loadTask(taskId, { silent: true }), refreshTasks({ silent: true })])
    } catch (err) {
      resolveAccepted(false)
      setNotice({ tone: 'error', text: errorMessage(err, (m) => m.errors.cancelRound) })
    }
  }

  const handleUpdateFinding = async (findingId: string, action: FindingAction) => {
    if (!selectedTaskId) return
    const taskId = selectedTaskId
    const seq = (findingSeqRef.current.get(findingId) ?? 0) + 1
    findingSeqRef.current.set(findingId, seq)
    setUpdatingFindingIds((prev) => (prev.includes(findingId) ? prev : [...prev, findingId]))
    try {
      const res = await api<{ finding: TrackedFinding; counts: TaskDetail['findingCounts'] }>(
        `/api/tasks/${taskId}/findings/${findingId}`,
        { method: 'PATCH', body: JSON.stringify({ action }) },
      )
      if (findingSeqRef.current.get(findingId) !== seq) return
      setDetail((prev) => {
        if (!prev || prev.task.id !== taskId) return prev
        const nextFindings = applyUpdatedFinding(prev.findings, res.finding)
        return {
          ...prev,
          findings: nextFindings,
          findingCounts: res.counts ?? computeFindingCounts(nextFindings),
        }
      })
    } catch (err) {
      setNotice({ tone: 'error', text: errorMessage(err, (m) => m.errors.updateFinding) })
    } finally {
      setUpdatingFindingIds((prev) => prev.filter((id) => id !== findingId))
    }
  }

  const handleOpenInEditor = async (path: string, line?: number | null) => {
    if (!selectedTaskId) return
    try {
      const res = await api<{ editor: string; path: string; line?: number | null }>(
        `/api/tasks/${selectedTaskId}/open-in-editor`,
        { method: 'POST', body: JSON.stringify({ path, line: line ?? null }) },
      )
      const loc = res.line ? `${res.path}:${res.line}` : res.path
      setNotice({ tone: 'info', text: (m) => m.workbench.openedInEditor(res.editor, loc) })
    } catch (err) {
      setNotice({ tone: 'error', text: errorMessage(err, (m) => m.workbench.openInEditorFailed) })
    }
  }

  const handleCopyPrompt = async (prompt: string) => {
    const ok = await copyTextToClipboard(prompt)
    setNotice(
      ok
        ? { tone: 'info', text: (m) => m.findings.copiedFixPrompt }
        : { tone: 'error', text: (m) => m.errors.copyFailed },
    )
  }

  const handleExportSummary = async () => {
    if (!selectedTaskId) return
    try {
      const res = await api<{ path: string }>(`/api/tasks/${selectedTaskId}/export-summary`, { method: 'POST' })
      setNotice({ tone: 'info', text: (m) => m.notices.exported(res.path) })
      void loadTask(selectedTaskId, { silent: true })
    } catch (err) {
      setNotice({ tone: 'error', text: errorMessage(err, (m) => m.errors.exportSummary) })
    }
  }

  const handleExportDiff = async () => {
    if (!selectedTaskId) return
    try {
      const res = await api<{ diff_path: string }>(`/api/tasks/${selectedTaskId}/export-diff`, { method: 'POST' })
      setNotice({ tone: 'info', text: (m) => m.notices.exported(res.diff_path) })
      void loadTask(selectedTaskId, { silent: true })
    } catch (err) {
      setNotice({ tone: 'error', text: errorMessage(err, (m) => m.errors.exportSummary) })
    }
  }

  const handleExportDownload = async (format: 'markdown' | 'sarif') => {
    if (!selectedTaskId) return
    try {
      await downloadTaskExport(selectedTaskId, format)
    } catch (err) {
      setNotice({
        tone: 'error',
        text: errorMessage(err, (m) => (format === 'markdown' ? m.errors.exportMarkdown : m.errors.exportSarif)),
      })
    }
  }

  const handleDeleteReview = async () => {
    if (!selectedTaskId) return
    if (!confirmDelete) {
      setConfirmDelete(true)
      return
    }
    const targetId = selectedTaskId
    try {
      await api(`/api/tasks/${targetId}`, { method: 'DELETE' })
      setConfirmDelete(false)
      removeTask(targetId)
      setNotice({ tone: 'info', text: (m) => m.workbench.deletedReview })
      await refreshTasks({ silent: true })
    } catch (err) {
      setConfirmDelete(false)
      setNotice({ tone: 'error', text: errorMessage(err, (m) => m.workbench.deleteFailed) })
    }
  }

  const handleVerifyFindings = async () => {
    if (!selectedTaskId || verifyingFindings) return
    setVerifyingFindings(true)
    try {
      const res = await api<{ verifier_backend: string }>(`/api/tasks/${selectedTaskId}/verify`, {
        method: 'POST',
        body: JSON.stringify({
          language: language === 'zh-CN' ? 'zh-CN' : 'en',
        }),
      })
      setNotice({ tone: 'info', text: (m) => m.findings.verificationStarted(res.verifier_backend) })
      void loadTask(selectedTaskId, { silent: true })
      void refreshTasks({ silent: true })
    } catch (err) {
      setNotice({ tone: 'error', text: errorMessage(err, (m) => m.findings.verificationFailed) })
    } finally {
      setVerifyingFindings(false)
    }
  }

  const handleRunBlindJury = async () => {
    if (!selectedTaskId || runningJury) return
    setRunningJury(true)
    try {
      const res = await api<{ jurors: string[] }>(`/api/tasks/${selectedTaskId}/jury`, {
        method: 'POST',
        body: JSON.stringify({
          language: language === 'zh-CN' ? 'zh-CN' : 'en',
        }),
      })
      setNotice({ tone: 'info', text: (m) => m.findings.juryStarted((res.jurors || []).join(' + ')) })
      void loadTask(selectedTaskId, { silent: true })
      void refreshTasks({ silent: true })
    } catch (err) {
      setNotice({ tone: 'error', text: errorMessage(err, (m) => m.findings.juryFailed) })
    } finally {
      setRunningJury(false)
    }
  }

  const handleRunChecks = async (mode: 'standard' | 'full') => {
    if (!selectedTaskId || runningValidation) return
    setRunningValidation(true)
    try {
      await api(`/api/tasks/${selectedTaskId}/validate`, {
        method: 'POST',
        body: JSON.stringify({ mode }),
      })
      setNotice({ tone: 'info', text: (m) => m.workbench.checksStarted })
      void loadTask(selectedTaskId, { silent: true })
    } catch (err) {
      setNotice({ tone: 'error', text: errorMessage(err, (m) => m.workbench.checksFailed) })
    } finally {
      setRunningValidation(false)
    }
  }

  const isVerifyingSelected = Boolean(
    selectedTask &&
      selectedTask.status === 'validating' &&
      (selectedTask.current_stage === 'verifying_findings' ||
        selectedTask.current_stage === 'blind_jury_running'),
  )
  const isStartingSelected = Boolean(selectedTask && startingTaskIds.includes(selectedTask.id))
  const isSelectedActive = Boolean(
    selectedTask && (isRoundActive(selectedTask.status) || isVerifyingSelected || isStartingSelected),
  )
  const nextRoundNumber = orderedRounds.length + 1
  const activeRoundNumber =
    latestRound && isRoundActive(selectedTask?.status) ? latestRound.round_index : nextRoundNumber

  const trackedFindings = activeDetail?.findings ?? []
  const findingCounts = activeDetail?.findingCounts ?? computeFindingCounts(trackedFindings)
  const visibleFindings = useMemo(() => {
    const byStatus = filterFindings(trackedFindings, findingFilter)
    if (!severityFilter) return byStatus
    return byStatus.filter((f) => f.severity.toLowerCase() === severityFilter)
  }, [trackedFindings, findingFilter, severityFilter])

  const latestErrorEvent = useMemo(() => {
    if (!activeDetail) return null
    for (let i = activeDetail.events.length - 1; i >= 0; i -= 1) {
      const ev = activeDetail.events[i]
      if (ev.level === 'error' || ev.kind === 'error') return ev
    }
    return null
  }, [activeDetail])

  const headerBackend =
    latestRound?.settings?.agent || latestRound?.backend || selectedTask?.backend || ''
  const headerHasSandbox = hasReadOnlySandbox(headerBackend)

  const headerSettingsLabel = useMemo(() => {
    if (!selectedTask) return ''
    const roundRef: ReviewRound = latestRound ?? {
      id: 'task',
      backend: selectedTask.backend,
      model: selectedTask.model,
      reasoning: selectedTask.reasoning,
      language: selectedTask.language,
      round_index: 0,
      status: selectedTask.status,
      started_at: selectedTask.updated_at,
    }
    return formatRoundSettingsLabel(roundRef, backends, {
      cliDefault: t.settings.agentDefault,
      modelDefault: t.settings.modelDefault,
    })
  }, [selectedTask, latestRound, backends, t])

  return (
    <div className="wb-root">
      <header className="wb-topbar">
        <div className="wb-topbar-left">
          {!showSettings && (
            <button
              type="button"
              className="wb-icon-btn wb-mobile-only"
              aria-label={t.topbar.toggleReviewList}
              onClick={() => setMobileNavOpen((v) => !v)}
            >
              <MenuIcon />
            </button>
          )}
          <button
            type="button"
            className="wb-brand"
            onClick={() => setShowSettings(false)}
          >
            <BrandMarkIcon />
            <span className="wb-brand-name">Mission Control</span>
          </button>

          {!showSettings && recentRepos.length > 0 && (
            <select
              aria-label={t.detail.repository}
              className="wb-select wb-select-xs wb-repo-switcher"
              value={repoFilter}
              onChange={(e) => setRepoFilter(e.target.value)}
            >
              <option value="">{t.workbench.allRepos}</option>
              {recentRepos.map((repo) => (
                <option key={repo} value={repo}>
                  {repoBasename(repo)}
                </option>
              ))}
            </select>
          )}
        </div>

        <div className="wb-topbar-right">
          <button
            type="button"
            className="wb-btn wb-btn-ghost wb-btn-sm"
            title={messages[languageOffer.code].topbar.switchToThisLanguage}
            onClick={() => chooseLanguage(languageOffer.code)}
          >
            {languageOffer.label}
          </button>
          <button
            type="button"
            className="wb-btn wb-btn-secondary wb-btn-sm"
            onClick={() => setShowSettings((v) => !v)}
          >
            <SlidersIcon size={14} />
            <span className="wb-hide-xs">{t.topbar.modelSelection}</span>
          </button>
          <button
            type="button"
            className="wb-btn wb-btn-primary wb-btn-sm"
            onClick={() => {
              setShowSettings(false)
              setShowNewModal(true)
            }}
          >
            <PlusIcon size={13} />
            <span>{t.topbar.newReview}</span>
          </button>
        </div>
      </header>

      {showSettings ? (
        <WorkbenchSettings
          repoPaths={recentRepos}
          t={t}
          onBack={() => setShowSettings(false)}
          onSaved={(cfg) => setSavedConfig(cfg)}
        />
      ) : (
        <div className="wb-workspace">
          <WorkbenchSidebar
            tasks={tasks}
            selectedTaskId={selectedTaskId}
            repoFilter={repoFilter}
            statusFilter={statusFilter}
            backends={backends}
            savedConfig={savedConfig}
            mobileOpen={mobileNavOpen}
            t={t}
            onSelectTask={(id) => setSelectedTaskId(id)}
            onChangeFilter={setStatusFilter}
            onOpenSettings={() => {
              setMobileNavOpen(false)
              setShowSettings(true)
            }}
            onCloseMobile={() => setMobileNavOpen(false)}
          />

          <main className="wb-main">
            {notice && (
              <div
                role={notice.tone === 'error' ? 'alert' : 'status'}
                className={`wb-alert wb-main-notice ${notice.tone === 'error' ? 'wb-alert-error' : 'wb-alert-info'}`}
              >
                <span>{notice.text(t)}</span>
                <button
                  type="button"
                  className="wb-icon-btn"
                  aria-label={t.common.dismiss}
                  onClick={() => setNotice(null)}
                >
                  <CloseIcon size={13} />
                </button>
              </div>
            )}

            {!selectedTask ? (
              <div className="wb-empty-state">
                {backendsLoaded && backends.length === 0 ? (
                  <div className="wb-card wb-empty-box">
                    <WarningIcon size={20} className="wb-warn-text" />
                    <h2>{t.workbench.noAgentsTitle}</h2>
                    <p className="wb-t2">{t.workbench.noAgentsBody}</p>
                    <button
                      type="button"
                      className="wb-btn wb-btn-primary"
                      onClick={() => setShowSettings(true)}
                    >
                      {t.workbench.openModelSelection}
                    </button>
                  </div>
                ) : (
                  <div className="wb-card wb-empty-box">
                    <h2>{tasks.length === 0 ? 'Mission Control' : t.empty.title}</h2>
                    <p className="wb-t2">
                      {tasks.length === 0 ? t.workbench.welcomeTagline : t.empty.body}
                    </p>
                    <div className="wb-empty-actions">
                      <button
                        type="button"
                        className="wb-btn wb-btn-primary"
                        onClick={() => setShowNewModal(true)}
                      >
                        <PlusIcon size={13} />
                        <span>{t.topbar.newReview}</span>
                      </button>
                      <button
                        type="button"
                        className="wb-btn wb-btn-secondary"
                        onClick={() => setShowSettings(true)}
                      >
                        {t.workbench.openModelSelection}
                      </button>
                    </div>
                  </div>
                )}
              </div>
            ) : (
              <div className="wb-detail-wrap">
                <div className="wb-detail-header">
                  <div className="wb-detail-title-col">
                    <div className="wb-detail-title-row">
                      <h1>{selectedTask.title}</h1>
                      <span className="wb-pill wb-pill-neutral">
                        {selectedTask.source_type === 'pull_request' && selectedTask.pr_number
                          ? `PR #${selectedTask.pr_number}`
                          : t.source.localChanges(selectedTask.pr_base_ref || null)}
                      </span>
                    </div>
                    <div className="wb-detail-meta">
                      <span className="wb-meta-chip wb-mono">{headerSettingsLabel}</span>
                      {headerHasSandbox && (
                        <span className="wb-meta-chip">
                          <LockIcon size={12} />
                          <span>{t.workbench.sandboxReadOnly}</span>
                        </span>
                      )}
                      <span className="wb-meta-chip">
                        {(selectedTask.language || 'en') === 'zh' ? t.detail.reviewLangZh : t.detail.reviewLangEn}
                      </span>
                      <span className="wb-xs wb-t3 wb-mono wb-truncate" title={selectedTask.repo_path}>
                        {selectedTask.repo_path}
                      </span>
                    </div>
                  </div>

                  <div className="wb-detail-actions">
                    {isSelectedActive ? (
                      <button
                        type="button"
                        className="wb-btn wb-btn-danger"
                        onClick={() => void abortTask(selectedTask.id)}
                      >
                        {t.detail.cancelRound}
                      </button>
                    ) : (
                      <div className="wb-split-wrap">
                        <div className="wb-split-btn">
                          <button
                            type="button"
                            className="wb-btn wb-btn-primary wb-split-main"
                            onClick={() => void startRound(selectedTask.id)}
                          >
                            {orderedRounds.length === 0
                              ? t.detail.runFirstRound
                              : t.workbench.runRoundN(nextRoundNumber)}
                          </button>
                          <button
                            type="button"
                            className="wb-btn wb-btn-primary wb-split-caret"
                            aria-label={t.workbench.runRoundTooltip}
                            aria-expanded={showRunPopover}
                            title={t.workbench.runRoundTooltip}
                            onClick={() => setShowRunPopover((v) => !v)}
                          >
                            <ChevronDownIcon size={13} />
                          </button>
                        </div>
                        <RunRoundPopover
                          open={showRunPopover}
                          nextRoundNumber={nextRoundNumber}
                          backends={backends}
                          draft={runDraft}
                          note={runDraft.note}
                          focusOverride={focusOverride}
                          language={runDraft.language}
                          t={t}
                          onClose={() => setShowRunPopover(false)}
                          onSelectAgent={(nextAgent) =>
                            setRunDraft((prev) => switchDraftAgent(prev, nextAgent, backends, savedConfig))
                          }
                          onSelectModel={(nextModel) => {
                            const cap = backends.find((b) => b.name === runDraft.agent)
                            setRunDraft((prev) => selectDraftModel(prev, nextModel, cap))
                          }}
                          onSelectReasoning={(nextReasoning) =>
                            setRunDraft((prev) => ({
                              ...prev,
                              reasoning: nextReasoning,
                              explicit: { ...prev.explicit, reasoning: true },
                              userEdited: { ...prev.userEdited, reasoning: true },
                            }))
                          }
                          onChangeLanguage={(nextLang: ReviewLanguage) =>
                            setRunDraft((prev) => ({
                              ...prev,
                              language: nextLang,
                              explicit: { ...prev.explicit, language: true },
                              userEdited: { ...prev.userEdited, language: true },
                            }))
                          }
                          onChangeNote={(note) => setRunDraft((prev) => ({ ...prev, note }))}
                          onChangeFocus={setFocusOverride}
                          onRunNow={() => void startRound(selectedTask.id)}
                        />
                      </div>
                    )}

                    {!isSelectedActive && backends.length >= 2 && (
                      <button
                        type="button"
                        className="wb-btn wb-btn-secondary wb-btn-sm"
                        disabled={runningJury}
                        onClick={() => void handleRunBlindJury()}
                      >
                        {runningJury ? t.findings.runningJury : t.findings.blindJury}
                      </button>
                    )}

                    {!isSelectedActive && findingCounts.open > 0 && (
                      <button
                        type="button"
                        className="wb-btn wb-btn-secondary wb-btn-sm"
                        disabled={verifyingFindings}
                        onClick={() => void handleVerifyFindings()}
                      >
                        {verifyingFindings ? t.findings.verifying : t.findings.verifyFindings}
                      </button>
                    )}

                    <button
                      type="button"
                      className="wb-btn wb-btn-secondary wb-btn-sm"
                      onClick={() => void handleExportSummary()}
                    >
                      {t.workbench.export}
                    </button>
                    <button
                      type="button"
                      className="wb-btn wb-btn-secondary wb-btn-sm"
                      onClick={() => void handleExportDownload('markdown')}
                    >
                      {t.workbench.exportMarkdown}
                    </button>
                    <button
                      type="button"
                      className="wb-btn wb-btn-secondary wb-btn-sm"
                      onClick={() => void handleExportDownload('sarif')}
                    >
                      {t.workbench.exportSarif}
                    </button>
                    {selectedTask.worktree_path && (
                      <button
                        type="button"
                        className="wb-btn wb-btn-secondary wb-btn-sm"
                        onClick={() => void handleExportDiff()}
                      >
                        {t.workbench.exportDiff}
                      </button>
                    )}
                    <button
                      type="button"
                      className={`wb-btn wb-btn-sm ${confirmDelete ? 'wb-btn-danger' : 'wb-btn-ghost'}`}
                      disabled={isSelectedActive}
                      onClick={() => void handleDeleteReview()}
                      onBlur={() => setConfirmDelete(false)}
                    >
                      <TrashIcon size={13} />
                      <span>{confirmDelete ? t.workbench.confirmDelete : t.workbench.deleteReview}</span>
                    </button>
                  </div>
                </div>

                {selectedTask.uncovered_submodules && selectedTask.uncovered_submodules.length > 0 && (
                  <div role="status" className="wb-alert wb-alert-warn">
                    <span>
                      {t.workbench.uncoveredSubmodulesBanner(selectedTask.uncovered_submodules.join(', '))}
                    </span>
                  </div>
                )}

                {isSelectedActive && (
                  <ProgressStepper
                    task={selectedTask}
                    activeRound={latestRound ?? null}
                    pendingSpec={startingSpecByTask[selectedTask.id] ?? null}
                    roundNumber={activeRoundNumber}
                    t={t}
                  />
                )}

                <RoundsStrip
                  rounds={orderedRounds}
                  latestRoundId={latestRound?.id}
                  backends={backends}
                  t={t}
                />

                <VerdictCard
                  task={selectedTask}
                  latestResult={latestResult}
                  latestErrorEvent={latestErrorEvent}
                  findingCounts={findingCounts}
                  isActive={isSelectedActive}
                  t={t}
                  onRetryRound={(opts) => void startRound(selectedTask.id, opts)}
                />

                <div className="wb-tabs-bar" role="tablist">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={activeTab === 'findings'}
                    className={`wb-tab ${activeTab === 'findings' ? 'active' : ''}`}
                    onClick={() => setActiveTab('findings')}
                  >
                    <span>{t.workbench.tabFindings}</span>
                    <span className="wb-tab-badge">{findingCounts.open}</span>
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={activeTab === 'activity'}
                    className={`wb-tab ${activeTab === 'activity' ? 'active' : ''}`}
                    onClick={() => setActiveTab('activity')}
                  >
                    <span>{t.workbench.tabActivity}</span>
                    <span className="wb-tab-badge">{activeDetail?.eventStats.important_count ?? 0}</span>
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={activeTab === 'changes'}
                    className={`wb-tab ${activeTab === 'changes' ? 'active' : ''}`}
                    onClick={() => setActiveTab('changes')}
                  >
                    <span>{t.workbench.tabChanges}</span>
                    <span className="wb-tab-badge">{selectedTask.review_paths.length}</span>
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={activeTab === 'checks'}
                    className={`wb-tab ${activeTab === 'checks' ? 'active' : ''}`}
                    onClick={() => setActiveTab('checks')}
                  >
                    <span>{t.workbench.tabChecks}</span>
                    <span className="wb-tab-badge">{activeDetail?.checks.length ?? 0}</span>
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={activeTab === 'artifacts'}
                    className={`wb-tab ${activeTab === 'artifacts' ? 'active' : ''}`}
                    onClick={() => setActiveTab('artifacts')}
                  >
                    <span>{t.workbench.tabArtifacts}</span>
                    <span className="wb-tab-badge">{activeDetail?.artifacts.length ?? 0}</span>
                  </button>
                </div>

                <div className="wb-tab-panel">
                  {activeTab === 'findings' && (
                    <FindingsTab
                      taskId={selectedTask.id}
                      trackedFindings={trackedFindings}
                      visibleFindings={visibleFindings}
                      findingCounts={findingCounts}
                      findingFilter={findingFilter}
                      severityFilter={severityFilter}
                      hasLatestResult={Boolean(latestResult)}
                      updatingFindingIds={updatingFindingIds}
                      t={t}
                      onChangeFindingFilter={setFindingFilter}
                      onChangeSeverityFilter={setSeverityFilter}
                      onUpdateFinding={(fid, action) => void handleUpdateFinding(fid, action)}
                      onCopyPrompt={(prompt) => void handleCopyPrompt(prompt)}
                      onOpenInEditor={(path, line) => void handleOpenInEditor(path, line)}
                    />
                  )}

                  {activeTab === 'activity' && (
                    <ActivityFeed
                      events={activeDetail?.events ?? []}
                      importantEvents={activeDetail?.importantEvents ?? []}
                      eventStats={
                        activeDetail?.eventStats ?? { all_count: 0, important_count: 0, hidden_count: 0 }
                      }
                      isRunning={isSelectedActive}
                      t={t}
                    />
                  )}

                  {activeTab === 'changes' && (
                    <ChangesTab
                      diffData={diffState.taskId === selectedTask.id ? diffState.data : null}
                      loading={diffState.taskId === selectedTask.id && diffState.loading}
                      reviewPaths={selectedTask.review_paths}
                      t={t}
                      onOpenInEditor={(path, line) => void handleOpenInEditor(path, line)}
                    />
                  )}

                  {activeTab === 'checks' && (
                    <ChecksTab
                      checks={activeDetail?.checks ?? []}
                      runningValidation={runningValidation || selectedTask.status === 'validating'}
                      disabled={isSelectedActive}
                      t={t}
                      onRunChecks={(mode) => void handleRunChecks(mode)}
                    />
                  )}

                  {activeTab === 'artifacts' && (
                    <ArtifactsTab artifacts={activeDetail?.artifacts ?? []} t={t} />
                  )}
                </div>
              </div>
            )}
          </main>
        </div>
      )}

      <NewReviewModal
        open={showNewModal}
        backends={backends}
        savedConfig={savedConfig}
        recentRepos={recentRepos}
        defaultRepo={repoFilter || recentRepos[0] || ''}
        t={t}
        onClose={() => setShowNewModal(false)}
        onNotice={setNotice}
        onCreated={(task, startImmediately) => {
          prependTask(task)
          if (startImmediately) {
            void startRound(task.id, {
              customDraft: createRunDraft(task, undefined, savedConfig, null),
              customFocus: '',
            })
          }
        }}
      />
    </div>
  )
}
