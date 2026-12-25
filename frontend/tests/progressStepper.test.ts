// Run with: npm test (from frontend/; Node >= 22.18 strips types natively)
import assert from 'node:assert/strict'
import { test } from 'node:test'

import { hasReadOnlySandbox, stepIndexForStage } from '../src/workbench/progress.ts'

test('hasReadOnlySandbox is true only for codex (case- and whitespace-insensitive)', () => {
  assert.equal(hasReadOnlySandbox('codex'), true)
  assert.equal(hasReadOnlySandbox('Codex'), true)
  assert.equal(hasReadOnlySandbox('  CODEX  '), true)

  assert.equal(hasReadOnlySandbox('claude-code'), false)
  assert.equal(hasReadOnlySandbox('opencode'), false)
  assert.equal(hasReadOnlySandbox('copilot'), false)
  assert.equal(hasReadOnlySandbox(''), false)
  assert.equal(hasReadOnlySandbox(null), false)
  assert.equal(hasReadOnlySandbox(undefined), false)
})

test('stepIndexForStage maps review stages and statuses to 4-step indices', () => {
  assert.equal(stepIndexForStage('preflight', 'running'), 0)
  assert.equal(stepIndexForStage('preflight', 'ingesting'), 0)

  assert.equal(stepIndexForStage('prepare_review', 'running'), 1)
  assert.equal(stepIndexForStage('created', 'ingesting'), 1)

  assert.equal(stepIndexForStage('review_in_progress', 'running'), 2)
  assert.equal(stepIndexForStage('verifying_findings', 'running'), 2)
  assert.equal(stepIndexForStage('unknown_stage', 'created'), 2)

  assert.equal(stepIndexForStage('review_done', 'running'), 2)
  assert.equal(stepIndexForStage('review_done', 'waiting_human'), 3)
  assert.equal(stepIndexForStage('handoff', 'completed'), 3)
})
