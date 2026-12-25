import { useCallback, useEffect, useRef, useState } from 'react'
import {
  createRunDraft,
  mergeEffectiveIntoDraft,
  type BackendCapability,
  type EffectiveSettingsResponse,
  type RunDraft,
  type SavedConfig,
} from '../runSettings'
import { api } from './api'
import type { ReviewRound, Task } from './types'

type Params = {
  selectedTask: Task | null
  latestRound: ReviewRound | undefined
  showSettings: boolean
}

/**
 * Loads detected agent capabilities, saved global config, and per-task effective
 * settings, keeping the Run Round draft synchronized without clobbering user edits.
 */
export function useConfigAndRunDraft({ selectedTask, latestRound, showSettings }: Params) {
  const [backends, setBackends] = useState<BackendCapability[]>([])
  const [backendsLoaded, setBackendsLoaded] = useState(false)
  const [savedConfig, setSavedConfig] = useState<SavedConfig | null>(null)
  const [taskEffective, setTaskEffective] = useState<{
    taskId: string
    data: EffectiveSettingsResponse
  } | null>(null)
  const [runDraft, setRunDraft] = useState<RunDraft>(() => createRunDraft(null, undefined, null))
  const [focusOverride, setFocusOverride] = useState('')
  const configSeqRef = useRef(0)

  const loadConfigMeta = useCallback(async () => {
    const seq = ++configSeqRef.current
    try {
      const [detectRes, currentRes] = await Promise.allSettled([
        api<{ backends: BackendCapability[] }>('/api/config/detect'),
        api<{ config: SavedConfig }>('/api/config/current'),
      ])
      if (configSeqRef.current !== seq) return
      if (detectRes.status === 'fulfilled') setBackends(detectRes.value.backends || [])
      if (currentRes.status === 'fulfilled') setSavedConfig(currentRes.value.config)
    } finally {
      if (configSeqRef.current === seq) setBackendsLoaded(true)
    }
  }, [])

  useEffect(() => {
    if (!showSettings) void loadConfigMeta()
  }, [showSettings, loadConfigMeta])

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
  }, [selectedTask?.id, latestRound?.id])

  useEffect(() => {
    if (!selectedTask) return
    setRunDraft((prev) =>
      mergeEffectiveIntoDraft(prev, selectedTask, latestRound, savedConfig, activeTaskEffective, backends),
    )
  }, [activeTaskEffective, savedConfig, backends, selectedTask?.id, latestRound?.id])

  return {
    backends,
    backendsLoaded,
    savedConfig,
    setSavedConfig,
    runDraft,
    setRunDraft,
    focusOverride,
    setFocusOverride,
  }
}
