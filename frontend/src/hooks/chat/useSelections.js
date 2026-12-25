import { useCallback, useMemo } from 'react'
import { usePersistentState } from './usePersistentState'
import { CANVAS_TOOL, migrateToolName, migrateToolNames } from '../../constants/atlasTools'
import { classificationsOf } from '../../utils/complianceAccess'
import { isKnownUser, userStorageKey } from '../../utils/userStorage'

const toSet = arr => new Set(arr)
const toArray = set => Array.from(set)

// Prefix that marks an active-prompt key as a user-authored custom prompt
// (issue #153) rather than an MCP-server prompt. The colon cannot appear in an
// MCP key (format "server_promptname"), so the namespaces never collide. User
// prompts replace the system prompt client-side and are never sent as
// selected_prompts (which are MCP prompts prepended server-side).
export const USER_PROMPT_PREFIX = 'userprompt:'

export const isUserPromptKey = key => typeof key === 'string' && key.startsWith(USER_PROMPT_PREFIX)
export const userPromptKey = id => `${USER_PROMPT_PREFIX}${id}`
export const userPromptIdFromKey = key => (isUserPromptKey(key) ? key.slice(USER_PROMPT_PREFIX.length) : null)

// Prefix that marks an active-prompt key as an admin-preconfigured persona
// (issue #880) loaded from the server's persona markdown folder. Only the id
// crosses the wire (as persona_id); the server resolves the prompt text after
// re-checking the access group. Personas are never sent as MCP
// selected_prompts either.
export const PERSONA_PREFIX = 'persona:'

export const isPersonaKey = key => typeof key === 'string' && key.startsWith(PERSONA_PREFIX)
export const personaKey = id => `${PERSONA_PREFIX}${id}`
export const personaIdFromKey = key => (isPersonaKey(key) ? key.slice(PERSONA_PREFIX.length) : null)

// Prefix for a team prompt-library entry (issue #1169). The key names the
// entry and the version the user chose: `libprompt:<promptId>@<versionId>`,
// or `@latest` to follow the newest published version. Only this reference
// crosses the wire (as `library_prompt`); the server resolves the text after
// re-checking access, so library prompts are never MCP selected_prompts and
// never inline custom_system_prompt text.
export const LIBRARY_PROMPT_PREFIX = 'libprompt:'
export const LIBRARY_LATEST = 'latest'

export const isLibraryPromptKey = key => typeof key === 'string' && key.startsWith(LIBRARY_PROMPT_PREFIX)
export const libraryPromptKey = (promptId, versionId = null) =>
  `${LIBRARY_PROMPT_PREFIX}${promptId}@${versionId || LIBRARY_LATEST}`
export const parseLibraryPromptKey = key => {
  if (!isLibraryPromptKey(key)) return null
  const body = key.slice(LIBRARY_PROMPT_PREFIX.length)
  const at = body.lastIndexOf('@')
  const promptId = at >= 0 ? body.slice(0, at) : body
  const version = at >= 0 ? body.slice(at + 1) : LIBRARY_LATEST
  if (!promptId) return null
  return { promptId, versionId: !version || version === LIBRARY_LATEST ? null : version }
}

// A library draft being tested in chat before it is published. The editor's
// own text is sent inline (it is the editor's to send, exactly like a private
// custom prompt), and the key is never persisted across reloads.
export const LIBRARY_DRAFT_PREFIX = 'libdraft:'
export const isLibraryDraftKey = key => typeof key === 'string' && key.startsWith(LIBRARY_DRAFT_PREFIX)
export const libraryDraftKey = promptId => `${LIBRARY_DRAFT_PREFIX}${promptId}`

// Keys that replace the system prompt and are never MCP prompts.
export const isNonMcpPromptKey = key =>
  isUserPromptKey(key) || isPersonaKey(key) || isLibraryPromptKey(key) || isLibraryDraftKey(key)

// Whether an active persona survives a switch of the compliance filter. The
// picker hides a persona whose level the filter does not allow and the server
// refuses to resolve it, so keeping such a persona selected would silently
// run the default prompt on the next turn. A missing persona is left alone
// here -- the stale-key effect owns that case. `isAllowed(classifications)` is
// the membership check the picker uses; without one only an exact level match
// survives.
export const personaSurvivesComplianceFilter = (persona, newLevel, isAllowed) => {
  if (!newLevel) return true
  if (!persona) return true
  const classifications = classificationsOf(persona)
  if (!classifications || classifications.length === 0) return false
  return isAllowed ? !!isAllowed(classifications) : classifications.includes(newLevel)
}

// `user` is the signed-in account; the compliance filter is remembered per
// user (issue #1050) and only in memory until the user is known.
export function useSelections(user) {
  // Auto-select canvas tool if empty
  const [toolsRaw, setToolsRaw] = usePersistentState('chatui-selected-tools', [CANVAS_TOOL])
  const [promptsRaw, setPromptsRaw] = usePersistentState('chatui-selected-prompts', [])
  const [dataSourcesRaw, setDataSourcesRaw] = usePersistentState('chatui-selected-data-sources', [])
  const [complianceLevelFilter, setComplianceLevelFilter] = usePersistentState(
    isKnownUser(user) ? userStorageKey('chatui-compliance-level-filter', user) : null,
    null
  )

  // RAG toggle: persistent boolean for enabling/disabling RAG
  const [ragEnabled, setRagEnabled] = usePersistentState('chatui-rag-enabled', false)

  // Built-in memory switch: off until the user turns it on in this browser.
  // Anything other than an explicit true counts as off. Remembered per user,
  // like the compliance filter, so on a shared browser one user's opt-in never
  // carries into the next user's session; in memory only until the user is known.
  const [useMemoryRaw, setUseMemory] = usePersistentState(
    isKnownUser(user) ? userStorageKey('chatui-use-memory', user) : null,
    false
  )
  const useMemory = useMemoryRaw === true

  // New state: activePromptKey stores which prompt is currently active (null = use default)
  const [activePromptKey, setActivePromptKey] = usePersistentState('chatui-active-prompt', null)

  // Browsers still hold pre-#855 built-in names ('canvas_canvas' and friends);
  // migrate on read so an old selection keeps working without a reset.
  const selectedTools = useMemo(() => toSet(migrateToolNames(toolsRaw)), [toolsRaw])
  const selectedPrompts = useMemo(() => toSet(promptsRaw), [promptsRaw])
  const selectedDataSources = useMemo(() => toSet(dataSourcesRaw), [dataSourcesRaw])
  
  // activePrompts: array to send to backend (empty array for default, or array with active prompt)
  const activePrompts = useMemo(() => {
    if (!activePromptKey) return []
    return [activePromptKey]
  }, [activePromptKey])

  const toggleSetItem = (currentSet, setUpdater, key) => {
    const next = new Set(currentSet)
    next.has(key) ? next.delete(key) : next.add(key)
    setUpdater(toArray(next))
  }

  const toggleTool = useCallback(k => toggleSetItem(selectedTools, setToolsRaw, migrateToolName(k)), [selectedTools, setToolsRaw])
  const togglePrompt = useCallback(k => toggleSetItem(selectedPrompts, setPromptsRaw, k), [selectedPrompts, setPromptsRaw])
  const toggleDataSource = useCallback(k => toggleSetItem(selectedDataSources, setDataSourcesRaw, k), [selectedDataSources, setDataSourcesRaw])

  // Batch operations (avoid stale snapshot when toggling many items sequentially)
  // Both operate on the migrated form of what is persisted, so a write also
  // converges storage onto the post-#855 names instead of leaving a legacy
  // name sitting beside its replacement forever.
  const addTools = useCallback(keys => {
    if (!Array.isArray(keys) || keys.length === 0) return
    setToolsRaw(prev => {
      const next = new Set(migrateToolNames(prev))
      migrateToolNames(keys).forEach(k => next.add(k))
      return toArray(next)
    })
  }, [setToolsRaw])

  const removeTools = useCallback(keys => {
    if (!Array.isArray(keys) || keys.length === 0) return
    setToolsRaw(prev => {
      const next = new Set(migrateToolNames(prev))
      migrateToolNames(keys).forEach(k => next.delete(k))
      return toArray(next)
    })
  }, [setToolsRaw])

  const setSinglePrompt = useCallback(promptKey => {
    // Enforce only 0 or 1 prompt globally
    if (!promptKey) {
      setPromptsRaw([])
      return
    }
    setPromptsRaw([promptKey])
  }, [setPromptsRaw])

  const addPrompts = useCallback(keys => {
    if (!Array.isArray(keys) || keys.length === 0) return
    setPromptsRaw(prev => {
      const next = new Set(prev)
      keys.forEach(k => next.add(k))
      return toArray(next)
    })
  }, [setPromptsRaw])

  const removePrompts = useCallback(keys => {
    if (!Array.isArray(keys) || keys.length === 0) return
    setPromptsRaw(prev => {
      const next = new Set(prev)
      keys.forEach(k => next.delete(k))
      return toArray(next)
    })
  }, [setPromptsRaw])

  // Batch operations for data sources
  const addDataSources = useCallback(keys => {
    if (!Array.isArray(keys) || keys.length === 0) return
    setDataSourcesRaw(prev => {
      const next = new Set(prev)
      keys.forEach(k => next.add(k))
      return toArray(next)
    })
  }, [setDataSourcesRaw])

  const removeDataSources = useCallback(keys => {
    if (!Array.isArray(keys) || keys.length === 0) return
    setDataSourcesRaw(prev => {
      const next = new Set(prev)
      keys.forEach(k => next.delete(k))
      return toArray(next)
    })
  }, [setDataSourcesRaw])

  const clearDataSources = useCallback(() => {
    setDataSourcesRaw([])
  }, [setDataSourcesRaw])

  const makePromptActive = useCallback(promptKey => {
    // Set the active prompt key (null for default)
    setActivePromptKey(promptKey)
    // Ensure MCP prompts are in the selectedPrompts set so they get loaded.
    // User-authored prompts (issue #153) and personas (issue #880) are not MCP
    // prompts and must NOT be added here, or they'd leak into the MCP
    // selected_prompts payload.
    if (promptKey && !isNonMcpPromptKey(promptKey) && !promptsRaw.includes(promptKey)) {
      setPromptsRaw(prev => [...prev, promptKey])
    }
  }, [setActivePromptKey, promptsRaw, setPromptsRaw])
  
  const clearActivePrompt = useCallback(() => {
    // Clear the active prompt to use default (but keep prompts loaded)
    setActivePromptKey(null)
  }, [setActivePromptKey])

  const toggleRagEnabled = useCallback(() => {
    setRagEnabled(prev => !prev)
  }, [setRagEnabled])

  // --- Workspaces -----------------------------------------------------------
  // A workspace is a saved snapshot of the selections below. Snapshot/apply
  // live here (rather than in the workspace hook) because this hook owns the
  // canonical shape of a selection; keeping them together means adding a new
  // selection dimension is a single-file change.

  const snapshotSelections = useCallback(() => ({
    // A draft under test is transient; a workspace never captures it.
    active_prompt_key: (activePromptKey && !isLibraryDraftKey(activePromptKey)) ? activePromptKey : null,
    selected_tools: toArray(selectedTools),
    selected_prompts: toArray(selectedPrompts),
    selected_data_sources: toArray(selectedDataSources),
    rag_enabled: !!ragEnabled,
  }), [activePromptKey, selectedTools, selectedPrompts, selectedDataSources, ragEnabled])

  const applyWorkspace = useCallback(config => {
    if (!config || typeof config !== 'object') return
    const list = v => (Array.isArray(v) ? v.filter(k => typeof k === 'string') : [])
    // Replace rather than merge: a workspace describes the whole context, so
    // leftovers from the previous one would silently widen tool/RAG access.
    setToolsRaw(list(config.selected_tools))
    setPromptsRaw(list(config.selected_prompts))
    setDataSourcesRaw(list(config.selected_data_sources))
    setRagEnabled(!!config.rag_enabled)
    const promptKey = typeof config.active_prompt_key === 'string' && config.active_prompt_key
      ? config.active_prompt_key
      : null
    setActivePromptKey(promptKey)
    // An MCP active prompt must also be loaded, mirroring makePromptActive.
    // User prompts and personas are not MCP prompts, so they stay out of the
    // selected_prompts set.
    if (promptKey && !isNonMcpPromptKey(promptKey)) {
      setPromptsRaw(prev => (prev.includes(promptKey) ? prev : [...prev, promptKey]))
    }
  }, [setToolsRaw, setPromptsRaw, setDataSourcesRaw, setRagEnabled, setActivePromptKey])

  // Apply the account-level working context restored from the server (issue
  // #1306). Unlike applyWorkspace this only touches the keys present: a key
  // the user never saved keeps its current value. Restoring is not a user
  // action, so it is deliberately absent from the guarded action list.
  const applyWorkingContext = useCallback(ctx => {
    if (!ctx || typeof ctx !== 'object') return
    const list = v => (Array.isArray(v) ? v.filter(k => typeof k === 'string') : [])
    if ('selected_tools' in ctx) setToolsRaw(list(ctx.selected_tools))
    if ('selected_prompts' in ctx) setPromptsRaw(list(ctx.selected_prompts))
    if ('selected_data_sources' in ctx) setDataSourcesRaw(list(ctx.selected_data_sources))
    if ('rag_enabled' in ctx) setRagEnabled(!!ctx.rag_enabled)
    if ('active_prompt_key' in ctx) {
      const promptKey = typeof ctx.active_prompt_key === 'string' && ctx.active_prompt_key
        ? ctx.active_prompt_key
        : null
      setActivePromptKey(promptKey)
      if (promptKey && !isNonMcpPromptKey(promptKey)) {
        setPromptsRaw(prev => (prev.includes(promptKey) ? prev : [...prev, promptKey]))
      }
    }
  }, [setToolsRaw, setPromptsRaw, setDataSourcesRaw, setRagEnabled, setActivePromptKey])

  const clearToolsAndPrompts = useCallback(() => {
    setToolsRaw([])
    setPromptsRaw([])
    localStorage.removeItem('chatui-selected-tools')
    localStorage.removeItem('chatui-selected-prompts')
  }, [setToolsRaw, setPromptsRaw])

  return {
    selectedTools,
    selectedPrompts,
    activePrompts,
    activePromptKey,
    selectedDataSources,
    toggleTool,
    togglePrompt,
    toggleDataSource,
    addTools,
    removeTools,
    addPrompts,
    setSinglePrompt,
    removePrompts,
    makePromptActive,
    clearActivePrompt,
    addDataSources,
    removeDataSources,
    clearDataSources,
    snapshotSelections,
    applyWorkspace,
    applyWorkingContext,
    clearToolsAndPrompts,
    complianceLevelFilter,
    setComplianceLevelFilter,
    useMemory,
    setUseMemory,
    ragEnabled,
    setRagEnabled,
    toggleRagEnabled
  }
}
