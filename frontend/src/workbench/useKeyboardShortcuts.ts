import { useEffect, useRef } from 'react'
import {
  matchWorkbenchShortcut,
  type EventTargetLike,
  type ShortcutAction,
  type ShortcutContext,
} from './keyboard'

/**
 * Binds global Workbench keyboard shortcuts using a single stable window
 * keydown listener that delegates to the pure `matchWorkbenchShortcut` matcher.
 */
export function useKeyboardShortcuts(
  context: ShortcutContext,
  onAction: (action: ShortcutAction) => boolean | void,
): void {
  const latestRef = useRef({ context, onAction })
  latestRef.current = { context, onAction }

  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      const target = (event.target as EventTargetLike) ?? null
      const action = matchWorkbenchShortcut(
        {
          key: event.key,
          keyCode: event.keyCode,
          metaKey: event.metaKey,
          ctrlKey: event.ctrlKey,
          altKey: event.altKey,
          shiftKey: event.shiftKey,
          isComposing: event.isComposing,
          defaultPrevented: event.defaultPrevented,
          target,
        },
        latestRef.current.context,
      )
      if (!action) return
      const handled = latestRef.current.onAction(action)
      if (handled !== false) {
        event.preventDefault()
      }
    }

    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [])
}
