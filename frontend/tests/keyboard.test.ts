// Run with: npm test (from frontend/; Node >= 22.18 strips types natively)
import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  isEditableTarget,
  isInteractiveTarget,
  matchWorkbenchShortcut,
  reconcileFocusedFinding,
  stepFindingFocus,
  type EventTargetLike,
  type ShortcutContext,
} from '../src/workbench/keyboard.ts'

const ACTIVE_CONTEXT: ShortcutContext = {
  hasOpenOverlay: false,
  shortcutHelpOpen: false,
  inSettings: false,
  findingsViewActive: true,
  visibleFindingCount: 3,
  hasFocusedFinding: true,
  canTriageFocusedFinding: true,
  hasActiveSearch: false,
}

test('isEditableTarget detects form controls, contenteditable nodes, and editable ancestors', () => {
  assert.equal(isEditableTarget({ tagName: 'INPUT' }), true)
  assert.equal(isEditableTarget({ tagName: 'textarea' }), true)
  assert.equal(isEditableTarget({ tagName: 'SELECT' }), true)
  assert.equal(isEditableTarget({ tagName: 'DIV', isContentEditable: true }), true)
  assert.equal(isEditableTarget({ tagName: 'DIV', getAttribute: () => '' }), true)
  assert.equal(isEditableTarget({ tagName: 'DIV', getAttribute: () => 'true' }), true)
  assert.equal(isEditableTarget({ tagName: 'DIV', getAttribute: () => 'plaintext-only' }), true)
  assert.equal(isEditableTarget({ tagName: 'DIV', getAttribute: () => 'false' }), false)
  assert.equal(
    isEditableTarget({ tagName: 'SPAN', closest: () => ({ tagName: 'DIV' }) }),
    true,
  )
  assert.equal(isEditableTarget({ tagName: 'DIV' }), false)
  assert.equal(isEditableTarget({ tagName: 'BODY' }), false)
  assert.equal(isEditableTarget(null), false)
  assert.equal(isEditableTarget(undefined), false)
})

test('isInteractiveTarget distinguishes native interactive controls from containers', () => {
  assert.equal(isInteractiveTarget({ tagName: 'BUTTON' }), true)
  assert.equal(isInteractiveTarget({ tagName: 'a' }), true)
  assert.equal(isInteractiveTarget({ tagName: 'SUMMARY' }), true)
  assert.equal(isInteractiveTarget({ tagName: 'DIV', getAttribute: () => 'button' }), true)
  assert.equal(isInteractiveTarget({ tagName: 'SPAN', getAttribute: () => 'tab' }), true)
  assert.equal(isInteractiveTarget({ tagName: 'DIV' }), false)
  assert.equal(isInteractiveTarget(null), false)
})

test('matchWorkbenchShortcut stays strictly inert in inputs, editable regions, IME, and with modifiers', () => {
  const editableTargets: EventTargetLike[] = [
    { tagName: 'INPUT' },
    { tagName: 'TEXTAREA' },
    { tagName: 'SELECT' },
    { tagName: 'DIV', isContentEditable: true },
    { tagName: 'SPAN', getAttribute: () => 'true' },
    { tagName: 'SPAN', closest: () => ({}) },
  ]
  const keys = ['j', 'k', 'o', 'Enter', 'r', 'd', '/', '?', 'Escape']

  for (const target of editableTargets) {
    for (const key of keys) {
      assert.equal(
        matchWorkbenchShortcut({ key, target }, ACTIVE_CONTEXT),
        null,
        `expected ${key} to be inert in ${target?.tagName}`,
      )
    }
  }

  for (const key of keys) {
    assert.equal(matchWorkbenchShortcut({ key, metaKey: true }, ACTIVE_CONTEXT), null)
    assert.equal(matchWorkbenchShortcut({ key, ctrlKey: true }, ACTIVE_CONTEXT), null)
    assert.equal(matchWorkbenchShortcut({ key, altKey: true }, ACTIVE_CONTEXT), null)
    assert.equal(matchWorkbenchShortcut({ key, isComposing: true }, ACTIVE_CONTEXT), null)
    assert.equal(matchWorkbenchShortcut({ key, keyCode: 229 }, ACTIVE_CONTEXT), null)
    assert.equal(matchWorkbenchShortcut({ key, defaultPrevented: true }, ACTIVE_CONTEXT), null)
  }
  assert.equal(matchWorkbenchShortcut({ key: 'Process' }, ACTIVE_CONTEXT), null)
})

test('matchWorkbenchShortcut maps navigation, expand, triage, search, help, and Escape accurately', () => {
  assert.equal(matchWorkbenchShortcut({ key: 'j' }, ACTIVE_CONTEXT), 'focus_next_finding')
  assert.equal(matchWorkbenchShortcut({ key: 'k' }, ACTIVE_CONTEXT), 'focus_prev_finding')
  assert.equal(matchWorkbenchShortcut({ key: 'o' }, ACTIVE_CONTEXT), 'toggle_finding_expand')
  assert.equal(matchWorkbenchShortcut({ key: 'Enter' }, ACTIVE_CONTEXT), 'toggle_finding_expand')
  assert.equal(matchWorkbenchShortcut({ key: 'r' }, ACTIVE_CONTEXT), 'resolve_focused_finding')
  assert.equal(matchWorkbenchShortcut({ key: 'd' }, ACTIVE_CONTEXT), 'dismiss_focused_finding')
  assert.equal(matchWorkbenchShortcut({ key: '/' }, ACTIVE_CONTEXT), 'focus_search')
  assert.equal(matchWorkbenchShortcut({ key: '/', shiftKey: true }, ACTIVE_CONTEXT), 'focus_search')
  assert.equal(matchWorkbenchShortcut({ key: '?', shiftKey: true }, ACTIVE_CONTEXT), 'toggle_shortcut_help')

  // Shift blocks single-letter actions
  assert.equal(matchWorkbenchShortcut({ key: 'j', shiftKey: true }, ACTIVE_CONTEXT), null)
  assert.equal(matchWorkbenchShortcut({ key: 'r', shiftKey: true }, ACTIVE_CONTEXT), null)
  assert.equal(matchWorkbenchShortcut({ key: 'd', shiftKey: true }, ACTIVE_CONTEXT), null)

  // Enter does not hijack focused buttons or links
  assert.equal(
    matchWorkbenchShortcut({ key: 'Enter', target: { tagName: 'BUTTON' } }, ACTIVE_CONTEXT),
    null,
  )
  assert.equal(
    matchWorkbenchShortcut({ key: 'Enter', target: { tagName: 'A' } }, ACTIVE_CONTEXT),
    null,
  )

  // Resolve/Dismiss require an actively focused and triageable finding
  const unfocused: ShortcutContext = { ...ACTIVE_CONTEXT, hasFocusedFinding: false }
  assert.equal(matchWorkbenchShortcut({ key: 'r' }, unfocused), null)
  assert.equal(matchWorkbenchShortcut({ key: 'd' }, unfocused), null)
  assert.equal(matchWorkbenchShortcut({ key: 'o' }, unfocused), null)
  assert.equal(matchWorkbenchShortcut({ key: 'Enter' }, unfocused), null)
  assert.equal(matchWorkbenchShortcut({ key: 'j' }, unfocused), 'focus_next_finding')

  const closedFocused: ShortcutContext = { ...ACTIVE_CONTEXT, canTriageFocusedFinding: false }
  assert.equal(matchWorkbenchShortcut({ key: 'r' }, closedFocused), null)
  assert.equal(matchWorkbenchShortcut({ key: 'd' }, closedFocused), null)
  assert.equal(matchWorkbenchShortcut({ key: 'o' }, closedFocused), 'toggle_finding_expand')

  // Empty finding list still allows '/' search and '?' help, disables j/k
  const emptyList: ShortcutContext = {
    ...ACTIVE_CONTEXT,
    visibleFindingCount: 0,
    hasFocusedFinding: false,
    canTriageFocusedFinding: false,
  }
  assert.equal(matchWorkbenchShortcut({ key: 'j' }, emptyList), null)
  assert.equal(matchWorkbenchShortcut({ key: 'k' }, emptyList), null)
  assert.equal(matchWorkbenchShortcut({ key: '/' }, emptyList), 'focus_search')
  assert.equal(matchWorkbenchShortcut({ key: '?', shiftKey: true }, emptyList), 'toggle_shortcut_help')
})

test('matchWorkbenchShortcut enforces Escape priority and overlay isolation', () => {
  // Overlay open blocks triage/search; Escape closes overlay
  const modalOpen: ShortcutContext = {
    ...ACTIVE_CONTEXT,
    hasOpenOverlay: true,
    hasActiveSearch: true,
  }
  assert.equal(matchWorkbenchShortcut({ key: 'j' }, modalOpen), null)
  assert.equal(matchWorkbenchShortcut({ key: '/' }, modalOpen), null)
  assert.equal(matchWorkbenchShortcut({ key: '?', shiftKey: true }, modalOpen), null)
  assert.equal(matchWorkbenchShortcut({ key: 'Escape' }, modalOpen), 'close_overlay')

  // When ShortcutHelpModal specifically is open, '?' toggles it closed
  const helpOpen: ShortcutContext = { ...modalOpen, shortcutHelpOpen: true }
  assert.equal(matchWorkbenchShortcut({ key: '?', shiftKey: true }, helpOpen), 'toggle_shortcut_help')
  assert.equal(matchWorkbenchShortcut({ key: 'Escape' }, helpOpen), 'close_overlay')

  // Without overlay: Escape clears search first, then clears focus
  assert.equal(
    matchWorkbenchShortcut({ key: 'Escape' }, { ...ACTIVE_CONTEXT, hasActiveSearch: true }),
    'clear_search',
  )
  assert.equal(
    matchWorkbenchShortcut({ key: 'Escape' }, { ...ACTIVE_CONTEXT, hasActiveSearch: false }),
    'clear_focus',
  )
  assert.equal(
    matchWorkbenchShortcut(
      { key: 'Escape' },
      { ...ACTIVE_CONTEXT, hasActiveSearch: false, hasFocusedFinding: false },
    ),
    null,
  )

  // Settings view disables finding navigation but still allows '?' help
  const inSettings: ShortcutContext = {
    ...ACTIVE_CONTEXT,
    inSettings: true,
    findingsViewActive: false,
  }
  assert.equal(matchWorkbenchShortcut({ key: 'j' }, inSettings), null)
  assert.equal(matchWorkbenchShortcut({ key: '/' }, inSettings), null)
  assert.equal(matchWorkbenchShortcut({ key: '?', shiftKey: true }, inSettings), 'toggle_shortcut_help')
})

test('stepFindingFocus moves cleanly through visible IDs and clamps at edges', () => {
  const ids = ['f1', 'f2', 'f3']
  assert.equal(stepFindingFocus([], null, 'next'), null)
  assert.equal(stepFindingFocus(ids, null, 'next'), 'f1')
  assert.equal(stepFindingFocus(ids, null, 'prev'), 'f3')
  assert.equal(stepFindingFocus(ids, 'missing', 'next'), 'f1')
  assert.equal(stepFindingFocus(ids, 'f1', 'next'), 'f2')
  assert.equal(stepFindingFocus(ids, 'f3', 'next'), 'f3')
  assert.equal(stepFindingFocus(ids, 'f2', 'prev'), 'f1')
  assert.equal(stepFindingFocus(ids, 'f1', 'prev'), 'f1')
})

test('reconcileFocusedFinding advances focus smoothly after triaging an item out of the list', () => {
  assert.equal(reconcileFocusedFinding(['f1', 'f2'], 'f2', ['f1', 'f2']), 'f2')
  // f2 resolved -> focus advances to f3 (which moved into index 1)
  assert.equal(reconcileFocusedFinding(['f1', 'f3'], 'f2', ['f1', 'f2', 'f3']), 'f3')
  // Last item f3 resolved -> focus moves to new last item f2
  assert.equal(reconcileFocusedFinding(['f1', 'f2'], 'f3', ['f1', 'f2', 'f3']), 'f2')
  // List emptied -> focus clears
  assert.equal(reconcileFocusedFinding([], 'f1', ['f1']), null)
  // Unrelated list (e.g. task switch) -> focus clears rather than jumping randomly
  assert.equal(reconcileFocusedFinding(['g1', 'g2'], 'f1', ['g1', 'g2']), null)
  assert.equal(reconcileFocusedFinding(['f1'], null, ['f1']), null)
})
