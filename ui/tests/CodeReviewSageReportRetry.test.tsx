// A finished review whose report read fails offers a way to read it again.
//
// The report is polled only while its run is running, and the dashboard's client
// never marks a query stale on its own, so for a finished run nothing re-reads it
// while the pane stays open. A failed read replaced the whole report with the
// notice and only the agent hand-off; the pane needs the same "Try again" the
// draft review bar offers for its own failed read.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { SageProvider, useSage } from '../src/context'
import { sageApi, sourceApi } from '../src/api'
import RunDetail from '../src/components/RunDetail'
import PrReviewDetail from '../src/components/PrReviewDetail'

vi.mock('../src/api', () => ({
  sageApi: {
    runs: vi.fn(),
    runReport: vi.fn(),
    settings: vi.fn(),
    pinnedRepos: vi.fn(),
    recentRepos: vi.fn(),
    repoPrs: vi.fn(),
    myRepos: vi.fn(),
    learnings: vi.fn(),
  },
  sourceApi: {
    pullRequestSource: vi.fn(),
    pullRequestPendingReview: vi.fn(),
  },
}))

// The report view has its own suites; this file is about whether it comes back.
vi.mock('../src/components/ReportView', () => ({
  default: () => <div data-testid="report">report shown</div>,
}))

const mockApi = sageApi as unknown as Record<string, ReturnType<typeof vi.fn>>
const mockSource = sourceApi as unknown as Record<string, ReturnType<typeof vi.fn>>

const RUN = {
  run_id: 'run-1', repo: 'o/r', changes: ['https://github.com/o/r/pull/1'],
  change_ids: ['CR-1'], started_at: '2026-01-01T00:00:00Z',
  finished_at: '2026-01-01T00:05:00Z', status: 'done',
}
// The gateway is restarting: every report read fails until it is back.
let down = true

const REPORT = {
  run_id: 'run-1', status: 'done', ready: true,
  bands: { red: 1, yellow: 0, green: 0 },
  rows: [{ change_id: 'CR-1', url: RUN.changes[0], title: 'A change', band: 'red' }],
  generated_at: '2026-01-01T00:05:00Z', total: 1, report_slug: null,
}

function Pane() {
  const { activeRun } = useSage()
  return activeRun
    ? <><span data-testid="active-status">{activeRun.status}</span><RunDetail run={activeRun} /></>
    : null
}

const PR = { url: RUN.changes[0], number: 1, change_id: 'CR-1', title: 'A change' }

function PrPane() {
  const { runs, selectedPr, selectPr } = useSage()
  if (!selectedPr) {
    return runs.length > 0
      ? <button onClick={() => selectPr(PR)}>open the pull request</button>
      : null
  }
  return <PrReviewDetail pr={selectedPr} />
}

function mount(pane = <Pane />, initialRunId: string | null = 'run-1') {
  // staleTime Infinity as the dashboard's client sets it; retry off so one
  // failed read is final.
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  })
  render(
    <MemoryRouter>
      <QueryClientProvider client={qc}>
        <SageProvider initialRunId={initialRunId}>
          {pane}
        </SageProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  )
}

describe('a finished review whose report read fails', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    mockApi.runs.mockResolvedValue({ runs: [RUN] })
    mockApi.settings.mockResolvedValue({ settings: {}, pool: null, reviewer: null })
    mockApi.pinnedRepos.mockResolvedValue({ repos: [] })
    mockApi.recentRepos.mockResolvedValue({ repos: [] })
    mockApi.repoPrs.mockResolvedValue({ repo: 'o/r', prs: [], count: 0 })
    mockSource.pullRequestSource.mockResolvedValue({})
    mockSource.pullRequestPendingReview.mockResolvedValue({ reviewId: null })
    down = true
    mockApi.runReport.mockImplementation(async () => {
      if (down) throw new Error('gateway restarting')
      return REPORT
    })
  })

  it('offers Try again in the run pane, and pressing it shows the report', async () => {
    mount()
    expect(await screen.findByText('gateway restarting')).toBeInTheDocument()
    expect(screen.getByTestId('active-status').textContent).toBe('done')
    down = false

    await userEvent.click(await screen.findByRole('button', { name: 'Try again' }))

    expect(await screen.findByTestId('report')).toBeInTheDocument()
    expect(screen.queryByText('gateway restarting')).not.toBeInTheDocument()
  })

  it('offers Try again in the pull request pane, and pressing it shows the report', async () => {
    mount(<PrPane />, null)
    await userEvent.click(await screen.findByRole('button', { name: 'open the pull request' }))
    expect(await screen.findByText('gateway restarting')).toBeInTheDocument()
    down = false

    await userEvent.click(await screen.findByRole('button', { name: 'Try again' }))

    expect(await screen.findByTestId('report')).toBeInTheDocument()
    expect(screen.queryByText('gateway restarting')).not.toBeInTheDocument()
  })
})
