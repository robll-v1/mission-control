/**
 * Pure keyboard shortcut matching and finding-focus stepping for the Workbench.
 *
 * Imports nothing and touches no browser globals so `node --test` runs it directly.
 */

export type EventTargetLike = {
  tagName?: string | null
  isContentEditable?: boolean
  getAttribute?: (name: string) => string | null
  closest?: (selector: string) => unknown
} | null

export type KeyboardEventLike = {
  key: string
  keyCode?: number
  metaKey?: boolean
  ctrlKey?: boolean
  altKey?: boolean
  shiftKey?: boolean
  isComposing?: boolean
  defaultPrevented?: boolean
  target?: EventTargetLike
}

export type ShortcutAction =
  | 'focus_next_finding'
  | 'focus_prev_finding'
  | 'toggle_finding_expand'
  | 'resolve_focused_finding'
  | 'dismiss_focused_finding'
  | 'focus_search'
  | 'toggle_shortcut_help'
  | 'close_overlay'
  | 'clear_search'
  | 'clear_focus'

export type ShortcutContext = {
  hasOpenOverlay: boolean
  shortcutHelpOpen: boolean
  inSettings: boolean
  findingsViewActive: boolean
  visibleFindingCount: number
  hasFocusedFinding: boolean
  canTriageFocusedFinding: boolean
  hasActiveSearch: boolean
}

const EDITABLE_TAGS = new Set(['INPUT', 'TEXTAREA', 'SELECT'])
const INTERACTIVE_TAGS = new Set(['BUTTON', 'A', 'SUMMARY'])
const INTERACTIVE_ROLES = new Set(['button', 'link', 'tab', 'menuitem'])
const EDITABLE_SELECTOR =
  'input, textarea, select, [contenteditable=""], [contenteditable="true"], [contenteditable="plaintext-only"]'

function isTruthyContentEditable(attr: string | null | undefined): boolean {
  if (attr === null || attr === undefined) return false
  const lower = attr.toLowerCase()
  return lower === '' || lower === 'true' || lower === 'plaintext-only'
}

/**
 * Returns true whenever keyboard focus sits inside a text/form control or
 * contenteditable region, so single-key shortcuts stay strictly inert.
 */
export function isEditableTarget(target: EventTargetLike | undefined): boolean {
  if (!target) return false
  const tag = (target.tagName ?? '').toUpperCase()
  if (EDITABLE_TAGS.has(tag)) return true
  if (target.isContentEditable) return true
  if (isTruthyContentEditable(target.getAttribute?.('contenteditable'))) return true
  if (typeof target.closest === 'function' && target.closest(EDITABLE_SELECTOR)) {
    return true
  }
  return false
}

/**
 * Returns true when the event target is a native interactive control (button,
 * link, tab, summary) so pressing Enter activates that control instead of being
 * hijacked by the card toggle shortcut.
 */
export function isInteractiveTarget(target: EventTargetLike | undefined): boolean {
  if (!target) return false
  const tag = (target.tagName ?? '').toUpperCase()
  if (INTERACTIVE_TAGS.has(tag)) return true
  const role = (target.getAttribute?.('role') ?? '').toLowerCase()
  if (INTERACTIVE_ROLES.has(role)) return true
  return false
}

export function matchWorkbenchShortcut(
  event: KeyboardEventLike,
  context: ShortcutContext,
): ShortcutAction | null {
  if (event.defaultPrevented || event.isComposing || event.key === 'Process' || event.keyCode === 229) {
    return null
  }
  if (event.metaKey || event.ctrlKey || event.altKey) return null
  if (isEditableTarget(event.target)) return null

  const { key } = event

  if (key === 'Escape' && !event.shiftKey) {
    if (context.hasOpenOverlay) return 'close_overlay'
    if (context.findingsViewActive && context.hasActiveSearch) return 'clear_search'
    if (context.findingsViewActive && context.hasFocusedFinding) return 'clear_focus'
    return null
  }

  if (key === '?') {
    if (context.shortcutHelpOpen) return 'toggle_shortcut_help'
    if (!context.hasOpenOverlay) return 'toggle_shortcut_help'
    return null
  }

  if (context.hasOpenOverlay || context.inSettings || !context.findingsViewActive) {
    return null
  }

  if (key === '/') {
    return 'focus_search'
  }

  if (event.shiftKey) return null

  if (key === 'j') {
    return context.visibleFindingCount > 0 ? 'focus_next_finding' : null
  }

  if (key === 'k') {
    return context.visibleFindingCount > 0 ? 'focus_prev_finding' : null
  }

  if (key === 'o') {
    return context.hasFocusedFinding ? 'toggle_finding_expand' : null
  }

  if (key === 'Enter') {
    if (!context.hasFocusedFinding || isInteractiveTarget(event.target)) return null
    return 'toggle_finding_expand'
  }

  if (key === 'r') {
    return context.hasFocusedFinding && context.canTriageFocusedFinding
      ? 'resolve_focused_finding'
      : null
  }

  if (key === 'd') {
    return context.hasFocusedFinding && context.canTriageFocusedFinding
      ? 'dismiss_focused_finding'
      : null
  }

  return null
}

/**
 * Moves active finding focus one step down (`next`) or up (`prev`) through the
 * currently visible finding IDs. Starts at the first/last item when unfocused.
 */
export function stepFindingFocus(
  visibleIds: readonly string[],
  currentId: string | null,
  direction: 'next' | 'prev',
): string | null {
  if (visibleIds.length === 0) return null
  if (!currentId) {
    return direction === 'next' ? visibleIds[0] : visibleIds[visibleIds.length - 1]
  }
  const idx = visibleIds.indexOf(currentId)
  if (idx === -1) {
    return direction === 'next' ? visibleIds[0] : visibleIds[visibleIds.length - 1]
  }
  if (direction === 'next') {
    return visibleIds[Math.min(idx + 1, visibleIds.length - 1)]
  }
  return visibleIds[Math.max(idx - 1, 0)]
}

/**
 * Keeps keyboard triage focus steady when a focused finding disappears from the
 * visible list (for example after resolving or dismissing it on the Open tab)
 * by advancing to the finding now occupying the same slot.
 */
export function reconcileFocusedFinding(
  visibleIds: readonly string[],
  currentId: string | null,
  previousIds: readonly string[],
): string | null {
  if (!currentId) return null
  if (visibleIds.includes(currentId)) return currentId
  if (visibleIds.length === 0) return null
  const prevIdx = previousIds.indexOf(currentId)
  if (prevIdx === -1) return null
  return visibleIds[Math.min(prevIdx, visibleIds.length - 1)]
}
