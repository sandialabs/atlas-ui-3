/**
 * Issue #1266: the open conversation survives the sign-in round trip.
 *
 * Renders the real ChatProvider. Just before the sign-in navigation the view
 * is kept in sessionStorage; on return it is restored only to the same user
 * the server names, retried when the socket reconnects after a failed probe,
 * reopened from the server when it was server-saved, and restored
 * display-only (never by an id the server has no record of) otherwise.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { renderHook, act } from '@testing-library/react'

// Shared mock handles (hoisted so the vi.mock factories can close over them).
const h = vi.hoisted(() => ({
  sendMessage: vi.fn(() => true),
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
  toastInfo: vi.fn((() => { let n = 0; return () => ++n })()),
  toastDismiss: vi.fn(),
  // selection spies
  applyWorkspace: vi.fn(),
  snapshotSelections: vi.fn(() => ({})),
  // workspace list state, mutable per test
  wsState: { workspaces: [], loaded: true, error: null },
  // initial active workspace id for usePersistentState, plus the setter, so
  // tests can assert the header pointer actually moves and not merely that the
  // selections were applied.
  activeWorkspaceId: null,
  setActiveWorkspaceId: vi.fn(),
  // config state, mutable per test: `configReady` is false until the config
  // fetch lands, and `workspacesEnabled` is the feature flag it carries.
  configReady: true,
  workspacesEnabled: true,
  // local-save spy + the persisted save mode that gates it
  saveLocalConv: vi.fn(() => Promise.resolve()),
  saveMode: 'none',
  isConnected: true,
  probe: vi.fn(),
  beforeReauth: [],
  authRequired: false,
  setBaselineUser: vi.fn(),
}))

vi.mock('../contexts/WSContext', () => ({
  useWS: () => ({
    sendMessage: h.sendMessage,
    isConnected: h.isConnected,
    addMessageHandler: () => () => {},
  }),
}))

vi.mock('../components/ui/toastContext', () => ({
  useToast: () => ({
    error: h.toastError,
    success: h.toastSuccess,
    info: h.toastInfo,
    dismiss: h.toastDismiss,
  }),
}))

vi.mock('../hooks/chat/useChatConfig', () => ({
  useChatConfig: () => ({
    currentModel: 'test-model',
    user: 'tester@example.com',
    ragServers: [],
    // Needed by the bulk select/deselect helpers.
    tools: [{ server: 'files', tools: ['read', 'write'] }],
    configReady: h.configReady,
    features: { workspaces: h.workspacesEnabled },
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
      selectedTools: new Set(['canvas_canvas']),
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
  // Never treat the pointer as stale in these tests.
  isStaleWorkspacePointer: () => false,
}))

vi.mock('../utils/authRecovery', () => ({
  PROBE_OK: 'ok',
  authRecovery: {
    probe: (...args) => h.probe(...args),
    isAuthRequired: () => h.authRequired,
    setBaselineUser: (...args) => h.setBaselineUser(...args),
    onBeforeReauth: (fn) => {
      h.beforeReauth.push(fn)
      return () => { h.beforeReauth = h.beforeReauth.filter(f => f !== fn) }
    },
  },
}))

import { ChatProvider, useChat } from '../contexts/ChatContext'
import { REAUTH_SNAPSHOT_KEY, saveReauthSnapshot } from '../utils/reauthConversationSnapshot'

const wrapper = ({ children }) => <ChatProvider>{children}</ChatProvider>
const renderChat = () => renderHook(() => useChat(), { wrapper })

const USER = 'tester@example.com'
const CONVERSATION = {
  id: 'conv-reauth-1',
  messages: [
    { role: 'user', content: 'Draft the summary', message_type: 'chat', timestamp: '2026-01-01T00:00:00Z' },
    { role: 'assistant', content: 'Here is a draft', message_type: 'chat', timestamp: '2026-01-01T00:00:01Z' },
  ],
  metadata: {},
}
const SNAPSHOT_MESSAGES = [
  { role: 'user', content: 'Draft the summary', message_type: 'chat' },
  { role: 'assistant', content: 'Here is a draft', message_type: 'chat' },
]
const restoreFrames = () =>
  h.sendMessage.mock.calls.map(c => c[0]).filter(m => m.type === 'restore_conversation')
const flush = () => act(async () => { await new Promise(r => setTimeout(r, 0)) })

beforeEach(() => {
  vi.clearAllMocks()
  window.sessionStorage.clear()
  h.sendMessage.mockImplementation(() => true)
  h.wsState.workspaces = []
  h.configReady = true
  h.workspacesEnabled = false
  h.activeWorkspaceId = null
  h.saveMode = 'none'
  h.isConnected = true
  h.beforeReauth = []
  h.authRequired = false
  h.probe.mockResolvedValue({ result: 'ok', user: USER })
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  window.sessionStorage.clear()
})

describe('keeping the conversation across sign-in (issue #1266)', () => {
  it('stores the open conversation for this user just before the sign-in navigation', async () => {
    const { result } = renderChat()
    await act(async () => { await result.current.loadSavedConversation(CONVERSATION) })
    expect(h.beforeReauth.length).toBe(1)

    h.beforeReauth[0]()

    const stored = JSON.parse(window.sessionStorage.getItem(REAUTH_SNAPSHOT_KEY))
    expect(stored.user).toBe(USER)
    expect(stored.snapshot.messages.map(m => m.content)).toEqual(['Draft the summary', 'Here is a draft'])
    // Not server-saved in this mode: never reopened by id.
    expect(stored.snapshot.serverStored).toBe(false)
  })

  it('warns when the conversation cannot be kept (storage full)', async () => {
    const { result } = renderChat()
    await act(async () => { await result.current.loadSavedConversation(CONVERSATION) })
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('QuotaExceededError') })
    h.beforeReauth[0]()
    expect(warn.mock.calls.some(([msg]) => String(msg).includes('Could not keep the open conversation'))).toBe(true)
  })

  it('stores nothing for an empty chat', () => {
    renderChat()
    h.beforeReauth[0]()
    expect(window.sessionStorage.getItem(REAUTH_SNAPSHOT_KEY)).toBeNull()
  })

  it('restores an unsaved conversation display-only, without a restore by id', async () => {
    saveReauthSnapshot({ id: 'run-id-without-record', messages: SNAPSHOT_MESSAGES, metadata: {}, serverStored: false }, USER)
    const { result } = renderChat()
    await flush()

    expect(result.current.messages.map(m => m.content)).toContain('Draft the summary')
    expect(restoreFrames().some(f => f.conversation_id === 'run-id-without-record')).toBe(false)
    expect(window.sessionStorage.getItem(REAUTH_SNAPSHOT_KEY)).toBeNull()
  })

  it('never restores to a different user, and drops the copy', async () => {
    saveReauthSnapshot({ id: null, messages: SNAPSHOT_MESSAGES, metadata: {}, serverStored: false }, USER)
    h.probe.mockResolvedValue({ result: 'ok', user: 'someone-else@example.com' })
    const { result } = renderChat()
    await flush()

    expect(result.current.messages.length).toBe(0)
    expect(window.sessionStorage.getItem(REAUTH_SNAPSHOT_KEY)).toBeNull()
  })

  it('retries after a failed probe once the socket reconnects', async () => {
    saveReauthSnapshot({ id: null, messages: SNAPSHOT_MESSAGES, metadata: {}, serverStored: false }, USER)
    h.probe.mockResolvedValueOnce({ result: 'unavailable' })
    h.isConnected = false
    const { result, rerender } = renderChat()
    await flush()
    expect(result.current.messages.length).toBe(0)
    expect(window.sessionStorage.getItem(REAUTH_SNAPSHOT_KEY)).not.toBeNull()

    h.isConnected = true
    rerender()
    await flush()
    expect(result.current.messages.map(m => m.content)).toContain('Draft the summary')
  })

  it('reopens a server-saved conversation from the server, picking up what finished meanwhile', async () => {
    h.saveMode = 'server'
    saveReauthSnapshot({ id: 'conv-srv', messages: SNAPSHOT_MESSAGES, metadata: {}, serverStored: true }, USER)
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        id: 'conv-srv',
        metadata: {},
        messages: [
          ...SNAPSHOT_MESSAGES,
          { role: 'user', content: 'And the conclusion?', message_type: 'chat' },
          { role: 'assistant', content: 'Finished while you signed in', message_type: 'chat' },
        ],
      }),
    }))
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderChat()
    await flush()

    expect(fetchMock.mock.calls.some(([url]) => String(url).startsWith('/api/conversations/conv-srv'))).toBe(true)
    expect(result.current.messages.map(m => m.content)).toContain('Finished while you signed in')
    expect(restoreFrames().some(f => f.conversation_id === 'conv-srv')).toBe(true)
  })

  it('falls back to the kept copy when the server copy cannot be fetched', async () => {
    h.saveMode = 'server'
    saveReauthSnapshot({ id: 'conv-srv', messages: SNAPSHOT_MESSAGES, metadata: {}, serverStored: true }, USER)
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: false, status: 503, json: async () => ({}) })))
    const { result } = renderChat()
    await flush()
    expect(result.current.messages.map(m => m.content)).toContain('Here is a draft')
    // No record was confirmed (e.g. a 404 after switching to server save
    // mode mid-chat), so it is never reopened by that id.
    expect(restoreFrames().some(f => f.conversation_id === 'conv-srv')).toBe(false)
  })

  it('falls back to the kept copy when reopening the server copy fails', async () => {
    h.saveMode = 'server'
    saveReauthSnapshot({ id: 'conv-srv', messages: SNAPSHOT_MESSAGES, metadata: {}, serverStored: true }, USER)
    // A record the reopen cannot load (it rejects after the fetch settled).
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, json: async () => ({ id: 'conv-srv', metadata: {}, messages: 42 }) })))
    const unhandled = vi.fn()
    process.on('unhandledRejection', unhandled)
    try {
      const { result } = renderChat()
      await flush()
      await flush()
      expect(result.current.messages.map(m => m.content)).toContain('Here is a draft')
      expect(window.sessionStorage.getItem(REAUTH_SNAPSHOT_KEY)).toBeNull()
      expect(unhandled).not.toHaveBeenCalled()
    } finally {
      process.off('unhandledRejection', unhandled)
    }
  })

  it('keeps the kept copy when the server record holds no messages', async () => {
    h.saveMode = 'server'
    saveReauthSnapshot({ id: 'conv-srv', messages: SNAPSHOT_MESSAGES, metadata: {}, serverStored: true }, USER)
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, json: async () => ({ id: 'conv-srv', metadata: {}, messages: [] }) })))
    const { result } = renderChat()
    await flush()
    await flush()
    expect(result.current.messages.map(m => m.content)).toContain('Here is a draft')
    expect(restoreFrames().some(f => f.conversation_id === 'conv-srv')).toBe(false)
  })

  it('keeps the newer turns the tab has when the server record is missing them', async () => {
    h.saveMode = 'server'
    // The last prompt (and its answer) met the expired login and was never
    // saved: the server record is nonempty but one turn short.
    const tabCopy = [
      ...SNAPSHOT_MESSAGES,
      { role: 'user', content: 'Now add the conclusion', message_type: 'chat' },
      { role: 'assistant', content: 'Conclusion drafted', message_type: 'chat' },
    ]
    saveReauthSnapshot({ id: 'conv-srv', messages: tabCopy, metadata: {}, serverStored: true }, USER)
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true, status: 200, json: async () => ({ id: 'conv-srv', metadata: {}, messages: SNAPSHOT_MESSAGES }),
    })))
    const { result } = renderChat()
    await flush()
    await flush()
    const shown = result.current.messages.map(m => m.content)
    expect(shown).toContain('Now add the conclusion')
    expect(shown).toContain('Conclusion drafted')
    // Not reopened by id: that would put the shorter record back on screen.
    expect(restoreFrames().some(f => f.conversation_id === 'conv-srv')).toBe(false)
    // The note says what happened, not that nothing is saved anywhere.
    expect(shown.some(c => typeof c === 'string' && c.includes('is missing some of them'))).toBe(true)
    // Dropped only now that the tab's copy is on screen.
    expect(window.sessionStorage.getItem(REAUTH_SNAPSHOT_KEY)).toBeNull()
  })

  it('keeps an answer the tab has when the server record stops at its prompt', async () => {
    h.saveMode = 'server'
    const tabCopy = [
      ...SNAPSHOT_MESSAGES,
      { role: 'user', content: 'Now add the conclusion', message_type: 'chat' },
      { role: 'assistant', content: 'Conclusion drafted', message_type: 'chat' },
    ]
    saveReauthSnapshot({ id: 'conv-srv', messages: tabCopy, metadata: {}, serverStored: true }, USER)
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true, status: 200, json: async () => ({ id: 'conv-srv', metadata: {}, messages: tabCopy.slice(0, 3) }),
    })))
    const { result } = renderChat()
    await flush()
    await flush()
    expect(result.current.messages.map(m => m.content)).toContain('Conclusion drafted')
    expect(restoreFrames().some(f => f.conversation_id === 'conv-srv')).toBe(false)
  })

  it('keeps the tab copy when the server record lacks an earlier answer', async () => {
    h.saveMode = 'server'
    const tabCopy = [
      ...SNAPSHOT_MESSAGES,
      { role: 'user', content: 'Now add the conclusion', message_type: 'chat' },
      { role: 'assistant', content: 'Conclusion drafted', message_type: 'chat' },
    ]
    // Same number of prompts, but the first answer was never saved.
    const record = [tabCopy[0], tabCopy[2], tabCopy[3]]
    saveReauthSnapshot({ id: 'conv-srv', messages: tabCopy, metadata: {}, serverStored: true }, USER)
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true, status: 200, json: async () => ({ id: 'conv-srv', metadata: {}, messages: record }),
    })))
    const { result } = renderChat()
    await flush()
    await flush()
    expect(result.current.messages.map(m => m.content)).toContain('Here is a draft')
    expect(restoreFrames().some(f => f.conversation_id === 'conv-srv')).toBe(false)
  })

  it('refuses every send path while sign-in is required', async () => {
    const { result } = renderChat()
    h.authRequired = true
    let sent
    act(() => { sent = result.current.sendChatMessage('from a suggestion chip') })
    expect(sent).toBe(false)
    expect(h.sendMessage.mock.calls.some(([m]) => m.type === 'chat')).toBe(false)
    expect(h.toastError).toHaveBeenCalledWith(expect.stringContaining('session expired'))
  })

  it('gives the page\'s own user to the controller as the identity baseline', () => {
    renderChat()
    expect(h.setBaselineUser).toHaveBeenCalledWith(USER)
  })

  it('keeps the stored copy until the conversation is back on screen', async () => {
    h.saveMode = 'server'
    saveReauthSnapshot({ id: 'conv-srv', messages: SNAPSHOT_MESSAGES, metadata: {}, serverStored: true }, USER)
    let answer
    vi.stubGlobal('fetch', vi.fn(() => new Promise((resolve) => { answer = resolve })))
    const { result } = renderChat()
    await flush()
    // Mid-restore: the only copy is still there if the tab dies now.
    expect(result.current.messages.length).toBe(0)
    expect(window.sessionStorage.getItem(REAUTH_SNAPSHOT_KEY)).not.toBeNull()

    await act(async () => {
      answer({ ok: true, status: 200, json: async () => ({ id: 'conv-srv', metadata: {}, messages: SNAPSHOT_MESSAGES }) })
    })
    await flush()
    expect(result.current.messages.map(m => m.content)).toContain('Here is a draft')
    expect(window.sessionStorage.getItem(REAUTH_SNAPSHOT_KEY)).toBeNull()
  })

  it('gives up on a stalled server copy, shows the kept one, and frees the restore', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      h.saveMode = 'server'
      saveReauthSnapshot({ id: 'conv-srv', messages: SNAPSHOT_MESSAGES, metadata: {}, serverStored: true }, USER)
      // A response that never comes; only the abort ends it.
      vi.stubGlobal('fetch', vi.fn((_, init) => new Promise((_, reject) => {
        init?.signal?.addEventListener('abort', () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' })))
      })))
      const { result } = renderChat()
      await act(async () => { await vi.advanceTimersByTimeAsync(0) })
      expect(result.current.messages.length).toBe(0)

      await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
      expect(result.current.messages.map(m => m.content)).toContain('Here is a draft')
      expect(window.sessionStorage.getItem(REAUTH_SNAPSHOT_KEY)).toBeNull()
      expect(restoreFrames().some(f => f.conversation_id === 'conv-srv')).toBe(false)
    } finally {
      vi.useRealTimers()
    }
  })
})
