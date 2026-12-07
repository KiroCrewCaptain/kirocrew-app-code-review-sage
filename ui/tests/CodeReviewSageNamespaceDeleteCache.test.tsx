// A deleted namespace leaves nothing on screen for one created under its name.
//
// The page's query client never treats a read as stale (the host's app client sets
// `staleTime: Infinity`), so the learnings read for a namespace is only made again
// when something invalidates or removes it. Deleting the namespace from the rail
// must drop that read, the way the rail already drops a selection pointing at it.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import LearningRail from '../src/components/LearningRail'
import LearningView from '../src/views/LearningView'
import { SageProvider } from '../src/context'
import { sageApi } from '../src/api'

vi.mock('../src/api', () => ({
  sageApi: {
    namespaces: vi.fn(),
    learnings: vi.fn(),
    consolidateLearnings: vi.fn(),
    createNamespace: vi.fn(),
    deleteNamespace: vi.fn(),
    settings: vi.fn(),
    putSettings: vi.fn(),
    runs: vi.fn(),
    pinnedRepos: vi.fn(),
    recentRepos: vi.fn(),
    myRepos: vi.fn(),
    repoPrs: vi.fn(),
  },
}))

const mockApi = sageApi as unknown as Record<string, ReturnType<typeof vi.fn>>

function pattern(title: string, id = title) {
  return { id, title, guidance: `Guidance for ${title}`, scope: 'common', impact: 'high' }
}

const TEAM_PATTERNS = [pattern('zzz deleted rule')]
const TEAM_CANDIDATES = [pattern('zzz deleted candidate', 'c1')]

const WITH_TEAM = {
  namespaces: [
    { name: 'default', patterns: 0, candidate: 0, active: true },
    {
      name: 'zzz-team',
      patterns: TEAM_PATTERNS.length,
      candidate: TEAM_CANDIDATES.length,
      active: false,
    },
  ],
  active: ['default'],
}

function mount() {
  const qc = new QueryClient({
    defaultOptions: {
      queries: { retry: false, refetchOnWindowFocus: false, staleTime: Infinity },
      mutations: { retry: false },
    },
  })
  render(
    <MemoryRouter>
      <QueryClientProvider client={qc}>
        <SageProvider initialRunId={null}>
          <LearningRail />
          <LearningView />
        </SageProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  )
  return qc
}

describe('deleting a namespace', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockApi.namespaces.mockResolvedValue(WITH_TEAM)
    mockApi.settings.mockResolvedValue({
      settings: { active_namespaces: ['default'] }, pool: null, reviewer: null,
    })
    mockApi.learnings.mockImplementation(async (ns: string) => (ns === 'zzz-team'
      ? {
        namespace: ns,
        patterns: TEAM_PATTERNS,
        candidate: TEAM_CANDIDATES,
        consolidating: false,
        consolidate_error: null,
      }
      : { namespace: ns, patterns: [], candidate: [], consolidating: false, consolidate_error: null }))
    mockApi.deleteNamespace.mockResolvedValue({ ok: true })
    mockApi.createNamespace.mockResolvedValue({ ok: true })
    mockApi.runs.mockResolvedValue({ runs: [] })
    mockApi.pinnedRepos.mockResolvedValue({ repos: [] })
    mockApi.repoPrs.mockResolvedValue({ repo: '', prs: [], count: 0 })
  })

  it('does not show its learnings again for a namespace created under its name', async () => {
    const qc = mount()
    await userEvent.click(await screen.findByRole('button', { name: /Read namespace zzz-team/i }))
    expect(await screen.findByText('zzz deleted rule')).toBeInTheDocument()
    const teamReads = () => mockApi.learnings.mock.calls.filter(([ns]) => ns === 'zzz-team').length
    const readsBeforeDelete = teamReads()

    mockApi.namespaces.mockResolvedValue({ namespaces: [WITH_TEAM.namespaces[0]], active: ['default'] })
    await userEvent.click(screen.getByRole('button', { name: /Delete namespace zzz-team/i }))
    await userEvent.click(screen.getAllByRole('button', { name: /^Delete$/ })[0])
    await waitFor(() => expect(mockApi.deleteNamespace).toHaveBeenCalledWith('zzz-team'))
    await waitFor(() => expect(screen.queryByRole('button', { name: /Read namespace zzz-team/i })).not.toBeInTheDocument())

    mockApi.learnings.mockResolvedValue({
      namespace: 'zzz-team', patterns: [], candidate: [], consolidating: false, consolidate_error: null,
    })
    mockApi.namespaces.mockResolvedValue({
      namespaces: [WITH_TEAM.namespaces[0], { name: 'zzz-team', patterns: 0, candidate: 0, active: false }],
      active: ['default'],
    })
    await userEvent.click(screen.getByRole('button', { name: /New namespace/i }))
    await userEvent.type(screen.getByRole('textbox', { name: /New namespace name/i }), 'zzz-team{Enter}')
    await waitFor(() => expect(mockApi.createNamespace).toHaveBeenCalledWith('zzz-team'))
    await userEvent.click(await screen.findByRole('button', { name: /Read namespace zzz-team/i }))

    await waitFor(() => expect(teamReads()).toBeGreaterThan(readsBeforeDelete))
    // The read is recorded when it starts; wait for its answer before judging the page.
    await waitFor(() => expect(
      qc.getQueryData(['code-review-sage', 'learnings', 'zzz-team']),
    ).toMatchObject({ patterns: [] }))
    expect(screen.queryByText('zzz deleted rule')).not.toBeInTheDocument()
    expect(screen.queryByText('zzz deleted candidate')).not.toBeInTheDocument()
  })
})
