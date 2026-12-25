/**
 * Pure helpers for ProgressStepper stage mapping and read-only sandbox detection.
 *
 * Imports nothing and touches no browser globals so `node --test` can load it directly.
 */

/** Only Codex CLI passes an explicit `--sandbox read-only` OS sandbox flag. */
export function hasReadOnlySandbox(backend?: string | null): boolean {
  return (backend || '').trim().toLowerCase() === 'codex'
}

export function stepIndexForStage(stage: string, status: string): number {
  if (stage === 'preflight') return 0
  if (stage === 'prepare_review' || status === 'ingesting') return 1
  if (stage === 'review_in_progress' || status === 'running') return 2
  if (stage === 'review_done' || status === 'completed') return 3
  return 2
}
