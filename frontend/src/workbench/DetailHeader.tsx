import type { Dispatch, SetStateAction } from 'react'
import type { Messages, ReviewLanguage } from '../i18n'
import {
  selectDraftModel,
  switchDraftAgent,
  type BackendCapability,
  type RunDraft,
  type SavedConfig,
} from '../runSettings'
import { ChevronDownIcon, LockIcon, TrashIcon } from './Icons'
import { RunRoundPopover } from './RunRoundPopover'
import type { Task } from './types'

type Props = {
  task: Task
  headerSettingsLabel: string
  headerHasSandbox: boolean
  isActive: boolean
  orderedRoundCount: number
  nextRoundNumber: number
  openFindingsCount: number
  backends: BackendCapability[]
  savedConfig: SavedConfig | null
  runDraft: RunDraft
  focusOverride: string
  showRunPopover: boolean
  runningJury: boolean
  verifyingFindings: boolean
  t: Messages
  onToggleRunPopover: () => void
  onCloseRunPopover: () => void
  onChangeRunDraft: Dispatch<SetStateAction<RunDraft>>
  onChangeFocusOverride: (value: string) => void
  onStartRound: () => void
  onAbortTask: () => void
  onRunBlindJury: () => void
  onVerifyFindings: () => void
  onExportSummary: () => void
  onExportDownload: (format: 'markdown' | 'sarif') => void
  onExportDiff: () => void
  onRequestDelete: () => void
}

export function DetailHeader({
  task,
  headerSettingsLabel,
  headerHasSandbox,
  isActive,
  orderedRoundCount,
  nextRoundNumber,
  openFindingsCount,
  backends,
  savedConfig,
  runDraft,
  focusOverride,
  showRunPopover,
  runningJury,
  verifyingFindings,
  t,
  onToggleRunPopover,
  onCloseRunPopover,
  onChangeRunDraft,
  onChangeFocusOverride,
  onStartRound,
  onAbortTask,
  onRunBlindJury,
  onVerifyFindings,
  onExportSummary,
  onExportDownload,
  onExportDiff,
  onRequestDelete,
}: Props) {
  return (
    <div className="wb-detail-header">
      <div className="wb-detail-title-col">
        <div className="wb-detail-title-row">
          <h1>{task.title}</h1>
          <span className="wb-pill wb-pill-neutral">
            {task.source_type === 'pull_request' && task.pr_number
              ? `PR #${task.pr_number}`
              : t.source.localChanges(task.pr_base_ref || null)}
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
            {(task.language || 'en') === 'zh' ? t.detail.reviewLangZh : t.detail.reviewLangEn}
          </span>
          <span className="wb-xs wb-t3 wb-mono wb-truncate" title={task.repo_path}>
            {task.repo_path}
          </span>
        </div>
      </div>

      <div className="wb-detail-actions">
        {isActive ? (
          <button type="button" className="wb-btn wb-btn-danger" onClick={onAbortTask}>
            {t.detail.cancelRound}
          </button>
        ) : (
          <div className="wb-split-wrap">
            <div className="wb-split-btn">
              <button
                type="button"
                className="wb-btn wb-btn-primary wb-split-main"
                onClick={onStartRound}
              >
                {orderedRoundCount === 0
                  ? t.detail.runFirstRound
                  : t.workbench.runRoundN(nextRoundNumber)}
              </button>
              <button
                type="button"
                className="wb-btn wb-btn-primary wb-split-caret"
                aria-label={t.workbench.runRoundTooltip}
                aria-expanded={showRunPopover}
                title={t.workbench.runRoundTooltip}
                onClick={onToggleRunPopover}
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
              onClose={onCloseRunPopover}
              onSelectAgent={(nextAgent) =>
                onChangeRunDraft((prev) => switchDraftAgent(prev, nextAgent, backends, savedConfig))
              }
              onSelectModel={(nextModel) => {
                const cap = backends.find((b) => b.name === runDraft.agent)
                onChangeRunDraft((prev) => selectDraftModel(prev, nextModel, cap))
              }}
              onSelectReasoning={(nextReasoning) =>
                onChangeRunDraft((prev) => ({
                  ...prev,
                  reasoning: nextReasoning,
                  explicit: { ...prev.explicit, reasoning: true },
                  userEdited: { ...prev.userEdited, reasoning: true },
                }))
              }
              onChangeLanguage={(nextLang: ReviewLanguage) =>
                onChangeRunDraft((prev) => ({
                  ...prev,
                  language: nextLang,
                  explicit: { ...prev.explicit, language: true },
                  userEdited: { ...prev.userEdited, language: true },
                }))
              }
              onChangeNote={(note) => onChangeRunDraft((prev) => ({ ...prev, note }))}
              onChangeFocus={onChangeFocusOverride}
              onRunNow={onStartRound}
            />
          </div>
        )}

        {!isActive && backends.length >= 2 && (
          <button
            type="button"
            className="wb-btn wb-btn-secondary wb-btn-sm"
            disabled={runningJury}
            onClick={onRunBlindJury}
          >
            {runningJury ? t.findings.runningJury : t.findings.blindJury}
          </button>
        )}

        {!isActive && openFindingsCount > 0 && (
          <button
            type="button"
            className="wb-btn wb-btn-secondary wb-btn-sm"
            disabled={verifyingFindings}
            onClick={onVerifyFindings}
          >
            {verifyingFindings ? t.findings.verifying : t.findings.verifyFindings}
          </button>
        )}

        <button type="button" className="wb-btn wb-btn-secondary wb-btn-sm" onClick={onExportSummary}>
          {t.workbench.export}
        </button>
        <button
          type="button"
          className="wb-btn wb-btn-secondary wb-btn-sm"
          onClick={() => onExportDownload('markdown')}
        >
          {t.workbench.exportMarkdown}
        </button>
        <button
          type="button"
          className="wb-btn wb-btn-secondary wb-btn-sm"
          onClick={() => onExportDownload('sarif')}
        >
          {t.workbench.exportSarif}
        </button>
        {task.worktree_path && (
          <button type="button" className="wb-btn wb-btn-secondary wb-btn-sm" onClick={onExportDiff}>
            {t.workbench.exportDiff}
          </button>
        )}
        <button
          type="button"
          className="wb-btn wb-btn-ghost wb-btn-sm"
          disabled={isActive}
          onClick={onRequestDelete}
        >
          <TrashIcon size={13} />
          <span>{t.workbench.deleteReview}</span>
        </button>
      </div>
    </div>
  )
}
