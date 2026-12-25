import { labelFor, type Messages } from '../i18n'
import { formatRoundSettingsLabel, type BackendCapability } from '../runSettings'
import { formatElapsed } from './api'
import type { ReviewRound } from './types'

type Props = {
  rounds: ReviewRound[]
  latestRoundId?: string
  backends: BackendCapability[]
  t: Messages
}

export function RoundsStrip({ rounds, latestRoundId, backends, t }: Props) {
  if (rounds.length === 0) return null

  return (
    <div className="wb-rounds-strip" aria-label={t.detail.rounds}>
      {rounds.map((round) => {
        const v = round.review_result?.verdict
        const tone =
          round.status === 'running'
            ? 'accent'
            : round.status === 'aborted'
              ? 'neutral'
              : v === 'clear'
                ? 'ok'
                : v === 'concerns'
                  ? 'warn'
                  : v === 'failed' || round.status === 'failed'
                    ? 'error'
                    : 'neutral'
        const label =
          round.status === 'aborted'
            ? t.status.aborted
            : v
              ? labelFor(t.verdict, v)
              : labelFor(t.status, round.status)
        const dur = round.ended_at ? formatElapsed(round.ended_at - round.started_at) : null
        return (
          <div key={round.id} className={`wb-round-card ${round.id === latestRoundId ? 'latest' : ''}`}>
            <div className="wb-round-card-top">
              <span className="wb-b wb-sm">{t.rounds.title(round.round_index)}</span>
              <span className={`wb-status-pill wb-tone-${tone}`}>{label}</span>
            </div>
            <div className="wb-xs wb-t2 wb-mono wb-truncate">
              {formatRoundSettingsLabel(round, backends, {
                cliDefault: t.settings.agentDefault,
                modelDefault: t.settings.modelDefault,
              })}
            </div>
            <div className="wb-round-card-foot wb-xs wb-t3">
              <span>{t.counts.findings(round.review_result?.finding_count ?? 0)}</span>
              {dur && <span>{dur}</span>}
            </div>
          </div>
        )
      })}
    </div>
  )
}
