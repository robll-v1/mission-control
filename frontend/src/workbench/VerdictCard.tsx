import type { FindingCounts } from '../findings'
import { labelFor, type Messages } from '../i18n'
import type { EventRecord, ReviewResult, Task } from './types'

const SEVERITY_ORDER = ['critical', 'high', 'medium', 'low'] as const

type Props = {
  task: Task
  latestResult: ReviewResult | null
  latestErrorEvent: EventRecord | null
  findingCounts: FindingCounts
  isActive: boolean
  t: Messages
  onRetryRound: (opts?: { forceModelDefault?: boolean }) => void
}

export function VerdictCard({
  task,
  latestResult,
  latestErrorEvent,
  findingCounts,
  isActive,
  t,
  onRetryRound,
}: Props) {
  if (task.status === 'failed') {
    return (
      <div className="wb-card wb-verdict-card wb-verdict-failed">
        <div className="wb-verdict-head">
          <div>
            <span className="wb-status-pill wb-tone-error">{t.verdict.failed}</span>
            <span className="wb-sm wb-t2 wb-ml-sm">
              {t.workbench.failedAtStage(labelFor(t.stage, task.current_stage))}
            </span>
          </div>
          <div className="wb-verdict-actions">
            <button
              type="button"
              className="wb-btn wb-btn-secondary wb-btn-sm"
              disabled={isActive}
              onClick={() => onRetryRound()}
            >
              {t.workbench.retryRound}
            </button>
            <button
              type="button"
              className="wb-btn wb-btn-primary wb-btn-sm"
              disabled={isActive}
              onClick={() => onRetryRound({ forceModelDefault: true })}
            >
              {t.workbench.retryModelDefault}
            </button>
          </div>
        </div>
        <p className="wb-verdict-summary">
          {String(
            latestErrorEvent?.payload?.message ||
              latestErrorEvent?.payload?.error ||
              latestResult?.summary ||
              t.result.noSummary,
          )}
        </p>
      </div>
    )
  }

  if (task.status === 'aborted') {
    return (
      <div className="wb-card wb-verdict-card wb-verdict-neutral">
        <div className="wb-verdict-head">
          <span className="wb-status-pill wb-tone-neutral">{t.status.aborted}</span>
          <button
            type="button"
            className="wb-btn wb-btn-secondary wb-btn-sm"
            onClick={() => onRetryRound()}
          >
            {t.workbench.retryRound}
          </button>
        </div>
      </div>
    )
  }

  if (latestResult) {
    const tone =
      latestResult.verdict === 'clear'
        ? 'ok'
        : latestResult.verdict === 'concerns'
          ? 'warn'
          : latestResult.verdict === 'failed'
            ? 'error'
            : 'neutral'
    return (
      <div className={`wb-card wb-verdict-card wb-verdict-${latestResult.verdict}`}>
        <div className="wb-verdict-head">
          <div className="wb-verdict-title-row">
            <span className={`wb-status-pill wb-tone-${tone}`}>
              {labelFor(t.verdict, latestResult.verdict)}
            </span>
            <span className="wb-sm wb-t2">
              {t.workbench.openCount(findingCounts.open)}
              {findingCounts.likely_fixed > 0
                ? ` · ${t.workbench.likelyFixedCount(findingCounts.likely_fixed)}`
                : ''}
            </span>
          </div>
          <div className="wb-sev-summary">
            {SEVERITY_ORDER.map((sev) => {
              const count = latestResult.severity_counts?.[sev] ?? 0
              if (!count) return null
              return (
                <span key={sev} className={`wb-sev-pill wb-sev-${sev}`}>
                  {labelFor(t.severity, sev)} {count}
                </span>
              )
            })}
          </div>
        </div>
        {latestResult.summary && <p className="wb-verdict-summary">{latestResult.summary}</p>}
      </div>
    )
  }

  if (!isActive) {
    return (
      <div className="wb-card wb-verdict-card wb-verdict-neutral">
        <div className="wb-verdict-head">
          <div>
            <span className="wb-status-pill wb-tone-neutral">
              {labelFor(t.stage, task.current_stage)}
            </span>
            <span className="wb-sm wb-t2 wb-ml-sm">
              {t.workbench.filesChanged(task.review_paths.length)}
            </span>
          </div>
        </div>
        <p className="wb-verdict-summary">{t.findings.noResultYet}</p>
      </div>
    )
  }

  return null
}
