// Adding a repo opens it. The provider drops an active repo the pinned list does
// not name (a restored repo someone unpinned elsewhere), and the pinned list is
// still the one read BEFORE the add when the add succeeds, so a freshly pinned
// repo has to survive until the refetch that lists it lands.
import { QueryClient, QueryClientProvider, useQueryClient } from '@tanstack/react-query'
import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useEffect, useRef } from 'react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { SageProvider, useSage } from '../src/context'
import AddReposModal from '../src/components/AddReposModal'
import { saveUiState, writeSnapshot } from '../src/lib/persist'

vi.mock('../src/api', () => ({
  sageApi: {
    runs: vi.fn(),
    runReport: vi.fn(),
    recentRepos: vi.fn(),
    myRepos: vi.fn(),
    pinnedRepos: vi.fn(),
    pinRepo: vi.fn(),
    pinRepoUrl: vi.fn(),
    unpinRepo: vi.fn(),
    repoPrs: vi.fn(),
    settings: vi.fn(),
  },
}))

import { sageApi } from '../src/api'

const api = sageApi as unknown as Record<string, ReturnType<typeof vi.fn>>

const PINNED_KEY = ['code-review-sage', 'repos']

type Listed = { repos: { owner: string; repo: string }[] }

function ArmedView() {
  const { openAddRepos, addingRepos, closeAddRepos, activeRepo, pinnedRepos } = useSage()
  // Rendered so a test can wait until the provider has rendered a failed read.
  const pinnedRead = useQueryClient().getQueryState(PINNED_KEY)?.status ?? 'none'
  const armed = useRef(false)
  useEffect(() => {
    if (!armed.current) {
      armed.current = true
      openAddRepos()
    }
  }, [openAddRepos])
  return (
    <>
      <span data-testid="probe">
        {activeRepo ? `repo:${activeRepo.owner}/${activeRepo.repo}` : 'repo:none'}
      </span>
      <span data-testid="pinned">{pinnedRepos.map((r) => `${r.owner}/${r.repo}`).join(',')}</span>
      <span data-testid="pinned-read">{pinnedRead}</span>
      {addingRepos ? <AddReposModal onClose={closeAddRepos} /> : null}
    </>
  )
}

function mount() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  })
  render(
    <MemoryRouter>
      <QueryClientProvider client={qc}>
        <SageProvider initialRunId={null}>
          <ArmedView />
        </SageProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  )
  return qc
}

describe('adding a repo opens it', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    api.runs.mockResolvedValue({ runs: [], pool: null, reviewer: null })
    api.recentRepos.mockResolvedValue({ repos: [], pinned: [], truncated: false })
    api.myRepos.mockResolvedValue({
      repos: [{
        owner: 'acme', repo: 'dormant', full_name: 'acme/dormant',
        pushed_at: '', private: false, archived: false, can_push: true,
      }],
      pinned: [], truncated: false,
    })
    api.repoPrs.mockResolvedValue({ repo: 'acme/dormant', prs: [], count: 0 })
    api.settings.mockResolvedValue({
      settings: { model: null, effort: '', active_namespaces: ['default'], max_concurrent: 5 },
      models: [], efforts: [], namespaces: ['default'], max_concurrent_max: 30,
    })
  })

  it('keeps a repo picked from the list active once the server lists it', async () => {
    // The server only lists the repo AFTER the add, like the real store.
    let added = false
    api.pinnedRepos.mockImplementation(async () => ({
      repos: added ? [{ owner: 'acme', repo: 'dormant' }] : [],
    }))
    api.pinRepo.mockImplementation(async () => {
      added = true
      return { repos: [{ owner: 'acme', repo: 'dormant' }] }
    })
    mount()
    await userEvent.click(await screen.findByRole('button', { name: /^Add acme\/dormant$/i }))
    await waitFor(() => expect(screen.getByTestId('pinned').textContent).toBe('acme/dormant'))
    expect(screen.getByTestId('probe').textContent).toBe('repo:acme/dormant')
  })

  it('keeps a repo typed as owner/repo active once the server lists it', async () => {
    let added = false
    api.pinnedRepos.mockImplementation(async () => ({
      repos: added ? [{ owner: 'other', repo: 'thing' }] : [],
    }))
    api.pinRepoUrl.mockImplementation(async () => {
      added = true
      return {
        ok: true,
        repos: [{ owner: 'other', repo: 'thing' }],
        added: { owner: 'other', repo: 'thing' },
      }
    })
    mount()
    const input = await screen.findByLabelText(/Repository or pull request URL/i)
    await userEvent.type(input, 'other/thing')
    await userEvent.click(screen.getByRole('button', { name: /^Add$/i }))
    await waitFor(() => expect(screen.getByTestId('pinned').textContent).toBe('other/thing'))
    expect(screen.getByTestId('probe').textContent).toBe('repo:other/thing')
  })

  it('keeps the repo of a pasted pull request link active once the server lists it', async () => {
    let added = false
    api.pinnedRepos.mockImplementation(async () => ({
      repos: added ? [{ owner: 'other', repo: 'thing' }] : [],
    }))
    api.pinRepoUrl.mockImplementation(async () => {
      added = true
      return {
        ok: true,
        repos: [{ owner: 'other', repo: 'thing' }],
        added: { owner: 'other', repo: 'thing' },
        pull_request: {
          owner: 'other', repo: 'thing', number: 5,
          url: 'https://github.com/other/thing/pull/5', change_id: 'GH-other-thing-5',
        },
      }
    })
    mount()
    const input = await screen.findByLabelText(/Repository or pull request URL/i)
    await userEvent.type(input, 'https://github.com/other/thing/pull/5')
    await userEvent.click(screen.getByRole('button', { name: /^Add$/i }))
    await waitFor(() => expect(screen.getByTestId('pinned').textContent).toBe('other/thing'))
    expect(screen.getByTestId('probe').textContent).toBe('repo:other/thing')
  })

  it('keeps an added repo active through a failed re-read of the list', async () => {
    // A failed re-read leaves the list from before the add in place.
    let added = false
    let failNextRead = false
    api.pinnedRepos.mockImplementation(async () => {
      if (failNextRead) {
        failNextRead = false
        throw new Error('pinned repos unreadable')
      }
      return { repos: added ? [{ owner: 'acme', repo: 'dormant' }] : [] }
    })
    api.pinRepo.mockImplementation(async () => {
      added = true
      failNextRead = true
      return { repos: [{ owner: 'acme', repo: 'dormant' }] }
    })
    const qc = mount()
    await userEvent.click(await screen.findByRole('button', { name: /^Add acme\/dormant$/i }))
    await waitFor(() => expect(screen.getByTestId('pinned-read').textContent).toBe('error'))
    // React runs the effects of the failed read's render before it renders the
    // next read, so a drop has happened by the time that read is on screen.
    await act(async () => { await qc.invalidateQueries({ queryKey: PINNED_KEY }) })
    await waitFor(() => expect(screen.getByTestId('pinned').textContent).toBe('acme/dormant'))
    expect(screen.getByTestId('probe').textContent).toBe('repo:acme/dormant')
  })

  it('still drops a restored repo the server no longer lists', async () => {
    saveUiState({
      mainView: 'reviews', listTab: 'pulls', activeRepo: { owner: 'gone', repo: 'away' },
      selectedRunId: null, selectedPr: null, detailTab: null,
    })
    api.pinnedRepos.mockResolvedValue({ repos: [{ owner: 'acme', repo: 'widgets' }] })
    mount()
    expect(screen.getByTestId('probe').textContent).toBe('repo:gone/away')
    await waitFor(() => expect(screen.getByTestId('probe').textContent).toBe('repo:none'))
  })

  it('drops a restored repo the saved list omits only once the server agrees', async () => {
    saveUiState({
      mainView: 'reviews', listTab: 'pulls', activeRepo: { owner: 'gone', repo: 'away' },
      selectedRunId: null, selectedPr: null, detailTab: null,
    })
    writeSnapshot('repos', { repos: [{ owner: 'acme', repo: 'widgets' }] })
    let answer: (list: Listed) => void = () => {}
    api.pinnedRepos.mockImplementation(() => new Promise<Listed>((resolve) => { answer = resolve }))
    mount()
    expect(screen.getByTestId('pinned').textContent).toBe('acme/widgets')
    expect(screen.getByTestId('probe').textContent).toBe('repo:gone/away')
    await waitFor(() => expect(api.pinnedRepos).toHaveBeenCalled())
    await act(async () => { answer({ repos: [{ owner: 'acme', repo: 'widgets' }] }) })
    await waitFor(() => expect(screen.getByTestId('probe').textContent).toBe('repo:none'))
  })

  it('keeps a restored repo the server still lists', async () => {
    saveUiState({
      mainView: 'reviews', listTab: 'pulls', activeRepo: { owner: 'acme', repo: 'widgets' },
      selectedRunId: null, selectedPr: null, detailTab: null,
    })
    api.pinnedRepos.mockResolvedValue({ repos: [{ owner: 'acme', repo: 'widgets' }] })
    mount()
    await waitFor(() => expect(screen.getByTestId('pinned').textContent).toBe('acme/widgets'))
    expect(screen.getByTestId('probe').textContent).toBe('repo:acme/widgets')
  })
})
