import { useEffect, useMemo, useRef, useState } from 'react'
import {
  buildFixPrompt,
  findingLocationText,
  formatAmcignoreRule,
  independentReporters,
  isClosedFinding,
  isConsensusFinding,
  latestFalsification,
  type FindingAction,
  type TrackedFinding,
} from '../findings'
import { labelFor, type Messages } from '../i18n'
import { api } from './api'
import { CheckIcon, CopyIcon } from './Icons'
import type { SnippetResponse } from './types'

type Props = {
  taskId: string
  finding: TrackedFinding
  updating: boolean
  expanded: boolean
  focused: boolean
  t: Messages
  onToggleExpand: () => void
  onFocus: () => void
  onUpdateStatus: (findingId: string, action: FindingAction) => void
  onCopyPrompt: (prompt: string) => void
  onCopySuppression: (rule: string) => Promise<boolean>
  onOpenInEditor: (path: string, line?: number | null) => void
}

export function FindingCard({
  taskId,
  finding,
  updating,
  expanded,
  focused,
  t,
  onToggleExpand,
  onFocus,
  onUpdateStatus,
  onCopyPrompt,
  onCopySuppression,
  onOpenInEditor,
}: Props) {
  const snippetKey = `${taskId}:${finding.path ?? ''}:${finding.line ?? ''}`
  const [snippetState, setSnippetState] = useState<{ key: string; data: SnippetResponse } | null>(null)
  const [copiedIgnore, setCopiedIgnore] = useState(false)
  const cardRef = useRef<HTMLDivElement | null>(null)
  const copiedTimerRef = useRef<number | null>(null)

  const loc = findingLocationText(finding)
  const sevKey = (finding.severity || 'low').toLowerCase()
  const closed = isClosedFinding(finding.status)
  const compact = !expanded
  const snippet = snippetState?.key === snippetKey ? snippetState.data : null
  const reporters = independentReporters(finding)
  const consensus = isConsensusFinding(finding)
  const attestation = latestFalsification(finding)
  const amcignoreRule = useMemo(() => formatAmcignoreRule(finding), [finding])

  useEffect(() => {
    if (focused && cardRef.current && typeof cardRef.current.scrollIntoView === 'function') {
      cardRef.current.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
    }
  }, [focused])

  useEffect(() => {
    return () => {
      if (copiedTimerRef.current !== null) window.clearTimeout(copiedTimerRef.current)
    }
  }, [])

  const attestationTone = (stance: string) => {
    if (stance === 'confirmed') return 'ok'
    if (stance === 'disputed') return 'warn'
    return 'neutral'
  }

  useEffect(() => {
    setSnippetState((prev) => (prev?.key === snippetKey ? prev : null))
    if (compact || !finding.path || !finding.line || finding.line < 1) return
    let cancelled = false
    const params = new URLSearchParams({
      path: finding.path,
      line: String(finding.line),
      context: '1',
    })
    api<SnippetResponse>(`/api/tasks/${taskId}/snippet?${params.toString()}`)
      .then((parsed) => {
        if (!cancelled) setSnippetState({ key: snippetKey, data: parsed })
      })
      .catch(() => {
        if (!cancelled) setSnippetState(null)
      })
    return () => {
      cancelled = true
    }
  }, [compact, snippetKey, taskId, finding.path, finding.line])

  const handleCopyIgnore = async () => {
    if (!amcignoreRule) return
    const ok = await onCopySuppression(amcignoreRule)
    if (!ok) return
    setCopiedIgnore(true)
    if (copiedTimerRef.current !== null) window.clearTimeout(copiedTimerRef.current)
    copiedTimerRef.current = window.setTimeout(() => {
      setCopiedIgnore(false)
      copiedTimerRef.current = null
    }, 1800)
  }

  const statusText = () => {
    const base = labelFor(t.findings.status, finding.status)
    if (finding.status === 'persistent') return `${base} · ${t.findings.roundSpan(finding.first_round, finding.last_round)}`
    return base
  }

  const statusTone = () => {
    switch (finding.status) {
      case 'likely_fixed':
      case 'resolved':
        return 'ok'
      case 'new':
        return 'accent'
      case 'persistent':
      case 'unverified':
        return 'neutral'
      case 'dismissed':
      default:
        return 'muted'
    }
  }

  if (compact) {
    return (
      <div
        ref={cardRef}
        data-finding-id={finding.id}
        data-focused={focused ? 'true' : undefined}
        className={`wb-finding-card wb-finding-compact ${focused ? 'wb-finding-focused' : ''}`}
        onClick={(e) => {
          if (!(e.target as HTMLElement).closest('button, a')) onFocus()
        }}
      >
        <div
          className="wb-finding-compact-left"
          onClick={onToggleExpand}
          role="button"
          tabIndex={0}
          aria-expanded={false}
          onKeyDown={(e) => {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault()
              onToggleExpand()
            }
          }}
        >
          <span className={`wb-sev-pill wb-sev-${sevKey}`}>
            {labelFor(t.severity, sevKey)}
          </span>
          <span className="wb-finding-title">{finding.title}</span>
          {loc && <span className="wb-mono wb-ac wb-sm">{loc}</span>}
        </div>
        <div className="wb-finding-compact-right">
          {consensus ? (
            <span className="wb-status-pill wb-tone-ok">
              {t.findings.consensusBadge(reporters.length, reporters.join(' + '))}
            </span>
          ) : reporters.length === 1 ? (
            <span className="wb-status-pill wb-tone-neutral">
              {t.findings.uniqueReporter(reporters[0])}
            </span>
          ) : null}
          {attestation && (
            <span className={`wb-status-pill wb-tone-${attestationTone(attestation.stance)}`}>
              {labelFor(t.findings.attestationStance, attestation.stance)} · {attestation.backend}
            </span>
          )}
          <span className={`wb-status-pill wb-tone-${statusTone()}`}>{statusText()}</span>
          {!closed && (
            <button
              type="button"
              className="wb-btn wb-btn-secondary wb-btn-sm"
              disabled={updating}
              onClick={() => onUpdateStatus(finding.id, 'resolve')}
            >
              {t.findings.markResolved}
            </button>
          )}
          {closed && (
            <button
              type="button"
              className="wb-btn wb-btn-secondary wb-btn-sm"
              disabled={updating}
              onClick={() => onUpdateStatus(finding.id, 'reopen')}
            >
              {t.findings.undo}
            </button>
          )}
        </div>
      </div>
    )
  }

  return (
    <div
      ref={cardRef}
      data-finding-id={finding.id}
      data-focused={focused ? 'true' : undefined}
      className={`wb-finding-card ${focused ? 'wb-finding-focused' : ''}`}
      onClick={(e) => {
        if (!(e.target as HTMLElement).closest('button, a')) onFocus()
      }}
    >
      <div className="wb-finding-head">
        <div className="wb-finding-title-group">
          <span className={`wb-sev-pill wb-sev-${sevKey}`}>
            {labelFor(t.severity, sevKey)}
          </span>
          <h4 className="wb-finding-title">{finding.title}</h4>
        </div>
        <div className="wb-finding-badges">
          {consensus ? (
            <span className="wb-status-pill wb-tone-ok">
              {t.findings.consensusBadge(reporters.length, reporters.join(' + '))}
            </span>
          ) : reporters.length === 1 ? (
            <span className="wb-status-pill wb-tone-neutral">
              {t.findings.uniqueReporter(reporters[0])}
            </span>
          ) : null}
          {attestation && (
            <span className={`wb-status-pill wb-tone-${attestationTone(attestation.stance)}`}>
              {labelFor(t.findings.attestationStance, attestation.stance)} · {attestation.backend}
            </span>
          )}
          {finding.reopened && (
            <span className="wb-status-pill wb-tone-warn">{t.findings.reopened}</span>
          )}
          {finding.location_changed && (
            <span className="wb-status-pill wb-tone-neutral">{t.findings.locationChanged}</span>
          )}
          <span className={`wb-status-pill wb-tone-${statusTone()}`}>{statusText()}</span>
        </div>
      </div>

      <div className="wb-finding-meta">
        {loc ? (
          finding.path ? (
            <button
              type="button"
              className="wb-loc-link wb-mono"
              onClick={() => onOpenInEditor(finding.path!, finding.line)}
            >
              {loc}
            </button>
          ) : (
            <span className="wb-mono wb-t2">{loc}</span>
          )
        ) : (
          <span className="wb-xs wb-t3">{t.findings.noLocation}</span>
        )}
        <span className="wb-xs wb-t3">
          {t.findings.roundSpan(finding.first_round, finding.last_round)}
        </span>
        {finding.location_changed && finding.previous_path && (
          <span className="wb-xs wb-t3">
            {t.findings.previousLocation(
              finding.previous_line ? `${finding.previous_path}:${finding.previous_line}` : finding.previous_path,
            )}
          </span>
        )}
        {finding.mentioned_after_dismiss && (
          <span className="wb-xs wb-warn-text">
            {t.findings.mentionedAfterDismiss(finding.last_round)}
          </span>
        )}
      </div>

      {finding.detail && finding.detail !== finding.title && (
        <p className="wb-finding-detail">{finding.detail}</p>
      )}

      {snippet && snippet.lines.length > 0 && (
        <div className="wb-snippet" aria-label={snippet.path}>
          {snippet.lines.map((ln) => (
            <div
              key={ln.number}
              className={`wb-snippet-line ${ln.highlighted ? 'highlighted' : ''}`}
            >
              <span className="wb-snippet-num wb-mono">{ln.number}</span>
              <code className="wb-snippet-code wb-mono">{ln.text || ' '}</code>
            </div>
          ))}
        </div>
      )}

      {attestation && (
        <div className={`wb-attestation-box wb-attestation-${attestation.stance}`}>
          <div className="wb-attestation-head wb-xs">
            <span className="wb-b">
              {labelFor(t.findings.attestationStance, attestation.stance)} · {attestation.backend}
            </span>
            {attestation.model && <span className="wb-mono wb-t3">{attestation.model}</span>}
            {!attestation.cross_model && (
              <span className="wb-t3">({t.findings.attestationSameModel})</span>
            )}
          </div>
          {attestation.rationale && <p className="wb-xs wb-t2 wb-attestation-text">{attestation.rationale}</p>}
          {attestation.evidence && (
            <p className="wb-xs wb-t3 wb-mono wb-attestation-text">
              {t.findings.attestationEvidence(attestation.evidence)}
            </p>
          )}
          {attestation.trigger_path && (
            <p className="wb-xs wb-t2 wb-mono wb-attestation-text">
              {t.findings.attestationTrigger(attestation.trigger_path)}
            </p>
          )}
        </div>
      )}

      {finding.status === 'likely_fixed' && (
        <p className="wb-xs wb-t2 wb-finding-hint">{t.findings.likelyFixedHint}</p>
      )}

      <div className="wb-finding-actions">
        <div className="wb-finding-actions-left">
          <button
            type="button"
            className="wb-btn wb-btn-secondary wb-btn-sm"
            onClick={() => onCopyPrompt(buildFixPrompt(finding))}
          >
            {t.findings.copyFixPrompt}
          </button>
          {finding.path && (
            <button
              type="button"
              className="wb-btn wb-btn-secondary wb-btn-sm"
              onClick={() => onOpenInEditor(finding.path!, finding.line)}
            >
              {t.workbench.openInEditor}
            </button>
          )}
          {!closed ? (
            <>
              <button
                type="button"
                className="wb-btn wb-btn-secondary wb-btn-sm"
                disabled={updating}
                onClick={() => onUpdateStatus(finding.id, 'resolve')}
              >
                {t.findings.markResolved}
              </button>
              <button
                type="button"
                className="wb-btn wb-btn-ghost wb-btn-sm"
                disabled={updating}
                onClick={() => onUpdateStatus(finding.id, 'dismiss')}
              >
                {t.findings.dismiss}
              </button>
            </>
          ) : (
            <button
              type="button"
              className="wb-btn wb-btn-secondary wb-btn-sm"
              disabled={updating}
              onClick={() => onUpdateStatus(finding.id, 'reopen')}
            >
              {t.findings.undo}
            </button>
          )}
          {amcignoreRule && (
            <button
              type="button"
              className={`wb-btn wb-btn-sm ${copiedIgnore ? 'wb-btn-copied' : 'wb-btn-ghost'}`}
              title={t.findings.copyAmcignoreTitle}
              onClick={() => void handleCopyIgnore()}
            >
              {copiedIgnore ? <CheckIcon size={12} /> : <CopyIcon size={12} />}
              <span>{copiedIgnore ? t.findings.copiedAmcignore : t.findings.copyAmcignore}</span>
            </button>
          )}
        </div>
        <button type="button" className="wb-text-btn wb-xs" onClick={onToggleExpand}>
          {t.findings.collapse}
        </button>
      </div>
    </div>
  )
}
