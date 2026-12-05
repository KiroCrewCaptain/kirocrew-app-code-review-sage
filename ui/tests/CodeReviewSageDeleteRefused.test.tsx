// A refused delete says so. The backend refuses to delete a review that is still
// running or still posting (409), and the trash on a review card is offered for
// every review, so the refusal has to reach the person instead of closing the
// confirm and leaving the card as it was.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { SageProvider, useSage } from '../src/context'
import MiddleColumn from '../src/components/MiddleColumn'
import { saveUiState } from '../src/lib/persist'
import type { Run } from '../src/lib/types'

vi.mock('../src/api', () => ({
  sageApi: {
    runs: vi.fn(),
    runReport: vi.fn(),
    deleteRun: vi.fn(),
    pinnedRepos: vi.fn(),
    repoPrs: vi.fn(),
    reviewQueue: vi.fn(),
    settings: vi.fn(),
  },
}))

import { sageApi } from '../src/api'

const api = sageApi as unknown as Record<string, ReturnType<typeof vi.fn>>

function run(over: Partial<Run> = {}): Run {
  return {
    run_id: 'run-aaa',
    repo: 'acme/widgets',
    changes: ['https://github.com/acme/widgets/pull/7'],
    change_ids: ['GH-acme-widgets-7'],
    status: 'running',
    started_at: new Date(Date.now() - 60_000).toISOString(),
    progress: { 'GH-acme-widgets-7': { phase: 'deep' } },
    ...over,
  }
}

function OpenRepo() {
  const { setActiveRepo } = useSage()
  return (
    <button type="button" onClick={() => setActiveRepo({ owner: 'acme', repo: 'widgets' })}>
      open acme/widgets
    </button>
  )
}

// The rail unmounts the column for Learning, Settings or a collapsed rail.
function Column() {
  const [shown, setShown] = useState(true)
  return (
    <>
      <button type="button" onClick={() => setShown((v) => !v)}>toggle column</button>
      {shown && <MiddleColumn />}
    </>
  )
}

function mount() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  })
  return render(
    <MemoryRouter>
      <QueryClientProvider client={qc}>
        <SageProvider initialRunId={null}>
          <OpenRepo />
          <Column />
        </SageProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  )
}

async function deleteFirstReview() {
  await userEvent.click(await screen.findByRole('button', { name: /^Delete review of acme\/widgets$/i }))
  await userEvent.click(screen.getByRole('button', { name: /^Delete$/ }))
}

describe('deleting a review the backend refuses to delete', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    saveUiState({
      mainView: 'reviews', listTab: 'reviews', activeRepo: null,
      selectedRunId: null, selectedPr: null, detailTab: null,
    })
    api.pinnedRepos.mockResolvedValue({ repos: [] })
    api.settings.mockResolvedValue({ settings: {}, models: [], efforts: [], namespaces: [] })
  })

  it('shows why a running review was not deleted', async () => {
    api.runs.mockResolvedValue({ runs: [run()], pool: null, reviewer: null })
    api.deleteRun.mockRejectedValue(new Error('run is still running — cancel it first'))
    mount()
    await deleteFirstReview()
    await waitFor(() => expect(api.deleteRun).toHaveBeenCalledWith('run-aaa'))
    expect(await screen.findByText(/cancel it first/)).toBeTruthy()
    expect(screen.getByRole('button', { name: /^Review of acme\/widgets$/i })).toBeTruthy()
  })

  it('shows why a review that is still posting was not deleted', async () => {
    api.runs.mockResolvedValue({
      runs: [run({ status: 'done', finished_at: new Date().toISOString(), posting: true })],
      pool: null,
      reviewer: null,
    })
    api.deleteRun.mockRejectedValue(
      new Error('this review is still posting its comments — wait for it to finish'),
    )
    mount()
    await deleteFirstReview()
    expect(await screen.findByText(/still posting its comments/)).toBeTruthy()
  })

  it('shows a server failure of the delete', async () => {
    api.runs.mockResolvedValue({
      runs: [run({ status: 'done', finished_at: new Date().toISOString() })],
      pool: null,
      reviewer: null,
    })
    api.deleteRun.mockRejectedValue(new Error('internal error'))
    mount()
    await deleteFirstReview()
    expect(await screen.findByText(/internal error/)).toBeTruthy()
  })

  it('lets the person dismiss the notice', async () => {
    api.runs.mockResolvedValue({ runs: [run()], pool: null, reviewer: null })
    api.deleteRun.mockRejectedValue(new Error('run is still running — cancel it first'))
    mount()
    await deleteFirstReview()
    await screen.findByText(/cancel it first/)
    await userEvent.click(screen.getByRole('button', { name: /^Dismiss$/ }))
    expect(screen.queryByText(/cancel it first/)).toBeNull()
  })

  it('drops the notice when another repo is opened', async () => {
    api.pinnedRepos.mockResolvedValue({ repos: [{ owner: 'acme', repo: 'widgets' }] })
    api.repoPrs.mockResolvedValue({ prs: [] })
    api.runs.mockResolvedValue({ runs: [run()], pool: null, reviewer: null })
    api.deleteRun.mockRejectedValue(new Error('run is still running — cancel it first'))
    mount()
    await deleteFirstReview()
    await screen.findByText(/cancel it first/)
    await userEvent.click(screen.getByRole('button', { name: 'open acme/widgets' }))
    await waitFor(() => expect(screen.queryByText(/cancel it first/)).toBeNull())
  })

  it('keeps the notice when the column is closed and opened again', async () => {
    api.runs.mockResolvedValue({ runs: [run()], pool: null, reviewer: null })
    api.deleteRun.mockRejectedValue(new Error('run is still running — cancel it first'))
    mount()
    await deleteFirstReview()
    await screen.findByText(/cancel it first/)
    await userEvent.click(screen.getByRole('button', { name: 'toggle column' }))
    expect(screen.queryByText(/cancel it first/)).toBeNull()
    await userEvent.click(screen.getByRole('button', { name: 'toggle column' }))
    expect(await screen.findByText(/cancel it first/)).toBeTruthy()
  })

  it('shows nothing for a delete that succeeds', async () => {
    api.runs
      .mockResolvedValueOnce({
        runs: [run({ status: 'done', finished_at: new Date().toISOString() })],
        pool: null,
        reviewer: null,
      })
      .mockResolvedValue({ runs: [], pool: null, reviewer: null })
    api.deleteRun.mockResolvedValue({ ok: true })
    mount()
    await deleteFirstReview()
    await waitFor(() => expect(api.deleteRun).toHaveBeenCalledWith('run-aaa'))
    await waitFor(() => expect(screen.queryByRole('button', { name: /^Review of acme\/widgets$/i })).toBeNull())
    expect(screen.queryByRole('alert')).toBeNull()
  })
})
