// A reviewer answer written one item per line keeps its lines.
//
// The host's chat keeps single line breaks in agent replies (the `softBreaks`
// option of its MarkdownRenderer), and the user's own turn here is echoed with
// `whitespace-pre-wrap`, so it keeps them too. The reviewer's answer goes through
// the same host renderer and must ask for the same option, or "Checked the
// caller\nChecked the test\nNo change needed" reads as one run-on line.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import type { ChatState, ChatTurn } from '../src/lib/types'

const chatState = vi.fn()

vi.mock('../src/api', () => ({
  sageApi: {
    chatState: (...a: unknown[]) => chatState(...a),
    followupStart: vi.fn(),
  },
  SageApiError: class extends Error {},
}))

// Stands in for the host renderer and records the options it was handed.
vi.mock('@kirocrew/app-sdk/ui', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  MarkdownRenderer: ({ content, softBreaks }: { content: string; softBreaks?: boolean }) => (
    <div data-markdown="" data-soft-breaks={softBreaks ? 'on' : 'off'}>{content}</div>
  ),
}))

const ReviewChat = (await import('../src/components/ReviewChat')).default

function turn(over: Partial<ChatTurn> = {}): ChatTurn {
  return {
    role: 'reviewer',
    text: '',
    thinking: '',
    tools: [],
    refusals: [],
    ts: 1,
    ...over,
  }
}

function state(turns: ChatTurn[]): ChatState {
  return {
    run_id: 'r1',
    change_id: 'c1',
    turns,
    resumable: true,
    reason: '',
    slot_key: 'sage-followup-abc123def456',
    followup_open: false,
  }
}

describe('ReviewChat line breaks', () => {
  it('keeps the single line breaks of a reviewer answer, as the user turn does', async () => {
    const answer = 'Checked the caller\nChecked the test\nNo change needed'
    chatState.mockResolvedValue(state([
      turn({ role: 'user', text: 'Did you check\nthe caller?' }),
      turn({ text: answer }),
    ]))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={qc}>
        <ReviewChat runId="r1" changeId="c1" />
      </QueryClientProvider>,
    )
    fireEvent.click(screen.getByRole('button', { name: /ask the reviewer/i }))
    await waitFor(() => expect(document.querySelector('[data-markdown]')).toBeTruthy())
    const md = document.querySelector('[data-markdown]') as HTMLElement
    expect(md.textContent).toBe(answer)
    expect(md.dataset.softBreaks).toBe('on')
  })
})
