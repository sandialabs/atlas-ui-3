/**
 * The header compliance filter against the real ChatProvider.
 *
 * Pins three behaviors found by driving the app in a browser:
 *   - nothing the filter hides is sent: untagged tools, MCP prompts and data
 *     sources, and those not approved for the level, are dropped from the
 *     payload even when a persisted selection still holds them (the MCP tool
 *     path has no server-side compliance check);
 *   - persisted selections are pruned against the filter with the explicit
 *     classification rule (the level must be one of the resource's
 *     `allowed_data_classifications`; HIPAA no longer keeps SOC2-only
 *     resources through `allowed_with`), and nothing is pruned before the
 *     level definitions load;
 *   - a persona approved for the level survives, an excluded persona or MCP
 *     prompt is cleared, the model moves to an approved one, and a turn is
 *     refused when no approved model exists -- on a switch and on load alike.
 *
 * Harness mirrors agent-mode-payload-gating.test.jsx: the real provider with
 * leaf hooks stubbed.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { describeDropped } from '../utils/workingContext'
import { renderHook, act } from '@testing-library/react'

const LEVELS = [
  { name: 'Public', aliases: [], allowed_with: ['Public'] },
  { name: 'SOC2', aliases: [], allowed_with: ['SOC2'] },
  { name: 'HIPAA', aliases: [], allowed_with: ['HIPAA', 'SOC2'] },
]

const h = vi.hoisted(() => ({
  sendMessage: vi.fn(() => true),
  toastInfo: vi.fn(),
  toastError: vi.fn(),
  setCurrentModel: vi.fn(),
  currentModel: 'public-model',
  levels: [],
  filter: 'HIPAA',
  selectedTools: new Set(),
  selectedPrompts: new Set(),
  activePrompts: [],
  activePromptKey: null,
  selectedDataSources: new Set(),
  ragEnabled: false,
  removeTools: vi.fn(),
  removePrompts: vi.fn(),
  removeDataSources: vi.fn(),
  clearActivePrompt: vi.fn(),
  setComplianceLevelFilter: vi.fn(),
  personas: [],
  features: { compliance_levels: true },
  defaultLevel: null,
  noteLocalChange: vi.fn(),
  autoApprove: false,
  useMemory: false,
  setUseMemory: vi.fn(),
  updateSettings: vi.fn(),
  syncArgs: null,
  levelsLoaded: true,
  fullConfigLoaded: false,
}))

vi.mock('../contexts/WSContext', () => ({
  useWS: () => ({
    sendMessage: h.sendMessage,
    isConnected: true,
    addMessageHandler: () => () => {},
  }),
}))

vi.mock('../components/ui/toastContext', () => ({
  useToast: () => ({ error: h.toastError, success: vi.fn(), info: h.toastInfo }),
}))

vi.mock('../hooks/chat/useComplianceLevels', () => ({
  useComplianceLevels: () => ({
    complianceLevels: h.levels,
    complianceMode: 'explicit_allowlist',
    defaultComplianceLevel: h.defaultLevel,
    loaded: h.levelsLoaded,
  }),
}))

vi.mock('../hooks/usePersonas', () => ({
  usePersonas: () => ({ personas: h.personas, loading: false, loaded: h.personasLoaded, error: null, fetchPersonas: vi.fn() }),
}))

const TOOLS = [
  { server: 'soc2srv', compliance_level: 'SOC2', tools: ['evaluate'] },
  { server: 'dualsrv', allowed_data_classifications: ['SOC2', 'HIPAA'], tools: ['evaluate'] },
  { server: 'pubsrv', compliance_level: 'Public', tools: ['evaluate'] },
  { server: 'loose', tools: ['plan'] },
  // Built-in server: tagged Public by /api/config, exempt from the filter.
  { server: 'atlas', compliance_level: 'Public', tools: ['canvas'] },
]
const PROMPTS = [
  { server: 'hipaasrv', compliance_level: 'HIPAA', prompts: [{ name: 'intake' }] },
  { server: 'pubprompts', compliance_level: 'Public', prompts: [{ name: 'hello' }] },
]
const RAG_SERVERS = [{
  server: 'rag',
  complianceLevel: 'Internal',
  sources: [
    { id: 'audit', complianceLevel: 'SOC2' },
    { id: 'claims', allowedDataClassifications: ['SOC2', 'HIPAA'] },
    { id: 'patients', complianceLevel: 'HIPAA' },
    { id: 'public', complianceLevel: 'Public' },
    { id: 'untagged' },
  ],
}]
const MODELS = [
  { name: 'public-model', compliance_level: 'Public' },
  { name: 'soc2-model', compliance_level: 'SOC2' },
  { name: 'soc2-hipaa-model', allowed_data_classifications: ['SOC2', 'HIPAA'] },
  { name: 'hipaa-model', compliance_level: 'HIPAA' },
]

vi.mock('../hooks/chat/useChatConfig', () => ({
  useChatConfig: () => ({
    currentModel: h.currentModel,
    setCurrentModel: h.setCurrentModel,
    models: MODELS,
    llmGateways: h.llmGateways || [],
    user: h.user || 'tester@example.com',
    tools: TOOLS,
    prompts: PROMPTS,
    ragServers: RAG_SERVERS,
    configReady: false,
    features: h.features,
    appName: 'Atlas',
    isInAdminGroup: false,
    fileExtraction: {},
    setIsCanvasOpen: vi.fn(),
    agentMaxStepsLimit: 10,
    agentCeilingConfirmed: true,
    fullConfigLoaded: h.fullConfigLoaded,
  }),
}))

vi.mock('../hooks/chat/useSelections', async (importActual) => {
  const actual = await importActual()
  return {
    ...actual,
    useSelections: () => ({
      selectedTools: h.selectedTools,
      selectedPrompts: h.selectedPrompts,
      activePrompts: h.activePrompts,
      activePromptKey: h.activePromptKey,
      clearActivePrompt: h.clearActivePrompt,
      applyWorkingContext: vi.fn(),
      selectedDataSources: h.selectedDataSources,
      ragEnabled: h.ragEnabled,
      toggleRagEnabled: vi.fn(),
      removeTools: h.removeTools,
      removePrompts: h.removePrompts,
      removeDataSources: h.removeDataSources,
      complianceLevelFilter: h.filter,
      setComplianceLevelFilter: h.setComplianceLevelFilter,
      useMemory: h.useMemory,
      setUseMemory: h.setUseMemory,
    }),
  }
})

vi.mock('../hooks/useUserPrompts', () => ({ useUserPrompts: () => ({ prompts: [] }) }))

vi.mock('../hooks/chat/useAgentMode', () => ({
  useAgentMode: () => ({
    agentModeEnabled: false,
    agentModeAvailable: true,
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

vi.mock('../hooks/useSettings', () => ({
  useSettings: () => ({ settings: { maxIterations: 10, llmTemperature: 0.7, autoApproveTools: h.autoApprove }, updateSettings: h.updateSettings }),
}))

vi.mock('../hooks/chat/usePersistentState', () => ({
  usePersistentState: (_key, initial) => [initial, vi.fn()],
}))

// The account sync is off in this deployment (no user_settings_sync); the
// stub only records which actions count as local choices.
vi.mock('../hooks/useWorkingContextSync', () => ({
  useWorkingContextSync: (args) => { h.syncArgs = args; return { status: h.syncStatus || 'idle', noteLocalChange: h.noteLocalChange, reconsiderHeldBack: h.reconsiderHeldBack } },
}))

import { ChatProvider, useChat } from '../contexts/ChatContext'

const wrapper = ({ children }) => <ChatProvider>{children}</ChatProvider>
const renderChat = () => renderHook(() => useChat(), { wrapper })
const lastPayload = () => h.sendMessage.mock.calls.at(-1)[0]

beforeEach(() => {
  vi.clearAllMocks()
  h.sendMessage.mockImplementation(() => true)
  h.levels = LEVELS
  h.filter = 'HIPAA'
  h.currentModel = 'hipaa-model'
  h.selectedTools = new Set(['soc2srv_evaluate', 'dualsrv_evaluate', 'pubsrv_evaluate', 'loose_plan', 'atlas_canvas'])
  h.selectedPrompts = new Set(['hipaasrv_intake', 'pubprompts_hello'])
  h.activePrompts = ['hipaasrv_intake', 'pubprompts_hello']
  h.activePromptKey = null
  h.selectedDataSources = new Set(['rag:audit', 'rag:claims', 'rag:patients', 'rag:public', 'rag:untagged'])
  h.ragEnabled = false
  h.personas = []
  h.features = { compliance_levels: true }
  h.defaultLevel = null
})

describe('compliance filter: outgoing payload', () => {
  it('sends only what is approved for the level, untagged and SOC2-only resources excluded', () => {
    const { result } = renderChat()
    act(() => { result.current.sendChatMessage('hi') })

    const payload = lastPayload()
    expect(payload.selected_tools).toEqual(['dualsrv_evaluate', 'atlas_canvas'])
    expect(payload.selected_prompts).toEqual(['hipaasrv_intake'])
    expect(payload.selected_data_sources).toEqual(['rag:claims', 'rag:patients'])
    expect(payload.compliance_level_filter).toBe('HIPAA')
  })

  it('filters the RAG-toggle "all sources" expansion too', () => {
    h.ragEnabled = true
    h.selectedDataSources = new Set()
    const { result } = renderChat()
    act(() => { result.current.sendChatMessage('hi') })

    expect(lastPayload().selected_data_sources).toEqual(['rag:claims', 'rag:patients'])
  })

  it('fails closed when a filter is set but the level definitions are missing', () => {
    // The pickers deny everything without definitions; the payload must not
    // carry what they hide.
    h.levels = []
    const { result } = renderChat()
    act(() => { result.current.sendChatMessage('hi') })

    expect(lastPayload().selected_tools).toEqual(['atlas_canvas'])
    expect(lastPayload().selected_data_sources).toEqual([])
  })

  it('holds back keys it cannot place yet instead of sending them unjudged', () => {
    // e.g. a persisted tool from a server /api/config has not reported yet
    h.selectedTools = new Set(['dualsrv_evaluate', 'notloaded_tool'])
    const { result } = renderChat()
    act(() => { result.current.sendChatMessage('hi') })

    expect(lastPayload().selected_tools).toEqual(['dualsrv_evaluate'])
  })

  it('sends everything when no filter is set', () => {
    h.filter = null
    const { result } = renderChat()
    act(() => { result.current.sendChatMessage('hi') })

    expect(lastPayload().selected_tools).toEqual(['soc2srv_evaluate', 'dualsrv_evaluate', 'pubsrv_evaluate', 'loose_plan', 'atlas_canvas'])
    expect(lastPayload().selected_data_sources).toHaveLength(5)
  })
})

describe('compliance filter: selection pruning', () => {
  it('prunes persisted selections not approved for the level, SOC2-only ones included', () => {
    renderChat()
    expect(h.removeTools).toHaveBeenCalledWith(['soc2srv_evaluate', 'pubsrv_evaluate', 'loose_plan'])
    expect(h.removePrompts).toHaveBeenCalledWith(['pubprompts_hello'])
    expect(h.removeDataSources).toHaveBeenCalledWith(['rag:audit', 'rag:public', 'rag:untagged'])
  })

  it('prunes nothing before the level definitions load', () => {
    h.levels = []
    renderChat()
    for (const fn of [h.removeTools, h.removePrompts, h.removeDataSources]) {
      for (const call of fn.mock.calls) expect(call[0]).toEqual([])
    }
  })

  it('drops a persisted filter naming a level that no longer exists', () => {
    h.filter = 'Retired'
    renderChat()
    expect(h.setComplianceLevelFilter).toHaveBeenCalledWith(null)
  })
})

describe('compliance filter: persona, active prompt and model', () => {
  // These run from the same effect on a level switch and on load, so a saved
  // filter with a saved persona/model is handled exactly like a fresh switch.
  it('keeps a persona approved for the level and switches to the first approved model', () => {
    // soc2-hipaa-model is listed before hipaa-model; there is no longer an
    // exact-level preference, so the first approved model wins.
    h.currentModel = 'public-model'
    h.activePromptKey = 'persona:auditor'
    h.personas = [{ id: 'auditor', allowed_data_classifications: ['SOC2', 'HIPAA'] }]
    renderChat()

    expect(h.clearActivePrompt).not.toHaveBeenCalled()
    expect(h.setCurrentModel).toHaveBeenCalledWith('soc2-hipaa-model')
    expect(h.toastInfo).toHaveBeenCalled()
  })

  it('clears a SOC2-only persona and moves off a SOC2-only model under HIPAA', () => {
    h.currentModel = 'soc2-model'
    h.activePromptKey = 'persona:auditor'
    h.personas = [{ id: 'auditor', compliance_level: 'SOC2' }]
    renderChat()

    expect(h.clearActivePrompt).toHaveBeenCalled()
    expect(h.setCurrentModel).toHaveBeenCalledWith('soc2-hipaa-model')
  })

  it('clears a persona the level excludes and leaves an approved model alone', () => {
    h.currentModel = 'soc2-hipaa-model'
    h.activePromptKey = 'persona:greeter'
    h.personas = [{ id: 'greeter', compliance_level: 'Public' }]
    renderChat()

    expect(h.clearActivePrompt).toHaveBeenCalled()
    expect(h.setCurrentModel).not.toHaveBeenCalled()
  })

  it('clears an active MCP prompt the level excludes', () => {
    h.activePromptKey = 'pubprompts_hello'
    renderChat()
    expect(h.clearActivePrompt).toHaveBeenCalled()
  })

  it('keeps an active MCP prompt the level allows', () => {
    h.activePromptKey = 'hipaasrv_intake'
    renderChat()
    expect(h.clearActivePrompt).not.toHaveBeenCalled()
  })

  it('refuses to send to an excluded model when no allowed model exists', () => {
    h.levels = [...LEVELS, { name: 'Internal', aliases: [], allowed_with: ['Internal'] }]
    h.filter = 'Internal'
    h.currentModel = 'public-model'
    const { result } = renderChat()
    let sent
    act(() => { sent = result.current.sendChatMessage('hi') })

    expect(h.setCurrentModel).not.toHaveBeenCalled()
    expect(sent).toBe(false)
    expect(h.sendMessage).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'chat' }))
    expect(h.toastError).toHaveBeenCalledWith(expect.stringMatching(/outside the Internal security level/))
  })

  it('names the display label in the model-switch notice (issue #1117)', () => {
    h.levels = LEVELS.map(level => (
      level.name === 'HIPAA' ? { ...level, display_name: 'HIPAA (PHI)' } : level
    ))
    h.currentModel = 'public-model'
    renderChat()

    expect(h.setCurrentModel).toHaveBeenCalledWith('soc2-hipaa-model')
    expect(h.toastInfo).toHaveBeenCalledWith(
      'Switched model to soc2-hipaa-model for the HIPAA (PHI) security level'
    )
  })

  it('names the display label when refusing an excluded model (issue #1117)', () => {
    h.levels = [
      ...LEVELS,
      { name: 'Internal', display_name: 'Internal (Company)', aliases: [], allowed_with: ['Internal'] },
    ]
    h.filter = 'Internal'
    h.currentModel = 'public-model'
    const { result } = renderChat()
    let sent
    act(() => { sent = result.current.sendChatMessage('hi') })

    expect(sent).toBe(false)
    expect(h.toastError).toHaveBeenCalledWith(
      expect.stringMatching(/outside the Internal \(Company\) security level/)
    )
  })

  it('does nothing to the persona or model without a filter', () => {
    h.filter = null
    h.currentModel = 'public-model'
    h.activePromptKey = 'persona:greeter'
    h.personas = [{ id: 'greeter', compliance_level: 'Public' }]
    renderChat()
    expect(h.clearActivePrompt).not.toHaveBeenCalled()
    expect(h.setCurrentModel).not.toHaveBeenCalled()
  })
})

describe('required compliance level (FEATURE_COMPLIANCE_LEVEL_REQUIRED)', () => {
  beforeEach(() => {
    h.features = { compliance_levels: true, compliance_level_required: true }
  })

  it('exposes the requirement to the header', () => {
    const { result } = renderChat()
    expect(result.current.complianceRequired).toBe(true)
  })

  it('is off when compliance levels are disabled', () => {
    h.features = { compliance_levels: false, compliance_level_required: true }
    const { result } = renderChat()
    expect(result.current.complianceRequired).toBe(false)
  })

  it('starts an unset filter on the configured default level', () => {
    h.filter = null
    h.defaultLevel = 'SOC2'
    renderChat()
    expect(h.setComplianceLevelFilter).toHaveBeenCalledWith('SOC2')
    expect(h.setComplianceLevelFilter).not.toHaveBeenCalledWith(null)
  })

  it('falls back to the first defined level without a usable default', () => {
    h.filter = null
    h.defaultLevel = 'Retired'
    renderChat()
    expect(h.setComplianceLevelFilter).toHaveBeenCalledWith('Public')
  })

  it('replaces a saved level the deployment no longer defines instead of clearing it', () => {
    h.filter = 'Retired'
    h.defaultLevel = 'HIPAA'
    renderChat()
    expect(h.setComplianceLevelFilter).toHaveBeenCalledWith('HIPAA')
    expect(h.setComplianceLevelFilter).not.toHaveBeenCalledWith(null)
  })

  it('keeps a saved level that is still defined', () => {
    h.filter = 'SOC2'
    h.defaultLevel = 'HIPAA'
    renderChat()
    expect(h.setComplianceLevelFilter).not.toHaveBeenCalled()
  })

  it('refuses to send while the level definitions are missing, saying why', () => {
    h.filter = null
    h.levels = []
    const { result } = renderChat()
    let sent
    act(() => { sent = result.current.sendChatMessage('hi') })
    expect(sent).toBe(false)
    expect(h.sendMessage).not.toHaveBeenCalled()
    expect(h.toastError).toHaveBeenCalledWith(expect.stringMatching(/could not be loaded/i))
  })

  it('asks the user to pick a level when definitions are loaded but none is set', () => {
    // The prune effect would normally pick the default; with the setter mocked
    // the filter stays unset, which is the window before that effect lands.
    h.filter = null
    const { result } = renderChat()
    let sent
    act(() => { sent = result.current.sendChatMessage('hi') })
    expect(sent).toBe(false)
    expect(h.sendMessage).not.toHaveBeenCalled()
    expect(h.toastError).toHaveBeenCalledWith('A security level is required. Select a security level before sending.')
  })

  it('sends the selected level with the turn', () => {
    h.filter = 'HIPAA'
    const { result } = renderChat()
    act(() => { result.current.sendChatMessage('hi') })
    expect(lastPayload().compliance_level_filter).toBe('HIPAA')
  })

  it('leaves an unset filter alone when a level is not required', () => {
    h.features = { compliance_levels: true }
    h.filter = null
    h.defaultLevel = 'HIPAA'
    renderChat()
    expect(h.setComplianceLevelFilter).not.toHaveBeenCalled()
  })
})

describe('security-level choices and the account working context', () => {
  it('counts the header level picker as a local choice, so a late load cannot replace it', () => {
    const { result } = renderChat()
    h.noteLocalChange.mockClear()
    act(() => result.current.setComplianceLevelFilter('SOC2'))
    expect(h.setComplianceLevelFilter).toHaveBeenCalledWith('SOC2')
    expect(h.noteLocalChange).toHaveBeenCalled()
    // Noted before the level changes, so the pre-edit context is captured.
    expect(h.noteLocalChange.mock.invocationCallOrder[0])
      .toBeLessThan(h.setComplianceLevelFilter.mock.invocationCallOrder.at(-1))
  })

  it('roams the save mode: the header choice is a local choice and part of the synced context', () => {
    const { result } = renderChat()
    expect(h.syncArgs.current.save_mode).toBe('none')
    h.noteLocalChange.mockClear()
    act(() => result.current.setSaveMode('server'))
    expect(h.noteLocalChange).toHaveBeenCalledWith(['save_mode'])
  })

  it('does not reset an upgrading browser\'s save mode, but does reset another account\'s', () => {
    localStorage.removeItem('chatui-working-context-owner')
    // A brand-new browser: nothing stored, so the default is not a choice.
    localStorage.removeItem('chatui-save-mode')
    renderChat()
    expect(h.syncArgs.defaults.save_mode).toBe('none')
    // No owner marker but a stored save mode: the cache predates roaming,
    // so its save mode is kept.
    localStorage.setItem('chatui-save-mode', JSON.stringify('server'))
    renderChat()
    expect(h.syncArgs.defaults).not.toHaveProperty('save_mode')
    // Another account's cache starts from "not saved".
    localStorage.setItem('chatui-working-context-owner', 'someone-else@example.com')
    renderChat()
    expect(h.syncArgs.defaults.save_mode).toBe('none')
    localStorage.removeItem('chatui-working-context-owner')
    localStorage.removeItem('chatui-save-mode')
  })

  it('gives a legacy save mode only to the first account this tab signs in as', () => {
    localStorage.removeItem('chatui-working-context-owner')
    localStorage.setItem('chatui-save-mode', JSON.stringify('server'))
    h.user = 'first@example.com'
    const { rerender } = renderChat()
    expect(h.syncArgs.defaults).not.toHaveProperty('save_mode')
    // The sync binds the first account and marks the cache as its own.
    localStorage.setItem('chatui-working-context-owner', 'first@example.com')
    rerender()
    expect(h.syncArgs.defaults).not.toHaveProperty('save_mode')
    // Another account signing in on the same tab does not inherit it ...
    h.user = 'second@example.com'
    rerender()
    expect(h.syncArgs.defaults.save_mode).toBe('none')
    // ... and the first account, back in this tab, does not get the
    // browser's (now another account's) save mode handed back as legacy.
    h.user = 'first@example.com'
    rerender()
    expect(h.syncArgs.defaults.save_mode).toBe('none')
    h.user = undefined
    localStorage.removeItem('chatui-working-context-owner')
    localStorage.removeItem('chatui-save-mode')
  })

  it('holds back a saved "all levels" preference where a level is required', () => {
    h.features = { compliance_levels: true, compliance_level_required: true }
    renderChat()
    expect(h.syncArgs.revalidate({ compliance_level_filter: null }).settings).not.toHaveProperty('compliance_level_filter')
    h.features = { compliance_levels: true }
  })

  it('roams tool auto-approval: the settings toggle is a local choice, and a restore applies it', () => {
    h.autoApprove = true
    const { result } = renderChat()
    expect(h.syncArgs.current.auto_approve_tools).toBe(true)
    // Never carried over from another account's (or a pre-roaming) cache.
    expect(h.syncArgs.defaults.auto_approve_tools).toBe(false)
    h.noteLocalChange.mockClear()
    h.updateSettings.mockClear()
    act(() => { result.current.updateSettings({ autoApproveTools: false }) })
    expect(h.noteLocalChange).toHaveBeenCalledWith(['auto_approve_tools'])
    expect(h.updateSettings).toHaveBeenCalledWith({ autoApproveTools: false })
    // Other settings are not part of the roaming context.
    h.noteLocalChange.mockClear()
    act(() => { result.current.updateSettings({ compactMessages: false }) })
    expect(h.noteLocalChange).not.toHaveBeenCalled()
    // The account's saved "off" replaces this browser's cached "on".
    h.updateSettings.mockClear()
    act(() => { h.syncArgs.apply({ auto_approve_tools: false }) })
    expect(h.updateSettings).toHaveBeenCalledWith({ autoApproveTools: false })
    h.autoApprove = false
  })

  it('never turns tool auto-approval on from a restore: a saved "on" is held back and the user is told', () => {
    h.autoApprove = false
    renderChat()
    const { settings, dropped } = h.syncArgs.revalidate({ auto_approve_tools: true, selected_tools: [] })
    expect(settings).not.toHaveProperty('auto_approve_tools')
    expect(dropped.autoApprove).toBe(true)
    expect(describeDropped(dropped)).toMatch(/auto-approval is on in your account but stays off in this browser/)
    // A saved "off" always applies.
    expect(h.syncArgs.revalidate({ auto_approve_tools: false }).settings.auto_approve_tools).toBe(false)
    // Where it is already on here, the saved "on" is not news and applies.
    h.autoApprove = true
    renderChat()
    expect(h.syncArgs.revalidate({ auto_approve_tools: true }).settings.auto_approve_tools).toBe(true)
    h.autoApprove = false
  })

  it('roams the memory switch where memory is offered: the switch is a local choice, and a restore applies it', () => {
    h.features = { compliance_levels: true, memory: true }
    h.useMemory = true
    const { result } = renderChat()
    expect(h.syncArgs.current.use_memory).toBe(true)
    expect(h.syncArgs.defaults.use_memory).toBe(false)
    h.noteLocalChange.mockClear()
    h.setUseMemory.mockClear()
    act(() => { result.current.setUseMemory(false) })
    expect(h.noteLocalChange).toHaveBeenCalledWith(['use_memory'])
    expect(h.setUseMemory).toHaveBeenCalledWith(false)
    // The account's saved "off" replaces this browser's "on".
    h.setUseMemory.mockClear()
    act(() => { h.syncArgs.apply({ use_memory: false }) })
    expect(h.setUseMemory).toHaveBeenCalledWith(false)
    h.useMemory = false
    h.features = { compliance_levels: true }
  })

  it('never syncs or applies the memory switch where the deployment has no memory', () => {
    h.useMemory = true
    renderChat()
    expect(h.syncArgs.current).not.toHaveProperty('use_memory')
    h.setUseMemory.mockClear()
    act(() => { h.syncArgs.apply({ use_memory: false }) })
    expect(h.setUseMemory).not.toHaveBeenCalled()
    h.useMemory = false
  })

  it('never turns memory on from a restore: a saved "on" is held back and the user is told', () => {
    h.features = { compliance_levels: true, memory: true }
    h.useMemory = false
    renderChat()
    const { settings, dropped } = h.syncArgs.revalidate({ use_memory: true, selected_tools: [] })
    expect(settings).not.toHaveProperty('use_memory')
    expect(dropped.memory).toBe(true)
    expect(describeDropped(dropped)).toMatch(/Memory is on in your account but stays off in this browser/)
    expect(h.syncArgs.revalidate({ use_memory: false }).settings.use_memory).toBe(false)
    h.useMemory = true
    renderChat()
    expect(h.syncArgs.revalidate({ use_memory: true }).settings.use_memory).toBe(true)
    h.useMemory = false
    h.features = { compliance_levels: true }
  })

  it('holds back saved selections the level in effect here excludes, instead of restoring and pruning them', () => {
    // Required mode: the account's "All levels" is held back, so this
    // browser's HIPAA level stays in effect.
    h.features = { compliance_levels: true, compliance_level_required: true }
    renderChat()
    const { settings, dropped } = h.syncArgs.revalidate({
      compliance_level_filter: null,
      selected_tools: ['soc2srv_evaluate', 'dualsrv_evaluate'],
      selected_data_sources: ['rag:audit', 'rag:claims'],
    })
    expect(settings).not.toHaveProperty('compliance_level_filter')
    // Left out (and so held back for the account by the sync), not restored
    // only to be pruned and saved back shorter.
    expect(settings.selected_tools).toEqual(['dualsrv_evaluate'])
    expect(settings.selected_data_sources).toEqual(['rag:claims'])
    expect(dropped.tools).toBe(1)
    expect(dropped.sources).toBe(1)
    // Scalars too: a SOC2-only active prompt and model are held back.
    const scalars = h.syncArgs.revalidate({
      compliance_level_filter: null, active_prompt_key: 'pubprompts_hello', selected_model: 'soc2-model',
    }).settings
    expect(scalars).not.toHaveProperty('active_prompt_key')
    expect(scalars).not.toHaveProperty('selected_model')
    expect(h.syncArgs.revalidate({ compliance_level_filter: null, selected_model: 'hipaa-model' }).settings.selected_model)
      .toBe('hipaa-model')
    // A saved persona is held back until the persona list (and its level) is in.
    h.personas = [{ id: 'greeter', compliance_level: 'HIPAA' }]
    h.personasLoaded = false
    renderChat()
    expect(h.syncArgs.revalidate({ compliance_level_filter: null, active_prompt_key: 'persona:greeter' }).settings)
      .not.toHaveProperty('active_prompt_key')
    h.personasLoaded = true
    renderChat()
    expect(h.syncArgs.revalidate({ compliance_level_filter: null, active_prompt_key: 'persona:greeter' }).settings.active_prompt_key)
      .toBe('persona:greeter')
    h.personasLoaded = undefined
    // A restored level that allows them keeps them.
    h.features = { compliance_levels: true }
    renderChat()
    expect(h.syncArgs.revalidate({ compliance_level_filter: 'SOC2', selected_tools: ['soc2srv_evaluate'] })
      .settings.selected_tools).toEqual(['soc2srv_evaluate'])
  })

  it('holds back a saved persona the loaded catalog does not offer, with or without levels', () => {
    h.personasLoaded = true
    h.personas = [{ id: 'kept', name: 'Kept' }]
    for (const features of [{ compliance_levels: true }, { compliance_levels: false }]) {
      h.features = features
      renderChat()
      const gone = h.syncArgs.revalidate({ active_prompt_key: 'persona:gone' })
      expect(gone.settings).not.toHaveProperty('active_prompt_key')
      expect(gone.dropped.prompts).toBe(1)
      // Before the catalog loads it is held back without a "not restored" note.
      h.personasLoaded = false
      renderChat()
      const pending = h.syncArgs.revalidate({ active_prompt_key: 'persona:kept' })
      expect(pending.settings).not.toHaveProperty('active_prompt_key')
      expect(pending.dropped.prompts || 0).toBe(0)
      h.personasLoaded = true
    }
    h.features = { compliance_levels: true }
    h.personas = []
    h.personasLoaded = undefined
  })

  it('leaves roaming settings off unless the server reports them enabled', () => {
    renderChat()
    expect(h.syncArgs.enabled).toBe(false)
    h.features = { compliance_levels: true, user_settings_sync: true }
    renderChat()
    expect(h.syncArgs.enabled).toBe(true)
    h.features = { compliance_levels: true }
  })

  it('judges a saved gateway model by its own level before restoring it', () => {
    h.llmGateways = [{
      name: 'gw', display_name: 'Gateway', compliance_level: 'HIPAA',
      model_compliance_levels: { 'soc2-only': 'SOC2' },
    }]
    renderChat()
    // HIPAA is in effect here: the SOC2-only gateway model is held back, not
    // applied and later replaced by the pruning effect (and that saved).
    const held = h.syncArgs.revalidate({ selected_model: 'gw::team1::soc2-only' })
    expect(held.settings).not.toHaveProperty('selected_model')
    expect(held.dropped.model).toBe(true)
    // A gateway model the level allows is restored.
    expect(h.syncArgs.revalidate({ selected_model: 'gw::team1::other' }).settings.selected_model)
      .toBe('gw::team1::other')
    h.llmGateways = undefined
  })

  it('reconsiders held-back values once the persona list has loaded', () => {
    h.reconsiderHeldBack = vi.fn()
    h.syncStatus = 'ready'
    h.personasLoaded = false
    const { rerender } = renderChat()
    const before = h.reconsiderHeldBack.mock.calls.length
    h.personasLoaded = true
    rerender()
    expect(h.reconsiderHeldBack.mock.calls.length).toBeGreaterThan(before)
    h.personasLoaded = undefined
    h.syncStatus = undefined
    h.reconsiderHeldBack = undefined
  })

  it('reconsiders held-back selections when the security level changes', () => {
    h.reconsiderHeldBack = vi.fn()
    h.syncStatus = 'ready'
    const { rerender } = renderChat()
    const before = h.reconsiderHeldBack.mock.calls.length
    h.filter = 'SOC2'
    rerender()
    expect(h.reconsiderHeldBack.mock.calls.length).toBeGreaterThan(before)
    h.syncStatus = undefined
    h.reconsiderHeldBack = undefined
  })

  it('does not restore the saved context until the level definitions have loaded', () => {
    h.fullConfigLoaded = true
    h.levelsLoaded = false
    const { rerender } = renderChat()
    expect(h.syncArgs.ready).toBe(false)
    h.levelsLoaded = true
    rerender()
    expect(h.syncArgs.ready).toBe(true)
    h.fullConfigLoaded = false
  })
})
