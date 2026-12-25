import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  messages,
  readStoredLanguage,
  storeLanguage,
  type Language,
  type Localized,
} from '../i18n'
import { createRunDraft, formatRoundSettingsLabel } from '../runSettings'
import { ActivityFeed } from './ActivityFeed'
import { api } from './api'
import { DeleteReviewModal } from './DeleteReviewModal'
import { DetailHeader } from './DetailHeader'
import { CloseIcon } from './Icons'
import { NewReviewModal } from './NewReviewModal'
import { hasReadOnlySandbox, ProgressStepper } from './ProgressStepper'
import { RoundsStrip } from './RoundsStrip'
import { ShortcutHelpModal } from './ShortcutHelpModal'
import type { DiffResponse, ReviewRound } from './types'
import { useConfigAndRunDraft } from './useConfigAndRunDraft'
import { useFindingsTriage } from './useFindingsTriage'
import { useReviewActions, type Notice } from './useReviewActions'
import { useTaskStream } from './useTaskStream'
import { VerdictCard } from './VerdictCard'
import { WorkbenchEmptyState } from './WorkbenchEmptyState'
import { WorkbenchSettings } from './WorkbenchSettings'
import { WorkbenchSidebar, type SidebarFilter } from './WorkbenchSidebar'
import { ArtifactsTab, ChangesTab, ChecksTab, FindingsTab } from './WorkbenchTabs'
import { WorkbenchTopbar } from './WorkbenchTopbar'

type TabKey = 'findings' | 'activity' | 'changes' | 'checks' | 'artifacts'

function isRoundActive(status?: string | null): boolean {
  return status === 'ingesting' || status === 'running'
}

export function WorkbenchApp() {
  const [language, setLanguage] = useState<Language>(() => readStoredLanguage())
  const t = messages[language]

  const [repoFilter, setRepoFilter] = useState('')
  const [statusFilter, setStatusFilter] = useState<SidebarFilter>('all')
  const [mobileNavOpen, setMobileNavOpen] = useState(false)
  const [showSettings, setShowSettings] = useState(false)
  const [showNewModal, setShowNewModal] = useState(false)
  const [showRunPopover, setShowRunPopover] = useState(false)
  const [showDeleteModal, setShowDeleteModal] = useState(false)
  const [showShortcutHelp, setShowShortcutHelp] = useState(false)

  const [activeTab, setActiveTab] = useState<TabKey>('findings')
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

  const orderedRounds = useMemo(
    () => (activeDetail ? [...activeDetail.rounds].sort((a, b) => a.round_index - b.round_index) : []),
    [activeDetail],
  )
  const latestRound = orderedRounds.length ? orderedRounds[orderedRounds.length - 1] : undefined
  const latestResult = activeDetail?.latestReviewResult ?? selectedTask?.latest_review_result ?? null

  const {
    backends,
    backendsLoaded,
    savedConfig,
    setSavedConfig,
    runDraft,
    setRunDraft,
    focusOverride,
    setFocusOverride,
  } = useConfigAndRunDraft({ selectedTask, latestRound, showSettings })

  const actions = useReviewActions({
    selectedTaskId,
    selectedTask,
    language,
    runDraft,
    focusOverride,
    setRunDraft,
    setFocusOverride,
    setNotice,
    setDetail,
    loadTask,
    refreshTasks,
    removeTask,
  })

  const trackedFindings = activeDetail?.findings ?? []
  const hasOpenOverlay = showNewModal || showDeleteModal || showRunPopover || showShortcutHelp

  const handleCloseOverlay = useCallback((): boolean | void => {
    if (showShortcutHelp) return void setShowShortcutHelp(false)
    if (showDeleteModal) return void (!actions.deletingReview && setShowDeleteModal(false))
    if (showRunPopover) return void setShowRunPopover(false)
    return false
  }, [showShortcutHelp, showDeleteModal, showRunPopover, actions.deletingReview])

  const triage = useFindingsTriage({
    selectedTaskId,
    trackedFindings,
    serverFindingCounts: activeDetail?.findingCounts,
    updatingFindingIds: actions.updatingFindingIds,
    findingsViewActive: Boolean(!showSettings && selectedTask && activeTab === 'findings'),
    inSettings: showSettings,
    hasOpenOverlay,
    shortcutHelpOpen: showShortcutHelp,
    onUpdateFinding: (fid, action) => void actions.updateFinding(fid, action),
    onToggleShortcutHelp: () => setShowShortcutHelp((v) => !v),
    onCloseOverlay: handleCloseOverlay,
  })

  useEffect(() => {
    document.documentElement.lang = language
    document.documentElement.setAttribute('data-theme', 'light')
  }, [language])

  const chooseLanguage = (next: Language) => {
    setLanguage(next)
    storeLanguage(next)
  }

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
    setShowDeleteModal(false)
    setShowRunPopover(false)
  }, [selectedTask?.id, latestRound?.id])

  useEffect(() => {
    if (selectedTaskId) setActiveTab('findings')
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

  const isVerifyingSelected = Boolean(
    selectedTask &&
      selectedTask.status === 'validating' &&
      (selectedTask.current_stage === 'verifying_findings' ||
        selectedTask.current_stage === 'blind_jury_running'),
  )
  const isStartingSelected = Boolean(selectedTask && actions.startingTaskIds.includes(selectedTask.id))
  const isSelectedActive = Boolean(
    selectedTask && (isRoundActive(selectedTask.status) || isVerifyingSelected || isStartingSelected),
  )
  const nextRoundNumber = orderedRounds.length + 1
  const activeRoundNumber =
    latestRound && isRoundActive(selectedTask?.status) ? latestRound.round_index : nextRoundNumber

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

  const handleConfirmDelete = async () => {
    await actions.deleteReview()
    setShowDeleteModal(false)
  }

  return (
    <div className="wb-root">
      <WorkbenchTopbar
        language={language}
        showSettings={showSettings}
        recentRepos={recentRepos}
        repoFilter={repoFilter}
        t={t}
        onToggleMobileNav={() => setMobileNavOpen((v) => !v)}
        onBrandClick={() => setShowSettings(false)}
        onChangeRepoFilter={setRepoFilter}
        onChooseLanguage={chooseLanguage}
        onToggleSettings={() => setShowSettings((v) => !v)}
        onNewReview={() => {
          setShowSettings(false)
          setShowNewModal(true)
        }}
      />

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
              <WorkbenchEmptyState
                backendsLoaded={backendsLoaded}
                backendsCount={backends.length}
                tasksCount={tasks.length}
                t={t}
                onNewReview={() => setShowNewModal(true)}
                onOpenSettings={() => setShowSettings(true)}
              />
            ) : (
              <div className="wb-detail-wrap">
                <DetailHeader
                  task={selectedTask}
                  headerSettingsLabel={headerSettingsLabel}
                  headerHasSandbox={headerHasSandbox}
                  isActive={isSelectedActive}
                  orderedRoundCount={orderedRounds.length}
                  nextRoundNumber={nextRoundNumber}
                  openFindingsCount={triage.findingCounts.open}
                  backends={backends}
                  savedConfig={savedConfig}
                  runDraft={runDraft}
                  focusOverride={focusOverride}
                  showRunPopover={showRunPopover}
                  runningJury={actions.runningJury}
                  verifyingFindings={actions.verifyingFindings}
                  t={t}
                  onToggleRunPopover={() => setShowRunPopover((v) => !v)}
                  onCloseRunPopover={() => setShowRunPopover(false)}
                  onChangeRunDraft={setRunDraft}
                  onChangeFocusOverride={setFocusOverride}
                  onStartRound={() => void actions.startRound(selectedTask.id)}
                  onAbortTask={() => void actions.abortTask(selectedTask.id)}
                  onRunBlindJury={() => void actions.runBlindJury()}
                  onVerifyFindings={() => void actions.verifyFindings()}
                  onExportSummary={() => void actions.exportSummary()}
                  onExportDownload={(fmt) => void actions.exportDownload(fmt)}
                  onExportDiff={() => void actions.exportDiff()}
                  onRequestDelete={() => setShowDeleteModal(true)}
                />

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
                    pendingSpec={actions.startingSpecByTask[selectedTask.id] ?? null}
                    roundNumber={activeRoundNumber}
                    t={t}
                  />
                )}

                <RoundsStrip rounds={orderedRounds} latestRoundId={latestRound?.id} backends={backends} t={t} />

                <VerdictCard
                  task={selectedTask}
                  latestResult={latestResult}
                  latestErrorEvent={latestErrorEvent}
                  findingCounts={triage.findingCounts}
                  isActive={isSelectedActive}
                  t={t}
                  onRetryRound={(opts) => void actions.startRound(selectedTask.id, opts)}
                />

                <div className="wb-tabs-bar" role="tablist">
                  {(
                    [
                      ['findings', t.workbench.tabFindings, triage.findingCounts.open],
                      ['activity', t.workbench.tabActivity, activeDetail?.eventStats.important_count ?? 0],
                      ['changes', t.workbench.tabChanges, selectedTask.review_paths.length],
                      ['checks', t.workbench.tabChecks, activeDetail?.checks.length ?? 0],
                      ['artifacts', t.workbench.tabArtifacts, activeDetail?.artifacts.length ?? 0],
                    ] as const
                  ).map(([tabKey, label, badge]) => (
                    <button
                      key={tabKey}
                      type="button"
                      role="tab"
                      aria-selected={activeTab === tabKey}
                      className={`wb-tab ${activeTab === tabKey ? 'active' : ''}`}
                      onClick={() => setActiveTab(tabKey)}
                    >
                      <span>{label}</span>
                      <span className="wb-tab-badge">{badge}</span>
                    </button>
                  ))}
                </div>

                <div className="wb-tab-panel">
                  {activeTab === 'findings' && (
                    <FindingsTab
                      taskId={selectedTask.id}
                      trackedFindings={trackedFindings}
                      visibleFindings={triage.visibleFindings}
                      findingCounts={triage.findingCounts}
                      severityCounts={triage.severityCounts}
                      findingFilter={triage.findingFilter}
                      severityFilter={triage.severityFilter}
                      searchQuery={triage.findingSearch}
                      focusedFindingId={triage.focusedFindingId}
                      expandedOverrides={triage.expandedOverrides}
                      searchInputRef={triage.searchInputRef}
                      hasLatestResult={Boolean(latestResult)}
                      updatingFindingIds={actions.updatingFindingIds}
                      t={t}
                      onChangeFindingFilter={triage.changeFindingFilter}
                      onChangeSeverityFilter={triage.changeSeverityFilter}
                      onChangeSearchQuery={triage.setFindingSearch}
                      onClearFilters={triage.clearFilters}
                      onFocusFirstFinding={triage.focusFirstFinding}
                      onFocusFinding={triage.setFocusedFindingId}
                      onToggleFindingExpand={triage.toggleFindingExpand}
                      onUpdateFinding={(fid, action) => void actions.updateFinding(fid, action)}
                      onCopyPrompt={(prompt) => void actions.copyPrompt(prompt)}
                      onCopySuppression={(rule) => actions.copySuppression(rule)}
                      onOpenInEditor={(path, line) => void actions.openInEditor(path, line)}
                      onOpenShortcutHelp={() => setShowShortcutHelp(true)}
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
                      onOpenInEditor={(path, line) => void actions.openInEditor(path, line)}
                    />
                  )}

                  {activeTab === 'checks' && (
                    <ChecksTab
                      checks={activeDetail?.checks ?? []}
                      runningValidation={actions.runningValidation || selectedTask.status === 'validating'}
                      disabled={isSelectedActive}
                      t={t}
                      onRunChecks={(mode) => void actions.runChecks(mode)}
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
            void actions.startRound(task.id, {
              customDraft: createRunDraft(task, undefined, savedConfig, null),
              customFocus: '',
            })
          }
        }}
      />

      <DeleteReviewModal
        open={showDeleteModal && Boolean(selectedTask)}
        taskTitle={selectedTask?.title ?? ''}
        deleting={actions.deletingReview}
        t={t}
        onClose={() => setShowDeleteModal(false)}
        onConfirm={() => void handleConfirmDelete()}
      />

      <ShortcutHelpModal open={showShortcutHelp} t={t} onClose={() => setShowShortcutHelp(false)} />
    </div>
  )
}
