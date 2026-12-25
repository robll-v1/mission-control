import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  computeFindingCounts,
  computeSeverityCounts,
  defaultFindingExpanded,
  filterFindings,
  filterFindingsWithQuery,
  isClosedFinding,
  matchesFindingQuery,
  type FindingAction,
  type FindingCounts,
  type FindingFilter,
  type TrackedFinding,
} from '../findings'
import { reconcileFocusedFinding, stepFindingFocus, type ShortcutAction } from './keyboard'
import { useKeyboardShortcuts } from './useKeyboardShortcuts'

type Params = {
  selectedTaskId: string | null
  trackedFindings: TrackedFinding[]
  serverFindingCounts?: FindingCounts
  updatingFindingIds: string[]
  findingsViewActive: boolean
  inSettings: boolean
  hasOpenOverlay: boolean
  shortcutHelpOpen: boolean
  onUpdateFinding: (findingId: string, action: FindingAction) => void
  onToggleShortcutHelp: () => void
  onCloseOverlay: () => boolean | void
}

/**
 * Manages findings status/severity/search filtering, card expand overrides,
 * keyboard focus tracking, and Workbench triage shortcuts.
 */
export function useFindingsTriage({
  selectedTaskId,
  trackedFindings,
  serverFindingCounts,
  updatingFindingIds,
  findingsViewActive,
  inSettings,
  hasOpenOverlay,
  shortcutHelpOpen,
  onUpdateFinding,
  onToggleShortcutHelp,
  onCloseOverlay,
}: Params) {
  const [findingFilter, setFindingFilter] = useState<FindingFilter>('open')
  const [severityFilter, setSeverityFilter] = useState('')
  const [findingSearch, setFindingSearch] = useState('')
  const [focusedFindingId, setFocusedFindingId] = useState<string | null>(null)
  const [expandedOverrides, setExpandedOverrides] = useState<Record<string, boolean>>({})

  const searchInputRef = useRef<HTMLInputElement | null>(null)
  const prevVisibleIdsRef = useRef<string[]>([])

  useEffect(() => {
    if (!selectedTaskId) return
    setFindingFilter('open')
    setSeverityFilter('')
    setFindingSearch('')
    setFocusedFindingId(null)
    setExpandedOverrides({})
    prevVisibleIdsRef.current = []
  }, [selectedTaskId])

  const findingCounts = serverFindingCounts ?? computeFindingCounts(trackedFindings)

  const searchScopedFindings = useMemo(() => {
    const byStatus = filterFindings(trackedFindings, findingFilter)
    return findingSearch.trim() ? byStatus.filter((f) => matchesFindingQuery(f, findingSearch)) : byStatus
  }, [trackedFindings, findingFilter, findingSearch])

  const severityCounts = useMemo(
    () => computeSeverityCounts(searchScopedFindings),
    [searchScopedFindings],
  )

  const visibleFindings = useMemo(
    () =>
      filterFindingsWithQuery(trackedFindings, {
        status: findingFilter,
        severity: severityFilter,
        query: findingSearch,
      }),
    [trackedFindings, findingFilter, severityFilter, findingSearch],
  )

  const visibleFindingIds = useMemo(() => visibleFindings.map((f) => f.id), [visibleFindings])

  useEffect(() => {
    setFocusedFindingId((curr) => reconcileFocusedFinding(visibleFindingIds, curr, prevVisibleIdsRef.current))
    prevVisibleIdsRef.current = visibleFindingIds
  }, [visibleFindingIds])

  const focusedFinding = useMemo(
    () => visibleFindings.find((f) => f.id === focusedFindingId) ?? null,
    [visibleFindings, focusedFindingId],
  )

  const canTriageFocusedFinding = Boolean(
    focusedFinding &&
      !isClosedFinding(focusedFinding.status) &&
      !updatingFindingIds.includes(focusedFinding.id),
  )

  const toggleFindingExpand = useCallback(
    (findingId: string) => {
      const target = trackedFindings.find((f) => f.id === findingId)
      if (!target) return
      setExpandedOverrides((prev) => {
        const current = prev[findingId] ?? defaultFindingExpanded(target.status)
        return { ...prev, [findingId]: !current }
      })
    },
    [trackedFindings],
  )

  const changeFindingFilter = (next: FindingFilter) => {
    prevVisibleIdsRef.current = []
    setFocusedFindingId(null)
    setFindingFilter(next)
  }

  const changeSeverityFilter = (next: string) => {
    prevVisibleIdsRef.current = []
    setFocusedFindingId(null)
    setSeverityFilter(next)
  }

  const clearFilters = () => {
    setFindingSearch('')
    changeSeverityFilter('')
  }

  const focusFirstFinding = () => {
    if (visibleFindingIds.length > 0) setFocusedFindingId(visibleFindingIds[0])
  }

  const handleShortcutAction = useCallback(
    (action: ShortcutAction): boolean | void => {
      switch (action) {
        case 'focus_next_finding':
          setFocusedFindingId((curr) => stepFindingFocus(visibleFindingIds, curr, 'next'))
          return
        case 'focus_prev_finding':
          setFocusedFindingId((curr) => stepFindingFocus(visibleFindingIds, curr, 'prev'))
          return
        case 'toggle_finding_expand':
          if (focusedFinding) toggleFindingExpand(focusedFinding.id)
          return
        case 'resolve_focused_finding':
          if (focusedFinding && canTriageFocusedFinding) onUpdateFinding(focusedFinding.id, 'resolve')
          return
        case 'dismiss_focused_finding':
          if (focusedFinding && canTriageFocusedFinding) onUpdateFinding(focusedFinding.id, 'dismiss')
          return
        case 'focus_search':
          searchInputRef.current?.focus()
          searchInputRef.current?.select()
          return
        case 'toggle_shortcut_help':
          onToggleShortcutHelp()
          return
        case 'close_overlay':
          return onCloseOverlay()
        case 'clear_search':
          setFindingSearch('')
          return
        case 'clear_focus':
          setFocusedFindingId(null)
          return
      }
    },
    [
      visibleFindingIds,
      focusedFinding,
      canTriageFocusedFinding,
      toggleFindingExpand,
      onUpdateFinding,
      onToggleShortcutHelp,
      onCloseOverlay,
    ],
  )

  useKeyboardShortcuts(
    {
      hasOpenOverlay,
      shortcutHelpOpen,
      inSettings,
      findingsViewActive,
      visibleFindingCount: visibleFindings.length,
      hasFocusedFinding: Boolean(focusedFinding),
      canTriageFocusedFinding,
      hasActiveSearch: Boolean(findingSearch.trim()),
    },
    handleShortcutAction,
  )

  return {
    findingFilter,
    severityFilter,
    findingSearch,
    focusedFindingId,
    expandedOverrides,
    searchInputRef,
    findingCounts,
    severityCounts,
    visibleFindings,
    changeFindingFilter,
    changeSeverityFilter,
    setFindingSearch,
    clearFilters,
    focusFirstFinding,
    setFocusedFindingId,
    toggleFindingExpand,
  }
}
