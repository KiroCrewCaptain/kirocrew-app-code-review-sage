import { render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { Run } from '../src/lib/types'
import type { SageContextValue } from '../src/context'

/**
 * "Run it again" on a failed review starts the same review through
 * `startReview`. When that start is refused (a 4xx, a 5xx, a dead worker) the
 * refusal sits in `startReview.error`; PrReviewDetail and PrPickList render it
 * beside their button, so the failed-run header must too, or the click reads as
 * dead. The mutation is shared by the page, so the header shows only a refusal
 * of its own retry.
 */
const sage: Record<string, unknown> = {}

vi.mock('../src/context', async importOriginal => {
  const actual = await importOriginal<typeof import('../src/context')>()
  return { ...actual, useSage: () => sage as unknown as SageContextValue }
})

import RunDetail from '../src/components/RunDetail'

const failedRun: Run = {
  run_id: 'zzz-run-1',
  repo: 'zzzowner/zzzrepo',
  changes: ['https://github.com/zzzowner/zzzrepo/pull/7'],
  status: 'error',
  error: 'zzz worker died',
  started_at: '2026-08-01T00:00:00Z',
  finished_at: '2026-08-01T00:05:00Z',
}

// `startReview` is one mutation shared by the whole page; `variables` is what
// the refused call asked to review. By default it is this run's own retry.
function setStartReview(error: Error | null, variables: string[] | undefined = failedRun.changes) {
  sage.startReview = { mutate: vi.fn(), isPending: false, error, data: undefined, variables }
}

beforeEach(() => {
  Object.keys(sage).forEach(k => delete sage[k])
  Object.assign(sage, {
    pool: null,
    runs: [],
    cancelRun: vi.fn(),
    cancelling: false,
    report: null,
    reportLoading: false,
    reportError: null,
    archiveRun: vi.fn(),
    archiving: false,
    archiveError: null,
    postComments: vi.fn(),
    postCommentGroups: vi.fn(async () => {}),
    posting: false,
    postError: null,
    postingSelection: undefined,
  })
  setStartReview(null)
})

describe('RunDetail retry of a failed review', () => {
  it('shows why the retry was refused', () => {
    setStartReview(new Error('zzz review service unavailable'))
    render(<RunDetail run={failedRun} />)
    expect(screen.getByText(/zzz review service unavailable/)).toBeInTheDocument()
  })

  it('shows a refusal with a different message too', () => {
    setStartReview(new Error('zzz 502 bad gateway'))
    render(<RunDetail run={failedRun} />)
    expect(screen.getByText(/zzz 502 bad gateway/)).toBeInTheDocument()
  })

  it('shows no refusal notice when the retry has not failed', () => {
    render(<RunDetail run={failedRun} />)
    expect(screen.getByText(/zzz worker died/)).toBeInTheDocument()
    expect(screen.queryByText(/zzz review service unavailable/)).not.toBeInTheDocument()
  })

  it('does not show a refusal of a start made for other pull requests', () => {
    setStartReview(new Error('zzz other start refused'), ['https://github.com/zzzowner/zzzrepo/pull/8'])
    render(<RunDetail run={failedRun} />)
    expect(screen.getByText(/zzz worker died/)).toBeInTheDocument()
    expect(screen.queryByText(/zzz other start refused/)).not.toBeInTheDocument()
  })

  it('does not show a refusal on a review that did not fail', () => {
    setStartReview(new Error('zzz same prs refused'))
    const doneRun: Run = { ...failedRun, status: 'done', error: undefined }
    render(<RunDetail run={doneRun} />)
    expect(screen.queryByText(/zzz same prs refused/)).not.toBeInTheDocument()
  })
})
