/**
 * Message-level actions under the message (issue #1268).
 *
 * Copy, Read aloud (with its playback controls) and Correct used to sit in
 * the message header, revealed on hover: after a long answer the reader had
 * to scroll back up, and a touch screen cannot hover. They now sit in one
 * action row under the content and are always visible. User-message
 * actions (Edit, Copy) stay in the bubble header and reveal on hover or
 * focus, with the touch-screen rule in index.css showing them there. Code-block copy buttons
 * are untouched (they live in the block headers, see copy-to-clipboard tests).
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { render, screen, cleanup, within } from '@testing-library/react'
import Message from '../components/Message'
import { copyMessageContent } from '../utils/clipboard'
import { useChat } from '../contexts/ChatContext'

vi.mock('../contexts/ChatContext')

const AVAILABLE = { enabled: true, show_button_by_default: true }

const context = (overrides = {}) => ({
  appName: 'Atlas',
  downloadFile: vi.fn(),
  isSynthesizing: false,
  settings: {},
  audio: { stt: AVAILABLE, tts: AVAILABLE },
  ...overrides,
})

const LONG_REPLY = Array.from({ length: 30 }, (_, i) => `Paragraph ${i + 1} of a long answer.`).join('\n\n')

describe('message action row (#1268)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    useChat.mockReturnValue(context())
  })

  afterEach(cleanup)

  it('puts Copy and Read aloud after the assistant reply content', () => {
    const { container } = render(<Message message={{ role: 'assistant', content: LONG_REPLY }} />)
    const row = screen.getByRole('group', { name: 'Response actions' })
    const copy = within(row).getByTitle('Copy message to clipboard')
    const speak = within(row).getByRole('button', { name: 'Read message aloud' })
    expect(copy).toBeInTheDocument()
    expect(speak).toBeInTheDocument()

    // The row follows the last paragraph of the reply in document order.
    const lastParagraph = within(container).getByText('Paragraph 30 of a long answer.')
    expect(lastParagraph.compareDocumentPosition(row) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()

    // Nothing is left in the header: the author line holds only the name.
    const author = screen.getByText('Atlas')
    expect(author.parentElement.parentElement.querySelectorAll('button')).toHaveLength(0)
  })

  it('shows assistant actions without hover', () => {
    render(<Message message={{ role: 'assistant', content: 'A finished reply.' }} onCorrect={vi.fn()} />)
    const row = screen.getByRole('group', { name: 'Response actions' })
    for (const button of within(row).getAllByRole('button')) {
      expect(button.className).not.toMatch(/(^|\s)opacity-0(\s|$)/)
    }
    expect(within(row).getByRole('button', { name: 'Correct this turn' })).toBeInTheDocument()
  })

  it('has no action row while the reply is still streaming', () => {
    render(<Message message={{ role: 'assistant', content: 'partial', _streaming: true }} />)
    expect(screen.queryByRole('group', { name: 'Response actions' })).toBeNull()
    expect(screen.queryByTitle('Copy message to clipboard')).toBeNull()
  })

  it('keeps user-message actions in the bubble header, revealed on hover or focus', () => {
    render(<Message message={{ role: 'user', content: 'my prompt' }} userIndex={0} onRewind={vi.fn()} />)
    // No action row under a user prompt: it would add height to every bubble.
    expect(screen.queryByTestId('message-actions')).toBeNull()
    const edit = screen.getByRole('button', { name: 'Edit and resubmit message' })
    const copy = screen.getByTitle('Copy message to clipboard')
    for (const button of [edit, copy]) {
      expect(button).toHaveClass('opacity-0', 'group-hover:opacity-100', 'focus-visible:opacity-100')
      // A contrasting chip on the blue bubble, not the muted ghost style
      // used on the gray assistant bubble.
      expect(button).toHaveClass('bg-gray-700', 'text-gray-200')
      expect(button).not.toHaveClass('text-gray-400')
    }
    // Header row: the buttons come before the prompt text.
    const text = screen.getByText('my prompt')
    expect(edit.compareDocumentPosition(text) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('keeps the touch-screen reveal for the hover-only buttons', () => {
    const css = readFileSync(resolve(process.cwd(), 'src/index.css'), 'utf8')
    const touchBlock = css.slice(css.indexOf('@media (hover: none)'))
    const rule = touchBlock.slice(0, touchBlock.indexOf('}'))
    for (const cls of ['.edit-message-button', '.copy-message-button', '.read-aloud-button', '.copy-button']) {
      expect(rule).toContain(cls)
    }
  })

  it('flashes the ghost Copy button with a white icon, then restores it', async () => {
    Object.assign(navigator, { clipboard: { writeText: vi.fn(() => Promise.resolve()) } })
    render(<Message message={{ role: 'assistant', content: 'A finished reply.' }} />)
    const copy = within(screen.getByRole('group', { name: 'Response actions' })).getByTitle('Copy message to clipboard')
    const resting = copy.className
    vi.useFakeTimers()
    try {
      copyMessageContent('A finished reply.', copy)
      await vi.advanceTimersByTimeAsync(0)
      expect(copy).toHaveClass('bg-green-600', 'text-white')
      expect(copy).not.toHaveClass('text-gray-400', 'border-transparent')
      await vi.advanceTimersByTimeAsync(3000)
      expect(copy.className).toBe(resting)
    } finally {
      vi.useRealTimers()
    }
  })
})
