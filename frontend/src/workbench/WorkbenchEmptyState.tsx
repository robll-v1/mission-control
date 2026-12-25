import type { Messages } from '../i18n'
import { PlusIcon, WarningIcon } from './Icons'

type Props = {
  backendsLoaded: boolean
  backendsCount: number
  tasksCount: number
  t: Messages
  onNewReview: () => void
  onOpenSettings: () => void
}

export function WorkbenchEmptyState({
  backendsLoaded,
  backendsCount,
  tasksCount,
  t,
  onNewReview,
  onOpenSettings,
}: Props) {
  return (
    <div className="wb-empty-state">
      {backendsLoaded && backendsCount === 0 ? (
        <div className="wb-card wb-empty-box">
          <WarningIcon size={20} className="wb-warn-text" />
          <h2>{t.workbench.noAgentsTitle}</h2>
          <p className="wb-t2">{t.workbench.noAgentsBody}</p>
          <button type="button" className="wb-btn wb-btn-primary" onClick={onOpenSettings}>
            {t.workbench.openModelSelection}
          </button>
        </div>
      ) : (
        <div className="wb-card wb-empty-box">
          <h2>{tasksCount === 0 ? 'Mission Control' : t.empty.title}</h2>
          <p className="wb-t2">{tasksCount === 0 ? t.workbench.welcomeTagline : t.empty.body}</p>
          <div className="wb-empty-actions">
            <button type="button" className="wb-btn wb-btn-primary" onClick={onNewReview}>
              <PlusIcon size={13} />
              <span>{t.topbar.newReview}</span>
            </button>
            <button type="button" className="wb-btn wb-btn-secondary" onClick={onOpenSettings}>
              {t.workbench.openModelSelection}
            </button>
          </div>
        </div>
      )}
    </div>
  )
}
