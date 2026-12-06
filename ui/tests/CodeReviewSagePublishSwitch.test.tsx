// A publish that is still in flight when the reader moves to another pull request
// must not paint its outcome on the pull request now on screen.
//
// The publish bar is not keyed by pull request (the detail pane re-renders the same
// instance with a new `url`), so its mutation outlives the switch.
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useLayoutEffect } from 'react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const mockApi = vi.hoisted(() => ({
  pullRequestSource: vi.fn(),
  pullRequestPendingReview: vi.fn(),
  submitPullRequestReview: vi.fn(),
}))
vi.mock('../src/api', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  sourceApi: mockApi,
}))

import DraftReviewActions from '../src/components/DraftReviewActions'
import { i18nT } from '../src/i18n'

/** The pending label, resolved at call time as the bar does. */
const publishingLabel = () => i18nT('apps.codeReviewSage.components.draftReviewActions.publishing')

const PR_A = 'https://github.com/acme/widgets/pull/12'
const PR_B = 'https://github.com/acme/widgets/pull/13'

const draft = (reviewId: string) => ({
  reviewId, comments: [], body: `[code-review-sage] draft ${reviewId}`,
  commitId: 'abcdef123456', headSha: 'abcdef123456',
  stale: false, contentRedacted: false, autoMergeArmed: false,
  contentDigest: `d${reviewId}`, staleDismissalEnabled: true,
})

function bar(url: string, reviewId: string, client: QueryClient) {
  return (
    <QueryClientProvider client={client}>
      <DraftReviewActions url={url} draftDelivered expectedReviewId={reviewId} />
    </QueryClientProvider>
  )
}

beforeEach(() => {
  Object.values(mockApi).forEach(fn => fn.mockReset())
  mockApi.pullRequestPendingReview.mockImplementation(async (url: string) =>
    draft(url === PR_A ? '1' : '2'))
})

afterEach(() => { vi.unstubAllGlobals() })

/** Wait until the publish mutation has settled, then let React paint it. */
async function settled(client: QueryClient, status: 'success' | 'error') {
  await waitFor(() => expect(client.getMutationCache().getAll()[0].state.status).toBe(status))
  await act(async () => {})
}

async function publishOnA(client: QueryClient) {
  const view = render(bar(PR_A, '1', client))
  fireEvent.click(await screen.findByRole('button', { name: 'Approve' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Approve' }))
  await waitFor(() => expect(mockApi.submitPullRequestReview).toHaveBeenCalledTimes(1))
  return view
}

it('does not report the other pull request as published when its publish lands late', async () => {
  let land: (v: unknown) => void = () => {}
  mockApi.submitPullRequestReview.mockReturnValue(new Promise((resolve) => { land = resolve }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = await publishOnA(client)

  view.rerender(bar(PR_B, '2', client))
  expect(await screen.findByText('[code-review-sage] draft 2')).toBeTruthy()
  land({ submitted: true, event: 'APPROVE' })
  await settled(client, 'success')

  expect(screen.queryByText('Published as')).toBeNull()
  expect(screen.getByRole('button', { name: 'Approve' })).toBeTruthy()
})

it('does not show the other pull request a publish failure that is not its own', async () => {
  let fail: (e: Error) => void = () => {}
  mockApi.submitPullRequestReview.mockReturnValue(new Promise((_r, reject) => { fail = reject }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = await publishOnA(client)

  view.rerender(bar(PR_B, '2', client))
  expect(await screen.findByText('[code-review-sage] draft 2')).toBeTruthy()
  fail(new Error('This draft review is no longer pending.'))
  await settled(client, 'error')

  expect(screen.queryByText(/no longer pending/)).toBeNull()
})

it('offers the verdicts on the new pull request while the old one is still publishing', async () => {
  mockApi.submitPullRequestReview.mockReturnValue(new Promise(() => {}))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = await publishOnA(client)

  view.rerender(bar(PR_B, '2', client))
  const approve = await screen.findByRole('button', { name: 'Approve' })
  expect((approve as HTMLButtonElement).disabled).toBe(false)
  expect(screen.queryByText(publishingLabel())).toBeNull()
})

it('still reports a publish on the same pull request', async () => {
  mockApi.submitPullRequestReview.mockResolvedValue({ submitted: true, event: 'APPROVE' })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  await publishOnA(client)
  expect(await screen.findByText('Published as')).toBeTruthy()
})

it('does not report an old draft as published when a later run replaced it mid-publish', async () => {
  let land: (v: unknown) => void = () => {}
  mockApi.submitPullRequestReview.mockReturnValue(new Promise((resolve) => { land = resolve }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = await publishOnA(client)

  mockApi.pullRequestPendingReview.mockImplementation(async () => draft('3'))
  view.rerender(bar(PR_A, '3', client))
  expect(await screen.findByText('[code-review-sage] draft 3')).toBeTruthy()
  land({ submitted: true, event: 'APPROVE' })
  await settled(client, 'success')

  expect(screen.queryByText('Published as')).toBeNull()
  expect(screen.getByRole('button', { name: 'Approve' })).toBeTruthy()
})

it('refreshes the pull request that was published, not the one now on screen', async () => {
  let land: (v: unknown) => void = () => {}
  mockApi.submitPullRequestReview.mockReturnValue(new Promise((resolve) => { land = resolve }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const refreshed = vi.spyOn(client, 'invalidateQueries')
  const view = await publishOnA(client)

  view.rerender(bar(PR_B, '2', client))
  expect(await screen.findByText('[code-review-sage] draft 2')).toBeTruthy()
  land({ submitted: true, event: 'APPROVE' })
  await settled(client, 'success')

  const urls = refreshed.mock.calls.map(([filters]) => filters?.queryKey?.[1])
  expect(urls).toContain(PR_A)
  expect(urls).not.toContain(PR_B)
})

it('holds the verdicts back on return to a pull request whose publish is still in flight', async () => {
  mockApi.submitPullRequestReview.mockReturnValue(new Promise(() => {}))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = await publishOnA(client)

  view.rerender(bar(PR_B, '2', client))
  expect(await screen.findByText('[code-review-sage] draft 2')).toBeTruthy()
  view.rerender(bar(PR_A, '1', client))
  expect(await screen.findByText('[code-review-sage] draft 1')).toBeTruthy()

  const approve = screen.getByRole('button', { name: 'Approve' }) as HTMLButtonElement
  expect(approve.disabled).toBe(true)
  expect(screen.getByText(publishingLabel())).toBeTruthy()
})

it('paints the right publish state in the first frame after each switch', async () => {
  // Cached, fresh drafts: the switch causes no read, so the first commit is the
  // frame a click can land on. The probe, a sibling rendered after the bar, reads
  // the bar's DOM in a layout effect, i.e. right after the frame the parent caused.
  mockApi.submitPullRequestReview.mockReturnValue(new Promise(() => {}))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  client.setQueryData(['code-review-sage-draft', PR_B, '2'], draft('2'))
  const firstFrame: boolean[] = []
  function Probe() {
    useLayoutEffect(() => {
      const approve = screen.queryByRole('button', { name: 'Approve' }) as HTMLButtonElement | null
      firstFrame.push(!!approve?.disabled)
    })
    return null
  }
  const probed = (url: string, reviewId: string) => <>{bar(url, reviewId, client)}<Probe /></>

  const view = await publishOnA(client)
  view.rerender(probed(PR_A, '1'))
  view.rerender(probed(PR_B, '2'))
  view.rerender(probed(PR_A, '1'))

  // [A while publishing, first frame of B, first frame of A again]
  expect(firstFrame).toEqual([true, false, true])
  expect(mockApi.pullRequestPendingReview).toHaveBeenCalledTimes(1)
})
