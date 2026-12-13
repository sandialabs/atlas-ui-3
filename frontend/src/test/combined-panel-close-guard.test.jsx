/**
 * The `closeGuardRef` / `requestClose` seam between SettingsPanel and the real
 * ToolsPanel (issue #839 review follow-ups).
 *
 * Unlike combined-tools-settings-panel.test.jsx, this renders the *real*
 * ToolsPanel inside the panel, so the unsaved-selection dialog, the deferred
 * "Full Admin Page" navigation, and Escape deferring to a nested modal are all
 * exercised end to end rather than against a mock.
 */
import { render, screen, fireEvent, within } from '@testing-library/react'
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
import { MemoryRouter } from 'react-router-dom'
import SettingsPanel from '../components/SettingsPanel'
import { ThemeProvider } from '../contexts/ThemeContext'
import { useChat } from '../contexts/ChatContext'
import { useMarketplace } from '../contexts/MarketplaceContext'

vi.mock('../contexts/ChatContext', () => ({ useChat: vi.fn() }))
vi.mock('../contexts/MarketplaceContext', () => ({ useMarketplace: vi.fn() }))
vi.mock('../hooks/useGlobusAuth', () => ({
  useGlobusAuth: () => ({
    authStatus: null, loading: false, error: null,
    fetchAuthStatus: vi.fn(), login: vi.fn(), logout: vi.fn(), isAuthenticated: false,
  })
}))
vi.mock('../hooks/useServerAuthStatus', () => ({
  useServerAuthStatus: () => ({
    authStatus: {}, loading: false, error: null,
    fetchAuthStatus: vi.fn(), uploadToken: vi.fn(), removeToken: vi.fn(),
    getServerAuth: vi.fn(() => null),
  })
}))

const mockNavigate = vi.fn()
vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual('react-router-dom')
  return { ...actual, useNavigate: () => mockNavigate }
})

// "save draft and close" mimics PromptManager after a successful save: it
// calls onSaveAndClose in the same tick, before the parent's copy of the dirty
// flag has caught up -- the race the save-and-close path must tolerate.
vi.mock('../components/PromptManager', () => ({
  default: ({ onDirtyChange, onSaveAndClose }) => (
    <div>
      prompt manager
      <button onClick={() => onDirtyChange?.(true)}>start draft</button>
      <button onClick={() => onSaveAndClose?.()}>save draft and close</button>
    </div>
  )
}))

vi.mock('../components/DataSourcesSelector', () => ({
  default: () => <div>data sources selector</div>,
}))

const testTools = [{
  server: 'test_server',
  description: 'Test server',
  tools: ['fetch', 'search'],
  tools_detailed: [],
  tool_count: 2,
  prompts: [],
  prompt_count: 0,
}]

const renderPanel = (props = {}, chatOverrides = {}) => {
  useChat.mockReturnValue({
    settings: {}, updateSettings: vi.fn(),
    features: { tools: true, custom_prompts: true },
    agentModeAvailable: false,
    isInAdminGroup: false,
    selectedTools: new Set(), selectedPrompts: new Set(),
    addTools: vi.fn(), addPrompts: vi.fn(),
    removeTools: vi.fn(), removePrompts: vi.fn(),
    clearToolsAndPrompts: vi.fn(),
    complianceLevelFilter: 'all',
    tools: testTools, prompts: [],
    ...chatOverrides,
  })
  useMarketplace.mockReturnValue({
    getComplianceFilteredTools: vi.fn(() => testTools),
    getComplianceFilteredPrompts: vi.fn(() => []),
    getFilteredTools: vi.fn(() => testTools),
    getFilteredPrompts: vi.fn(() => []),
  })
  return render(
    <MemoryRouter>
      <ThemeProvider>
        <SettingsPanel isOpen onClose={vi.fn()} initialTab="tools" {...props} />
      </ThemeProvider>
    </MemoryRouter>
  )
}

describe('combined panel close guard, against the real ToolsPanel', () => {
  let rectsSpy

  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    // The admin tab fetches system status on mount.
    global.fetch = vi.fn(() => Promise.resolve({ ok: true, json: () => Promise.resolve({}) }))
    // The shared useFocusTrap filters focusable elements on getClientRects()
    // for visibility; jsdom has no layout and returns none, so pretend every
    // element renders -- the same stub the drawer suite uses.
    rectsSpy = vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([{}])
  })

  afterEach(() => {
    rectsSpy.mockRestore()
  })

  it('raises the unsaved-changes dialog when closing with staged selections', () => {
    const onClose = vi.fn()
    renderPanel({ onClose })

    fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
    fireEvent.click(screen.getByRole('button', { name: /Close tools and settings/ }))

    expect(screen.getByRole('dialog', { name: /Unsaved Changes/ })).toBeInTheDocument()
    expect(onClose).not.toHaveBeenCalled()
  })

  it('closes once the unsaved-changes dialog is answered', () => {
    const onClose = vi.fn()
    renderPanel({ onClose })

    fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
    fireEvent.click(screen.getByRole('button', { name: /Close tools and settings/ }))
    fireEvent.click(within(screen.getByRole('dialog', { name: /Unsaved Changes/ }))
      .getByRole('button', { name: /Discard Changes/ }))

    expect(onClose).toHaveBeenCalled()
  })

  it('defers to a nested modal for Escape', () => {
    const onClose = vi.fn()
    renderPanel({ onClose })

    fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
    fireEvent.click(screen.getByRole('button', { name: /Close tools and settings/ }))
    expect(screen.getByRole('dialog', { name: /Unsaved Changes/ })).toBeInTheDocument()

    // Escape while the prompt is up must not tear the whole panel down.
    fireEvent.keyDown(screen.getByRole('dialog', { name: 'Tools and Settings' }), { key: 'Escape' })
    expect(onClose).not.toHaveBeenCalled()
  })

  it('keeps Tab inside the nested unsaved-changes dialog while it is up', () => {
    // #1039: the shared trap scopes Tab to the innermost open dialog. Before
    // the unification the panel stood down whenever a nested dialog was the
    // topmost modal, so nothing trapped Tab and focus could walk straight
    // out of the guard into the panel behind it.
    renderPanel()

    fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
    fireEvent.click(screen.getByRole('button', { name: /Close tools and settings/ }))
    const guard = screen.getByRole('dialog', { name: /Unsaved Changes/ })

    const guardButtons = within(guard).getAllByRole('button')
    guardButtons[guardButtons.length - 1].focus()
    fireEvent.keyDown(guard, { key: 'Tab' })
    expect(document.activeElement).toBe(guardButtons[0])
  })

  it('lets Escape dismiss the nested dialog without closing the panel', () => {
    const onClose = vi.fn()
    renderPanel({ onClose })

    fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
    fireEvent.click(screen.getByRole('button', { name: /Close tools and settings/ }))
    expect(screen.getByRole('dialog', { name: /Unsaved Changes/ })).toBeInTheDocument()

    // The overlay handles its own Escape now, so it closes and the panel stays.
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('dialog', { name: /Unsaved Changes/ })).not.toBeInTheDocument()
    expect(screen.getByRole('dialog', { name: 'Tools and Settings' })).toBeInTheDocument()
    expect(onClose).not.toHaveBeenCalled()
  })

  it('does not navigate to the full admin page until the guard is answered', () => {
    const onClose = vi.fn()
    renderPanel({ onClose }, { isInAdminGroup: true })

    fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
    fireEvent.click(screen.getByRole('tab', { name: /Admin/ }))
    fireEvent.click(screen.getByRole('button', { name: /Full Admin Page/ }))

    // The guard is up; navigating now would drop the staged selection.
    expect(mockNavigate).not.toHaveBeenCalled()

    fireEvent.click(within(screen.getByRole('dialog', { name: /Unsaved Changes/ }))
      .getByRole('button', { name: /Discard Changes/ }))
    expect(mockNavigate).toHaveBeenCalledWith('/admin')
  })

  it('drops the deferred navigation when the user backs out of the guard', () => {
    renderPanel({}, { isInAdminGroup: true })

    fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
    fireEvent.click(screen.getByRole('tab', { name: /Admin/ }))
    fireEvent.click(screen.getByRole('button', { name: /Full Admin Page/ }))
    const guard = screen.getByRole('dialog', { name: /Unsaved Changes/ })
    fireEvent.click(within(guard).getByRole('button', { name: /^Cancel$/ }))

    expect(mockNavigate).not.toHaveBeenCalled()

    // And a later, clean close must not resurrect the navigation.
    fireEvent.click(screen.getByRole('button', { name: /Close tools and settings/ }))
    fireEvent.click(within(screen.getByRole('dialog', { name: /Unsaved Changes/ }))
      .getByRole('button', { name: /Discard Changes/ }))
    expect(mockNavigate).not.toHaveBeenCalled()
  })

  // "Add from Marketplace" both navigates away and clears the *saved* tool and
  // prompt selections, so it is a close and must go through the same guard
  // (PR #839 review). It used to do both unconditionally, silently wiping saved
  // selections with no dialog at all.
  it('does not clear or navigate for the marketplace until the guard is answered', () => {
    const clearToolsAndPrompts = vi.fn()
    renderPanel({}, { clearToolsAndPrompts })

    fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
    fireEvent.click(screen.getByRole('button', { name: /Add from Marketplace/ }))

    expect(clearToolsAndPrompts).not.toHaveBeenCalled()
    expect(mockNavigate).not.toHaveBeenCalled()

    fireEvent.click(within(screen.getByRole('dialog', { name: /Unsaved Changes/ }))
      .getByRole('button', { name: /Discard Changes/ }))
    expect(clearToolsAndPrompts).toHaveBeenCalled()
    expect(mockNavigate).toHaveBeenCalledWith('/marketplace')
  })

  it('leaves saved selections intact when the marketplace guard is cancelled', () => {
    const clearToolsAndPrompts = vi.fn()
    renderPanel({}, { clearToolsAndPrompts })

    fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
    fireEvent.click(screen.getByRole('button', { name: /Add from Marketplace/ }))
    fireEvent.click(within(screen.getByRole('dialog', { name: /Unsaved Changes/ }))
      .getByRole('button', { name: /^Cancel$/ }))

    expect(clearToolsAndPrompts).not.toHaveBeenCalled()
    expect(mockNavigate).not.toHaveBeenCalled()
    expect(screen.getByRole('dialog', { name: 'Tools and Settings' })).toBeInTheDocument()
  })

  it('goes straight to the marketplace when nothing is staged', () => {
    const clearToolsAndPrompts = vi.fn()
    renderPanel({}, { clearToolsAndPrompts })

    fireEvent.click(screen.getByRole('button', { name: /Add from Marketplace/ }))

    expect(screen.queryByRole('dialog', { name: /Unsaved Changes/ })).not.toBeInTheDocument()
    expect(clearToolsAndPrompts).toHaveBeenCalled()
    expect(mockNavigate).toHaveBeenCalledWith('/marketplace')
  })
})

/**
 * A selection made outside this tab -- the chat-bar tool menu -- while the tab
 * holds staged edits (PR #839 review). The re-seed effect used to bail out
 * entirely while dirty, so the external addition never reached the pending set
 * and the next Save read its absence as a removal and turned the tool back off.
 */
describe('selections changed outside a dirty tools tab', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
  })

  it('keeps an externally added tool through Save instead of removing it', () => {
    const addTools = vi.fn()
    const removeTools = vi.fn()
    const { rerender } = renderPanel({}, { addTools, removeTools })

    // Stage an edit here: 'search' on, so the tab is dirty.
    fireEvent.click(screen.getByRole('button', { name: 'search' }))

    // Meanwhile the chat-bar menu turns 'fetch' on, which lands in the saved
    // set the panel reads from the chat context.
    useChat.mockReturnValue({
      ...useChat(),
      selectedTools: new Set(['test_server_fetch']),
    })
    rerender(
      <MemoryRouter>
        <ThemeProvider>
          <SettingsPanel isOpen onClose={vi.fn()} initialTab="tools" />
        </ThemeProvider>
      </MemoryRouter>
    )

    fireEvent.click(screen.getByRole('button', { name: /Save and Close/ }))

    // 'search' is the staged addition. 'fetch' arrived from outside and is
    // already saved, so it is neither re-added nor -- the bug -- removed.
    expect(addTools).toHaveBeenCalledWith(['test_server_search'])
    expect(removeTools).not.toHaveBeenCalled()
  })

  it('drops an externally removed tool from the pending set', () => {
    const addTools = vi.fn()
    const removeTools = vi.fn()
    const { rerender } = renderPanel({}, {
      addTools,
      removeTools,
      selectedTools: new Set(['test_server_fetch']),
    })

    fireEvent.click(screen.getByRole('button', { name: 'search' }))

    // 'fetch' turned off elsewhere: the pending set must follow, so Save does
    // not resurrect it as an addition.
    useChat.mockReturnValue({ ...useChat(), selectedTools: new Set() })
    rerender(
      <MemoryRouter>
        <ThemeProvider>
          <SettingsPanel isOpen onClose={vi.fn()} initialTab="tools" />
        </ThemeProvider>
      </MemoryRouter>
    )

    fireEvent.click(screen.getByRole('button', { name: /Save and Close/ }))

    expect(addTools).toHaveBeenCalledWith(['test_server_search'])
    expect(removeTools).not.toHaveBeenCalled()
  })
})

/**
 * An in-progress prompt draft is unsaved work too, and gets the same guard.
 */
describe('prompt draft close guard', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
  })

  it('warns before closing over an unfinished prompt', () => {
    const onClose = vi.fn()
    renderPanel({ onClose, initialTab: 'prompts' })

    fireEvent.click(screen.getByRole('button', { name: 'start draft' }))
    fireEvent.click(screen.getByRole('button', { name: /Close tools and settings/ }))

    expect(screen.getByRole('dialog', { name: /Unsaved Prompt/ })).toBeInTheDocument()
    expect(onClose).not.toHaveBeenCalled()
  })

  it('closes once the draft is discarded', () => {
    const onClose = vi.fn()
    renderPanel({ onClose, initialTab: 'prompts' })

    fireEvent.click(screen.getByRole('button', { name: 'start draft' }))
    fireEvent.click(screen.getByRole('button', { name: /Close tools and settings/ }))
    fireEvent.click(screen.getByRole('button', { name: /Discard Changes/ }))

    expect(onClose).toHaveBeenCalled()
  })

  it('asks again after a discard whose close was then aborted', () => {
    const onClose = vi.fn()
    renderPanel({ onClose, initialTab: 'prompts' })

    // Both a prompt draft and a staged tool selection are outstanding.
    fireEvent.click(screen.getByRole('button', { name: 'start draft' }))
    fireEvent.click(screen.getByRole('tab', { name: /Tools & Integrations/ }))
    fireEvent.click(screen.getByRole('button', { name: 'fetch' }))

    fireEvent.click(screen.getByRole('button', { name: /Close tools and settings/ }))
    // Discard the draft, then back out of the tools guard: the close is aborted.
    fireEvent.click(within(screen.getByRole('dialog', { name: /Unsaved Prompt/ }))
      .getByRole('button', { name: /Discard Changes/ }))
    fireEvent.click(within(screen.getByRole('dialog', { name: /Unsaved Changes/ }))
      .getByRole('button', { name: /^Cancel$/ }))
    expect(onClose).not.toHaveBeenCalled()

    // The draft is still there, so the next close must ask about it again.
    fireEvent.click(screen.getByRole('button', { name: /Close tools and settings/ }))
    expect(screen.getByRole('dialog', { name: /Unsaved Prompt/ })).toBeInTheDocument()
  })

  it('keeps the panel open when the user chooses to keep editing', () => {
    const onClose = vi.fn()
    renderPanel({ onClose, initialTab: 'prompts' })

    fireEvent.click(screen.getByRole('button', { name: 'start draft' }))
    fireEvent.click(screen.getByRole('button', { name: /Close tools and settings/ }))
    const guard = screen.getByRole('dialog', { name: /Unsaved Prompt/ })
    fireEvent.click(within(guard).getByRole('button', { name: /^Cancel$/ }))

    expect(onClose).not.toHaveBeenCalled()
    expect(screen.queryByRole('dialog', { name: /Unsaved Prompt/ })).not.toBeInTheDocument()
  })
})

/**
 * Save and Close behaves the same from every tab (issue #1309): the tab's
 * changes are committed, the whole panel closes, and unsaved work on any
 * *other* tab still raises its guard instead of being silently dropped.
 */
describe('Save and Close from every tab', () => {
  let rectsSpy

  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    global.fetch = vi.fn(() => Promise.resolve({ ok: true, json: () => Promise.resolve({}) }))
    rectsSpy = vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([{}])
  })

  afterEach(() => {
    rectsSpy.mockRestore()
  })

  const editTemperature = (value = '0.9') => {
    const [temperature] = screen.getAllByRole('slider')
    fireEvent.change(temperature, { target: { value } })
  }

  const answer = (dialogName, buttonName) => {
    fireEvent.click(within(screen.getByRole('dialog', { name: dialogName }))
      .getByRole('button', { name: buttonName }))
  }

  describe('General tab', () => {
    it('offers Save and Close in place of a commit-and-stay Save', () => {
      renderPanel({ initialTab: 'general' })

      expect(screen.getByRole('button', { name: 'Save and Close' })).toBeEnabled()
      expect(screen.queryByRole('button', { name: 'Save Changes' })).not.toBeInTheDocument()
    })

    it('saves the draft and closes the panel', () => {
      const onClose = vi.fn()
      const updateSettings = vi.fn()
      renderPanel({ onClose, initialTab: 'general' }, { updateSettings })

      editTemperature()
      fireEvent.click(screen.getByRole('button', { name: 'Save and Close' }))

      expect(updateSettings).toHaveBeenCalledWith(expect.objectContaining({ llmTemperature: 0.9 }))
      expect(onClose).toHaveBeenCalledTimes(1)
      expect(screen.queryByRole('dialog', { name: /Unsaved/ })).not.toBeInTheDocument()
    })

    it('closes from a clean General tab too, without writing the untouched draft', () => {
      const onClose = vi.fn()
      const updateSettings = vi.fn()
      renderPanel({ onClose, initialTab: 'general' }, { updateSettings })

      fireEvent.click(screen.getByRole('button', { name: 'Save and Close' }))

      expect(onClose).toHaveBeenCalledTimes(1)
      // The draft may be older than a change another browser tab saved.
      expect(updateSettings).not.toHaveBeenCalled()
    })

    it('still asks about staged tool selections before closing', () => {
      const onClose = vi.fn()
      const updateSettings = vi.fn()
      renderPanel({ onClose }, { updateSettings })

      fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
      fireEvent.click(screen.getByRole('tab', { name: /General/ }))
      editTemperature()
      fireEvent.click(screen.getByRole('button', { name: 'Save and Close' }))

      // General is saved, but the staged tool selection is not dropped.
      expect(updateSettings).toHaveBeenCalledWith(expect.objectContaining({ llmTemperature: 0.9 }))
      expect(screen.getByRole('dialog', { name: /Unsaved Changes/ })).toBeInTheDocument()
      expect(screen.getByRole('tab', { name: /Tools & Integrations/ })).toHaveAttribute('aria-selected', 'true')
      expect(onClose).not.toHaveBeenCalled()

      answer(/Unsaved Changes/, /Discard Changes/)
      expect(onClose).toHaveBeenCalledTimes(1)
    })

    it('still asks about an unfinished prompt before closing', () => {
      const onClose = vi.fn()
      renderPanel({ onClose, initialTab: 'prompts' })

      fireEvent.click(screen.getByRole('button', { name: 'start draft' }))
      fireEvent.click(screen.getByRole('tab', { name: /General/ }))
      fireEvent.click(screen.getByRole('button', { name: 'Save and Close' }))

      expect(screen.getByRole('dialog', { name: /Unsaved Prompt/ })).toBeInTheDocument()
      expect(onClose).not.toHaveBeenCalled()

      // Keeping the draft keeps the panel open.
      answer(/Unsaved Prompt/, /^Cancel$/)
      expect(onClose).not.toHaveBeenCalled()
      expect(screen.getByRole('dialog', { name: 'Tools and Settings' })).toBeInTheDocument()
    })

    it('Cancel discards the General draft without asking about it', () => {
      const onClose = vi.fn()
      const updateSettings = vi.fn()
      renderPanel({ onClose, initialTab: 'general' }, { updateSettings })

      editTemperature()
      fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))

      expect(screen.queryByRole('dialog', { name: /Unsaved Settings/ })).not.toBeInTheDocument()
      expect(updateSettings).not.toHaveBeenCalled()
      expect(onClose).toHaveBeenCalledTimes(1)
    })
  })

  describe('a General draft is guarded from the other tabs', () => {
    it('asks about it when the tools tab saves and closes', () => {
      const onClose = vi.fn()
      const updateSettings = vi.fn()
      const addTools = vi.fn()
      renderPanel({ onClose, initialTab: 'general' }, { updateSettings, addTools })

      editTemperature()
      fireEvent.click(screen.getByRole('tab', { name: /Tools & Integrations/ }))
      fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
      fireEvent.click(screen.getByRole('button', { name: /Save and Close/ }))

      expect(addTools).toHaveBeenCalledWith(['test_server_fetch'])
      expect(screen.getByRole('dialog', { name: /Unsaved Settings/ })).toBeInTheDocument()
      expect(screen.getByRole('tab', { name: /General/ })).toHaveAttribute('aria-selected', 'true')
      expect(onClose).not.toHaveBeenCalled()

      // Saving from the guard writes the draft, then the close goes through --
      // the tools selections were just saved, so they are not asked about.
      answer(/Unsaved Settings/, /Save Changes/)
      expect(updateSettings).toHaveBeenCalledWith(expect.objectContaining({ llmTemperature: 0.9 }))
      expect(screen.queryByRole('dialog', { name: /Unsaved Changes/ })).not.toBeInTheDocument()
      expect(onClose).toHaveBeenCalledTimes(1)
    })

    it('reverts the draft when it is discarded from the guard', () => {
      const onClose = vi.fn()
      const updateSettings = vi.fn()
      renderPanel({ onClose, initialTab: 'general' }, { updateSettings })

      editTemperature()
      fireEvent.click(screen.getByRole('button', { name: /Close tools and settings/ }))
      answer(/Unsaved Settings/, /Discard Changes/)

      expect(updateSettings).not.toHaveBeenCalled()
      expect(onClose).toHaveBeenCalledTimes(1)
      // The panel stays mounted (the mock onClose does not hide it), so the
      // reverted draft is visible.
      expect(screen.getAllByRole('slider')[0]).toHaveValue('0.7')
    })

    it('keeps the panel and the draft when the guard is cancelled', () => {
      const onClose = vi.fn()
      renderPanel({ onClose, initialTab: 'general' })

      editTemperature()
      fireEvent.click(screen.getByRole('tab', { name: /Tools & Integrations/ }))
      fireEvent.click(screen.getByRole('button', { name: /Save and Close/ }))
      answer(/Unsaved Settings/, /^Cancel$/)

      expect(onClose).not.toHaveBeenCalled()
      expect(screen.getAllByRole('slider')[0]).toHaveValue('0.9')
    })

    it('asks about every kind of unsaved work in turn on a plain close', () => {
      const onClose = vi.fn()
      renderPanel({ onClose, initialTab: 'prompts' })

      fireEvent.click(screen.getByRole('button', { name: 'start draft' }))
      fireEvent.click(screen.getByRole('tab', { name: /General/ }))
      editTemperature()
      fireEvent.click(screen.getByRole('tab', { name: /Tools & Integrations/ }))
      fireEvent.click(screen.getByRole('button', { name: 'fetch' }))

      fireEvent.click(screen.getByRole('button', { name: /Close tools and settings/ }))
      answer(/Unsaved Prompt/, /Discard Changes/)
      answer(/Unsaved Settings/, /Discard Changes/)
      expect(onClose).not.toHaveBeenCalled()
      answer(/Unsaved Changes/, /Discard Changes/)
      expect(onClose).toHaveBeenCalledTimes(1)
    })
  })

  describe('Prompts tab', () => {
    it('closes after the prompt editor saves, without asking about the saved draft', () => {
      const onClose = vi.fn()
      renderPanel({ onClose, initialTab: 'prompts' })

      // The draft flag is still set when the editor reports its save.
      fireEvent.click(screen.getByRole('button', { name: 'start draft' }))
      fireEvent.click(screen.getByRole('button', { name: 'save draft and close' }))

      expect(screen.queryByRole('dialog', { name: /Unsaved Prompt/ })).not.toBeInTheDocument()
      expect(onClose).toHaveBeenCalledTimes(1)
    })

    it('still asks about staged tool selections', () => {
      const onClose = vi.fn()
      renderPanel({ onClose })

      fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
      fireEvent.click(screen.getByRole('tab', { name: /Prompts/ }))
      fireEvent.click(screen.getByRole('button', { name: 'save draft and close' }))

      expect(screen.getByRole('dialog', { name: /Unsaved Changes/ })).toBeInTheDocument()
      expect(onClose).not.toHaveBeenCalled()
    })

    it('has a Done button that closes through the prompt-draft guard', () => {
      const onClose = vi.fn()
      renderPanel({ onClose, initialTab: 'prompts' })

      fireEvent.click(screen.getByRole('button', { name: 'start draft' }))
      fireEvent.click(screen.getByRole('button', { name: 'Done' }))

      expect(screen.getByRole('dialog', { name: /Unsaved Prompt/ })).toBeInTheDocument()
      expect(onClose).not.toHaveBeenCalled()
    })
  })

  describe('Tools tab', () => {
    it('still asks about an unfinished prompt after saving selections', () => {
      const onClose = vi.fn()
      const addTools = vi.fn()
      renderPanel({ onClose, initialTab: 'prompts' }, { addTools })

      fireEvent.click(screen.getByRole('button', { name: 'start draft' }))
      fireEvent.click(screen.getByRole('tab', { name: /Tools & Integrations/ }))
      fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
      fireEvent.click(screen.getByRole('button', { name: /Save and Close/ }))

      expect(addTools).toHaveBeenCalledWith(['test_server_fetch'])
      expect(screen.getByRole('dialog', { name: /Unsaved Prompt/ })).toBeInTheDocument()
      expect(onClose).not.toHaveBeenCalled()

      // Discarding the draft finishes the close; the saved selections are not
      // asked about again.
      answer(/Unsaved Prompt/, /Discard Changes/)
      expect(screen.queryByRole('dialog', { name: /Unsaved Changes/ })).not.toBeInTheDocument()
      expect(onClose).toHaveBeenCalledTimes(1)
    })
  })

  // Data Sources apply immediately, User Info has nothing to save, and Admin
  // saves inside its own config editors: each gets a plain Done, not a save
  // step that does not exist.
  describe.each([
    ['Data Sources', 'dataSources', { features: { tools: true, custom_prompts: true, rag: true } }],
    ['User Info', 'userInfo', {}],
    ['Admin', 'admin', { isInAdminGroup: true }],
  ])('%s tab', (label, tabId, chatOverrides) => {
    it('offers Done rather than a save button', () => {
      renderPanel({ initialTab: tabId }, chatOverrides)

      expect(screen.getByRole('tab', { name: new RegExp(label) })).toHaveAttribute('aria-selected', 'true')
      expect(screen.getByRole('button', { name: 'Done' })).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: /Save and Close/ })).not.toBeInTheDocument()
    })

    it('closes from Done when nothing is unsaved', () => {
      const onClose = vi.fn()
      renderPanel({ onClose, initialTab: tabId }, chatOverrides)

      fireEvent.click(screen.getByRole('button', { name: 'Done' }))
      expect(onClose).toHaveBeenCalledTimes(1)
    })

    it('asks about staged tool selections from Done', () => {
      const onClose = vi.fn()
      renderPanel({ onClose }, chatOverrides)

      fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
      fireEvent.click(screen.getByRole('tab', { name: new RegExp(label) }))
      fireEvent.click(screen.getByRole('button', { name: 'Done' }))

      expect(screen.getByRole('dialog', { name: /Unsaved Changes/ })).toBeInTheDocument()
      expect(onClose).not.toHaveBeenCalled()
    })
  })
})
