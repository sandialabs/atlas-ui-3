/**
 * Chat-bar controls and the sources/tools consolidation (PR #839 UX review).
 *
 * cmlanca asked for the day-to-day controls to move to where the work happens:
 * tools toggled from the chat bar with descriptions rather than a flat list of
 * names, enabled datasets visible as pills, and quick access to data source
 * selection.
 */
import { render, screen, fireEvent, createEvent } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { BrowserRouter } from 'react-router-dom'
import ChatArea from '../components/ChatArea'
import ToolSelector from '../components/ToolSelector'
import EnabledDataSourcesIndicator from '../components/EnabledDataSourcesIndicator'
import { useChat } from '../contexts/ChatContext'
import { useWS } from '../contexts/WSContext'
import { useOptionalMarketplace, useMarketplace } from '../contexts/MarketplaceContext'
import { OPEN_SETTINGS_EVENT, parseOpenSettingsDetail } from '../utils/settingsPanelEvents'

vi.mock('../contexts/ChatContext', () => ({ useChat: vi.fn() }))
vi.mock('../contexts/WSContext', () => ({ useWS: vi.fn() }))
vi.mock('../contexts/MarketplaceContext', () => ({
  useOptionalMarketplace: vi.fn(),
  useMarketplace: vi.fn(),
}))
vi.mock('../components/ui/toastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), dismiss: vi.fn() }),
  useDialog: () => ({ prompt: vi.fn(), confirm: vi.fn() }),
}))

const tools = [{
  server: 'files',
  tools: ['read_file', 'write_file'],
  tools_detailed: [
    { name: 'read_file', description: 'Read a file from the session workspace' },
    { name: 'write_file', description: 'Write a file into the session workspace' },
  ],
}]

const ragSources = [
  { serverName: 'corp', id: 'west', label: 'West Region Fleet' },
  { serverName: 'corp', id: 'east', label: 'East Region Fleet' },
  { serverName: 'corp', id: 'central', label: 'Central Region Fleet' },
  { serverName: 'corp', id: 'exec', label: 'Executive Fleet' },
]

// The chat-bar menu lists what the Tools and Settings panel lists, so its rows
// come from the marketplace filters rather than the raw tool list.
const mockMarketplace = ({ filtered = tools, complianceFiltered = tools } = {}) => {
  useOptionalMarketplace.mockReturnValue({
    getFilteredTools: () => filtered,
    getToolsForSecurityLevel: () => complianceFiltered,
  })
}

describe('ToolSelector in the chat bar', () => {
  let toggleTool

  beforeEach(() => {
    toggleTool = vi.fn()
    useChat.mockReturnValue({
      selectedTools: new Set(['files_read_file']),
      toggleTool,
      features: { tools: true },
    })
    mockMarketplace()
  })

  it('summarises the selection on the closed control', () => {
    render(<ToolSelector />)
    // The count and the word are split so a narrow composer can drop the
    // word visually (#1268); the trigger still reads "1 tool".
    expect(screen.getByRole('button', { name: /^1 tool$/ })).toBeInTheDocument()
    expect(screen.getByText(/^\s*tool$/)).toHaveClass('composer-narrow-sr')
  })

  it('lists each tool with a description and an on/off state', () => {
    render(<ToolSelector />)
    fireEvent.click(screen.getByRole('button', { name: /1 tool/ }))

    expect(screen.getByText('read_file')).toBeInTheDocument()
    expect(screen.getByText('Read a file from the session workspace')).toBeInTheDocument()

    const on = screen.getByRole('button', { name: /read_file/ })
    const off = screen.getByRole('button', { name: /write_file/ })
    expect(on).toHaveAttribute('aria-pressed', 'true')
    expect(off).toHaveAttribute('aria-pressed', 'false')
  })

  it('toggles a tool without leaving the chat bar', () => {
    render(<ToolSelector />)
    fireEvent.click(screen.getByRole('button', { name: /1 tool/ }))
    fireEvent.click(screen.getByRole('button', { name: /write_file/ }))
    expect(toggleTool).toHaveBeenCalledWith('files_write_file')
  })

  it('lists a tool the security level disables, greyed out and not toggleable (issue #1333)', () => {
    mockMarketplace({
      complianceFiltered: [
        ...tools,
        { server: 'restricted', tools: ['lookup'], tools_detailed: [], securityLevelRestricted: true },
      ],
    })
    useChat.mockReturnValue({
      selectedTools: new Set(['files_read_file']),
      toggleTool,
      features: { tools: true, compliance_levels: true },
      complianceLevelFilter: 'HIPAA',
    })
    render(<ToolSelector />)
    fireEvent.click(screen.getByRole('button', { name: /1 tool/ }))

    const row = screen.getByRole('button', { name: /lookup/ })
    expect(row).toHaveAttribute('aria-disabled', 'true')
    expect(row).toHaveAttribute('title', 'Unavailable at the selected security level.')
    expect(screen.getByTestId('security-level-unavailable')).toHaveTextContent(
      'Unavailable at the selected security level.'
    )
    fireEvent.click(row)
    expect(toggleTool).not.toHaveBeenCalled()

    // An unrestricted tool in the same menu still toggles.
    fireEvent.click(screen.getByRole('button', { name: /write_file/ }))
    expect(toggleTool).toHaveBeenCalledWith('files_write_file')
  })

  it('opens the full panel from the footer link', () => {
    const listener = vi.fn()
    window.addEventListener(OPEN_SETTINGS_EVENT, listener)
    render(<ToolSelector />)
    fireEvent.click(screen.getByRole('button', { name: /1 tool/ }))
    fireEvent.click(screen.getByText(/Open Tools and Settings/))
    expect(listener).toHaveBeenCalled()
    expect(listener.mock.calls[0][0].detail).toEqual({ tab: 'tools' })
    window.removeEventListener(OPEN_SETTINGS_EVENT, listener)
  })

  it('renders nothing when the tools feature is off', () => {
    useChat.mockReturnValue({ selectedTools: new Set(), toggleTool, features: {} })
    const { container } = render(<ToolSelector />)
    expect(container).toBeEmptyDOMElement()
  })

  // The menu closed only on outside mousedown, so a keyboard user who opened it
  // had no way to dismiss it and focus was left adrift (PR #839 review).
  it('closes on Escape and returns focus to its button', () => {
    render(<ToolSelector />)
    const trigger = screen.getByRole('button', { name: /1 tool/ })
    fireEvent.click(trigger)
    expect(screen.getByPlaceholderText('Search tools...')).toBeInTheDocument()

    fireEvent.keyDown(document, { key: 'Escape' })

    expect(screen.queryByPlaceholderText('Search tools...')).not.toBeInTheDocument()
    expect(trigger).toHaveFocus()
  })

  // The menu is a popover with a search box, not an ARIA menu, so it says so,
  // and opening it lands keyboard focus in the search rather than leaving it
  // on the trigger. Its footer uses the Tools and Settings glyph (gear and
  // wrench), not a generic sliders icon.
  it('opens as a labelled dialog with focus in the search box', () => {
    render(<ToolSelector />)
    const trigger = screen.getByRole('button', { name: /1 tool/ })
    expect(trigger).toHaveAttribute('aria-haspopup', 'dialog')
    fireEvent.click(trigger)
    const popover = screen.getByRole('dialog', { name: 'Tools' })
    expect(trigger).toHaveAttribute('aria-controls', popover.id)
    expect(screen.getByRole('searchbox', { name: 'Search tools' })).toHaveFocus()
    const footer = screen.getByText(/Open Tools and Settings/)
    expect(footer.querySelector('.lucide-settings')).not.toBeNull()
  })

  // A touch open must not focus the search box: that raises the on-screen
  // keyboard over the popover's rows.
  it.each(['touch', 'pen'])('does not focus the search box when opened by %s', (pointerType) => {
    render(<ToolSelector />)
    const trigger = screen.getByRole('button', { name: /1 tool/ })
    // jsdom has no PointerEvent, so set pointerType on the event by hand.
    const down = createEvent.pointerDown(trigger)
    Object.defineProperty(down, 'pointerType', { value: pointerType })
    fireEvent(trigger, down)
    fireEvent.click(trigger)
    expect(screen.getByRole('searchbox', { name: 'Search tools' })).not.toHaveFocus()
  })

  it('does not carry a touch open over to a later synthetic-click open', () => {
    render(<ToolSelector />)
    const trigger = screen.getByRole('button', { name: /1 tool/ })
    const down = createEvent.pointerDown(trigger)
    Object.defineProperty(down, 'pointerType', { value: 'touch' })
    fireEvent(trigger, down)
    fireEvent.click(trigger)
    fireEvent.click(trigger)
    // A screen reader's click action: no pointerdown, no keydown.
    fireEvent.click(trigger)
    expect(screen.getByRole('searchbox', { name: 'Search tools' })).toHaveFocus()
  })

  // A touch pointerdown that never becomes a click (cancelled tap, drag off)
  // must not leak into the next, pointer-less open.
  it.each([
    ['cancelled', (trigger) => fireEvent(trigger, createEvent.pointerCancel(trigger))],
    ['stale', () => vi.advanceTimersByTime(5000)],
  ])('ignores a %s touch pointerdown on the next synthetic-click open', (_label, settle) => {
    vi.useFakeTimers({ toFake: ['Date'] })
    try {
      render(<ToolSelector />)
      const trigger = screen.getByRole('button', { name: /1 tool/ })
      const down = createEvent.pointerDown(trigger)
      Object.defineProperty(down, 'pointerType', { value: 'touch' })
      fireEvent(trigger, down)
      settle(trigger)
      fireEvent.click(trigger)
      expect(screen.getByRole('searchbox', { name: 'Search tools' })).toHaveFocus()
    } finally {
      vi.useRealTimers()
    }
  })

  it('still focuses the search box when opened with a mouse', () => {
    render(<ToolSelector />)
    const trigger = screen.getByRole('button', { name: /1 tool/ })
    const down = createEvent.pointerDown(trigger)
    Object.defineProperty(down, 'pointerType', { value: 'mouse' })
    fireEvent(trigger, down)
    fireEvent.click(trigger)
    expect(screen.getByRole('searchbox', { name: 'Search tools' })).toHaveFocus()
  })

  // Parity with ToolsPanel (PR #839 review). The menu used to read the raw
  // `tools` list off the chat context, so a tool the panel hid -- its server
  // unselected in the marketplace -- was still listed and toggleable here.
  it('hides tools whose server is not selected in the marketplace', () => {
    mockMarketplace({
      filtered: [{ ...tools[0], tools: ['read_file'] }],
      complianceFiltered: [{ ...tools[0], tools: ['read_file'] }],
    })
    render(<ToolSelector />)
    fireEvent.click(screen.getByRole('button', { name: /1 tool/ }))

    expect(screen.getByText('read_file')).toBeInTheDocument()
    expect(screen.queryByText('write_file')).not.toBeInTheDocument()
  })

  // With compliance levels on, the panel switches filters; the chat bar must
  // switch with it rather than keep showing the unrestricted list.
  it('uses the compliance-filtered list when compliance levels are enabled', () => {
    useChat.mockReturnValue({
      selectedTools: new Set(),
      toggleTool,
      features: { tools: true, compliance_levels: true },
      complianceLevelFilter: 'low',
    })
    mockMarketplace({
      filtered: tools,
      complianceFiltered: [{ ...tools[0], tools: ['write_file'] }],
    })
    render(<ToolSelector />)
    fireEvent.click(screen.getByRole('button', { name: /Tools/ }))

    expect(screen.getByText('write_file')).toBeInTheDocument()
    expect(screen.queryByText('read_file')).not.toBeInTheDocument()
  })
})

describe('EnabledDataSourcesIndicator', () => {
  const renderWith = (keys, overrides = {}) => {
    useChat.mockReturnValue({
      ragSources,
      selectedDataSources: new Set(keys),
      toggleDataSource: vi.fn(),
      features: { rag: true },
      ...overrides,
    })
    return render(<EnabledDataSourcesIndicator />)
  }

  it('stays out of the way when nothing is enabled', () => {
    const { container } = renderWith([])
    expect(container).toBeEmptyDOMElement()
  })

  it('names each enabled dataset as a pill', () => {
    renderWith(['corp:west', 'corp:east'])
    expect(screen.getByText('West Region Fleet')).toBeInTheDocument()
    expect(screen.getByText('East Region Fleet')).toBeInTheDocument()
  })

  it('collapses a long list into an expandable summary', () => {
    renderWith(['corp:west', 'corp:east', 'corp:central', 'corp:exec'])
    expect(screen.queryByText('Executive Fleet')).not.toBeInTheDocument()

    fireEvent.click(screen.getByText('+1 more'))
    expect(screen.getByText('Executive Fleet')).toBeInTheDocument()
  })

  it('removes a dataset from its pill', () => {
    const toggleDataSource = vi.fn()
    renderWith(['corp:west'], { toggleDataSource })
    fireEvent.click(screen.getByRole('button', { name: 'Remove West Region Fleet' }))
    expect(toggleDataSource).toHaveBeenCalledWith('corp:west')
  })

  it('opens the Data Sources tab from its label', () => {
    const listener = vi.fn()
    window.addEventListener(OPEN_SETTINGS_EVENT, listener)
    renderWith(['corp:west'])

    fireEvent.click(screen.getByRole('button', { name: 'Data Sources' }))

    expect(listener).toHaveBeenCalledTimes(1)
    expect(listener.mock.calls[0][0].detail).toEqual({ tab: 'dataSources' })
    expect(parseOpenSettingsDetail(listener.mock.calls[0][0].detail).tab).toBe('dataSources')
    window.removeEventListener(OPEN_SETTINGS_EVENT, listener)
  })

  it('is hidden when RAG is disabled', () => {
    const { container } = renderWith(['corp:west'], { features: {} })
    expect(container).toBeEmptyDOMElement()
  })

  // Mirrors the Active Tools strip directly above it (#870/#871). Without this
  // the dataset pills wrap into a second and third row on a narrow viewport --
  // the exact bug #870 fixed, reintroduced one row down.
  it('keeps the pills to a single scrolling row rather than wrapping', () => {
    renderWith(['corp:west', 'corp:east'])
    const pillRow = screen.getByText('West Region Fleet').closest('.overflow-x-auto')
    expect(pillRow).not.toBeNull()
    expect(pillRow.className).toContain('flex-nowrap')
    expect(pillRow.className).not.toContain('flex-wrap')
  })

  it('does not wrap at the strip root either', () => {
    renderWith(['corp:west'])
    const strip = screen.getByTestId('active-data-sources')
    expect(strip.className).not.toContain('flex-wrap')
  })

  it('keeps the "+N more" toggle outside the scroll region', () => {
    renderWith(['corp:west', 'corp:east', 'corp:central', 'corp:exec'])
    const more = screen.getByText('+1 more')
    expect(more.closest('.overflow-x-auto')).toBeNull()
  })
})

// The footer workspace control is the whole point of PR #917, so its gating
// and opening direction are asserted against the real control row rather
// than the selector in isolation (PR #917 review).
describe('WorkspaceSelector in the chat bar', () => {
  const chatAreaContext = {
    messages: [],
    isWelcomeVisible: true,
    isThinking: false,
    sendChatMessage: vi.fn(),
    currentModel: 'gpt-4',
    models: [],
    tools: [],
    prompts: [],
    personas: [],
    userPrompts: [],
    selectedTools: new Set(),
    selectedPrompts: new Set(),
    selectedDataSources: new Set(),
    toggleTool: vi.fn(),
    togglePrompt: vi.fn(),
    sessionFiles: { files: [], total_files: 0, categories: {} },
    agentModeEnabled: false,
    agentPendingQuestion: null,
    setAgentPendingQuestion: vi.fn(),
    stopAgent: vi.fn(),
    answerAgentQuestion: vi.fn(),
    followUpSuggestions: [],
    setFollowUpSuggestions: vi.fn(),
    contextCompaction: {
      enabled: true,
      usage: {
        estimated_tokens: 2000,
        context_window: 6000,
        usable_tokens: 5000,
        threshold_tokens: 4800,
        window_source: 'config',
        estimate_method: 'tokenizer',
      },
      autoCompact: true,
      setAutoCompact: vi.fn(),
      compactNow: vi.fn(),
    },
    // WorkspaceSelector's state/actions come from the same shared useChat()
    // path the header selector uses.
    workspaces: [],
    activeWorkspaceId: null,
    switchWorkspace: vi.fn(),
    clearActiveWorkspace: vi.fn(),
  }

  const renderChatArea = features => {
    useChat.mockReturnValue({ ...chatAreaContext, features })
    useWS.mockReturnValue({ isConnected: true, sendMessage: vi.fn() })
    useOptionalMarketplace.mockReturnValue(null)
    useMarketplace.mockReturnValue({ isComplianceAccessible: () => true })
    return render(
      <BrowserRouter>
        <ChatArea />
      </BrowserRouter>
    )
  }

  it('places the context meter on the control row under the composer', () => {
    renderChatArea({})
    const meter = screen.getByTestId('context-usage-meter')
    const controls = meter.closest('[aria-label="Chat controls"]')
    expect(controls).not.toBeNull()
    const composer = screen.getByPlaceholderText(/Type a message/)
    expect(composer.compareDocumentPosition(meter) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    // A chip in the wrapping row, not a stretched line of its own.
    expect(meter.className).toContain('whitespace-nowrap')
    expect(meter.parentElement.className).not.toContain('w-full')
  })

  it('renders the workspace control in the chat bar when the workspaces feature is on', () => {
    renderChatArea({ workspaces: true })
    const control = screen.getByRole('button', { name: 'Workspaces' })
    expect(control.closest('[aria-label="Chat controls"]')).not.toBeNull()
  })

  // Mirrors the ToolSelector feature-gating case above: the control belongs
  // to the chat bar only when the feature flag is on.
  it('renders no workspace control when the workspaces feature is off', () => {
    renderChatArea({})
    expect(screen.queryByRole('button', { name: /workspaces/i })).not.toBeInTheDocument()
  })

  it('is hidden when features is undefined', () => {
    renderChatArea(undefined)
    expect(screen.queryByRole('button', { name: /workspaces/i })).not.toBeInTheDocument()
  })

  // The chat bar is pinned to the bottom of the viewport and the chat area
  // root clips overflow, so the panel must open upward like the footer's
  // tool autocomplete, not downward where it is unreachable (PR #917 review).
  it('opens its panel upward from the chat bar', () => {
    renderChatArea({ workspaces: true })
    fireEvent.click(screen.getByRole('button', { name: 'Workspaces' }))
    const panel = screen
      .getByRole('button', { name: 'Workspaces' })
      .closest('.relative')
      .querySelector('.absolute')
    expect(panel).not.toBeNull()
    expect(panel.className).toContain('bottom-full')
    expect(panel.className).not.toContain('top-full')
  })
})
