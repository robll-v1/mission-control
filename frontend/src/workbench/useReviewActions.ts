import { useRef, useState, type Dispatch, type SetStateAction } from 'react'
import {
  applyUpdatedFinding,
  computeFindingCounts,
  type FindingAction,
  type TrackedFinding,
} from '../findings'
import { errorMessage, type Language, type Localized } from '../i18n'
import { buildStartRoundPayload, type RunDraft } from '../runSettings'
import { StartTracker } from '../startTracker'
import { api } from './api'
import { copyTextToClipboard, downloadTaskExport } from './exportDownload'
import type { PendingRoundSpec } from './ProgressStepper'
import type { Task, TaskDetail } from './types'

export type Notice = { tone: 'error' | 'info'; text: Localized }

type UseReviewActionsParams = {
  selectedTaskId: string | null
  selectedTask: Task | null
  language: Language
  runDraft: RunDraft
  focusOverride: string
  setRunDraft: Dispatch<SetStateAction<RunDraft>>
  setFocusOverride: Dispatch<SetStateAction<string>>
  setNotice: Dispatch<SetStateAction<Notice | null>>
  setDetail: Dispatch<SetStateAction<TaskDetail | null>>
  loadTask: (taskId: string, opts?: { silent?: boolean }) => Promise<void>
  refreshTasks: (opts?: { silent?: boolean }) => Promise<void>
  removeTask: (taskId: string) => void
}

export function useReviewActions({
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
}: UseReviewActionsParams) {
  const [updatingFindingIds, setUpdatingFindingIds] = useState<string[]>([])
  const [startingTaskIds, setStartingTaskIds] = useState<string[]>([])
  const [startingSpecByTask, setStartingSpecByTask] = useState<Record<string, PendingRoundSpec>>({})
  const [runningValidation, setRunningValidation] = useState(false)
  const [verifyingFindings, setVerifyingFindings] = useState(false)
  const [runningJury, setRunningJury] = useState(false)
  const [deletingReview, setDeletingReview] = useState(false)

  const startTrackerRef = useRef(new StartTracker())
  const findingSeqRef = useRef<Map<string, number>>(new Map())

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

  const updateFinding = async (findingId: string, action: FindingAction) => {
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

  const openInEditor = async (path: string, line?: number | null) => {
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

  const copyPrompt = async (prompt: string) => {
    const ok = await copyTextToClipboard(prompt)
    setNotice(
      ok
        ? { tone: 'info', text: (m) => m.findings.copiedFixPrompt }
        : { tone: 'error', text: (m) => m.errors.copyFailed },
    )
  }

  const copySuppression = async (rule: string): Promise<boolean> => {
    const ok = await copyTextToClipboard(rule)
    setNotice(
      ok
        ? { tone: 'info', text: (m) => m.findings.copiedAmcignoreNotice }
        : { tone: 'error', text: (m) => m.errors.copyFailed },
    )
    return ok
  }

  const exportSummary = async () => {
    if (!selectedTaskId) return
    try {
      const res = await api<{ path: string }>(`/api/tasks/${selectedTaskId}/export-summary`, { method: 'POST' })
      setNotice({ tone: 'info', text: (m) => m.notices.exported(res.path) })
      void loadTask(selectedTaskId, { silent: true })
    } catch (err) {
      setNotice({ tone: 'error', text: errorMessage(err, (m) => m.errors.exportSummary) })
    }
  }

  const exportDiff = async () => {
    if (!selectedTaskId) return
    try {
      const res = await api<{ diff_path: string }>(`/api/tasks/${selectedTaskId}/export-diff`, { method: 'POST' })
      setNotice({ tone: 'info', text: (m) => m.notices.exported(res.diff_path) })
      void loadTask(selectedTaskId, { silent: true })
    } catch (err) {
      setNotice({ tone: 'error', text: errorMessage(err, (m) => m.errors.exportSummary) })
    }
  }

  const exportDownload = async (format: 'markdown' | 'sarif') => {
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

  const deleteReview = async (): Promise<boolean> => {
    if (!selectedTaskId || deletingReview) return false
    const targetId = selectedTaskId
    setDeletingReview(true)
    try {
      await api(`/api/tasks/${targetId}`, { method: 'DELETE' })
      removeTask(targetId)
      setNotice({ tone: 'info', text: (m) => m.workbench.deletedReview })
      await refreshTasks({ silent: true })
      return true
    } catch (err) {
      setNotice({ tone: 'error', text: errorMessage(err, (m) => m.workbench.deleteFailed) })
      return false
    } finally {
      setDeletingReview(false)
    }
  }

  const verifyFindings = async () => {
    if (!selectedTaskId || verifyingFindings) return
    setVerifyingFindings(true)
    try {
      const res = await api<{ verifier_backend: string }>(`/api/tasks/${selectedTaskId}/verify`, {
        method: 'POST',
        body: JSON.stringify({ language: language === 'zh-CN' ? 'zh-CN' : 'en' }),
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

  const runBlindJury = async () => {
    if (!selectedTaskId || runningJury) return
    setRunningJury(true)
    try {
      const res = await api<{ jurors: string[] }>(`/api/tasks/${selectedTaskId}/jury`, {
        method: 'POST',
        body: JSON.stringify({ language: language === 'zh-CN' ? 'zh-CN' : 'en' }),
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

  const runChecks = async (mode: 'standard' | 'full') => {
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

  return {
    updatingFindingIds,
    startingTaskIds,
    startingSpecByTask,
    runningValidation,
    verifyingFindings,
    runningJury,
    deletingReview,
    startRound,
    abortTask,
    updateFinding,
    openInEditor,
    copyPrompt,
    copySuppression,
    exportSummary,
    exportDiff,
    exportDownload,
    deleteReview,
    verifyFindings,
    runBlindJury,
    runChecks,
  }
}
