import { messages, otherLanguage, type Language, type Messages } from '../i18n'
import { repoBasename } from './api'
import { BrandMarkIcon, MenuIcon, PlusIcon, SlidersIcon } from './Icons'

type Props = {
  language: Language
  showSettings: boolean
  recentRepos: string[]
  repoFilter: string
  t: Messages
  onToggleMobileNav: () => void
  onBrandClick: () => void
  onChangeRepoFilter: (repo: string) => void
  onChooseLanguage: (next: Language) => void
  onToggleSettings: () => void
  onNewReview: () => void
}

export function WorkbenchTopbar({
  language,
  showSettings,
  recentRepos,
  repoFilter,
  t,
  onToggleMobileNav,
  onBrandClick,
  onChangeRepoFilter,
  onChooseLanguage,
  onToggleSettings,
  onNewReview,
}: Props) {
  const languageOffer = otherLanguage(language)

  return (
    <header className="wb-topbar">
      <div className="wb-topbar-left">
        {!showSettings && (
          <button
            type="button"
            className="wb-icon-btn wb-mobile-only"
            aria-label={t.topbar.toggleReviewList}
            onClick={onToggleMobileNav}
          >
            <MenuIcon />
          </button>
        )}
        <button type="button" className="wb-brand" onClick={onBrandClick}>
          <BrandMarkIcon />
          <span className="wb-brand-name">Mission Control</span>
        </button>

        {!showSettings && recentRepos.length > 0 && (
          <select
            aria-label={t.detail.repository}
            className="wb-select wb-select-xs wb-repo-switcher"
            value={repoFilter}
            onChange={(e) => onChangeRepoFilter(e.target.value)}
          >
            <option value="">{t.workbench.allRepos}</option>
            {recentRepos.map((repo) => (
              <option key={repo} value={repo}>
                {repoBasename(repo)}
              </option>
            ))}
          </select>
        )}
      </div>

      <div className="wb-topbar-right">
        <button
          type="button"
          className="wb-btn wb-btn-ghost wb-btn-sm"
          title={messages[languageOffer.code].topbar.switchToThisLanguage}
          onClick={() => onChooseLanguage(languageOffer.code)}
        >
          {languageOffer.label}
        </button>
        <button
          type="button"
          className="wb-btn wb-btn-secondary wb-btn-sm"
          onClick={onToggleSettings}
        >
          <SlidersIcon size={14} />
          <span className="wb-hide-xs">{t.topbar.modelSelection}</span>
        </button>
        <button
          type="button"
          className="wb-btn wb-btn-primary wb-btn-sm"
          onClick={onNewReview}
        >
          <PlusIcon size={13} />
          <span>{t.topbar.newReview}</span>
        </button>
      </div>
    </header>
  )
}
