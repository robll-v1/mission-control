import type { Messages } from '../i18n'
import { CloseIcon, TrashIcon } from './Icons'

type Props = {
  open: boolean
  taskTitle: string
  deleting: boolean
  t: Messages
  onClose: () => void
  onConfirm: () => void
}

export function DeleteReviewModal({ open, taskTitle, deleting, t, onClose, onConfirm }: Props) {
  if (!open) return null

  return (
    <div
      className="wb-backdrop"
      role="presentation"
      onClick={(e) => {
        if (e.target === e.currentTarget && !deleting) onClose()
      }}
    >
      <div
        className="wb-modal wb-modal-sm"
        role="dialog"
        aria-modal="true"
        aria-labelledby="wb-delete-modal-title"
      >
        <div className="wb-modal-header">
          <h2 id="wb-delete-modal-title">{t.workbench.deleteModalTitle}</h2>
          <button
            type="button"
            className="wb-icon-btn"
            aria-label={t.common.cancel}
            disabled={deleting}
            onClick={onClose}
          >
            <CloseIcon size={15} />
          </button>
        </div>

        <div className="wb-modal-body">
          <p className="wb-modal-copy">{t.workbench.deleteModalBody(taskTitle)}</p>
        </div>

        <div className="wb-modal-footer">
          <span />
          <div className="wb-modal-footer-actions">
            <button
              type="button"
              className="wb-btn wb-btn-secondary"
              disabled={deleting}
              onClick={onClose}
            >
              {t.common.cancel}
            </button>
            <button
              type="button"
              className="wb-btn wb-btn-danger"
              disabled={deleting}
              onClick={onConfirm}
            >
              <TrashIcon size={13} />
              <span>{deleting ? t.workbench.deletingReview : t.workbench.confirmDelete}</span>
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}
