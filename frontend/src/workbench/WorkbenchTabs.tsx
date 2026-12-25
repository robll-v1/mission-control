import type { RefObject } from 'react'
import {
  defaultFindingExpanded,
  FINDING_SEVERITIES,
  type FindingAction,
  type FindingCounts,
  type FindingFilter,
  type SeverityCounts,
  type TrackedFinding,
} from '../findings'
import { labelFor, type Messages } from '../i18n'
import { FindingCard } from './FindingCard'
import { CloseIcon, FileDocIcon, KeyboardIcon, SearchIcon } from './Icons'
import type { ArtifactEntry, CheckRun, DiffResponse } from './types'

const FINDING_FILTERS: FindingFilter[] = [
  'open',
  'all',
  'new',
  'persistent',
  'likely_fixed',
  'unverified',
  'resolved',
  'dismissed',
]

export function FindingsTab({
  taskId,
  trackedFindings,
  visibleFindings,
  findingCounts,
  severityCounts,
  findingFilter,
  severityFilter,
  searchQuery,
  focusedFindingId,
  expandedOverrides,
  searchInputRef,
  hasLatestResult,
  updatingFindingIds,
  t,
  onChangeFindingFilter,
  onChangeSeverityFilter,
  onChangeSearchQuery,
  onClearFilters,
  onFocusFirstFinding,
  onFocusFinding,
  onToggleFindingExpand,
  onUpdateFinding,
  onCopyPrompt,
  onCopySuppression,
  onOpenInEditor,
  onOpenShortcutHelp,
}: {
  taskId: string
  trackedFindings: TrackedFinding[]
  visibleFindings: TrackedFinding[]
  findingCounts: FindingCounts
  severityCounts: SeverityCounts
  findingFilter: FindingFilter
  severityFilter: string
  searchQuery: string
  focusedFindingId: string | null
  expandedOverrides: Record<string, boolean>
  searchInputRef: RefObject<HTMLInputElement | null>
  hasLatestResult: boolean
  updatingFindingIds: string[]
  t: Messages
  onChangeFindingFilter: (filter: FindingFilter) => void
  onChangeSeverityFilter: (severity: string) => void
  onChangeSearchQuery: (query: string) => void
  onClearFilters: () => void
  onFocusFirstFinding: () => void
  onFocusFinding: (findingId: string) => void
  onToggleFindingExpand: (findingId: string) => void
  onUpdateFinding: (findingId: string, action: FindingAction) => void
  onCopyPrompt: (prompt: string) => void
  onCopySuppression: (rule: string) => Promise<boolean>
  onOpenInEditor: (path: string, line?: number | null) => void
  onOpenShortcutHelp: () => void
}) {
  const hasActiveFilters = Boolean(searchQuery.trim() || severityFilter)

  return (
    <div className="wb-findings-wrap">
      <div className="wb-findings-toolbar">
        <div className="wb-filter-pills">
          {FINDING_FILTERS.map((key) => {
            const count = findingCounts[key]
            if (key !== 'open' && key !== 'all' && count === 0 && findingFilter !== key) return null
            return (
              <button
                key={key}
                type="button"
                className={`wb-fpill ${findingFilter === key ? 'active' : ''}`}
                onClick={() => onChangeFindingFilter(key)}
              >
                {t.findings.filter[key]}
                <span className="wb-fpill-count">{count}</span>
              </button>
            )
          })}
        </div>

        <div className="wb-findings-search-group">
          <div className="wb-search-box">
            <SearchIcon size={13} className="wb-search-icon" />
            <input
              ref={searchInputRef}
              type="text"
              className="wb-search-input"
              aria-label={t.findings.searchAriaLabel}
              placeholder={t.findings.searchPlaceholder}
              value={searchQuery}
              onChange={(e) => onChangeSearchQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing || e.key === 'Process' || e.keyCode === 229) return
                if (e.key === 'Escape') {
                  e.preventDefault()
                  e.stopPropagation()
                  if (searchQuery) onChangeSearchQuery('')
                  e.currentTarget.blur()
                } else if (e.key === 'Enter') {
                  e.preventDefault()
                  e.currentTarget.blur()
                  if (visibleFindings.length > 0) onFocusFirstFinding()
                }
              }}
            />
            {searchQuery ? (
              <button
                type="button"
                className="wb-search-clear"
                aria-label={t.findings.clearSearch}
                onClick={() => {
                  onChangeSearchQuery('')
                  searchInputRef.current?.focus()
                }}
              >
                <CloseIcon size={12} />
              </button>
            ) : (
              <kbd className="wb-kbd wb-kbd-inline" aria-hidden="true">
                /
              </kbd>
            )}
          </div>

          <button
            type="button"
            className="wb-icon-btn wb-shortcut-trigger"
            title={t.workbench.shortcutsHint}
            aria-label={t.workbench.shortcutsTitle}
            onClick={onOpenShortcutHelp}
          >
            <KeyboardIcon size={14} />
          </button>
        </div>
      </div>

      {trackedFindings.length > 0 && (
        <div className="wb-findings-subbar">
          <div className="wb-filter-pills">
            <button
              type="button"
              className={`wb-fpill ${severityFilter === '' ? 'active' : ''}`}
              onClick={() => onChangeSeverityFilter('')}
            >
              {t.workbench.allSeverities}
            </button>
            {FINDING_SEVERITIES.map((sev) => {
              const count = severityCounts[sev]
              const active = severityFilter === sev
              if (count === 0 && !active) return null
              return (
                <button
                  key={sev}
                  type="button"
                  className={`wb-fpill wb-fpill-sev-${sev} ${active ? 'active' : ''}`}
                  onClick={() => onChangeSeverityFilter(active ? '' : sev)}
                >
                  <span className={`wb-sev-dot wb-sev-dot-${sev}`} />
                  <span>{labelFor(t.severity, sev)}</span>
                  <span className="wb-fpill-count">{count}</span>
                </button>
              )
            })}
          </div>

          <div className="wb-findings-count-bar">
            <span className="wb-count-chip wb-mono">
              {t.findings.showingCount(visibleFindings.length, trackedFindings.length)}
            </span>
            {hasActiveFilters && (
              <button type="button" className="wb-text-btn wb-xs" onClick={onClearFilters}>
                {t.findings.clearFilters}
              </button>
            )}
          </div>
        </div>
      )}

      {findingCounts.likely_fixed > 0 && (
        <p className="wb-xs wb-t2 wb-likely-legend">{t.workbench.likelyFixedLegend}</p>
      )}

      {visibleFindings.length === 0 ? (
        <div className="wb-empty-panel">
          <div>
            {trackedFindings.length === 0
              ? hasLatestResult
                ? t.findings.noneThisRound
                : t.findings.noResultYet
              : t.findings.noneMatchingFilter}
          </div>
          {trackedFindings.length > 0 && (hasActiveFilters || findingFilter !== 'all') && (
            <button
              type="button"
              className="wb-text-btn wb-mt-xs"
              onClick={hasActiveFilters ? onClearFilters : () => onChangeFindingFilter('all')}
            >
              {hasActiveFilters ? t.findings.clearFilters : t.findings.showAll}
            </button>
          )}
        </div>
      ) : (
        <div className="wb-findings-list">
          {visibleFindings.map((finding) => {
            const expanded = expandedOverrides[finding.id] ?? defaultFindingExpanded(finding.status)
            return (
              <FindingCard
                key={finding.id}
                taskId={taskId}
                finding={finding}
                updating={updatingFindingIds.includes(finding.id)}
                expanded={expanded}
                focused={focusedFindingId === finding.id}
                t={t}
                onToggleExpand={() => onToggleFindingExpand(finding.id)}
                onFocus={() => onFocusFinding(finding.id)}
                onUpdateStatus={onUpdateFinding}
                onCopyPrompt={onCopyPrompt}
                onCopySuppression={onCopySuppression}
                onOpenInEditor={onOpenInEditor}
              />
            )
          })}
        </div>
      )}
    </div>
  )
}

export function ChangesTab({
  diffData,
  loading,
  reviewPaths,
  t,
  onOpenInEditor,
}: {
  diffData: DiffResponse | null
  loading: boolean
  reviewPaths: string[]
  t: Messages
  onOpenInEditor: (path: string, line?: number | null) => void
}) {
  const files = diffData?.changed_files.length ? diffData.changed_files : reviewPaths

  if (loading && !diffData) {
    return <div className="wb-empty-panel">Loading…</div>
  }

  if (!diffData?.diff && files.length === 0) {
    return <div className="wb-empty-panel">{t.workbench.changesEmpty}</div>
  }

  const lines = diffData?.diff ? diffData.diff.split('\n') : []

  return (
    <div className="wb-changes-wrap">
      {files.length > 0 && (
        <div className="wb-file-pills">
          {files.map((file) => (
            <button
              key={file}
              type="button"
              className="wb-file-pill wb-mono"
              onClick={() => onOpenInEditor(file, 1)}
              title={t.workbench.openInEditor}
            >
              <FileDocIcon size={12} />
              <span>{file}</span>
            </button>
          ))}
        </div>
      )}

      {diffData?.truncated && (
        <div className="wb-alert wb-alert-warn">{t.workbench.changesTruncated}</div>
      )}

      {lines.length > 0 ? (
        <div className="wb-diff-box wb-mono">
          {lines.map((line, idx) => {
            let cls = 'wb-diff-line'
            if (line.startsWith('+++') || line.startsWith('---') || line.startsWith('diff ')) {
              cls += ' meta'
            } else if (line.startsWith('@@')) {
              cls += ' hunk'
            } else if (line.startsWith('+')) {
              cls += ' add'
            } else if (line.startsWith('-')) {
              cls += ' del'
            }
            return (
              <div key={idx} className={cls}>
                {line || ' '}
              </div>
            )
          })}
        </div>
      ) : (
        <div className="wb-empty-panel">{t.workbench.changesEmpty}</div>
      )}
    </div>
  )
}

export function ChecksTab({
  checks,
  runningValidation,
  disabled,
  t,
  onRunChecks,
}: {
  checks: CheckRun[]
  runningValidation: boolean
  disabled: boolean
  t: Messages
  onRunChecks: (mode: 'standard' | 'full') => void
}) {
  return (
    <div className="wb-checks-wrap">
      <div className="wb-checks-bar">
        <span className="wb-cap">{t.workbench.checksHeading}</span>
        <div className="wb-checks-actions">
          <button
            type="button"
            className="wb-btn wb-btn-secondary wb-btn-sm"
            disabled={disabled || runningValidation}
            onClick={() => onRunChecks('standard')}
          >
            {t.workbench.runChecksStandard}
          </button>
          <button
            type="button"
            className="wb-btn wb-btn-secondary wb-btn-sm"
            disabled={disabled || runningValidation}
            onClick={() => onRunChecks('full')}
          >
            {t.workbench.runChecksFull}
          </button>
        </div>
      </div>

      {checks.length === 0 ? (
        <div className="wb-empty-panel">{t.workbench.checksEmpty}</div>
      ) : (
        <div className="wb-checks-list">
          {checks.map((check) => {
            const ok = check.status === 'passed' || check.exit_code === 0
            const failed = check.status === 'failed' || (typeof check.exit_code === 'number' && check.exit_code !== 0)
            const tone = ok ? 'ok' : failed ? 'error' : 'neutral'
            const logFile = check.stdout_path || check.stderr_path || check.log_path
            return (
              <div key={check.id} className="wb-card wb-check-card">
                <div className="wb-check-card-head">
                  <span className="wb-b">{check.name}</span>
                  <span className={`wb-status-pill wb-tone-${tone}`}>
                    {labelFor(t.status, check.status)}
                    {typeof check.exit_code === 'number' ? ` (${check.exit_code})` : ''}
                  </span>
                </div>
                <div className="wb-mono wb-xs wb-t2 wb-check-cmd">{check.command}</div>
                <div className="wb-check-meta wb-xs wb-t3">
                  {typeof check.duration_sec === 'number' && (
                    <span>{check.duration_sec.toFixed(1)}s</span>
                  )}
                  {logFile && <span className="wb-mono wb-truncate">{logFile}</span>}
                </div>
                {check.output_excerpt && (
                  <pre className="wb-raw-json wb-mono">{check.output_excerpt}</pre>
                )}
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}

export function ArtifactsTab({
  artifacts,
  t,
}: {
  artifacts: ArtifactEntry[]
  t: Messages
}) {
  if (artifacts.length === 0) {
    return <div className="wb-empty-panel">{t.artifacts.empty}</div>
  }
  return (
    <div className="wb-card wb-artifacts-list">
      {artifacts.map((art) => (
        <div key={art.path} className="wb-artifact-row">
          <FileDocIcon size={14} className="wb-t3" />
          <div className="wb-artifact-paths">
            <span className="wb-mono wb-sm wb-b">{art.relative_path}</span>
            <span className="wb-mono wb-xs wb-t3 wb-truncate">{art.path}</span>
          </div>
        </div>
      ))}
    </div>
  )
}
