/**
 * Mid-run refresh of a joined conversation (parallel-run tool-call visibility).
 *
 * A conversation opened while its run is still executing receives none of the
 * frames the run goes on to emit -- they stay bound to the socket that started
 * it -- so a tool call that lands afterwards is invisible until the run ends
 * and the final reload runs. ChatContext now polls the run's live record while
 * this view is the joined one and appends what has appeared since, using the
 * same reconciliation as the run-end reload.
 *
 * Renders the real ChatProvider (leaf hooks stubbed) and drives the real
 * websocket handler, so the gate that decides whether to poll is the one the
 * app actually uses.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { renderHook, act } from '@testing-library/react'
import { applyRunEndRefresh } from '../utils/runEndRefresh'
import { resetInterruptedRunNotices } from '../handlers/chat/websocketHandlers'

const h = vi.hoisted(() => ({
  sendMessage: vi.fn(() => true),
  handlers: new Set(),
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
  toastInfo: vi.fn(),
  applyWorkspace: vi.fn(),
  snapshotSelections: vi.fn(() => ({})),
  wsState: { workspaces: [], loaded: true, error: null },
  activeWorkspaceId: null,
  setActiveWorkspaceId: vi.fn(),
  configReady: true,
  chatHistoryEnabled: true,
  workspacesEnabled: false,
  isConnected: true,
  setCanvasContent: vi.fn(),
  setCustomUIContent: vi.fn(),
  setSessionFiles: vi.fn(),
  switchCanvasConversation: vi.fn(),
  mergeCanvasDocuments: vi.fn(),
  saveLocalConv: vi.fn(() => Promise.resolve()),
  saveMode: 'server',
  fetchMock: vi.fn(),
}))

vi.mock('../contexts/WSContext', () => ({
  useWS: () => ({
    sendMessage: h.sendMessage,
    isConnected: h.isConnected,
    addMessageHandler: (fn) => {
      h.handlers.add(fn)
      return () => h.handlers.delete(fn)
    },
  }),
}))

vi.mock('../components/ui/toastContext', () => ({
  useToast: () => ({ error: h.toastError, success: h.toastSuccess, info: h.toastInfo }),
}))

vi.mock('../hooks/chat/useChatConfig', () => ({
  useChatConfig: () => ({
    currentModel: 'test-model',
    user: 'tester@example.com',
    ragServers: [],
    tools: [{ server: 'files', tools: ['read', 'write'] }],
    configReady: h.configReady,
    features: { chat_history: h.chatHistoryEnabled, workspaces: h.workspacesEnabled },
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
      selectedTools: new Set(),
      selectedPrompts: new Set(),
      activePrompts: [],
      activePromptKey: null,
      clearActivePrompt: vi.fn(),
      selectedDataSources: new Set(),
      ragEnabled: false,
      toggleRagEnabled: vi.fn(),
      complianceLevelFilter: '',
      addTools: vi.fn(),
      removeTools: vi.fn(),
      addPrompts: vi.fn(),
      removePrompts: vi.fn(),
      addDataSources: vi.fn(),
      clearDataSources: vi.fn(),
      toggleTool: vi.fn(),
      togglePrompt: vi.fn(),
      toggleDataSource: vi.fn(),
      makePromptActive: vi.fn(),
      setSinglePrompt: vi.fn(),
      clearToolsAndPrompts: vi.fn(),
      setComplianceLevelFilter: vi.fn(),
      setRagEnabled: vi.fn(),
      applyWorkspace: h.applyWorkspace,
      snapshotSelections: h.snapshotSelections,
    }),
  }
})

vi.mock('../hooks/useUserPrompts', () => ({ useUserPrompts: () => ({ prompts: [] }) }))
vi.mock('../hooks/usePersonas', () => ({ usePersonas: () => ({ personas: [], loading: false, loaded: true, error: null }) }))

vi.mock('../hooks/chat/useAgentMode', () => ({
  useAgentMode: () => ({
    agentModeEnabled: false,
    agentMaxSteps: 10,
    setCurrentAgentStep: vi.fn(),
    setAgentPendingQuestion: vi.fn(),
    agentPendingQuestion: null,
  }),
}))

vi.mock('../hooks/chat/useFiles', () => ({
  useFiles: () => ({
    getTaggedFilesContent: () => ({}),
    setCanvasContent: h.setCanvasContent,
    setCanvasFiles: vi.fn(),
    setCurrentCanvasFileIndex: vi.fn(),
    setCustomUIContent: h.setCustomUIContent,
    setSessionFiles: h.setSessionFiles,
    switchCanvasConversation: h.switchCanvasConversation,
    mergeCanvasDocuments: h.mergeCanvasDocuments,
    getFileType: vi.fn(),
    canvasContent: h.canvasContent,
    sessionFiles: { files: [], total_files: 0, categories: {} },
  }),
}))

vi.mock('../utils/localConversationDB', () => ({
  saveConversation: (...args) => h.saveLocalConv(...args),
  getConversation: vi.fn(),
  listConversations: vi.fn(() => Promise.resolve([])),
  deleteConversation: vi.fn(),
}))

vi.mock('../hooks/useSettings', () => ({
  useSettings: () => ({ settings: {}, updateSettings: vi.fn() }),
}))

vi.mock('../hooks/chat/usePersistentState', () => ({
  usePersistentState: (key, initial) => {
    if (key === 'chatui-active-workspace') return [h.activeWorkspaceId, h.setActiveWorkspaceId]
    if (key === 'chatui-save-mode') return [h.saveMode, vi.fn()]
    return [initial, vi.fn()]
  },
}))

vi.mock('../hooks/useWorkspaces', () => ({
  useWorkspaces: () => ({
    workspaces: h.wsState.workspaces,
    loading: false,
    loaded: h.wsState.loaded,
    error: h.wsState.error,
    fetchWorkspaces: vi.fn(),
    createWorkspace: vi.fn(),
    updateWorkspace: vi.fn(),
    deleteWorkspace: vi.fn(),
  }),
  isStaleWorkspacePointer: () => false,
}))

import { ChatProvider, useChat } from '../contexts/ChatContext'

const wrapper = ({ children }) => <ChatProvider>{children}</ChatProvider>
const renderChat = () => renderHook(() => useChat(), { wrapper })

const dispatchFrame = (frame) => {
  act(() => {
    for (const fn of h.handlers) fn(frame)
  })
}

const storedChat = (role, content) => ({
  role,
  content,
  timestamp: '2026-01-01T00:00:00Z',
  message_type: 'chat',
})
const storedToolCall = (toolCallId, toolName) => ({
  role: 'tool',
  content: `Tool call: ${toolCallId}`,
  timestamp: '2026-01-01T00:00:01Z',
  message_type: 'tool_call',
  metadata: {
    tool_call_id: toolCallId,
    tool_name: toolName,
    server_name: toolName.split('_')[0],
    arguments: { seconds: 5 },
    result: 'ok',
    status: 'completed',
  },
})

const liveRecord = (extraToolRow, streamingText) => ({
  id: 'conv-1',
  in_flight: true,
  run_id: 'run-1',
  metadata: {},
  streaming_text: streamingText,
  messages: [
    storedChat('user', 'What is the weather'),
    storedToolCall('call-bash', 'basic_fns_bash'),
    ...(extraToolRow ? [extraToolRow] : []),
  ],
})

beforeEach(() => {
  resetInterruptedRunNotices()
  vi.clearAllMocks()
  h.sendMessage.mockImplementation(() => true)
  h.handlers.clear()
  h.wsState.workspaces = []
  h.wsState.loaded = true
  h.wsState.error = null
  h.activeWorkspaceId = null
  h.configReady = true
  h.chatHistoryEnabled = true
  h.workspacesEnabled = false
  h.isConnected = true
  h.saveMode = 'server'
  h.canvasContent = null
  h.saveLocalConv.mockImplementation(() => Promise.resolve())
  vi.stubGlobal('fetch', h.fetchMock)
  h.fetchMock.mockResolvedValue({ ok: true, json: async () => ({}) })
})

describe('same-conversation WebSocket reconnect (issue #1005)', () => {
  const setConnected = async (rerender, connected) => {
    await act(async () => {
      h.isConnected = connected
      rerender()
    })
  }

  it('reloads missed rows and partial text, then keeps polling until the run ends', async () => {
    vi.useFakeTimers()
    try {
      const { result, rerender, unmount } = renderChat()
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1', messages: [storedChat('user', 'What is the weather')],
        })
      })
      dispatchFrame({ type: 'run_started', conversation_id: 'conv-1', run_id: 'run-1' })
      dispatchFrame({
        type: 'tool_start', conversation_id: 'conv-1', run_id: 'run-1',
        tool_call_id: 'call-bash', tool_name: 'basic_fns_bash', arguments: {},
      })
      dispatchFrame({
        type: 'token_stream', conversation_id: 'conv-1', run_id: 'run-1', token: 'Working', is_first: true,
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(30) })
      expect(result.current.messages.find(m => m._streaming)?.content).toBe('Working')
      expect(h.fetchMock.mock.calls.filter(([url]) => String(url).includes('/api/conversations/'))).toHaveLength(0)

      await setConnected(rerender, false)
      let record = liveRecord(storedToolCall('call-sleep', 'atlas_sleep'), 'Working on it')
      h.fetchMock.mockImplementation(async (url) => ({
        ok: true, json: async () => String(url).includes('/api/conversations/conv-1') ? record : {},
      }))
      await setConnected(rerender, true)
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running' }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(30) })
      expect(result.current.activeConversationId).toBe('conv-1')
      expect(result.current.messages.filter(m => m.tool_call_id === 'call-bash')).toHaveLength(1)
      expect(result.current.messages.filter(m => m.tool_call_id === 'call-sleep')).toHaveLength(1)
      expect(result.current.messages.filter(m => m._streaming)).toHaveLength(1)
      expect(result.current.messages.find(m => m._streaming)).toMatchObject({
        content: 'Working on it', _replayed: true,
      })
      // The socket answers a reconnect with its own `runs_snapshot`, so the
      // resync must not add a second `list_runs` on top of the one the
      // connect-up effect already sends.
      expect(h.sendMessage.mock.calls.filter(
        c => c[0]?.type === 'list_runs' && c[0]?.conversation_id === 'conv-1',
      )).toHaveLength(1)
      expect(h.sendMessage).toHaveBeenCalledWith(expect.objectContaining({
        type: 'restore_conversation', conversation_id: 'conv-1',
      }))

      record = liveRecord(storedToolCall('call-next', 'atlas_sleep'), 'More progress')
      record.messages.splice(2, 0, storedToolCall('call-sleep', 'atlas_sleep'))
      await act(async () => { await vi.advanceTimersByTimeAsync(3100) })
      expect(result.current.messages.filter(m => m.tool_call_id === 'call-next')).toHaveLength(1)
      expect(result.current.messages.find(m => m._streaming)?.content).toBe('More progress')

      record = { id: 'conv-1', messages: [...record.messages, storedChat('assistant', 'All done')] }
      dispatchFrame({
        type: 'run_status',
        run: { conversation_id: 'conv-1', run_id: 'run-1', status: 'completed' },
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(2600) })
      expect(result.current.runEndedConversationId).toBe('conv-1')
      // Sidebar consumes this obligation through the shared run-end path.
      await act(async () => {
        applyRunEndRefresh({
          fullConv: record,
          refreshJoinedConversation: result.current.refreshJoinedConversation,
          loadSavedConversation: result.current.loadSavedConversation,
        })
        result.current.clearRunEndedConversation()
      })
      expect(result.current.messages.at(-1).content).toBe('All done')
      expect(result.current.messages.some(m => m._streaming)).toBe(false)
      expect(result.current.messages.filter(m => m.tool_call_id === 'call-bash')).toHaveLength(1)
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('shows the final transcript when the run completed while disconnected', async () => {
    const { result, rerender, unmount } = renderChat()
    await act(async () => {
      await result.current.loadSavedConversation({
        id: 'conv-1', messages: [storedChat('user', 'What is the weather')],
      })
    })
    dispatchFrame({ type: 'run_started', conversation_id: 'conv-1', run_id: 'run-1' })
    await setConnected(rerender, false)
    const record = {
      id: 'conv-1',
      messages: [
        storedChat('user', 'What is the weather'),
        storedToolCall('call-bash', 'basic_fns_bash'),
        storedChat('assistant', 'Clear skies'),
      ],
    }
    h.fetchMock.mockResolvedValue({ ok: true, json: async () => record })
    await setConnected(rerender, true)
    dispatchFrame({ type: 'runs_snapshot', runs: [] })
    expect(result.current.messages.map(m => m.content)).toEqual(record.messages.map(m => m.content))
    expect(result.current.messages.some(m => m._streaming)).toBe(false)
    unmount()
  })

  it.each(['navigation', 'disconnect'])('ignores a reconnect response after %s', async (change) => {
    const { result, rerender, unmount } = renderChat()
    await act(async () => {
      await result.current.loadSavedConversation({
        id: 'conv-1', messages: [storedChat('user', 'Original')],
      })
    })
    await setConnected(rerender, false)
    let resolveFetch
    h.fetchMock.mockImplementation(() => new Promise(resolve => { resolveFetch = resolve }))
    await setConnected(rerender, true)
    expect(resolveFetch).toBeTypeOf('function')
    if (change === 'navigation') {
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-2', messages: [storedChat('user', 'Another conversation')],
        })
      })
    } else {
      await setConnected(rerender, false)
    }
    const before = result.current.messages
    await act(async () => {
      resolveFetch({ ok: true, json: async () => liveRecord(null, 'Stale response') })
    })
    expect(result.current.messages).toBe(before)
    unmount()
  })

  it.each(['local', 'none'])('does not reload browser-only conversations in %s save mode', async (saveMode) => {
    h.saveMode = saveMode
    const { result, rerender, unmount } = renderChat()
    await act(async () => {
      await result.current.loadSavedConversation({
        id: 'conv-1', messages: [storedChat('user', 'Browser only')],
      })
    })
    await setConnected(rerender, false)
    h.fetchMock.mockClear()
    await setConnected(rerender, true)
    expect(h.fetchMock.mock.calls.filter(([url]) => String(url).includes('/api/conversations/'))).toHaveLength(0)
    unmount()
  })

  it('preserves canvas, session files and the current workspace across a reconnect', async () => {
    h.workspacesEnabled = true
    h.wsState.workspaces = [{ id: 'ws-saved', name: 'Saved workspace', config: {} }]
    h.activeWorkspaceId = 'ws-current'
    const { result, rerender, unmount } = renderChat()
    await act(async () => {
      await result.current.loadSavedConversation({
        id: 'conv-1',
        metadata: { workspace_id: 'ws-saved' },
        messages: [storedChat('user', 'Original')],
      })
    })
    // Drop the load's own calls so only the reconnect can dirty them.
    h.setCanvasContent.mockClear()
    h.setCustomUIContent.mockClear()
    h.setSessionFiles.mockClear()
    h.applyWorkspace.mockClear()
    h.setActiveWorkspaceId.mockClear()

    await setConnected(rerender, false)
    // A changed record so the resync actually runs.
    h.fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({
        id: 'conv-1',
        in_flight: false,
        metadata: { workspace_id: 'ws-saved' },
        messages: [storedChat('user', 'Original'), storedChat('assistant', 'Missed answer')],
      }),
    })
    await setConnected(rerender, true)
    await act(async () => {})

    expect(result.current.messages.at(-1).content).toBe('Missed answer')
    expect(h.setCanvasContent).not.toHaveBeenCalled()
    expect(h.setCustomUIContent).not.toHaveBeenCalled()
    expect(h.setSessionFiles).not.toHaveBeenCalled()
    // The user's deliberate switch away from the stored workspace stands.
    expect(h.applyWorkspace).not.toHaveBeenCalled()
    expect(h.setActiveWorkspaceId).not.toHaveBeenCalled()
    unmount()
  })

  it.each([
    ['non-OK response', { ok: false, status: 500, json: async () => ({}) }],
    ['rejection', new Error('network down')],
    ['error payload', { ok: true, json: async () => ({ error: 'gone' }) }],
    ['mismatched id', { ok: true, json: async () => ({ id: 'conv-2', messages: [storedChat('assistant', 'Wrong')] }) }],
  ])('leaves messages unchanged when the reconnect fetch returns a %s', async (_label, response) => {
    const { result, rerender, unmount } = renderChat()
    await act(async () => {
      await result.current.loadSavedConversation({
        id: 'conv-1', messages: [storedChat('user', 'Original')],
      })
    })
    await setConnected(rerender, false)
    if (response instanceof Error) h.fetchMock.mockRejectedValue(response)
    else h.fetchMock.mockResolvedValue(response)
    const before = result.current.messages
    await setConnected(rerender, true)
    await act(async () => {})
    expect(result.current.messages).toBe(before)
    unmount()
  })

  it('skips the resync when an idle conversation matches what is on screen', async () => {
    const { result, rerender, unmount } = renderChat()
    await act(async () => {
      await result.current.loadSavedConversation({
        id: 'conv-1', messages: [storedChat('user', 'Original')],
      })
    })
    await setConnected(rerender, false)
    // Same transcript the view already shows: no reload, no re-seed.
    h.fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: 'conv-1', in_flight: false, metadata: {}, messages: [storedChat('user', 'Original')] }),
    })
    h.sendMessage.mockClear()
    h.setCanvasContent.mockClear()
    await setConnected(rerender, true)
    await act(async () => {})
    expect(h.sendMessage.mock.calls.filter(c => c[0]?.type === 'restore_conversation')).toHaveLength(0)
    expect(h.setCanvasContent).not.toHaveBeenCalled()
    unmount()
  })

  it.each([true, false])('invalidates a pending reconnect snapshot only when a new turn is sent (sent=%s)', async (sent) => {
    const { result, rerender, unmount } = renderChat()
    await act(async () => {
      await result.current.loadSavedConversation({
        id: 'conv-1', messages: [storedChat('user', 'Original')],
      })
    })
    await setConnected(rerender, false)
    let resolveFetch
    h.fetchMock.mockImplementation(() => new Promise(resolve => { resolveFetch = resolve }))
    await setConnected(rerender, true)
    h.sendMessage.mockReturnValue(sent)
    act(() => {
      expect(result.current.sendChatMessage('New turn')).toBe(sent)
    })
    const before = result.current.messages
    await act(async () => {
      resolveFetch({
        ok: true, json: async () => ({
          id: 'conv-1',
          messages: [storedChat('user', 'Original'), storedChat('assistant', 'Old answer')],
        }),
      })
    })
    if (sent) {
      expect(result.current.messages).toBe(before)
      expect(result.current.messages.at(-1).content).toBe('New turn')
      expect(result.current.isThinking).toBe(true)
    } else {
      expect(result.current.messages.at(-1).content).toBe('Old answer')
    }
    unmount()
  })
})

describe('mid-run live refresh of a joined conversation', () => {
  it('appends a tool row that lands while the answer is still in progress', async () => {
    vi.useFakeTimers()
    try {
      const sleepRow = storedToolCall('call-sleep', 'atlas_sleep')
      h.fetchMock.mockImplementation(async (url) => {
        if (String(url).includes('/api/conversations/conv-1')) {
          return { ok: true, json: async () => liveRecord(sleepRow, 'Working on it') }
        }
        return { ok: false, status: 404, json: async () => ({}) }
      })

      const { result } = renderChat()
      // The run is tracked as active, then the conversation is opened from a
      // tab that receives no further frames (that is what the placeholder
      // marks).
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ run_id: 'run-1', conversation_id: 'conv-1', status: 'running', created_at: 1 }],
      })
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1',
          in_flight: true,
          run_id: 'run-1',
          streaming_text: 'Working',
          metadata: {},
          messages: [storedChat('user', 'What is the weather'), storedToolCall('call-bash', 'basic_fns_bash')],
        })
      })

      // The poll fires immediately on enable, then again each interval.
      await act(async () => { await vi.advanceTimersByTimeAsync(5000) })

      const toolIds = result.current.messages.filter(m => m.type === 'tool_call').map(m => m.tool_call_id)
      expect(toolIds).toEqual(['call-bash', 'call-sleep'])
      // The open bubble tracks the newest segment rather than the seed.
      const bubble = result.current.messages.find(m => m._streaming)
      expect(bubble.content).toBe('Working on it')
      // The mid-run pass did not claim the run-end obligation.
      expect(result.current.runEndedConversationId).toBeNull()

      // A later poll that finds nothing new dispatches nothing: the message
      // list keeps its identity, so an idle poll does not re-render the
      // transcript (or re-stamp the bubble's timestamp) every interval.
      const settledMessages = result.current.messages
      await act(async () => { await vi.advanceTimersByTimeAsync(3200) })
      expect(result.current.messages).toBe(settledMessages)

      // A changed streaming segment with the same rows is real movement and
      // must still reach the bubble on the next pass.
      h.fetchMock.mockImplementation(async (url) => {
        if (String(url).includes('/api/conversations/conv-1')) {
          return { ok: true, json: async () => liveRecord(sleepRow, 'Working on it some more') }
        }
        return { ok: false, status: 404, json: async () => ({}) }
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(3200) })
      const bubbleAfter = result.current.messages.find(m => m._streaming)
      expect(bubbleAfter.content).toBe('Working on it some more')
    } finally {
      vi.useRealTimers()
    }
  })

  it('retires the reopen notice as the run advances and keeps one placeholder for 22 tool steps (issue #1193)', async () => {
    vi.useFakeTimers()
    try {
      const toolRows = n => Array.from({ length: n }, (_, i) => storedToolCall(`call-${i + 1}`, 'notes_search'))
      const record = (n, streamingText) => ({
        id: 'conv-1',
        in_flight: true,
        run_id: 'run-1',
        metadata: {},
        streaming_text: streamingText,
        messages: [storedChat('user', 'Tidy my notes'), ...toolRows(n)],
      })
      // One poll interval per step: a longer step would drift until two polls
      // share one act(), and the second would read the list before React
      // had committed the first.
      const STEP_MS = 3000
      let current = record(1)
      h.fetchMock.mockImplementation(async (url) => {
        if (String(url).includes('/api/conversations/conv-1')) return { ok: true, json: async () => current }
        return { ok: false, status: 404, json: async () => ({}) }
      })

      const { result } = renderChat()
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ run_id: 'run-1', conversation_id: 'conv-1', status: 'running', created_at: 1 }],
      })
      // Reopened between steps: one finished tool call, no open segment.
      await act(async () => { await result.current.loadSavedConversation(record(1)) })
      const placeholders = () => result.current.messages.filter(m => m._streaming)
      expect(placeholders()).toHaveLength(1)
      expect(placeholders()[0]._seed).toBe(true)
      expect(placeholders()[0]._stepAdvanced).toBe(false)

      // A poll that finds the same record is not progress: the notice stands.
      await act(async () => { await vi.advanceTimersByTimeAsync(STEP_MS) })
      expect(placeholders()[0]._stepAdvanced).toBe(false)

      const firstRow = result.current.messages.find(m => m.tool_call_id === 'call-1')
      for (let n = 2; n <= 22; n += 1) {
        current = record(n)
        await act(async () => { await vi.advanceTimersByTimeAsync(STEP_MS) })
        expect(result.current.messages.filter(m => m.type === 'tool_call')).toHaveLength(n)
        // Still exactly one placeholder -- the poll is gated on it -- and it
        // is last, but it no longer claims an unfinished answer.
        expect(placeholders()).toHaveLength(1)
        expect(placeholders()[0]._seed).toBe(true)
        expect(placeholders()[0]._stepAdvanced).toBe(true)
        expect(result.current.messages.at(-1)).toBe(placeholders()[0])
      }
      // Rows already on screen kept their identity through every pass.
      expect(result.current.messages.find(m => m.tool_call_id === 'call-1')).toBe(firstRow)
      // The run is still reported as running.
      expect(result.current.isAgentRunning).toBe(true)

      // A segment the run opens later is a genuinely incomplete answer again.
      current = record(22, 'Here is what I')
      await act(async () => { await vi.advanceTimersByTimeAsync(STEP_MS) })
      expect(placeholders()).toHaveLength(1)
      expect(placeholders()[0]).toMatchObject({ content: 'Here is what I', _seed: false, _replayed: true })
      expect(placeholders()[0]._stepAdvanced).toBeUndefined()

      // ...and once that segment closes, the notice does not outlive it.
      current = record(22)
      await act(async () => { await vi.advanceTimersByTimeAsync(STEP_MS) })
      expect(placeholders()).toHaveLength(1)
      expect(placeholders()[0]).toMatchObject({ content: '', _seed: true, _stepAdvanced: true })
    } finally {
      vi.useRealTimers()
    }
  })

  it('stops polling once the run reaches a terminal state', async () => {
    vi.useFakeTimers()
    try {
      h.fetchMock.mockImplementation(async (url) => {
        if (String(url).includes('/api/conversations/conv-1')) {
          return { ok: true, json: async () => liveRecord(null, 'Working on it') }
        }
        return { ok: false, status: 404, json: async () => ({}) }
      })

      const { result } = renderChat()
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ run_id: 'run-1', conversation_id: 'conv-1', status: 'running', created_at: 1 }],
      })
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1',
          in_flight: true,
          run_id: 'run-1',
          streaming_text: 'Working',
          metadata: {},
          messages: [storedChat('user', 'What is the weather')],
        })
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(4000) })
      const callsWhileRunning = h.fetchMock.mock.calls.length
      expect(callsWhileRunning).toBeGreaterThan(0)

      dispatchFrame({ type: 'run_status', run: { run_id: 'run-1', conversation_id: 'conv-1', status: 'completed' } })
      await act(async () => { await vi.advanceTimersByTimeAsync(10000) })

      expect(h.fetchMock.mock.calls.length).toBe(callsWhileRunning)
    } finally {
      vi.useRealTimers()
    }
  })

  it('wires the fetch timeout, the backoff base and the backoff cap', async () => {
    vi.useFakeTimers()
    // Pin the jitter draw so the 503 retry lands exactly on backoffBase:
    // calculateBackoffDelay jitters 0.8-1.2x, so an unpinned draw can push
    // the retry past the 3.5s this test advances and flake the assertion
    // (seen once in CI). Same trick as the backoff-cap test below.
    const randomSpy = vi.spyOn(Math, 'random').mockReturnValue(0.5)
    try {
      // Fail from the first poll: then the retry delay is the backoff, not the
      // normal interval, so this actually pins backoffBase.
      h.fetchMock.mockImplementation(async () => ({ ok: false, status: 503, json: async () => ({}) }))
      const { result } = renderChat()
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ run_id: 'run-1', conversation_id: 'conv-1', status: 'running', created_at: 1 }],
      })
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1',
          in_flight: true,
          run_id: 'run-1',
          streaming_text: 'Working',
          metadata: {},
          messages: [storedChat('user', 'What is the weather')],
        })
      })
      // The request carries an abort signal (the 15s hang guard).
      const firstCall = h.fetchMock.mock.calls.find(c => String(c[0]).includes('/api/conversations/'))
      expect(firstCall?.[1]?.signal).toBeTruthy()
      expect(typeof firstCall[1].signal.aborted).toBe('boolean')

      // The 503 is retried on the live poll's 3s backoffBase, not the hook's
      // 1s default: at 1.5s there is no second attempt; by 3.5s there is.
      const callsAtStart = h.fetchMock.mock.calls.length
      await act(async () => { await vi.advanceTimersByTimeAsync(1500) })
      expect(h.fetchMock.mock.calls.length).toBe(callsAtStart)
      await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
      expect(h.fetchMock.mock.calls.length).toBeGreaterThan(callsAtStart)
    } finally {
      randomSpy.mockRestore()
      vi.useRealTimers()
    }
  })

  it('caps the live poll backoff at 30s', async () => {
    vi.useFakeTimers()
    const randomSpy = vi.spyOn(Math, 'random').mockReturnValue(0.5) // no jitter
    try {
      h.fetchMock.mockImplementation(async () => ({ ok: false, status: 503, json: async () => ({}) }))
      const { result } = renderChat()
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ run_id: 'run-1', conversation_id: 'conv-1', status: 'running', created_at: 1 }],
      })
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1',
          in_flight: true,
          run_id: 'run-1',
          streaming_text: 'Working',
          metadata: {},
          messages: [storedChat('user', 'What is the weather')],
        })
      })
      const liveCalls = () => h.fetchMock.mock.calls
        .filter(c => String(c[0]).includes('/api/conversations/')).length

      // The immediate poll plus retries at 3s, 6s, 12s and 24s. The fifth
      // failure's uncapped backoff would be 48s; the live poll caps at 30s.
      for (const step of [3000, 6000, 12000, 24000]) {
        await act(async () => { await vi.advanceTimersByTimeAsync(step) })
      }
      const afterCap = liveCalls()
      await act(async () => { await vi.advanceTimersByTimeAsync(29000) })
      expect(liveCalls()).toBe(afterCap)
      await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
      expect(liveCalls()).toBeGreaterThan(afterCap)
    } finally {
      randomSpy.mockRestore()
      vi.useRealTimers()
    }
  })

  it('does not poll while the tab is hidden', async () => {
    vi.useFakeTimers()
    const originalHidden = Object.getOwnPropertyDescriptor(document, 'hidden')
    try {
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => true })
      const { result } = renderChat()
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ run_id: 'run-1', conversation_id: 'conv-1', status: 'running', created_at: 1 }],
      })
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1',
          in_flight: true,
          run_id: 'run-1',
          streaming_text: 'Working',
          metadata: {},
          messages: [storedChat('user', 'What is the weather')],
        })
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(10000) })
      expect(h.fetchMock.mock.calls.some(c => String(c[0]).includes('/api/conversations/'))).toBe(false)
    } finally {
      if (originalHidden) Object.defineProperty(document, 'hidden', originalHidden)
      else delete document.hidden
      vi.useRealTimers()
    }
  })

  it('does not poll the tab that owns the stream (no replay placeholder)', async () => {
    vi.useFakeTimers()
    try {
      const { result } = renderChat()
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ run_id: 'run-1', conversation_id: 'conv-1', status: 'running', created_at: 1 }],
      })
      // A stored, idle load seeds no replay placeholder: this is the tab that
      // started (or is live-streaming) the run, so it must not be polled.
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1',
          messages: [storedChat('user', 'What is the weather')],
          metadata: {},
        })
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(10000) })

      expect(h.fetchMock.mock.calls.some(c => String(c[0]).includes('/api/conversations/'))).toBe(false)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a settled or errored record leaves the view untouched', async () => {
    vi.useFakeTimers()
    try {
      const { result } = renderChat()
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ run_id: 'run-1', conversation_id: 'conv-1', status: 'running', created_at: 1 }],
      })
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1',
          in_flight: true,
          run_id: 'run-1',
          streaming_text: 'seed text',
          metadata: {},
          messages: [storedChat('user', 'What is the weather')],
        })
      })
      const before = result.current.messages.map(m => m.content)

      // The run settled between polls: applying a stored record here would
      // discharge the run-end obligation early. The non-OK case backs off.
      h.fetchMock.mockImplementation(async () => ({ ok: false, status: 503, json: async () => ({}) }))
      await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
      expect(result.current.messages.map(m => m.content)).toEqual(before)

      h.fetchMock.mockImplementation(async () => ({ ok: true, json: async () => ({ id: 'conv-1', in_flight: false, metadata: {}, messages: [] }) }))
      await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
      expect(result.current.messages.map(m => m.content)).toEqual(before)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a settled record holding the run\'s final rows is not applied mid-run', async () => {
    // The `in_flight` guard exists so a record the run has settled belongs to
    // the run-end path, not to the poll. A settled record whose transcript
    // holds rows the view lacks must be refused whole: appending them here
    // would discharge the run-end obligation against a record that was
    // already final. (An empty transcript cannot pin this -- alignment would
    // refuse it anyway -- so this record genuinely aligns.)
    vi.useFakeTimers()
    try {
      h.fetchMock.mockImplementation(async (url) => {
        if (String(url).includes('/api/conversations/conv-1')) {
          return {
            ok: true,
            json: async () => ({
              id: 'conv-1',
              in_flight: false,
              metadata: {},
              streaming_text: '',
              messages: [
                storedChat('user', 'What is the weather'),
                storedToolCall('call-bash', 'basic_fns_bash'),
                storedChat('assistant', 'Done sleeping'),
              ],
            }),
          }
        }
        return { ok: false, status: 404, json: async () => ({}) }
      })

      const { result } = renderChat()
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ run_id: 'run-1', conversation_id: 'conv-1', status: 'running', created_at: 1 }],
      })
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1',
          in_flight: true,
          run_id: 'run-1',
          streaming_text: 'Working',
          metadata: {},
          messages: [storedChat('user', 'What is the weather')],
        })
      })
      const before = result.current.messages
      const restoreCountBefore = h.sendMessage.mock.calls.filter(c => c[0].type === 'restore_conversation').length

      await act(async () => { await vi.advanceTimersByTimeAsync(7000) })

      // Neither the tool row nor the final answer may reach the view, and the
      // final transcript must not be re-seeded into the backend session.
      expect(result.current.messages.map(m => m.content || '')).toEqual(before.map(m => m.content || ''))
      expect(result.current.messages.some(m => m.type === 'tool_call')).toBe(false)
      expect(h.sendMessage.mock.calls.filter(c => c[0].type === 'restore_conversation').length).toBe(restoreCountBefore)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a poll response that resolves after the run went terminal leaves the view untouched', async () => {
    // The run can reach a terminal state while a poll is in the air. The
    // record in hand is the run's session as it stood at fetch time -- a
    // snapshot, not the final transcript -- and the run-end path is already
    // working from the tracker's terminal status. The poll must re-check the
    // run state after the await instead of appending the snapshot.
    vi.useFakeTimers()
    try {
      let resolvePoll
      h.fetchMock.mockImplementation((url) => {
        if (String(url).includes('/api/conversations/conv-1')) {
          return new Promise((resolve) => {
            resolvePoll = () => resolve({
              ok: true,
              json: async () => liveRecord(storedToolCall('call-late', 'atlas_sleep'), 'late segment'),
            })
          })
        }
        return Promise.resolve({ ok: true, json: async () => ({}) })
      })

      const { result } = renderChat()
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ run_id: 'run-1', conversation_id: 'conv-1', status: 'running', created_at: 1 }],
      })
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1',
          in_flight: true,
          run_id: 'run-1',
          streaming_text: 'Working',
          metadata: {},
          messages: [storedChat('user', 'What is the weather')],
        })
      })
      // The immediate poll is in the air when the run goes terminal.
      expect(typeof resolvePoll).toBe('function')
      dispatchFrame({ type: 'run_status', run: { run_id: 'run-1', conversation_id: 'conv-1', status: 'completed' } })

      await act(async () => {
        resolvePoll()
        await Promise.resolve()
        await Promise.resolve()
      })

      const contents = result.current.messages.map(m => m.content || '')
      expect(contents.some(c => c.includes('late segment'))).toBe(false)
      expect(result.current.messages.some(m => m.tool_call_id === 'call-late')).toBe(false)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a stale response for the conversation the user left cannot touch the new view', async () => {
    vi.useFakeTimers()
    try {
      let resolveOld
      h.fetchMock.mockImplementation((url) => {
        if (String(url).includes('/api/conversations/conv-1')) {
          return new Promise((resolve) => {
            resolveOld = () => resolve({
              ok: true,
              json: async () => liveRecord(storedToolCall('call-late', 'atlas_sleep'), 'conv-1 late segment'),
            })
          })
        }
        return Promise.resolve({ ok: true, json: async () => ({}) })
      })

      const { result } = renderChat()
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ run_id: 'run-1', conversation_id: 'conv-1', status: 'running', created_at: 1 }],
      })
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1',
          in_flight: true,
          run_id: 'run-1',
          streaming_text: 'conv-1 partial',
          metadata: {},
          messages: [storedChat('user', 'What is the weather')],
        })
      })
      // The immediate poll is now in flight against conv-1.
      expect(typeof resolveOld).toBe('function')

      // The user switches to another conversation before it resolves.
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-2',
          in_flight: true,
          run_id: 'run-2',
          streaming_text: 'conv-2 partial',
          metadata: {},
          messages: [storedChat('user', 'A different question')],
        })
      })

      await act(async () => {
        resolveOld()
        await Promise.resolve()
        await Promise.resolve()
      })

      // The stale conv-1 text and tool row must not appear in conv-2's view.
      const contents = result.current.messages.map(m => m.content || '')
      expect(contents.some(c => c.includes('conv-1 late'))).toBe(false)
      expect(result.current.messages.some(m => m.tool_call_id === 'call-late')).toBe(false)
      const bubble = result.current.messages.find(m => m._streaming)
      expect(bubble.content).toBe('conv-2 partial')
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('canvas rehydration (issue #1157)', () => {
  const script = "print('hello')\nkeep this exact\n"
  const storedCanvas = (content) => ({
    role: 'system',
    content: 'Canvas artifact',
    timestamp: '2026-01-01T00:00:02Z',
    message_type: 'canvas_artifact',
    metadata: {
      message_type: 'canvas_artifact',
      artifact_id: 'c1',
      tool_call_id: 'c1',
      tool_name: 'atlas_canvas',
      canvas_content: content,
      status: 'completed',
    },
  })

  const setConnected = async (rerender, connected) => {
    await act(async () => {
      h.isConnected = connected
      rerender()
    })
  }

  it('puts the saved canvas back in the panel and sends it on restore', async () => {
    const { result, unmount } = renderChat()
    await act(async () => {
      await result.current.loadSavedConversation({
        id: 'conv-1',
        messages: [
          storedChat('user', 'write a script'),
          storedCanvas(script),
          storedChat('assistant', 'Wrote it.'),
        ],
      })
    })
    expect(h.setCanvasContent).toHaveBeenCalledWith(script)
    const restore = h.sendMessage.mock.calls.map(c => c[0]).find(c => c?.type === 'restore_conversation')
    expect(restore.messages.map(m => m.role)).toEqual(['user', 'system', 'assistant'])
    expect(restore.messages[1].metadata.canvas_content).toBe(script)
    // The row is in history for association, and it is not a visible bubble.
    expect(result.current.messages.some(m => m.type === 'canvas_artifact' && m.canvas_content === script)).toBe(true)
    unmount()
  })

  it('fills the panel from a canvas saved while the socket was down', async () => {
    const { result, rerender, unmount } = renderChat()
    await act(async () => {
      await result.current.loadSavedConversation({
        id: 'conv-1',
        messages: [storedChat('user', 'Original'), storedChat('assistant', 'Done')],
      })
    })
    await setConnected(rerender, false)
    h.fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({
        id: 'conv-1',
        in_flight: false,
        metadata: {},
        messages: [
          storedChat('user', 'Original'),
          storedCanvas(script),
          storedChat('assistant', 'Done'),
        ],
      }),
    })
    h.setCanvasContent.mockClear()
    h.setCustomUIContent.mockClear()
    h.setSessionFiles.mockClear()
    await setConnected(rerender, true)
    await act(async () => {})
    expect(h.setCanvasContent).toHaveBeenCalledWith(script)
    // The blip must not wipe the rest of the workspace the way an open does.
    expect(h.setCustomUIContent).not.toHaveBeenCalled()
    expect(h.setSessionFiles).not.toHaveBeenCalled()
    unmount()
  })

  it('does not replace a newer live canvas with an older in-flight snapshot', async () => {
    h.canvasContent = 'newer live document'
    const { result, rerender, unmount } = renderChat()
    await act(async () => {
      await result.current.loadSavedConversation({
        id: 'conv-1',
        messages: [storedChat('user', 'Original')],
      })
    })
    await setConnected(rerender, false)
    h.fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({
        id: 'conv-1',
        in_flight: true,
        metadata: {},
        messages: [
          storedChat('user', 'Original'),
          storedCanvas('older saved document'),
          storedChat('assistant', 'Missed answer'),
        ],
      }),
    })
    h.setCanvasContent.mockClear()
    await setConnected(rerender, true)
    await act(async () => {})
    expect(result.current.messages.some(m => m.content === 'Missed answer')).toBe(true)
    expect(h.setCanvasContent).not.toHaveBeenCalled()
    unmount()
  })

  it('does not put a shown canvas back over a later file view on an idle reconnect', async () => {
    const { result, rerender, unmount } = renderChat()
    await act(async () => {
      await result.current.loadSavedConversation({
        id: 'conv-1',
        messages: [storedChat('user', 'Original')],
      })
    })
    // A live canvas write reaches the panel, then a tool's file output
    // replaces it with a file view, which clears the canvas text.
    await act(async () => { h.canvasContent = 'live document'; rerender() })
    await act(async () => { h.canvasContent = ''; rerender() })
    await setConnected(rerender, false)
    h.fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({
        id: 'conv-1',
        in_flight: false,
        metadata: {},
        messages: [
          storedChat('user', 'Original'),
          storedCanvas('live document'),
          storedChat('assistant', 'Missed answer'),
        ],
      }),
    })
    h.setCanvasContent.mockClear()
    await setConnected(rerender, true)
    await act(async () => {})
    expect(result.current.messages.some(m => m.content === 'Missed answer')).toBe(true)
    expect(h.setCanvasContent).not.toHaveBeenCalled()
    unmount()
  })

  it('does not resync an idle reconnect only because a file view cleared the panel', async () => {
    const { result, rerender, unmount } = renderChat()
    const stored = [
      storedChat('user', 'Original'),
      storedCanvas(script),
      storedChat('assistant', 'Done'),
    ]
    await act(async () => {
      await result.current.loadSavedConversation({ id: 'conv-1', messages: stored })
    })
    await act(async () => { h.canvasContent = ''; rerender() })
    await setConnected(rerender, false)
    h.fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: 'conv-1', in_flight: false, metadata: {}, messages: stored }),
    })
    h.setCanvasContent.mockClear()
    h.sendMessage.mockClear()
    await setConnected(rerender, true)
    await act(async () => {})
    expect(h.setCanvasContent).not.toHaveBeenCalled()
    const restores = h.sendMessage.mock.calls.map(c => c[0]).filter(c => c?.type === 'restore_conversation')
    expect(restores).toHaveLength(0)
    unmount()
  })

  // Issue #1297: the canvas history gets every stored document, not only the
  // newest, keyed by the conversation being left and the one opened.
  const storedCanvasWithId = (id, content) => {
    const row = storedCanvas(content)
    return { ...row, metadata: { ...row.metadata, artifact_id: id, tool_call_id: id } }
  }

  it('opening a conversation hands every stored canvas document to the history', async () => {
    const { result, unmount } = renderChat()
    h.switchCanvasConversation.mockClear()
    await act(async () => {
      await result.current.loadSavedConversation({
        id: 'conv-1',
        messages: [
          storedChat('user', 'two docs'),
          storedCanvasWithId('c1', 'first document'),
          storedCanvasWithId('c2', 'second document'),
          storedChat('assistant', 'done'),
        ],
      })
    })
    expect(h.switchCanvasConversation).toHaveBeenCalledTimes(1)
    const [fromId, toId, docs] = h.switchCanvasConversation.mock.calls[0]
    expect(fromId).toBeNull()
    expect(toId).toBe('conv-1')
    expect(docs.map(d => [d.id, d.text])).toEqual([['doc:c1', 'first document'], ['doc:c2', 'second document']])

    // Opening another conversation names the one being left.
    h.switchCanvasConversation.mockClear()
    await act(async () => {
      await result.current.loadSavedConversation({ id: 'conv-2', messages: [storedChat('user', 'other')] })
    })
    expect(h.switchCanvasConversation.mock.calls[0].slice(0, 2)).toEqual(['conv-1', 'conv-2'])
    unmount()
  })

  it('a reconnect merges stored documents instead of resetting the history', async () => {
    const { result, rerender, unmount } = renderChat()
    await act(async () => {
      await result.current.loadSavedConversation({
        id: 'conv-1',
        messages: [storedChat('user', 'Original'), storedChat('assistant', 'Done')],
      })
    })
    await setConnected(rerender, false)
    h.fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({
        id: 'conv-1',
        in_flight: false,
        metadata: {},
        messages: [
          storedChat('user', 'Original'),
          storedCanvasWithId('c1', 'saved while offline'),
          storedChat('assistant', 'Done'),
        ],
      }),
    })
    h.switchCanvasConversation.mockClear()
    h.mergeCanvasDocuments.mockClear()
    await setConnected(rerender, true)
    await act(async () => {})
    expect(h.switchCanvasConversation).not.toHaveBeenCalled()
    expect(h.mergeCanvasDocuments).toHaveBeenCalled()
    const docs = h.mergeCanvasDocuments.mock.calls.at(-1)[0]
    expect(docs.map(d => d.text)).toEqual(['saved while offline'])
    unmount()
  })
})

describe('reconnect to a replica that does not own the run (issue #1219)', () => {
  const setConnected = async (rerender, connected) => {
    await act(async () => {
      h.isConnected = connected
      rerender()
    })
  }
  const listRunsWatching = () => h.sendMessage.mock.calls
    .map(c => c[0])
    .filter(c => c?.type === 'list_runs' && c.watch_end === true)

  it('keeps the view, polls, and loads the stored turn when the run ends', async () => {
    vi.useFakeTimers()
    try {
      const { result, rerender, unmount } = renderChat()
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1', messages: [storedChat('user', 'first question'), storedChat('assistant', 'first answer')],
        })
      })
      dispatchFrame({ type: 'run_started', conversation_id: 'conv-1', run_id: 'run-2' })
      const before = result.current.messages.map(m => m.content)

      await setConnected(rerender, false)
      // The other replica only knows the last saved turn plus a shared run record.
      h.fetchMock.mockImplementation(async () => ({
        ok: true,
        json: async () => ({
          id: 'conv-1', run_elsewhere: true, run_id: 'run-2', run_status: 'running',
          messages: [storedChat('user', 'first question'), storedChat('assistant', 'first answer')],
        }),
      }))
      await setConnected(rerender, true)
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-2', status: 'running', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(50) })
      // The on-screen transcript was not replaced by the stored one.
      expect(result.current.messages.map(m => m.content)).toEqual(before)
      expect(result.current.isAgentRunning).toBe(true)

      await act(async () => { await vi.advanceTimersByTimeAsync(4100) })
      expect(listRunsWatching().length).toBeGreaterThan(0)
      expect(listRunsWatching()[0].conversation_id).toBe('conv-1')

      const finalRecord = {
        id: 'conv-1',
        messages: [
          storedChat('user', 'first question'), storedChat('assistant', 'first answer'),
          storedChat('user', 'second question'), storedChat('assistant', 'second answer'),
        ],
      }
      h.fetchMock.mockImplementation(async () => ({ ok: true, json: async () => finalRecord }))
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-2', status: 'completed', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(2700) })
      expect(result.current.isAgentRunning).toBe(false)
      expect(result.current.isThinking).toBe(false)
      expect(result.current.messages.at(-1).content).toBe('second answer')

      // Nothing is left to ask about once the run is over.
      const polls = listRunsWatching().length
      await act(async () => { await vi.advanceTimersByTimeAsync(9000) })
      expect(listRunsWatching().length).toBe(polls)
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('treats a move to local tracking as a handoff, not an end', async () => {
    vi.useFakeTimers()
    try {
      const { result, unmount } = renderChat()
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1', messages: [storedChat('user', 'hello')],
        })
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
      })
      // The same run is now held by this socket's own replica.
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running' }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
      expect(h.toastError).not.toHaveBeenCalled()
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('keeps tracking a remote run through a degraded snapshot', async () => {
    const { result, unmount } = renderChat()
    await act(async () => {
      await result.current.loadSavedConversation({
        id: 'conv-1', messages: [storedChat('user', 'hello')],
      })
    })
    dispatchFrame({
      type: 'runs_snapshot',
      runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
    })
    h.fetchMock.mockClear()
    // The shared store could not be read: the run is not in the list, but that
    // is not an end.
    dispatchFrame({ type: 'runs_snapshot', runs: [], degraded: true })
    expect(result.current.isAgentRunning).toBe(true)
    // A retained earlier (finished) run of the conversation does not end it.
    dispatchFrame({
      type: 'runs_snapshot',
      runs: [{ conversation_id: 'conv-1', run_id: 'run-0', status: 'completed' }],
      degraded: true,
    })
    expect(result.current.isAgentRunning).toBe(true)
    expect(h.fetchMock).not.toHaveBeenCalled()
    unmount()
  })

  it('asks again while the shared record still reports the ended run live', async () => {
    vi.useFakeTimers()
    try {
      const { result, unmount } = renderChat()
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1', messages: [storedChat('user', 'hello')],
        })
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
      })
      let calls = 0
      const record = { id: 'conv-1', messages: [storedChat('user', 'hello'), storedChat('assistant', 'done')] }
      h.fetchMock.mockImplementation(async () => {
        calls += 1
        return {
          ok: true,
          json: async () => (calls === 1
            ? { id: 'conv-1', run_elsewhere: true, run_id: 'run-1', messages: [] }
            : record),
        }
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'completed', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(2600) })
      expect(calls).toBe(1)
      expect(result.current.messages.at(-1).content).toBe('hello')
      await act(async () => { await vi.advanceTimersByTimeAsync(1100) })
      expect(result.current.messages.at(-1).content).toBe('done')
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('a live remote run outranks a retained finished run of the conversation', async () => {
    const { result, unmount } = renderChat()
    await act(async () => {
      await result.current.loadSavedConversation({
        id: 'conv-1', messages: [storedChat('user', 'hello')],
      })
    })
    dispatchFrame({
      type: 'runs_snapshot',
      runs: [
        { conversation_id: 'conv-1', run_id: 'run-0', status: 'completed', created_at: 100 },
        { conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true },
      ],
    })
    expect(result.current.isAgentRunning).toBe(true)
    unmount()
  })

  it('does not interrupt a run that moved to this socket (handoff)', async () => {
    vi.useFakeTimers()
    try {
      const { result, unmount } = renderChat()
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1', messages: [storedChat('user', 'hello')],
        })
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
      })
      dispatchFrame({
        type: 'tool_start', conversation_id: 'conv-1', run_id: 'run-1',
        tool_call_id: 'call-a', tool_name: 'basic_fns_bash', arguments: {},
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running' }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(3500) })
      const row = result.current.messages.find(m => m.tool_call_id === 'call-a')
      expect(row?.status).not.toBe('interrupted')
      expect(result.current.isAgentRunning).toBe(true)
      expect(h.toastError).not.toHaveBeenCalled()
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not load a record that predates the ended run\'s save', async () => {
    vi.useFakeTimers()
    try {
      const { result, unmount } = renderChat()
      const stored = [storedChat('user', 'first'), storedChat('assistant', 'one')]
      h.fetchMock.mockImplementation(async () => ({
        ok: true, json: async () => ({ id: 'conv-1', run_elsewhere: true, run_id: 'run-1', messages: stored }),
      }))
      await act(async () => {
        await result.current.loadSavedConversation({ id: 'conv-1', messages: stored })
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(50) })
      // The run ends, but the record is still the previous turn for a while.
      let saved = false
      h.fetchMock.mockImplementation(async () => ({
        ok: true,
        json: async () => ({
          id: 'conv-1',
          messages: saved ? [...stored, storedChat('user', 'second'), storedChat('assistant', 'two')] : stored,
        }),
      }))
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'completed', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
      // The stale record was refused: the view still has its own rows.
      expect(result.current.messages.at(-1).content).not.toBe('two')
      saved = true
      await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
      expect(result.current.messages.at(-1).content).toBe('two')
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('shows one interrupted-run notice when the end arrives as the socket\'s own frame', async () => {
    vi.useFakeTimers()
    try {
      const { result, unmount } = renderChat()
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1', messages: [storedChat('user', 'hello')],
        })
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
      })
      // This socket now owns the run and reports how it ended.
      dispatchFrame({
        type: 'run_status',
        run: { conversation_id: 'conv-1', run_id: 'run-1', status: 'failed', end_reason: 'fenced' },
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
      const notices = result.current.messages.filter(m => m.type === 'warning')
      expect(notices).toHaveLength(1)
      expect(notices[0].content).toMatch(/interrupted/)
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('shows an interrupted notice once when a remote run ends as failed', async () => {
    vi.useFakeTimers()
    try {
      const { result, unmount } = renderChat()
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1', messages: [storedChat('user', 'hello')],
        })
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'failed', end_reason: 'owner_lost', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
      expect(result.current.messages.filter(m => m.type === 'warning')).toHaveLength(1)
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('loads the final record when an older finished run is also in the list', async () => {
    vi.useFakeTimers()
    try {
      const { result, unmount } = renderChat()
      const final = {
        id: 'conv-1',
        messages: [storedChat('user', 'first'), storedChat('assistant', 'one'),
          storedChat('user', 'second'), storedChat('assistant', 'two')],
      }
      // The baseline read lands after the run already saved: it must not
      // become the baseline, since the response does not say the run is live.
      h.fetchMock.mockImplementation(async () => ({ ok: true, json: async () => final }))
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1', messages: [storedChat('user', 'first'), storedChat('assistant', 'one')],
        })
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(50) })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [
          { conversation_id: 'conv-1', run_id: 'run-0', status: 'completed', created_at: 100 },
          { conversation_id: 'conv-1', run_id: 'run-1', status: 'completed', detached: true },
        ],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
      expect(result.current.messages.at(-1).content).toBe('two')
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('ends the run state when the watched run vanishes behind an older finished run', async () => {
    vi.useFakeTimers()
    try {
      const { result, unmount } = renderChat()
      const final = [storedChat('user', 'a'), storedChat('assistant', 'b')]
      h.fetchMock.mockImplementation(async () => ({ ok: true, json: async () => ({ id: 'conv-1', messages: final }) }))
      await act(async () => {
        await result.current.loadSavedConversation({ id: 'conv-1', messages: [storedChat('user', 'a')] })
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(50) })
      expect(result.current.isAgentRunning).toBe(true)
      // A complete snapshot: the watched run is gone, an older finished one remains.
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-0', status: 'completed', created_at: 100 }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(3500) })
      expect(result.current.isAgentRunning).toBe(false)
      expect(result.current.messages.at(-1).content).toBe('b')
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not load an older record when the baseline read failed', async () => {
    vi.useFakeTimers()
    try {
      const { result, unmount } = renderChat()
      const before = [storedChat('user', 'a'), storedChat('assistant', 'b')]
      h.fetchMock.mockImplementation(async () => ({ ok: true, json: async () => ({ id: 'conv-1', messages: before }) }))
      await act(async () => {
        await result.current.loadSavedConversation({ id: 'conv-1', messages: before })
      })
      // Every baseline read fails.
      h.fetchMock.mockImplementation(async () => ({ ok: false, status: 500, json: async () => ({}) }))
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(50) })
      // The run ends while the store still holds only the earlier turns.
      let saved = false
      h.fetchMock.mockImplementation(async () => ({
        ok: true,
        json: async () => ({
          id: 'conv-1',
          messages: saved ? [...before, storedChat('user', 'c'), storedChat('assistant', 'd')] : before,
        }),
      }))
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'completed', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
      // The stale record (only the earlier turns) was refused: nothing changed.
      expect(result.current.messages.at(-1).content).toBe('b')
      saved = true
      await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
      expect(result.current.messages.at(-1).content).toBe('d')
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('asks the server again when it gives up on the final record, and tracks a run still live', async () => {
    vi.useFakeTimers()
    try {
      const { result, unmount } = renderChat()
      const before = [storedChat('user', 'a'), storedChat('assistant', 'b')]
      // The record keeps saying the run is live.
      h.fetchMock.mockImplementation(async () => ({
        ok: true, json: async () => ({ id: 'conv-1', run_elsewhere: true, run_id: 'run-1', messages: before }),
      }))
      await act(async () => {
        await result.current.loadSavedConversation({ id: 'conv-1', messages: before })
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(50) })
      h.sendMessage.mockClear()
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'completed', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(400000) })
      expect(h.sendMessage).toHaveBeenCalledWith(
        { type: 'list_runs', conversation_id: 'conv-1', watch_end: true },
      )
      // The server says the run is in fact still going: tracking resumes.
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
      })
      expect(result.current.isAgentRunning).toBe(true)
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('stops the end-of-run reads when the provider unmounts', async () => {
    vi.useFakeTimers()
    try {
      const { result, unmount } = renderChat()
      const before = [storedChat('user', 'a'), storedChat('assistant', 'b')]
      h.fetchMock.mockImplementation(async () => ({ ok: true, json: async () => ({ id: 'conv-1', messages: before }) }))
      await act(async () => {
        await result.current.loadSavedConversation({ id: 'conv-1', messages: before })
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(50) })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'completed', detached: true }],
      })
      unmount()
      h.fetchMock.mockClear()
      await act(async () => { await vi.advanceTimersByTimeAsync(60000) })
      expect(h.fetchMock).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  it('never polls with watch_end and no conversation, and ignores a refusal of one', async () => {
    vi.useFakeTimers()
    try {
      const { result, unmount } = renderChat()
      // No conversation is open, and a remote run is tracked in another one.
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-2', run_id: 'run-2', status: 'running', detached: true }],
      })
      h.sendMessage.mockClear()
      await act(async () => { await vi.advanceTimersByTimeAsync(10000) })
      const polls = h.sendMessage.mock.calls.map(c => c[0]).filter(c => c?.type === 'list_runs')
      expect(polls.length).toBeGreaterThan(0)
      for (const poll of polls) {
        if (poll.watch_end) expect(poll.conversation_id).toBeTruthy()
      }
      // A refusal of such a poll would be noise, never a transcript line or a state change.
      const before = result.current.messages.length
      dispatchFrame({
        type: 'error', error_type: 'invalid_request', message: 'watch_end needs a conversation_id',
      })
      expect(result.current.messages).toHaveLength(before)
      expect(result.current.isThinking).toBe(false)
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('keeps trying for the final record through a store outage that outlasts one round', async () => {
    vi.useFakeTimers()
    try {
      const { result, unmount } = renderChat()
      const before = [storedChat('user', 'a'), storedChat('assistant', 'b')]
      h.fetchMock.mockImplementation(async () => ({ ok: true, json: async () => ({ id: 'conv-1', messages: before }) }))
      await act(async () => {
        await result.current.loadSavedConversation({ id: 'conv-1', messages: before })
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(50) })
      // The store is down for more reads than one round makes, then recovers.
      let calls = 0
      const final = [...before, storedChat('user', 'c'), storedChat('assistant', 'd')]
      h.fetchMock.mockImplementation(async () => {
        calls += 1
        if (calls <= 8) return { ok: false, status: 503, json: async () => ({}) }
        return { ok: true, json: async () => ({ id: 'conv-1', messages: final }) }
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'completed', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(120000) })
      expect(calls).toBeGreaterThan(8)
      expect(result.current.messages.at(-1).content).toBe('d')
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('accepts a final record that is shorter than before (edit and resubmit)', async () => {
    vi.useFakeTimers()
    try {
      const { result, unmount } = renderChat()
      const before = [storedChat('user', 'a'), storedChat('assistant', 'b'),
        storedChat('user', 'c'), storedChat('assistant', 'd')]
      h.fetchMock.mockImplementation(async () => ({
        ok: true, json: async () => ({ id: 'conv-1', run_elsewhere: true, run_id: 'run-1', messages: before }),
      }))
      await act(async () => {
        await result.current.loadSavedConversation({ id: 'conv-1', messages: before })
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(50) })
      const edited = [storedChat('user', 'a'), storedChat('assistant', 'edited answer')]
      h.fetchMock.mockImplementation(async () => ({ ok: true, json: async () => ({ id: 'conv-1', messages: edited }) }))
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'completed', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
      expect(result.current.messages.at(-1).content).toBe('edited answer')
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('waits for a stopped run to save before reading the record', async () => {
    vi.useFakeTimers()
    try {
      const { result, unmount } = renderChat()
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1', messages: [storedChat('user', 'hello')],
        })
      })
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'running', detached: true }],
      })
      h.fetchMock.mockClear()
      dispatchFrame({
        type: 'runs_snapshot',
        runs: [{ conversation_id: 'conv-1', run_id: 'run-1', status: 'cancelled', detached: true }],
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(1000) })
      expect(h.fetchMock).not.toHaveBeenCalled()
      await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
      expect(h.fetchMock).toHaveBeenCalled()
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('retries the resync read after a failed fetch', async () => {
    vi.useFakeTimers()
    try {
      const { result, rerender, unmount } = renderChat()
      await act(async () => {
        await result.current.loadSavedConversation({
          id: 'conv-1', messages: [storedChat('user', 'hello')],
        })
      })
      dispatchFrame({ type: 'run_started', conversation_id: 'conv-1', run_id: 'run-1' })
      await setConnected(rerender, false)
      const record = {
        id: 'conv-1',
        messages: [storedChat('user', 'hello'), storedChat('assistant', 'hi there')],
      }
      let calls = 0
      h.fetchMock.mockImplementation(async () => {
        calls += 1
        if (calls === 1) return { ok: false, status: 404, json: async () => ({}) }
        return { ok: true, json: async () => record }
      })
      await setConnected(rerender, true)
      dispatchFrame({ type: 'runs_snapshot', runs: [] })
      await act(async () => { await vi.advanceTimersByTimeAsync(50) })
      expect(result.current.messages.at(-1).content).toBe('hello')
      await act(async () => { await vi.advanceTimersByTimeAsync(1100) })
      expect(calls).toBe(2)
      expect(result.current.messages.at(-1).content).toBe('hi there')
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })
})
