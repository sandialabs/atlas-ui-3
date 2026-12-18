/**
 * Agent mode with no tools selected: warn, don't block (#921 follow-up).
 *
 * With agent mode on but no tools selected, the agent loop has nothing to
 * call. That used to block the send outright; now the send goes through with
 * agent_mode: true and the backend downgrades the turn to a normal chat with
 * its own in-chat note, while the composer shows a persistent warning banner
 * (covered by the ChatArea suite). The real ChatProvider must never swallow
 * the message.
 *
 * The component suites mock ChatContext, so the real `sendChatMessage` never
 * runs there -- this renders the *real* provider with leaf hooks stubbed.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { renderHook, act, waitFor } from '@testing-library/react'

const h = vi.hoisted(() => ({
  sendMessage: vi.fn(() => true),
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
  toastInfo: vi.fn(),
  selectedTools: new Set(),
  ragEnabled: false,
  setAgentPendingQuestion: vi.fn(),
  connected: true,
  settingsLoaded: false,
  autoApprove: false,
  toolNames: [],
  updateSettings: vi.fn((patch) => patch),
}))

vi.mock('../contexts/WSContext', () => ({
  useWS: () => ({
    sendMessage: h.sendMessage,
    isConnected: h.connected,
    addMessageHandler: () => () => {},
  }),
}))

vi.mock('../components/ui/toastContext', () => ({
  useToast: () => ({ error: h.toastError, success: h.toastSuccess, info: h.toastInfo }),
}))

vi.mock('../hooks/chat/useChatConfig', () => ({
  useChatConfig: () => ({
    currentModel: 'test-model',
    user: 'tester@example.com',
    ragServers: [{ server: 'srv', sources: [{ id: 'src1' }] }],
    configReady: false,
    features: {},
    prompts: [],
    appName: 'Atlas',
    isInAdminGroup: false,
    fileExtraction: {},
    setIsCanvasOpen: vi.fn(),
  }),
}))

vi.mock('../hooks/chat/useSelections', async (importActual) => {
  const actual = await importActual()
  return {
    ...actual,
    useSelections: () => ({
      selectedTools: h.selectedTools,
      selectedPrompts: new Set(),
      activePrompts: [],
      activePromptKey: null,
      clearActivePrompt: vi.fn(),
      selectedDataSources: new Set(),
      ragEnabled: h.ragEnabled,
      toggleRagEnabled: vi.fn(),
      complianceLevelFilter: '',
    }),
  }
})

vi.mock('../hooks/useUserPrompts', () => ({ useUserPrompts: () => ({ prompts: [] }) }))

vi.mock('../hooks/chat/useAgentMode', () => ({
  useAgentMode: () => ({
    agentModeEnabled: true,
    agentModeAvailable: true,
    agentMaxSteps: 10,
    setCurrentAgentStep: vi.fn(),
    setAgentPendingQuestion: h.setAgentPendingQuestion,
    agentPendingQuestion: null,
  }),
}))

vi.mock('../hooks/chat/useFiles', () => ({
  useFiles: () => ({
    getTaggedFilesContent: () => ({}),
    setCanvasContent: vi.fn(),
    setCanvasFiles: vi.fn(),
    setCurrentCanvasFileIndex: vi.fn(),
    setCustomUIContent: vi.fn(),
    setSessionFiles: vi.fn(),
    getFileType: vi.fn(),
    canvasContent: null,
    sessionFiles: { files: [], total_files: 0, categories: {} },
  }),
}))

vi.mock('../hooks/useSettings', () => ({
  useSettings: () => ({
    settings: { autoApproveTools: h.autoApprove, autoApproveToolNames: h.toolNames },
    updateSettings: h.updateSettings,
    isLoaded: h.settingsLoaded,
    readLatestSettings: () => h.latest || { autoApproveTools: h.autoApprove, autoApproveToolNames: h.toolNames },
  }),
}))

vi.mock('../hooks/chat/usePersistentState', () => ({
  usePersistentState: (_key, initial) => [initial, vi.fn()],
}))

import { ChatProvider, useChat } from '../contexts/ChatContext'

const wrapper = ({ children }) => <ChatProvider>{children}</ChatProvider>
const renderChat = () => renderHook(() => useChat(), { wrapper })

beforeEach(() => {
  vi.clearAllMocks()
  h.sendMessage.mockImplementation(() => true)
  h.selectedTools = new Set()
  h.ragEnabled = false
  h.connected = true
  h.settingsLoaded = false
  h.autoApprove = false
  h.toolNames = []
  h.latest = null
})

describe('Agent mode with no tools sends anyway (real ChatProvider)', () => {
  it('does not block the send when agent mode is on with no tools', () => {
    const { result } = renderChat()
    let ret
    act(() => { ret = result.current.sendChatMessage('do a task') })

    expect(ret).toBe(true)
    expect(h.sendMessage).toHaveBeenCalledTimes(1)
    expect(h.toastError).not.toHaveBeenCalled()
    const payload = h.sendMessage.mock.calls[0][0]
    expect(payload.agent_mode).toBe(true)
    expect(payload.selected_tools).toEqual([])
    // The server stores this on the run. Absent means off, never a truthy string.
    expect(payload.auto_approve_tools).toBe(false)
    // No RAG toggle and no hand-picked sources: the frame must not claim
    // the source list was expanded on the user's behalf.
    expect(payload.data_sources_auto).toBe(false)
  })

  it('marks the source list auto when the RAG toggle expands it', () => {
    // The RAG toggle on with no source picked sends every reachable id --
    // those were not hand-picked, and the backend suppresses the per-turn
    // stranded-sources warning for them (#930 review).
    h.ragEnabled = true
    const { result } = renderChat()
    act(() => { result.current.sendChatMessage('do a task') })

    const payload = h.sendMessage.mock.calls[0][0]
    expect(payload.selected_data_sources.length).toBeGreaterThan(0)
    expect(payload.data_sources_auto).toBe(true)
  })

  it('sends the same payload once a tool is selected', () => {
    h.selectedTools = new Set(['server_tool1'])
    const { result } = renderChat()
    act(() => { result.current.sendChatMessage('do a task') })

    expect(h.sendMessage).toHaveBeenCalledTimes(1)
    const payload = h.sendMessage.mock.calls[0][0]
    expect(payload.agent_mode).toBe(true)
    expect(payload.selected_tools).toEqual(['server_tool1'])
  })
})

describe('auto-approve is announced when the socket connects', () => {
  it('sends the saved switch after settings load, and retries a failed send', async () => {
    h.connected = false
    h.settingsLoaded = true
    h.autoApprove = false
    let attempts = 0
    h.sendMessage.mockImplementation(() => {
      attempts += 1
      return attempts > 1
    })
    const { rerender } = renderChat()
    expect(h.sendMessage).not.toHaveBeenCalled()

    h.connected = true
    rerender()

    await waitFor(() => {
      const announces = h.sendMessage.mock.calls.filter(
        (call) => call[0]?.type === 'auto_approve_tools',
      )
      expect(announces.length).toBeGreaterThan(1)
      expect(announces[0][0]).toEqual({ type: 'auto_approve_tools', enabled: false, auto_approve_tool_names: [] })
    })
    expect(attempts).toBeGreaterThan(1)
  })

  it('announces the latest persisted value rather than render state', async () => {
    h.connected = true
    h.settingsLoaded = true
    h.autoApprove = true
    h.latest = { autoApproveTools: false, autoApproveToolNames: [] }
    renderChat()
    await waitFor(() => {
      const announces = h.sendMessage.mock.calls.filter(
        (call) => call[0]?.type === 'auto_approve_tools',
      )
      expect(announces[0][0]).toEqual({ type: 'auto_approve_tools', enabled: false, auto_approve_tool_names: [] })
    })
  })

  it('leaves the Always allow list out when this device never chose (#1310)', async () => {
    // A second browser or cleared storage: no list stored here. Sending []
    // would revoke the list another device set on every live run.
    h.connected = true
    h.settingsLoaded = true
    h.toolNames = null
    const { result } = renderChat()
    await waitFor(() => {
      expect(h.sendMessage).toHaveBeenCalledWith({ type: 'auto_approve_tools', enabled: false })
    })
    act(() => { result.current.sendChatMessage('do a task') })
    const payload = h.sendMessage.mock.calls.find((call) => call[0]?.type === 'chat')[0]
    expect(payload).not.toHaveProperty('auto_approve_tool_names')
  })

  it('forwards a change another tab made on this socket', async () => {
    h.connected = true
    h.settingsLoaded = true
    h.autoApprove = true
    const { rerender } = renderChat()
    await waitFor(() => {
      expect(h.sendMessage).toHaveBeenCalledWith({ type: 'auto_approve_tools', enabled: true, auto_approve_tool_names: [] })
    })
    h.sendMessage.mockClear()

    // useSettings adopted another tab's write (storage event).
    h.autoApprove = false
    rerender()

    await waitFor(() => {
      expect(h.sendMessage).toHaveBeenCalledWith({ type: 'auto_approve_tools', enabled: false, auto_approve_tool_names: [] })
    })
    // Re-rendering with the same value sends nothing more.
    h.sendMessage.mockClear()
    rerender()
    expect(h.sendMessage).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'auto_approve_tools' }))
  })

  it('carries the Always allow list on the chat frame (#1310)', () => {
    h.toolNames = ['docs_search']
    const { result } = renderChat()
    act(() => { result.current.sendChatMessage('do a task') })

    const payload = h.sendMessage.mock.calls.find((call) => call[0]?.type === 'chat')[0]
    expect(payload.auto_approve_tools).toBe(false)
    expect(payload.auto_approve_tool_names).toEqual(['docs_search'])
  })

  it('publishes a change to the Always allow list with the switch (#1310)', async () => {
    h.connected = true
    h.settingsLoaded = true
    const { result } = renderChat()
    await waitFor(() => {
      expect(h.sendMessage).toHaveBeenCalledWith({ type: 'auto_approve_tools', enabled: false, auto_approve_tool_names: [] })
    })
    h.sendMessage.mockClear()
    h.updateSettings.mockReturnValueOnce({ autoApproveTools: false, autoApproveToolNames: ['docs_search'] })

    act(() => { result.current.updateSettings({ autoApproveToolNames: ['docs_search'] }) })

    expect(h.sendMessage).toHaveBeenCalledWith({
      type: 'auto_approve_tools', enabled: false, auto_approve_tool_names: ['docs_search'],
    })
  })

  it('forwards a list another tab changed on this socket (#1310)', async () => {
    h.connected = true
    h.settingsLoaded = true
    const { rerender } = renderChat()
    await waitFor(() => {
      expect(h.sendMessage).toHaveBeenCalledWith({ type: 'auto_approve_tools', enabled: false, auto_approve_tool_names: [] })
    })
    h.sendMessage.mockClear()

    h.toolNames = ['docs_search']
    rerender()

    await waitFor(() => {
      expect(h.sendMessage).toHaveBeenCalledWith({
        type: 'auto_approve_tools', enabled: false, auto_approve_tool_names: ['docs_search'],
      })
    })
  })

  it('stops retrying a failing announcement after a bounded number of tries', async () => {
    vi.useFakeTimers()
    try {
      h.connected = true
      h.settingsLoaded = true
      h.sendMessage.mockImplementation(() => false)
      renderChat()
      await vi.advanceTimersByTimeAsync(120000)
      const announces = h.sendMessage.mock.calls.filter(
        (call) => call[0]?.type === 'auto_approve_tools',
      )
      expect(announces.length).toBe(8)
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('stopAgent (real ChatProvider)', () => {
  it('clears a pending agent question along with the run', () => {
    // Otherwise the footer's "waiting for your answer" row and both Stop
    // buttons stay up after Stop with nothing left to answer.
    const { result } = renderChat()
    h.setAgentPendingQuestion.mockClear()
    h.sendMessage.mockClear()

    act(() => { result.current.stopAgent() })

    expect(h.setAgentPendingQuestion).toHaveBeenCalledWith(null)
    expect(h.sendMessage).toHaveBeenCalledWith(expect.objectContaining({ type: 'agent_control', action: 'stop' }))
  })
})
