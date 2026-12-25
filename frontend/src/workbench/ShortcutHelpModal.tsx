import type { Messages } from '../i18n'
import { CloseIcon, KeyboardIcon } from './Icons'

type Props = {
  open: boolean
  t: Messages
  onClose: () => void
}

type ShortcutRow = {
  keys: readonly string[]
  label: string
}

function ShortcutList({ heading, rows }: { heading: string; rows: readonly ShortcutRow[] }) {
  return (
    <div className="wb-shortcut-group">
      <div className="wb-cap">{heading}</div>
      <div className="wb-shortcut-list">
        {rows.map((row) => (
          <div key={row.label} className="wb-shortcut-row">
            <span className="wb-shortcut-desc">{row.label}</span>
            <span className="wb-shortcut-keys">
              {row.keys.map((key, idx) => (
                <span key={key} className="wb-shortcut-key-item">
                  {idx > 0 && <span className="wb-t3 wb-xs">/</span>}
                  <kbd className="wb-kbd">{key}</kbd>
                </span>
              ))}
            </span>
          </div>
        ))}
      </div>
    </div>
  )
}

export function ShortcutHelpModal({ open, t, onClose }: Props) {
  if (!open) return null

  const triageRows: ShortcutRow[] = [
    { keys: ['j'], label: t.workbench.shortcutNextFinding },
    { keys: ['k'], label: t.workbench.shortcutPrevFinding },
    { keys: ['Enter', 'o'], label: t.workbench.shortcutToggleExpand },
    { keys: ['r'], label: t.workbench.shortcutResolve },
    { keys: ['d'], label: t.workbench.shortcutDismiss },
    { keys: ['/'], label: t.workbench.shortcutSearch },
  ]

  const generalRows: ShortcutRow[] = [
    { keys: ['?'], label: t.workbench.shortcutHelp },
    { keys: ['Esc'], label: t.workbench.shortcutEscape },
  ]

  return (
    <div
      className="wb-backdrop"
      role="presentation"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div
        className="wb-modal wb-modal-sm"
        role="dialog"
        aria-modal="true"
        aria-labelledby="wb-shortcuts-modal-title"
      >
        <div className="wb-modal-header">
          <div className="wb-shortcut-title-row">
            <KeyboardIcon size={16} className="wb-t2" />
            <h2 id="wb-shortcuts-modal-title">{t.workbench.shortcutsTitle}</h2>
          </div>
          <button
            type="button"
            className="wb-icon-btn"
            aria-label={t.common.dismiss}
            onClick={onClose}
          >
            <CloseIcon size={15} />
          </button>
        </div>

        <div className="wb-modal-body wb-shortcut-body">
          <ShortcutList heading={t.workbench.shortcutsSectionTriage} rows={triageRows} />
          <ShortcutList heading={t.workbench.shortcutsSectionGeneral} rows={generalRows} />
          <p className="wb-xs wb-t3 wb-shortcut-note">{t.workbench.shortcutsInputNote}</p>
        </div>
      </div>
    </div>
  )
}
