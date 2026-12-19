/**
 * The Use memory switch and the chat frame, against the real ChatProvider
 * (leaf hooks stubbed, as in agent-mode-allows-no-tools.test.jsx).
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { renderHook, act } from '@testing-library/react'

const h = vi.hoisted(() => ({
  sendMessage: vi.fn(() => true),
  features: {},
  useMemory: false,
}))

vi.mock('../contexts/WSContext', () => ({
  useWS: () => ({ sendMessage: h.sendMessage, isConnected: true, addMessageHandler: () => () => {} }),
}))
vi.mock('../components/ui/toastContext', () => ({
  useToast: () => ({ error: vi.fn(), success: vi.fn(), info: vi.fn() }),
}))
vi.mock('../hooks/chat/useChatConfig', () => ({
  useChatConfig: () => ({
    currentModel: 'test-model', user: 'tester@example.com', ragServers: [], configReady: false,
    features: h.features, prompts: [], appName: 'Atlas', isInAdminGroup: false, fileExtraction: {},
    setIsCanvasOpen: vi.fn(),
  }),
}))
vi.mock('../hooks/chat/useSelections', async (importActual) => {
  const actual = await importActual()
  return {
    ...actual,
    useSelections: () => ({
      selectedTools: new Set(), selectedPrompts: new Set(), activePrompts: [], activePromptKey: null,
      clearActivePrompt: vi.fn(), selectedDataSources: new Set(), ragEnabled: false, toggleRagEnabled: vi.fn(),
      complianceLevelFilter: '', useMemory: h.useMemory, setUseMemory: vi.fn(),
    }),
  }
})
vi.mock('../hooks/useUserPrompts', () => ({ useUserPrompts: () => ({ prompts: [] }) }))
vi.mock('../hooks/chat/useAgentMode', () => ({
  useAgentMode: () => ({
    agentModeEnabled: false, agentModeAvailable: false, agentMaxSteps: 10,
    setCurrentAgentStep: vi.fn(), setAgentPendingQuestion: vi.fn(), agentPendingQuestion: null,
  }),
}))
vi.mock('../hooks/chat/useFiles', () => ({
  useFiles: () => ({
    getTaggedFilesContent: () => ({}), setCanvasContent: vi.fn(), setCanvasFiles: vi.fn(),
    setCurrentCanvasFileIndex: vi.fn(), setCustomUIContent: vi.fn(), setSessionFiles: vi.fn(),
    getFileType: vi.fn(), canvasContent: null, sessionFiles: { files: [], total_files: 0, categories: {} },
  }),
}))
vi.mock('../hooks/useSettings', () => ({
  useSettings: () => ({
    settings: { autoApproveTools: false }, updateSettings: vi.fn((p) => p), isLoaded: false,
    readLatestSettings: () => ({ autoApproveTools: false }),
  }),
}))
vi.mock('../hooks/chat/usePersistentState', () => ({ usePersistentState: (_k, initial) => [initial, vi.fn()] }))

import { ChatProvider, useChat } from '../contexts/ChatContext'

const wrapper = ({ children }) => <ChatProvider>{children}</ChatProvider>
const frame = () => {
  const { result } = renderHook(() => useChat(), { wrapper })
  act(() => { result.current.sendChatMessage('hello') })
  return h.sendMessage.mock.calls.find((c) => c[0]?.type === 'chat')?.[0] ?? h.sendMessage.mock.calls.at(-1)[0]
}

beforeEach(() => {
  vi.clearAllMocks()
  h.features = {}
  h.useMemory = false
})

describe('use_memory on the chat frame', () => {
  it('is false when the feature is off even if the switch is on', () => {
    h.features = { memory: false }
    h.useMemory = true
    expect(frame().use_memory).toBe(false)
  })
  it('is false when the feature is on but the switch is off', () => {
    h.features = { memory: true }
    expect(frame().use_memory).toBe(false)
  })
  it('is true only when the feature and the switch are both on', () => {
    h.features = { memory: true }
    h.useMemory = true
    expect(frame().use_memory).toBe(true)
  })
})
