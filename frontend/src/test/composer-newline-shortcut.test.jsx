/**
 * Composer newline shortcut without a persistent hint (issue #1270).
 *
 * The visible "Press Shift + Enter for new line" text under the message box
 * was removed on every screen size so the composer prioritizes the
 * conversation. The shortcut itself is unchanged: Shift+Enter leaves the
 * browser's default newline insertion alone, and plain Enter sends. Screen
 * readers still get the shortcut through a visually hidden description.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, createEvent, cleanup, waitFor } from '@testing-library/react'
import { BrowserRouter } from 'react-router-dom'
import ChatArea from '../components/ChatArea'
import { useChat } from '../contexts/ChatContext'
import { useWS } from '../contexts/WSContext'
import { SHORT_VIEWPORT_QUERY } from '../hooks/useShortViewport'

vi.mock('../contexts/ChatContext')
vi.mock('../contexts/MarketplaceContext', () => ({
  useMarketplace: () => ({ isComplianceAccessible: () => true }),
  useOptionalMarketplace: () => null,
}))
vi.mock('../contexts/WSContext')

const chatContext = (overrides = {}) => ({
  messages: [{ role: 'assistant', content: 'Earlier answer.' }],
  isWelcomeVisible: false,
  isThinking: false,
  isStreaming: false,
  sendChatMessage: vi.fn(() => true),
  currentModel: 'gpt-4',
  models: [{ name: 'gpt-4', display_name: 'GPT-4', supports_tools: true }],
  tools: [{ key: 'srv_tool', name: 'lookup', server: 'srv' }],
  prompts: [],
  selectedTools: new Set(['srv_tool']),
  selectedPrompts: new Set(),
  toggleTool: vi.fn(),
  togglePrompt: vi.fn(),
  sessionFiles: { files: [], total_files: 0, categories: {} },
  agentModeAvailable: true,
  agentModeEnabled: true,
  setAgentModeEnabled: vi.fn(),
  isAgentRunning: false,
  currentAgentStep: 0,
  agentPendingQuestion: null,
  setAgentPendingQuestion: vi.fn(),
  stopAgent: vi.fn(),
  stopStreaming: vi.fn(),
  answerAgentQuestion: vi.fn(),
  followUpSuggestions: [],
  setFollowUpSuggestions: vi.fn(),
  settings: {},
  features: { workspaces: true, tools: true },
  workspaces: [],
  ...overrides,
})

const VIEWPORTS = [
  // [label, innerWidth, matches the short-viewport query]
  ['phone', 375, false],
  ['short desktop', 1400, true],
  ['tall desktop', 1400, false],
]

describe('composer newline shortcut (issue #1270)', () => {
  const originalMatchMedia = window.matchMedia
  const originalInnerWidth = window.innerWidth

  const setViewport = (width, short) => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: width })
    window.matchMedia = (query) => ({
      matches: query === SHORT_VIEWPORT_QUERY ? short : false,
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
    })
  }

  beforeEach(() => {
    vi.clearAllMocks()
    setViewport(1400, false)
    useWS.mockReturnValue({ isConnected: true, connectionStatus: 'Connected', sendMessage: vi.fn() })
    useChat.mockReturnValue(chatContext())
  })

  afterEach(() => {
    cleanup()
    window.matchMedia = originalMatchMedia
    Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: originalInnerWidth })
  })

  const renderChat = () => render(
    <BrowserRouter>
      <ChatArea />
    </BrowserRouter>
  )

  // Any text naming the shortcut must be the screen-reader-only description.
  const expectNoVisibleHint = () => {
    const mentions = screen.queryAllByText(/Shift ?\+ ?Enter/i)
    expect(mentions).toHaveLength(1)
    expect(mentions[0]).toHaveClass('sr-only')
  }

  it.each(VIEWPORTS)('shows no visible newline hint on a %s, focused or not', (_label, width, short) => {
    setViewport(width, short)
    renderChat()
    const box = screen.getByPlaceholderText(/Type a message/)
    expectNoVisibleHint()
    fireEvent.focus(box)
    expectNoVisibleHint()
    fireEvent.blur(box)
    expectNoVisibleHint()
  })

  it('describes the shortcut to screen readers through aria-describedby', () => {
    renderChat()
    const box = screen.getByPlaceholderText(/Type a message/)
    const describedBy = box.getAttribute('aria-describedby')
    expect(describedBy).toBeTruthy()
    const description = document.getElementById(describedBy)
    expect(description).toHaveClass('sr-only')
    expect(description).toHaveTextContent(/Enter sends/i)
    expect(description).toHaveTextContent(/picks the highlighted suggestion/i)
    expect(description).toHaveTextContent(/Shift\+Enter adds a new line/i)
  })

  it.each(VIEWPORTS)('Shift+Enter inserts a newline and Enter sends on a %s', async (_label, width, short) => {
    setViewport(width, short)
    const sendChatMessage = vi.fn(() => true)
    useChat.mockReturnValue(chatContext({ sendChatMessage }))
    renderChat()
    const box = screen.getByPlaceholderText(/Type a message/)
    fireEvent.change(box, { target: { value: 'first line' } })

    // Shift+Enter is left to the browser, whose default inserts the newline.
    const shiftEnter = createEvent.keyDown(box, { key: 'Enter', shiftKey: true })
    fireEvent(box, shiftEnter)
    expect(shiftEnter.defaultPrevented).toBe(false)
    expect(sendChatMessage).not.toHaveBeenCalled()

    // Plain Enter is taken over by the composer and sends the draft.
    const enter = createEvent.keyDown(box, { key: 'Enter', shiftKey: false })
    fireEvent(box, enter)
    expect(enter.defaultPrevented).toBe(true)
    await waitFor(() => expect(sendChatMessage).toHaveBeenCalledTimes(1))
    expect(sendChatMessage).toHaveBeenCalledWith('first line', expect.any(Object))
  })
})
