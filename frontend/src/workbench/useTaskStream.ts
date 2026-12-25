import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  computeOverflowResyncDelayMs,
  mergeEventLists,
  mergeStreamEvent,
  parseStreamEventPayload,
  shouldRefreshTaskOnEvent,
} from '../eventStream'
import { errorMessage, type Localized } from '../i18n'
import { api, normalizeTaskDetail } from './api'
import type { EventRecord, Task, TaskDetail, TaskDetailResponse } from './types'

const STREAM_BUFFER_LIMIT = 500
const TASK_POLL_INTERVAL_MS = 4000

type UseTaskStreamOptions = {
  onError: (text: Localized) => void
}

export function useTaskStream({ onError }: UseTaskStreamOptions) {
  const [tasks, setTasks] = useState<Task[]>([])
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null)
  const [detail, setDetail] = useState<TaskDetail | null>(null)

  const onErrorRef = useRef(onError)
  onErrorRef.current = onError
  const selectedTaskIdRef = useRef<string | null>(null)
  selectedTaskIdRef.current = selectedTaskId
  const listSeqRef = useRef(0)
  const eventSourceRef = useRef<EventSource | null>(null)
  const loadSeqByTaskRef = useRef<Map<string, number>>(new Map())
  const activeLoadSeqByTaskRef = useRef<Map<string, number>>(new Map())
  const streamEventsByTaskRef = useRef<Map<string, EventRecord[]>>(new Map())
  const streamOverflowCutoffByTaskRef = useRef<Map<string, number>>(new Map())
  const overflowResyncTimerByTaskRef = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map())
  const overflowRetryAttemptByTaskRef = useRef<Map<string, number>>(new Map())
  const loadTaskRef = useRef<
    (taskId: string, options?: { silent?: boolean; isOverflowResync?: boolean }) => Promise<void>
  >(async () => {})

  const clearOverflowResync = useCallback((taskId: string, opts?: { clearCutoff?: boolean }) => {
    const timer = overflowResyncTimerByTaskRef.current.get(taskId)
    if (timer !== undefined) {
      clearTimeout(timer)
      overflowResyncTimerByTaskRef.current.delete(taskId)
    }
    overflowRetryAttemptByTaskRef.current.delete(taskId)
    if (opts?.clearCutoff) {
      streamOverflowCutoffByTaskRef.current.delete(taskId)
    }
  }, [])

  const scheduleOverflowResync = useCallback((taskId: string, opts?: { immediate?: boolean }) => {
    if (overflowResyncTimerByTaskRef.current.has(taskId)) return
    const attempt = overflowRetryAttemptByTaskRef.current.get(taskId) ?? 0
    const delayMs = computeOverflowResyncDelayMs(attempt, Boolean(opts?.immediate))
    overflowRetryAttemptByTaskRef.current.set(taskId, attempt + 1)
    const timer = setTimeout(() => {
      overflowResyncTimerByTaskRef.current.delete(taskId)
      if (selectedTaskIdRef.current !== taskId) return
      if ((streamOverflowCutoffByTaskRef.current.get(taskId) ?? 0) <= 0) return
      if (activeLoadSeqByTaskRef.current.has(taskId)) return
      void loadTaskRef.current(taskId, { silent: true, isOverflowResync: true })
    }, delayMs)
    overflowResyncTimerByTaskRef.current.set(taskId, timer)
  }, [])

  const refreshTasks = useCallback(async (options?: { silent?: boolean }) => {
    const seq = ++listSeqRef.current
    try {
      const list = await api<Task[]>('/api/tasks')
      if (listSeqRef.current !== seq) return
      setTasks(list)
      setSelectedTaskId((prev) => {
        if (prev && list.some((item) => item.id === prev)) return prev
        return list[0]?.id ?? null
      })
    } catch (err) {
      if (listSeqRef.current !== seq) return
      if (!options?.silent) {
        onErrorRef.current(errorMessage(err, (m) => m.errors.loadReviews))
      }
    }
  }, [])

  const loadTask = useCallback(
    async (taskId: string, options?: { silent?: boolean; isOverflowResync?: boolean }) => {
      const nextSeq = (loadSeqByTaskRef.current.get(taskId) ?? 0) + 1
      loadSeqByTaskRef.current.set(taskId, nextSeq)
      activeLoadSeqByTaskRef.current.set(taskId, nextSeq)
      let needsOverflowRetry = false
      let immediateOverflowRetry = false
      try {
        const raw = await api<TaskDetailResponse>(`/api/tasks/${taskId}`)
        if (selectedTaskIdRef.current !== taskId || loadSeqByTaskRef.current.get(taskId) !== nextSeq) return
        const data = normalizeTaskDetail(raw)
        const rawMaxSeq = data.events.reduce((max, ev) => Math.max(max, ev.seq), 0)
        const buffered = streamEventsByTaskRef.current.get(taskId) ?? []
        const mergedBuf = buffered.length
          ? mergeEventLists(data.events, data.importantEvents, buffered)
          : { events: data.events, importantEvents: data.importantEvents, eventStats: data.eventStats }
        const mergedDetail: TaskDetail = {
          ...data,
          events: mergedBuf.events,
          importantEvents: mergedBuf.importantEvents,
          eventStats: mergedBuf.eventStats,
        }
        setDetail((prev) => {
          if (prev && prev.task.id === taskId && prev.events.length > 0) {
            const withPrev = mergeEventLists(mergedDetail.events, mergedDetail.importantEvents, prev.events)
            return {
              ...mergedDetail,
              events: withPrev.events,
              importantEvents: withPrev.importantEvents,
              eventStats: withPrev.eventStats,
            }
          }
          return mergedDetail
        })
        const cutoff = streamOverflowCutoffByTaskRef.current.get(taskId) ?? 0
        if (cutoff > 0) {
          if (rawMaxSeq >= cutoff) {
            clearOverflowResync(taskId, { clearCutoff: true })
          } else {
            needsOverflowRetry = true
            immediateOverflowRetry = !options?.isOverflowResync
          }
        }
      } catch (err) {
        if (selectedTaskIdRef.current === taskId && (streamOverflowCutoffByTaskRef.current.get(taskId) ?? 0) > 0) {
          needsOverflowRetry = true
        }
        if (selectedTaskIdRef.current !== taskId || loadSeqByTaskRef.current.get(taskId) !== nextSeq) return
        if (!options?.silent) {
          onErrorRef.current(errorMessage(err, (m) => m.errors.loadReview))
        }
      } finally {
        if (activeLoadSeqByTaskRef.current.get(taskId) === nextSeq) {
          activeLoadSeqByTaskRef.current.delete(taskId)
          if (
            needsOverflowRetry &&
            selectedTaskIdRef.current === taskId &&
            (streamOverflowCutoffByTaskRef.current.get(taskId) ?? 0) > 0
          ) {
            scheduleOverflowResync(taskId, { immediate: immediateOverflowRetry })
          }
        }
      }
    },
    [clearOverflowResync, scheduleOverflowResync],
  )
  loadTaskRef.current = loadTask

  useEffect(() => {
    void refreshTasks()
    const timer = window.setInterval(() => void refreshTasks({ silent: true }), TASK_POLL_INTERVAL_MS)
    return () => window.clearInterval(timer)
  }, [refreshTasks])

  useEffect(() => {
    if (!selectedTaskId) return
    void loadTask(selectedTaskId)
  }, [selectedTaskId, loadTask])

  useEffect(() => {
    if (!selectedTaskId) return
    eventSourceRef.current?.close()
    const source = new EventSource(`/api/tasks/${selectedTaskId}/stream`)
    eventSourceRef.current = source
    let hadError = false

    source.onopen = () => {
      if (hadError) {
        hadError = false
        void loadTask(selectedTaskId, { silent: true })
        void refreshTasks({ silent: true })
      }
    }

    source.onmessage = (msg) => {
      const parsed = parseStreamEventPayload(msg.data)
      if (!parsed) {
        void loadTask(selectedTaskId, { silent: true })
        void refreshTasks({ silent: true })
        return
      }
      const prevBuf = streamEventsByTaskRef.current.get(selectedTaskId) ?? []
      if (!prevBuf.some((ev) => ev.seq === parsed.seq || ev.id === parsed.id)) {
        const combined = [...prevBuf, parsed]
        if (combined.length > STREAM_BUFFER_LIMIT) {
          const evicted = combined.slice(0, combined.length - STREAM_BUFFER_LIMIT)
          const evictedMax = evicted.reduce((max, ev) => Math.max(max, ev.seq), 0)
          const prevCutoff = streamOverflowCutoffByTaskRef.current.get(selectedTaskId) ?? 0
          streamOverflowCutoffByTaskRef.current.set(selectedTaskId, Math.max(prevCutoff, evictedMax))
          streamEventsByTaskRef.current.set(selectedTaskId, combined.slice(-STREAM_BUFFER_LIMIT))
        } else {
          streamEventsByTaskRef.current.set(selectedTaskId, combined)
        }
      }
      setDetail((prev) => {
        if (!prev || prev.task.id !== selectedTaskId) return prev
        const merged = mergeStreamEvent(prev.events, prev.importantEvents, parsed)
        if (!merged.changed) return prev
        return {
          ...prev,
          events: merged.events,
          importantEvents: merged.importantEvents,
          eventStats: merged.eventStats,
        }
      })
      if (shouldRefreshTaskOnEvent(parsed)) {
        void loadTask(selectedTaskId, { silent: true })
        void refreshTasks({ silent: true })
      } else if (
        (streamOverflowCutoffByTaskRef.current.get(selectedTaskId) ?? 0) > 0 &&
        !activeLoadSeqByTaskRef.current.has(selectedTaskId)
      ) {
        scheduleOverflowResync(selectedTaskId)
      }
    }

    source.onerror = () => {
      hadError = true
    }

    return () => {
      clearOverflowResync(selectedTaskId)
      source.close()
      if (eventSourceRef.current === source) eventSourceRef.current = null
    }
  }, [selectedTaskId, loadTask, refreshTasks, clearOverflowResync, scheduleOverflowResync])

  useEffect(
    () => () => {
      for (const timer of overflowResyncTimerByTaskRef.current.values()) {
        clearTimeout(timer)
      }
      overflowResyncTimerByTaskRef.current.clear()
    },
    [],
  )

  const prependTask = useCallback((task: Task) => {
    listSeqRef.current += 1
    setTasks((prev) => [task, ...prev.filter((item) => item.id !== task.id)])
    setSelectedTaskId(task.id)
  }, [])

  const removeTask = useCallback(
    (targetId: string) => {
      listSeqRef.current += 1
      clearOverflowResync(targetId, { clearCutoff: true })
      streamEventsByTaskRef.current.delete(targetId)
      setTasks((prev) => prev.filter((item) => item.id !== targetId))
      setDetail((prev) => (prev?.task.id === targetId ? null : prev))
      if (selectedTaskIdRef.current === targetId) {
        setSelectedTaskId(null)
      }
    },
    [clearOverflowResync],
  )

  const activeDetail = detail && detail.task.id === selectedTaskId ? detail : null
  const selectedTask = useMemo(
    () => tasks.find((item) => item.id === selectedTaskId) ?? activeDetail?.task ?? null,
    [tasks, selectedTaskId, activeDetail?.task],
  )

  return {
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
  }
}
