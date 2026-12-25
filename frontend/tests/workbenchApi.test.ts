// Run with: npm test (from frontend/; Node >= 22.18 strips types natively)
import assert from 'node:assert/strict'
import { test } from 'node:test'

import type { TrackedFinding } from '../src/findings.ts'
import {
  api,
  apiBlob,
  formatClockTime,
  formatElapsed,
  formatShortTime,
  normalizeTaskDetail,
  parseApiErrorText,
  repoBasename,
} from '../src/workbench/api.ts'
import { buildExportFilename, sanitizeDownloadSegment } from '../src/workbench/exportDownload.ts'
import type { EventRecord, ReviewRound, Task, TaskDetailResponse } from '../src/workbench/types.ts'

const BASE_TASK: Task = {
  id: 'task-1',
  title: 'Review auth middleware',
  repo_path: '/workspace/repos/mission-control',
  description: '',
  source_type: 'local_diff',
  backend: 'codex',
  status: 'waiting_human',
  current_stage: 'awaiting_next_round',
  review_paths: ['src/auth.ts'],
  latest_review_result: {
    verdict: 'concerns',
    summary: 'Found one token validation bug.',
    findings: [],
    finding_count: 1,
    severity_counts: { high: 1 },
  },
  updated_at: 1700000000,
}

const SAMPLE_EVENTS: EventRecord[] = [
  { id: 'e1', kind: 'task.created', level: 'info', seq: 1, ts: 1700000001, payload: {} },
  { id: 'e2', kind: 'agent.step_start', level: 'info', seq: 2, ts: 1700000002, payload: {} },
  { id: 'e3', kind: 'review.round_finished', level: 'info', seq: 3, ts: 1700000003, payload: {} },
]

const SAMPLE_FINDINGS: TrackedFinding[] = [
  {
    id: 'f1',
    task_id: 'task-1',
    fingerprint: 'fp-1',
    severity: 'high',
    path: 'src/auth.ts',
    line: 42,
    title: 'Missing signature check',
    first_round: 1,
    last_round: 1,
    status: 'new',
    system_status: 'new',
    attestations: [
      {
        id: 'att-1',
        task_id: 'task-1',
        finding_id: 'f1',
        stance: 'confirmed',
        backend: 'claude-code',
        cross_model: true,
        rationale: 'Verified directly.',
      },
    ],
  },
  {
    id: 'f2',
    task_id: 'task-1',
    fingerprint: 'fp-2',
    severity: 'low',
    path: 'src/auth.ts',
    line: 10,
    title: 'Unused variable',
    first_round: 1,
    last_round: 1,
    status: 'resolved',
    system_status: 'likely_fixed',
    user_status: 'resolved',
  },
]

const SAMPLE_ROUND: ReviewRound = {
  id: 'r1',
  backend: 'codex',
  round_index: 1,
  status: 'completed',
  started_at: 1700000000,
  ended_at: 1700000045,
}

test('normalizeTaskDetail computes fallback stats, counts, result, and legacy runs', () => {
  const payload: TaskDetailResponse = {
    task: BASE_TASK,
    events: SAMPLE_EVENTS,
    important_events: [SAMPLE_EVENTS[0], SAMPLE_EVENTS[2]],
    findings: SAMPLE_FINDINGS,
    runs: [SAMPLE_ROUND],
    artifacts: [{ path: '/tmp/a.md', relative_path: 'a.md' }],
  }

  const detail = normalizeTaskDetail(payload)
  assert.equal(detail.task.id, 'task-1')
  assert.equal(detail.events.length, 3)
  assert.equal(detail.importantEvents.length, 2)
  assert.deepEqual(detail.eventStats, { all_count: 3, important_count: 2, hidden_count: 1 })
  assert.equal(detail.latestReviewResult?.verdict, 'concerns')
  assert.equal(detail.findingCounts.all, 2)
  assert.equal(detail.findingCounts.open, 1)
  assert.equal(detail.findingCounts.resolved, 1)
  assert.deepEqual(detail.attestationCounts, {
    confirmed: 1,
    disputed: 0,
    uncertain: 0,
    unattested: 1,
    cross_model_verified: 1,
  })
  assert.deepEqual(detail.rounds, [SAMPLE_ROUND])
  assert.deepEqual(detail.checks, [])
  assert.equal(detail.artifacts.length, 1)
})

test('normalizeTaskDetail prefers explicit server fields and defaults empty collections safely', () => {
  const explicitResult = {
    verdict: 'clear' as const,
    summary: 'All clear',
    findings: [],
    finding_count: 0,
    severity_counts: {},
  }
  const detail = normalizeTaskDetail({
    task: { ...BASE_TASK, latest_review_result: null },
    events: [],
    latest_review_result: explicitResult,
    review_rounds: [SAMPLE_ROUND],
    runs: [],
    artifacts: [],
  })

  assert.deepEqual(detail.events, [])
  assert.deepEqual(detail.importantEvents, [])
  assert.deepEqual(detail.eventStats, { all_count: 0, important_count: 0, hidden_count: 0 })
  assert.equal(detail.latestReviewResult?.verdict, 'clear')
  assert.deepEqual(detail.rounds, [SAMPLE_ROUND])
  assert.equal(detail.findingCounts.all, 0)
  assert.equal(detail.attestationCounts.unattested, 0)
})

test('repoBasename handles POSIX, Windows, trailing slashes, and empty inputs', () => {
  assert.equal(repoBasename('/workspace/repos/mission-control'), 'mission-control')
  assert.equal(repoBasename('/workspace/repos/mission-control///'), 'mission-control')
  assert.equal(repoBasename('C:\\workspace\\amc\\'), 'amc')
  assert.equal(repoBasename('single-name'), 'single-name')
  assert.equal(repoBasename(''), 'repository')
  assert.equal(repoBasename('/'), 'repository')
})

test('formatShortTime and formatClockTime format epoch seconds in zero-padded HH:MM(:SS)', () => {
  assert.equal(formatShortTime(0), '')
  assert.equal(formatClockTime(0), '')

  const localDate = new Date(2025, 0, 15, 7, 5, 9)
  const ts = Math.floor(localDate.getTime() / 1000)
  assert.equal(formatShortTime(ts), '07:05')
  assert.equal(formatClockTime(ts), '07:05:09')
})

test('formatElapsed formats seconds and minutes with zero-padded seconds', () => {
  assert.equal(formatElapsed(-10), '0s')
  assert.equal(formatElapsed(0), '0s')
  assert.equal(formatElapsed(42.9), '42s')
  assert.equal(formatElapsed(59), '59s')
  assert.equal(formatElapsed(60), '1:00')
  assert.equal(formatElapsed(65), '1:05')
  assert.equal(formatElapsed(125.7), '2:05')
  assert.equal(formatElapsed(3661), '61:01')
})

test('parseApiErrorText extracts FastAPI string detail or falls back cleanly', () => {
  assert.equal(parseApiErrorText(JSON.stringify({ detail: 'Task not found' }), 404), 'Task not found')
  assert.equal(parseApiErrorText(JSON.stringify({ detail: ['bad'] }), 422), '{"detail":["bad"]}')
  assert.equal(parseApiErrorText('gateway timeout', 504), 'gateway timeout')
  assert.equal(parseApiErrorText('', 500), 'Request failed (500)')
})

test('api and apiBlob handle JSON, Blob, headers, and error detail propagation', async () => {
  const originalFetch = globalThis.fetch
  const calls: { input: string | URL | Request; init?: RequestInit }[] = []

  globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
    calls.push({ input, init })
    const url = String(input)
    if (url === '/api/ok') {
      return new Response(JSON.stringify({ ok: true }), { status: 200 })
    }
    if (url === '/api/blob') {
      return new Response('# Report', { status: 200, headers: { 'Content-Type': 'text/markdown' } })
    }
    return new Response(JSON.stringify({ detail: 'Forbidden action' }), { status: 403 })
  }) as typeof fetch

  try {
    const data = await api<{ ok: boolean }>('/api/ok', {
      method: 'POST',
      headers: { 'X-Test': '1' },
      body: JSON.stringify({ a: 1 }),
    })
    assert.deepEqual(data, { ok: true })
    assert.deepEqual(calls[0]?.init?.headers, {
      'Content-Type': 'application/json',
      'X-Test': '1',
    })

    const blob = await apiBlob('/api/blob')
    assert.equal(await blob.text(), '# Report')

    await assert.rejects(() => api('/api/denied'), { message: 'Forbidden action' })
    await assert.rejects(() => apiBlob('/api/denied'), { message: 'Forbidden action' })
  } finally {
    globalThis.fetch = originalFetch
  }
})

test('export filename helpers sanitize task IDs cleanly', () => {
  assert.equal(sanitizeDownloadSegment('task-123_abc'), 'task-123_abc')
  assert.equal(sanitizeDownloadSegment('task/../evil name'), 'task____evil_name')
  assert.equal(buildExportFilename('abc-123', 'markdown'), 'amc-review-abc-123.md')
  assert.equal(buildExportFilename('abc/123', 'sarif'), 'amc-abc_123.sarif.json')
})
