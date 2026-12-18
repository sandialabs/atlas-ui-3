import { X, Trash2, Search, Plus, Wrench, Shield, Info, Check, Circle, ChevronDown, ChevronRight, Sparkles, Save, Server, User, Mail, Key, ShieldCheck, ShieldOff, Loader2 } from 'lucide-react'
import { useNavigate } from 'react-router-dom'
import { memo, useState, useEffect, useMemo, useRef, useCallback } from 'react'
import { useChat } from '../contexts/ChatContext'
import { useMarketplace } from '../contexts/MarketplaceContext'
import { classificationsOf, SECURITY_LEVEL_UNAVAILABLE } from '../utils/complianceAccess'
import { classificationsDisplayLabel, permitsAllClassifications } from '../utils/complianceDisplay'
import UnsavedChangesDialog from './UnsavedChangesDialog'
import TokenInputModal from './TokenInputModal'
import { useServerAuthStatus } from '../hooks/useServerAuthStatus'
import { sortAtlasFirst, atlasToolGroup, subagentToolLabel } from '../constants/atlasTools'
import {
  SEARCH_AUTO_ENABLED_NOTE,
  SEARCH_EXPLICIT_NOTE,
  SEARCH_AUTO_ENABLED_SELECT_TITLE,
  SEARCH_EXPLICIT_REMOVE_TITLE,
  SEARCH_TOOL_KEY,
  isSearchSelected,
  searchToolAutoEnabled
} from '../utils/searchToolAvailability'
import { FOCUS_RING } from '../utils/focusRing'

// Tool and prompt chips are on/off toggles. Green alone was the only cue that
// one was on, so the state is also a check mark (an empty ring when off) and
// aria-pressed, and the hover no longer previews the "on" colour -- that made
// an off chip look selected under the pointer.
// `blocked`: the selected security level disables the item (issue #1333). It
// stays focusable (aria-disabled) so the explanation in its title is reachable.
const selectionChipClass = (selected, blocked = false) => `inline-flex items-center gap-1 px-2 py-0.5 text-xs rounded transition-colors ${FOCUS_RING} ${
  blocked
    ? 'bg-gray-600 text-gray-400 opacity-50 cursor-not-allowed'
    : selected ? 'bg-green-700 hover:bg-green-800 text-white' : 'bg-gray-600 hover:bg-gray-700 text-gray-50'
}`

const SelectionMark = ({ selected }) => (selected
  ? <Check className="w-3 h-3 flex-shrink-0" aria-hidden="true" />
  : <Circle className="w-3 h-3 flex-shrink-0 opacity-60" aria-hidden="true" />)
import { useEscapeKey } from '../hooks/useEscapeKey'
import { isUserPromptKey } from '../hooks/chat/useSelections'

// Default type for schema properties without explicit type
const DEFAULT_PARAM_TYPE = 'any'

// Set equality by contents. The chat context can republish a fresh Set on every
// render, so the re-seed effect below must not key off Set identity.
const sameKeys = (a, b) => {
  if (a === b) return true
  if (!a || !b || a.size !== b.size) return false
  for (const key of a) {
    if (!b.has(key)) return false
  }
  return true
}

// Replay a change made to the saved selections onto a dirty pending set.
// `snapshotRef` holds what the saved set looked like the last time this ran, so
// the additions and removals made elsewhere can be told apart from the edits
// staged here and merged in without discarding either.
const applySavedDelta = (setPending, snapshotRef, saved) => {
  const previous = snapshotRef.current
  if (sameKeys(previous, saved)) return
  const added = []
  const removed = []
  saved.forEach(key => { if (!previous?.has(key)) added.push(key) })
  previous?.forEach(key => { if (!saved.has(key)) removed.push(key) })
  snapshotRef.current = new Set(saved)
  if (added.length === 0 && removed.length === 0) return
  setPending(prev => {
    const next = new Set(prev)
    added.forEach(key => next.add(key))
    removed.forEach(key => next.delete(key))
    return sameKeys(next, prev) ? prev : next
  })
}

// Truncation message constant for better maintainability
const TRUNCATION_MESSAGE = 'This description has been truncated. Showing start and end of content.'

/**
 * Tools, integrations, and prompt selection.
 *
 * Renders as a standalone modal by default. When `embedded` is set it renders
 * only its body so it can live inside the combined "Tools and Settings" panel
 * (issue #836) as a tab: the parent supplies the modal chrome, keeps this
 * mounted across tab switches (`active` toggles visibility so pending
 * selections survive), and routes its own close attempts through
 * `closeGuardRef` so unsaved tool changes still prompt. The footer's
 * "Save and Close" commits the staged selections and then dismisses the whole
 * panel in both modes.
 */
// The OAuth routes redirect back with a machine-readable code. Each one is
// turned into a sentence that says whether retrying is worth it or whether an
// administrator has to change something -- "invalid_state" on its own tells a
// user nothing.
const OAUTH_ERROR_MESSAGES = {
  access_denied: 'You declined the authorization request.',
  invalid_state: 'The sign-in attempt expired or did not match. Please try connecting again.',
  missing_params: 'The provider returned an incomplete response. Please try connecting again.',
  session_unavailable: 'This Atlas deployment is not set up for OAuth sign-in yet. Please ask an administrator to finish configuring it.',
  discovery_failed: 'Atlas could not reach the server\'s sign-in provider. Ask an administrator to check the server URL and network access.',
  token_exchange_failed: 'The provider rejected the sign-in at the last step. Please try again, and tell an administrator if it keeps happening.',
  not_authorized: 'You are not authorized to connect this server.',
  invalid_client: 'Atlas is not registered correctly with the provider. An administrator needs to look at this.',
  invalid_grant: 'The authorization expired before it could be used. Please try connecting again.',
  invalid_scope: 'The server asked for permissions the provider would not grant. An administrator needs to adjust its configuration.',
  server_error: 'The sign-in provider reported an internal error. Please try again shortly.',
  temporarily_unavailable: 'The sign-in provider is temporarily unavailable. Please try again shortly.',
  consent_required: 'The provider needs you to grant consent. Please try connecting again.',
  login_required: 'The provider needs you to sign in first. Please try connecting again.',
  interaction_required: 'The provider needs more input from you. Please try connecting again.',
  unauthorized_client: 'The provider refused Atlas as a client. An administrator needs to look at this.',
  unsupported_response_type: 'The provider does not support the sign-in method Atlas uses. An administrator needs to look at this.',
  unknown_error: 'The sign-in failed for an unrecognized reason. Please try again, and tell an administrator if it keeps happening.',
}

// Retrying only helps where the failure is transient or the user's own choice.
// A misconfigured deployment or an unregistered client will fail identically
// every time, so offering "Try again" there would just waste the user's time.
const OAUTH_RETRYABLE_ERRORS = new Set([
  'access_denied',
  'invalid_state',
  'missing_params',
  'invalid_grant',
  'server_error',
  'temporarily_unavailable',
  'consent_required',
  'login_required',
  'interaction_required',
])

// Which auth types put a connect control on the server row. An oauth server
// connects by redirect, the rest by pasting a token, but every one of them is
// a server the user can do something about.
const CONNECTABLE_AUTH_TYPES = new Set(['jwt', 'bearer', 'api_key', 'oauth'])

// Shared by the connect button and the empty-body hint so the two cannot
// disagree about whether this server is waiting on the user.
const connectState = (server, serverAuth) => {
  const isOAuth = server.auth_type === 'oauth'
  // An expired OAuth token with a refresh token is not disconnected: Atlas
  // renews it on the next tool call. Showing "connect" there sends the user
  // through a flow they do not need.
  const willRefresh = isOAuth && serverAuth?.is_expired && serverAuth?.has_refresh_token
  return {
    isOAuth,
    willRefresh,
    connectable: CONNECTABLE_AUTH_TYPES.has(server.auth_type),
    isAuthenticated: Boolean(
      serverAuth?.authenticated && (!serverAuth?.is_expired || willRefresh)
    ),
  }
}

const describeOAuthError = (code) =>
  OAUTH_ERROR_MESSAGES[code] ||
  'The sign-in failed. Please try again, and tell an administrator if it keeps happening.'

const ToolsPanel = ({ isOpen, onClose, embedded = false, active = true, closeGuardRef = null, onDirtyChange = null, onNavigate = null, onSaveAndClose = null }) => {
  const [searchTerm, setSearchTerm] = useState('')
  const [expandedTools, setExpandedTools] = useState(new Set())
  const [expandedPrompts, setExpandedPrompts] = useState(new Set())
  const [collapsedServers, setCollapsedServers] = useState(new Set())
  const [expandedDescriptions, setExpandedDescriptions] = useState(new Set())
  const navigate = useNavigate()
  const prevOpenRef = useRef(false)
  // What the saved selections looked like the last time the re-seed effect ran,
  // so changes made outside this tab can be merged into staged edits.
  const prevSavedToolsRef = useRef(null)
  const prevSavedPromptsRef = useRef(null)
  const {
    selectedTools: savedSelectedTools,
    selectedPrompts: savedSelectedPrompts,
    addTools: saveAddTools,
    removeTools: saveRemoveTools,
    addPrompts: saveAddPrompts,
    removePrompts: saveRemovePrompts,
    clearToolsAndPrompts,
    complianceLevelFilter,
    tools: allTools,
    prompts: allPrompts,
    features,
    refreshConfig,
    effectiveDataSources,
    currentModel,
    models
  } = useChat()
  const { getToolsForSecurityLevel, getPromptsForSecurityLevel, getFilteredTools, getFilteredPrompts, isComplianceAccessible, complianceLevels } = useMarketplace()
  
  // Local state for pending changes
  const [pendingSelectedTools, setPendingSelectedTools] = useState(new Set())
  const [pendingSelectedPrompts, setPendingSelectedPrompts] = useState(new Set())
  const [hasChanges, setHasChanges] = useState(false)
  const [showUnsavedDialog, setShowUnsavedDialog] = useState(false)
  // The dialog is raised by two different things: a close attempt (save /
  // discard / cancel) and the embedded Cancel button, which only discards.
  const [discardOnly, setDiscardOnly] = useState(false)

  // Auth status state
  const [tokenModalServer, setTokenModalServer] = useState(null)
  const [tokenUploadLoading, setTokenUploadLoading] = useState(false)
  const [tokenUploadError, setTokenUploadError] = useState(null)
  const [disconnectServer, setDisconnectServer] = useState(null)
  const [disconnectError, setDisconnectError] = useState(null)
  const { authStatus, fetchAuthStatus, uploadToken, removeToken, startOAuth, getServerAuth } = useServerAuthStatus()
  
  // Seed pending state from saved state when the panel opens, and re-seed it
  // whenever the saved selections change underneath an un-edited panel. The
  // panel now stays mounted across tab switches (issue #836), so a save made
  // elsewhere -- the Admin tab's "Reload MCP" prunes keys for servers that no
  // longer exist -- would otherwise be undone by a later Save Changes here.
  //
  // This runs in the steady state, and the context may hand back a fresh Set on
  // every render, so it compares contents rather than Set identity: setting
  // state on identity alone would re-render forever.
  useEffect(() => {
    if (!isOpen) {
      prevOpenRef.current = false
      return
    }
    const opening = !prevOpenRef.current
    prevOpenRef.current = true

    if (opening) {
      prevSavedToolsRef.current = new Set(savedSelectedTools)
      prevSavedPromptsRef.current = new Set(savedSelectedPrompts)
      setPendingSelectedTools(new Set(savedSelectedTools))
      setPendingSelectedPrompts(new Set(savedSelectedPrompts))
      setHasChanges(false)
      return
    }

    // Staged edits are in flight, so the pending set cannot simply be replaced.
    // Replay the *delta* in the saved selections onto it instead: a tool turned
    // on from the chat-bar menu while this tab holds unsaved edits would
    // otherwise be missing from the pending set, and the next Save would read
    // that absence as a removal and switch the tool straight back off.
    if (hasChanges) {
      applySavedDelta(setPendingSelectedTools, prevSavedToolsRef, savedSelectedTools)
      applySavedDelta(setPendingSelectedPrompts, prevSavedPromptsRef, savedSelectedPrompts)
      return
    }

    prevSavedToolsRef.current = new Set(savedSelectedTools)
    prevSavedPromptsRef.current = new Set(savedSelectedPrompts)
    setPendingSelectedTools(prev => (sameKeys(prev, savedSelectedTools) ? prev : new Set(savedSelectedTools)))
    setPendingSelectedPrompts(prev => (sameKeys(prev, savedSelectedPrompts) ? prev : new Set(savedSelectedPrompts)))
  }, [isOpen, hasChanges, savedSelectedTools, savedSelectedPrompts])

  // Fetch auth status when panel opens
  useEffect(() => {
    if (isOpen) {
      fetchAuthStatus()
    }
  }, [isOpen, fetchAuthStatus])

  // App.jsx reads the OAuth callback's query parameters (the panel is
  // unmounted when the callback lands) and leaves the outcome here for us to
  // show. Consumed once, so re-opening the panel does not replay it.
  const [oauthNotice, setOauthNotice] = useState(null)
  // Discovery can take several seconds before the browser leaves for the
  // provider, so the button says so rather than looking inert.
  const [oauthConnecting, setOauthConnecting] = useState(null)
  useEffect(() => {
    if (!isOpen) return
    let stashed = null
    try {
      stashed = sessionStorage.getItem('mcpOAuthResult')
      if (stashed) sessionStorage.removeItem('mcpOAuthResult')
    } catch {
      // Storage unavailable: no banner, but the connection itself is fine.
      return
    }
    if (!stashed) return

    try {
      setOauthNotice(JSON.parse(stashed))
    } catch {
      return
    }
    fetchAuthStatus()
  }, [isOpen, fetchAuthStatus])
  
  // Use pending state while editing
  const selectedTools = pendingSelectedTools
  const selectedPrompts = pendingSelectedPrompts

  // Toggle functions that work with pending state
  const toggleTool = (toolKey) => {
    setPendingSelectedTools(prev => {
      const next = new Set(prev)
      if (next.has(toolKey)) {
        next.delete(toolKey)
      } else {
        next.add(toolKey)
      }
      setHasChanges(true)
      return next
    })
  }
  
  const togglePrompt = (promptKey) => {
    setPendingSelectedPrompts(prev => {
      const next = new Set(prev)
      if (next.has(promptKey)) {
        next.delete(promptKey)
      } else {
        next.add(promptKey)
      }
      setHasChanges(true)
      return next
    })
  }
  
  const addTools = (toolKeys) => {
    setPendingSelectedTools(prev => {
      const next = new Set(prev)
      toolKeys.forEach(k => next.add(k))
      setHasChanges(true)
      return next
    })
  }
  
  const removeTools = (toolKeys) => {
    setPendingSelectedTools(prev => {
      const next = new Set(prev)
      toolKeys.forEach(k => next.delete(k))
      setHasChanges(true)
      return next
    })
  }
  
  const addPrompts = (promptKeys) => {
    setPendingSelectedPrompts(prev => {
      const next = new Set(prev)
      promptKeys.forEach(k => next.add(k))
      setHasChanges(true)
      return next
    })
  }
  
  const removePrompts = (promptKeys) => {
    setPendingSelectedPrompts(prev => {
      const next = new Set(prev)
      promptKeys.forEach(k => next.delete(k))
      setHasChanges(true)
      return next
    })
  }
  
  // Commit pending changes to context, without dismissing anything.
  const commitChanges = () => {
    // A pending key for a tool that no longer exists (a server dropped by an
    // MCP reload while the panel was open) is not written back.
    const liveToolKeys = new Set()
    const livePromptKeys = new Set()
    allTools.forEach(server => {
      server?.tools?.forEach(name => liveToolKeys.add(`${server.server}_${name}`))
    })
    allPrompts.forEach(server => {
      server?.prompts?.forEach(prompt => livePromptKeys.add(`${server.server}_${prompt.name}`))
    })
    // The live-key intersection filters *additions* only. Removals are computed
    // against the unpruned pending set, so a server that is simply absent from
    // the current list -- an MCP reload that has republished some servers but
    // not others, a marketplace filter -- keeps the user's saved selection
    // instead of having it wiped by the next unrelated save.
    const canAddTool = key => liveToolKeys.size === 0 || liveToolKeys.has(key)
    const canAddPrompt = key => livePromptKeys.size === 0 || livePromptKeys.has(key) || isUserPromptKey(key)

    // Determine what tools to add or remove
    const toolsToAdd = Array.from(pendingSelectedTools).filter(t => !savedSelectedTools.has(t) && canAddTool(t))
    const toolsToRemove = Array.from(savedSelectedTools).filter(t => !pendingSelectedTools.has(t))

    if (toolsToAdd.length > 0) saveAddTools(toolsToAdd)
    if (toolsToRemove.length > 0) saveRemoveTools(toolsToRemove)

    // Determine what prompts to add or remove
    const promptsToAdd = Array.from(pendingSelectedPrompts).filter(p => !savedSelectedPrompts.has(p) && canAddPrompt(p))
    const promptsToRemove = Array.from(savedSelectedPrompts).filter(p => !pendingSelectedPrompts.has(p))

    if (promptsToAdd.length > 0) saveAddPrompts(promptsToAdd)
    if (promptsToRemove.length > 0) saveRemovePrompts(promptsToRemove)

    setHasChanges(false)
  }

  // Revert pending changes back to what is saved, without dismissing anything.
  const revertChanges = () => {
    setPendingSelectedTools(new Set(savedSelectedTools))
    setPendingSelectedPrompts(new Set(savedSelectedPrompts))
    setHasChanges(false)
  }

  // Save handler. "Save and Close" commits the staged selections and then
  // dismisses. Standalone that closes this modal. Embedded it dismisses the
  // whole combined panel via onSaveAndClose, which still asks about unsaved
  // work on the other tabs (prompt draft, General settings) -- the tools guard is skipped because the
  // commit that just ran is the reason the panel is closing (the parent's
  // copy of the dirty flag only updates in an effect, so the regular guard
  // would read it as still dirty and ask about changes that were just saved).
  const handleSave = () => {
    commitChanges()
    if (embedded) {
      (onSaveAndClose || onClose)()
      return
    }
    onClose()
  }

  // Cancel handler - reverts pending changes. Standalone it is the modal's
  // "cancel and close"; embedded it discards staged selections without closing,
  // so it asks first, like every other exit path.
  const handleCancel = () => {
    if (embedded) {
      if (hasChanges) {
        setDiscardOnly(true)
        setShowUnsavedDialog(true)
      }
      return
    }
    revertChanges()
    finishClose()
  }
  
  // Clear all tools and prompts in pending state
  const handleClearAll = () => {
    setPendingSelectedTools(new Set())
    setPendingSelectedPrompts(new Set())
    setHasChanges(true)
  }

  // Set while the unsaved-changes dialog is up, so a parent that deferred an
  // action behind the close (navigating to the full admin page) learns that the
  // user backed out and the action must not run.
  const closeCancelledRef = useRef(null)

  // An action deferred until this panel has really been dismissed -- navigating
  // to the marketplace, which also clears the saved selections. Running it
  // before the dialog is answered would wipe those selections even if the user
  // then backs out.
  const afterCloseRef = useRef(null)

  const finishClose = () => {
    const afterClose = afterCloseRef.current
    afterCloseRef.current = null
    onClose()
    afterClose?.()
  }

  // Handle close attempts - check for unsaved changes
  const handleCloseAttempt = (onCancelled = null, afterClose = null) => {
    afterCloseRef.current = typeof afterClose === 'function' ? afterClose : null
    if (hasChanges) {
      closeCancelledRef.current = typeof onCancelled === 'function' ? onCancelled : null
      setDiscardOnly(false)
      setShowUnsavedDialog(true)
    } else {
      finishClose()
    }
  }

  // Handle confirmation dialog actions
  // These two come from the unsaved-changes dialog, which is only raised by a
  // close attempt -- so they always dismiss, embedded or not.
  const handleSaveAndClose = () => {
    commitChanges()
    setDiscardOnly(false)
    closeCancelledRef.current = null
    setShowUnsavedDialog(false)
    finishClose()
  }

  const handleDiscardAndClose = () => {
    revertChanges()
    setDiscardOnly(false)
    closeCancelledRef.current = null
    setShowUnsavedDialog(false)
    finishClose()
  }

  // Discard without closing -- the embedded Cancel button's answer.
  const handleDiscardOnly = () => {
    revertChanges()
    setShowUnsavedDialog(false)
    setDiscardOnly(false)
  }

  const handleCancelDialog = () => {
    setShowUnsavedDialog(false)
    setDiscardOnly(false)
    afterCloseRef.current = null
    const onCancelled = closeCancelledRef.current
    closeCancelledRef.current = null
    onCancelled?.()
  }

  // Let an embedding parent know whether there are unsaved selections.
  useEffect(() => {
    onDirtyChange?.(hasChanges)
  }, [hasChanges, onDirtyChange])

  // When embedded, let the parent panel route its close attempts through the
  // same unsaved-changes guard. Re-registered every render so the ref always
  // holds a handler closed over current state.
  useEffect(() => {
    if (!embedded || !closeGuardRef) return undefined
    closeGuardRef.current = handleCloseAttempt
    return () => { closeGuardRef.current = null }
  })

  // Re-fetch /api/config after an in-page authorization change. OAuth connects
  // by full-page navigation and picks the new catalogue up on reload, but token
  // upload and disconnect stay on the page, so the tool list would otherwise
  // keep showing what was visible before the credential changed.
  const refreshCatalogue = useCallback(() => {
    if (!refreshConfig) return
    Promise.resolve(refreshConfig()).catch(err => {
      console.error('Failed to refresh config after auth change:', err)
    })
  }, [refreshConfig])

  // Handle token upload for JWT/bearer auth servers
  const handleTokenUpload = async (tokenData) => {
    if (!tokenModalServer) return
    setTokenUploadLoading(true)
    setTokenUploadError(null)
    try {
      await uploadToken(tokenModalServer, tokenData)
      setTokenModalServer(null)
      setTokenUploadError(null)
      // The token may unlock a server that gates tools/list, so the catalogue
      // the panel is rendering is now stale. Refresh it rather than making the
      // user reload the page. Best-effort: the connection itself succeeded.
      refreshCatalogue()
    } catch (err) {
      console.error('Token upload failed:', err)
      setTokenUploadError(err.message || 'Failed to save token. Please try again.')
    } finally {
      setTokenUploadLoading(false)
    }
  }

  // Clear error when opening token modal
  const openTokenModal = (serverName) => {
    setTokenUploadError(null)
    setTokenModalServer(serverName)
  }

  const closeDisconnectConfirm = useCallback(() => {
    setDisconnectServer(null)
    setDisconnectError(null)
  }, [])
  useEscapeKey(!!disconnectServer, closeDisconnectConfirm)

  // Handle disconnect confirmation
  const handleDisconnect = async () => {
    if (!disconnectServer) return
    setDisconnectError(null)
    try {
      await removeToken(disconnectServer)
      setDisconnectServer(null)
      // Dropping the token can remove tools that were only visible through it.
      refreshCatalogue()
    } catch (err) {
      console.error('Token disconnect failed:', err)
      setDisconnectError(err?.message || 'Failed to disconnect. Please try again.')
    }
  }
  
  // With compliance levels on, every installed server stays listed; the ones
  // the selected security level does not permit come back marked
  // `securityLevelRestricted` and are shown disabled (issue #1333).
  const complianceEnabled = features?.compliance_levels
  const tools = complianceEnabled ? getToolsForSecurityLevel(complianceLevelFilter) : getFilteredTools()
  const prompts = complianceEnabled ? getPromptsForSecurityLevel(complianceLevelFilter) : getFilteredPrompts()

  // The built-in search tool is on because the user selected data sources
  // (issue #1102). The server offers it for the very same reason, so the chip
  // is shown as on -- and cannot be switched off, which would contradict the
  // source selection.
  const searchAutoEnabled = searchToolAutoEnabled({
    tools,
    effectiveDataSources,
    currentModel,
    models,
    selectedTools: savedSelectedTools,
    searchWithOutboundTools: features?.atlas_search_with_outbound_tools,
    builtinNames: features?.atlas_builtin_tools
  })
  
  // Extract unique compliance levels from all available tools and prompts
  const availableComplianceLevels = new Set()
  allTools.forEach(tool => {
    if (tool.compliance_level) availableComplianceLevels.add(tool.compliance_level)
  })
  allPrompts.forEach(prompt => {
    if (prompt.compliance_level) availableComplianceLevels.add(prompt.compliance_level)
  })

  // "Add from Marketplace" leaves this surface and resets the selection, so it
  // is a close, not a side trip: it routes through the same unsaved-changes
  // guard as the X, and both the clear and the navigation are deferred until
  // the close actually goes through. Backing out of the dialog must leave the
  // saved selections exactly as they were.
  // Starting OAuth is a full-page navigation to the provider, so any staged
  // tool selections are lost the moment it fires. It goes through the same
  // guard as navigating to the marketplace rather than silently discarding
  // them -- and the redirect only happens once the user has answered.
  const connectWithOAuth = (serverName) => {
    const go = () => {
      setOauthConnecting(serverName)
      startOAuth(serverName)
    }
    if (embedded && onNavigate) {
      onNavigate(go)
      return
    }
    handleCloseAttempt(null, go)
  }

  const navigateToMarketplace = () => {
    const go = () => {
      clearToolsAndPrompts()
      navigate('/marketplace')
    }
    // Embedded, the whole panel has to close -- the guard here only covers this
    // one tab, and an unsaved prompt draft elsewhere deserves its own prompt.
    if (embedded && onNavigate) {
      onNavigate(go)
      return
    }
    handleCloseAttempt(null, go)
  }

  // Combine tools and prompts into a unified server list
  // The panel stays mounted for the life of the combined "Tools and Settings"
  // panel, so this merge/sort would otherwise redo itself on every unrelated
  // state change in the host -- each General-tab slider step, for instance.
  const serverList = useMemo(() => {
    const allServers = {}
  
    // Add tools to the unified list
    tools.forEach(toolServer => {
      if (!allServers[toolServer.server]) {
        allServers[toolServer.server] = {
          server: toolServer.server,
          description: toolServer.description,
          short_description: toolServer.short_description,
          author: toolServer.author,
          help_email: toolServer.help_email,
          is_exclusive: toolServer.is_exclusive,
          compliance_level: toolServer.compliance_level,
          allowed_data_classifications: toolServer.allowed_data_classifications,
          all_data_classifications: toolServer.all_data_classifications,
          auth_type: toolServer.auth_type,
          securityLevelRestricted: !!toolServer.securityLevelRestricted,
          tools: toolServer.tools || [],
          tools_detailed: toolServer.tools_detailed || [],
          tool_count: toolServer.tool_count || 0,
          prompts: [],
          prompt_count: 0
        }
      }
    })
  
    // Add prompts to the unified list
    prompts.forEach(promptServer => {
      if (!allServers[promptServer.server]) {
        allServers[promptServer.server] = {
          server: promptServer.server,
          description: promptServer.description,
          short_description: promptServer.short_description,
          author: promptServer.author,
          help_email: promptServer.help_email,
          is_exclusive: false,
          // Carry the classification metadata the same way tool rows do, so a
          // prompt-only server shows its badge too (issue #1262).
          compliance_level: promptServer.compliance_level,
          allowed_data_classifications: promptServer.allowed_data_classifications,
          auth_type: promptServer.auth_type,
          securityLevelRestricted: !!promptServer.securityLevelRestricted,
          tools: [],
          tools_detailed: [],
          tool_count: 0,
          prompts: promptServer.prompts || [],
          prompt_count: promptServer.prompt_count || 0
        }
      } else {
        allServers[promptServer.server].prompts = promptServer.prompts || []
        allServers[promptServer.server].prompt_count = promptServer.prompt_count || 0
        // Also update auth_type if not already set
        if (!allServers[promptServer.server].auth_type && promptServer.auth_type) {
          allServers[promptServer.server].auth_type = promptServer.auth_type
        }
        // Fill classification metadata the tool entry lacks, so a server is
        // badged the same whether it offers tools, prompts, or both.
        const merged = allServers[promptServer.server]
        if (merged.compliance_level == null && promptServer.compliance_level != null) {
          merged.compliance_level = promptServer.compliance_level
        }
        if (merged.allowed_data_classifications == null && promptServer.allowed_data_classifications != null) {
          merged.allowed_data_classifications = promptServer.allowed_data_classifications
        }
      }
    })
  
    // A server that requires authorization and has discovered nothing yet still
    // needs a row: the connect control lives on it, so leaving it out is a
    // bootstrap deadlock -- no tools until the user authorizes, and no way to
    // authorize because the control only appears once there are tools
    // (issue #912). /api/mcp/auth/status lists every configured server the user
    // can reach, including ones with no tools, so it is the one source that can
    // still describe them. Only unauthenticated ones are synthesized: once
    // connected, a server with genuinely no tools has nothing to offer and no
    // action left to take.
    //
    // The selected security level applies per row: the auth status reports
    // each server's classifications, so these rows are judged by the same
    // strict rule as the discovered ones and, like them, are shown disabled
    // rather than dropped (issue #1333). The status endpoint lists only
    // servers the user is authorized for.
    const complianceFilterActive = complianceEnabled && !!complianceLevelFilter
    Object.values(authStatus || {}).forEach(status => {
      const name = status?.server_name
      if (!name || allServers[name]) return
      if (!status.auth_required || status.authenticated) return
      const securityLevelRestricted = complianceFilterActive &&
        !isComplianceAccessible(complianceLevelFilter, classificationsOf(status))
      allServers[name] = {
        server: name,
        description: status.description || '',
        short_description: status.description || '',
        author: '',
        help_email: '',
        is_exclusive: false,
        compliance_level: status.compliance_level ?? null,
        allowed_data_classifications: status.allowed_data_classifications ?? null,
        auth_type: status.auth_type,
        securityLevelRestricted,
        tools: [],
        tools_detailed: [],
        tool_count: 0,
        prompts: [],
        prompt_count: 0
      }
    })

    return sortAtlasFirst(Object.values(allServers))
  }, [tools, prompts, authStatus, complianceEnabled, complianceLevelFilter, isComplianceAccessible])

  // Filter servers based on search term
  const filteredServers = serverList.filter(server => {
    if (!searchTerm) return true
    
    const searchLower = searchTerm.toLowerCase()
    
    // Search in server name and description
    if (server.server.toLowerCase().includes(searchLower) || 
        (server.description && server.description.toLowerCase().includes(searchLower))) {
      return true
    }
    
    // Search in tool names, and in the title a subagent tool is shown by
    if (server.tools.some(tool =>
      tool.toLowerCase().includes(searchLower)
      || (subagentToolLabel(`${server.server}_${tool}`) || '').toLowerCase().includes(searchLower)
    )) {
      return true
    }
    
    // Search in prompt names and descriptions
    if (server.prompts.some(prompt => 
      prompt.name.toLowerCase().includes(searchLower) || 
      (prompt.description && prompt.description.toLowerCase().includes(searchLower))
    )) {
      return true
    }
    
    return false
  })

  /* -------------------------- Selection Utilities -------------------------- */
  const getServerByName = (serverName) => serverList.find(s => s.server === serverName)

  const getServerKeys = (server) => {
    return {
      toolKeys: server.tools.map(t => `${server.server}_${t}`),
      promptKeys: server.prompts.map(p => `${server.server}_${p.name}`)
    }
  }

  // Returns true if ALL tools AND ALL prompts are selected
  const isServerAllSelected = (serverName) => {
    const server = getServerByName(serverName)
    if (!server) return false
    const { toolKeys, promptKeys } = getServerKeys(server)
    // The server-level button is about the user's own selection: the search
    // tool the data sources imply (#1102) is not counted here, because it
    // cannot be switched off from this row and counting it would leave the
    // button reading "All On" with nothing left to turn off.
    const allToolsSelected = toolKeys.length === 0 || toolKeys.every(k => selectedTools.has(k))
    const allPromptsSelected = promptKeys.length === 0 || promptKeys.every(k => selectedPrompts.has(k))
    return allToolsSelected && allPromptsSelected
  }

  // Backward compat helper retained but now references "all selected" semantics
  const isServerSelected = (serverName) => isServerAllSelected(serverName)

  const toggleServerItems = (serverName) => {
    const server = getServerByName(serverName)
    if (!server) return

    const { toolKeys, promptKeys } = getServerKeys(server)
    // A server the security level disables can only be turned off.
    const currentlySelected = isServerSelected(serverName) || server.securityLevelRestricted

    if (currentlySelected) {
      const toolsToRemove = toolKeys.filter(k => selectedTools.has(k))
      const promptsToRemove = promptKeys.filter(k => selectedPrompts.has(k))
      if (toolsToRemove.length) removeTools(toolsToRemove)
      if (promptsToRemove.length) removePrompts(promptsToRemove)
      return
    }

    const toolsToAdd = toolKeys.filter(k => !selectedTools.has(k))
    if (toolsToAdd.length) addTools(toolsToAdd)

    if (promptKeys.length > 0) {
      const promptsToAdd = promptKeys.filter(k => !selectedPrompts.has(k))
      if (promptsToAdd.length) addPrompts(promptsToAdd)
    }
  }


  const toggleToolExpansion = (toolKey) => {
    const newExpanded = new Set(expandedTools)
    if (newExpanded.has(toolKey)) {
      newExpanded.delete(toolKey)
    } else {
      newExpanded.add(toolKey)
    }
    setExpandedTools(newExpanded)
  }

  const toggleServerCollapse = (serverName) => {
    const newCollapsed = new Set(collapsedServers)
    if (newCollapsed.has(serverName)) {
      newCollapsed.delete(serverName)
    } else {
      newCollapsed.add(serverName)
    }
    setCollapsedServers(newCollapsed)
  }

  const toggleDescriptionExpansion = (serverName) => {
    const newExpanded = new Set(expandedDescriptions)
    if (newExpanded.has(serverName)) {
      newExpanded.delete(serverName)
    } else {
      newExpanded.add(serverName)
    }
    setExpandedDescriptions(newExpanded)
  }

  const togglePromptExpansion = (promptKey) => {
    const newExpanded = new Set(expandedPrompts)
    if (newExpanded.has(promptKey)) {
      newExpanded.delete(promptKey)
    } else {
      newExpanded.add(promptKey)
    }
    setExpandedPrompts(newExpanded)
  }

  /**
   * Truncates long prompt descriptions by showing start and end with ellipsis in the middle
   * @param {string} description - The full description text
   * @param {number} maxLength - Maximum length before truncation (default: 500)
   * @param {number} edgeLength - Number of characters to show at start and end (default: 200)
   * @returns {Object} Object with truncated text and isTruncated flag
   */
  const truncatePromptDescription = (description, maxLength = 500, edgeLength = 200) => {
    if (!description || description.length <= maxLength) {
      return { text: description, isTruncated: false }
    }
    
    const start = description.substring(0, edgeLength)
    const end = description.substring(description.length - edgeLength)
    return { 
      text: `${start}\n\n...\n\n${end}`,
      isTruncated: true
    }
  }

  /**
   * Renders the input schema parameters for a tool.
   * @param {Object} schema - The JSON schema object containing properties and required fields
   * @param {Object} schema.properties - Object mapping parameter names to their definitions
   * @param {Array<string>} [schema.required] - Array of required parameter names
   * @returns {JSX.Element} Formatted display of input parameters with types and descriptions
   */
  const renderInputSchema = (schema) => {
    if (!schema || !schema.properties) {
      return <p className="text-xs text-gray-400 italic">No input parameters</p>
    }
    
    const properties = schema.properties
    const required = schema.required || []
    
    return (
      <div className="space-y-1">
        {Object.entries(properties).map(([paramName, paramDef]) => (
          <div key={paramName} className="text-xs">
            <span className="font-mono atlas-fg-info">{paramName}</span>
            {required.includes(paramName) && (
              <span className="atlas-fg-danger ml-1">*</span>
            )}
            <span className="text-gray-400 ml-2">({paramDef.type || DEFAULT_PARAM_TYPE})</span>
            {paramDef.description && (
              <p className="text-gray-400 ml-4 mt-0.5">{paramDef.description}</p>
            )}
          </div>
        ))}
      </div>
    )
  }

  // (Legacy isServerSelected removed; new implementation above.)

  if (!isOpen) return null

  const panelBody = (
    <>
        {/* Controls Section */}
        <div className="px-4 py-3 border-b border-gray-700 flex-shrink-0 space-y-3">
          {/* Top Row: Add from Marketplace and Clear All */}
          <div className="flex gap-3">
            <button
              onClick={navigateToMarketplace}
              className="flex-1 px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 text-sm font-medium transition-colors flex items-center justify-center gap-2 text-white"
            >
              <Plus className="w-4 h-4" />
              Add from Marketplace
            </button>
            <button
              onClick={handleClearAll}
              className="px-3 py-2 rounded-lg bg-red-600 hover:bg-red-700 text-sm font-medium transition-colors flex items-center gap-2 text-white"
              title="Clear all tool and prompt selections"
            >
              <Trash2 className="w-3 h-3" />
              Clear All
            </button>
          </div>
        </div>

        {/* Outcome of an OAuth connection the user just came back from.
            Outside the server-list branch on purpose: a failed authorization
            can leave the list empty, and that is exactly when the user most
            needs to see why. */}
        {oauthNotice && (
          <div className="px-4 pt-2">
            <div
              role={oauthNotice.error ? 'alert' : 'status'}
              className={`flex items-start gap-2 px-3 py-2 rounded text-xs ${
                oauthNotice.error
                  ? 'atlas-notice-danger border'
                  : 'atlas-notice-success border'
              }`}
            >
              <span className="flex-1">
                {oauthNotice.error ? (
                  <>
                    Could not connect to <strong>{oauthNotice.server}</strong>.{' '}
                    {describeOAuthError(oauthNotice.error)}
                    {OAUTH_RETRYABLE_ERRORS.has(oauthNotice.error) && (
                      <button
                        onClick={() => {
                          setOauthNotice(null)
                          connectWithOAuth(oauthNotice.server)
                        }}
                        className="ml-2 underline hover:no-underline font-medium"
                      >
                        Try again
                      </button>
                    )}
                  </>
                ) : (
                  <>Connected to <strong>{oauthNotice.server}</strong>.</>
                )}
              </span>
              <button
                type="button"
                onClick={() => setOauthNotice(null)}
                className={`text-gray-400 hover:text-gray-200 rounded ${FOCUS_RING}`}
                aria-label="Dismiss"
              >
                <X className="w-3 h-3" />
              </button>
            </div>
          </div>
        )}

        {/* Tools List */}
        <div className="flex-1 overflow-y-auto custom-scrollbar min-h-0">
          {serverList.length === 0 ? (
            <div className="text-gray-400 text-center py-12 px-6">
              <div className="text-lg mb-4">No servers selected</div>
              <p className="mb-6 text-gray-400">Add MCP servers from the marketplace to enable tools, integrations, and prompts</p>
              <button
                onClick={navigateToMarketplace}
                className="px-6 py-3 bg-blue-600 hover:bg-blue-700 rounded-lg transition-colors font-medium text-white"
              >
                Browse Marketplace
              </button>
            </div>
          ) : (
            <>
              {/* Section Header */}
              <div className="px-4 py-2 border-b border-gray-700">
                <h3 className="text-sm font-semibold text-gray-50">
                  Your Installed Tools, Integrations, and Prompts ({serverList.reduce((total, server) => total + server.tool_count + server.prompt_count, 0)})
                </h3>
              </div>
              
              {/* Search Bar */}
              <div className="px-4 py-2">
                <div className="relative">
                  <Search className="absolute left-3 top-1/2 transform -translate-y-1/2 text-gray-400 w-4 h-4" />
                  <input
                    type="text"
                    placeholder="Search installed tools..."
                    aria-label="Search installed tools"
                    value={searchTerm}
                    onChange={(e) => setSearchTerm(e.target.value)}
                    className="w-full pl-10 pr-4 py-2 bg-gray-700 border border-gray-600 rounded-lg text-gray-200 placeholder-gray-400 focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent text-sm"
                  />
                </div>
              </div>
              
              {filteredServers.length === 0 ? (
                <div className="text-gray-400 text-center py-12 px-6">
                  <div className="text-lg mb-4">No results found</div>
                  <p className="text-gray-400">Try adjusting your search terms</p>
                </div>
              ) : (
                <div className="px-4 pb-4 space-y-3">
                  {filteredServers.map(server => {
                    const isCollapsed = collapsedServers.has(server.server)
                    const toolCount = server.tools.length
                    const promptCount = server.prompts.length
                    const totalItems = toolCount + promptCount
                    const authState = connectState(server, getServerAuth(server.server))
                    const restricted = !!server.securityLevelRestricted
                    const restrictedHasSelection = restricted && (
                      server.tools.some(t => selectedTools.has(`${server.server}_${t}`))
                      || server.prompts.some(p => selectedPrompts.has(`${server.server}_${p.name}`))
                    )
                    
                    return (
                      <div
                        key={server.server}
                        className="bg-gray-700 rounded-lg overflow-hidden"
                        data-security-level-restricted={restricted || undefined}
                      >
                        {/* Main Server Row */}
                        <div className="p-2 flex items-start gap-2">
                          {/* Collapse/Expand Button */}
                          <button
                            type="button"
                            onClick={() => toggleServerCollapse(server.server)}
                            className={`flex-shrink-0 p-1 hover:bg-gray-600 rounded transition-colors ${FOCUS_RING}`}
                            title={isCollapsed ? 'Expand server' : 'Collapse server'}
                            aria-label={`${isCollapsed ? 'Expand' : 'Collapse'} ${server.server}`}
                            aria-expanded={!isCollapsed}
                          >
                            {isCollapsed ? (
                              <ChevronRight className="w-4 h-4 text-gray-300" />
                            ) : (
                              <ChevronDown className="w-4 h-4 text-gray-300" />
                            )}
                          </button>
                          
                          {/* Server Icon */}
                          <div className="bg-gray-600 rounded p-1.5 flex-shrink-0 text-gray-50">
                            <Server className="w-3 h-3 text-gray-300" />
                          </div>
                          
                          {/* Server Content */}
                          <div className="flex-1 min-w-0">
                            <div className="flex items-center gap-2 mb-1">
                              <h3 className={`font-medium text-base capitalize truncate ${restricted ? 'text-gray-400' : 'text-gray-50'}`}>
                                {server.server}
                              </h3>
                              <span className="text-xs text-gray-400 flex-shrink-0">
                                ({totalItems} {totalItems === 1 ? 'item' : 'items'})
                              </span>
                              {server.is_exclusive && (
                                <span className="px-1.5 py-0.5 bg-orange-700 text-xs rounded flex-shrink-0 text-white">
                                  Exclusive
                                </span>
                              )}
                              {complianceEnabled && classificationsDisplayLabel(server, complianceLevels) && (
                                <span
                                  className="px-1.5 py-0.5 bg-blue-600 text-xs rounded text-white flex items-center gap-1 flex-shrink-0"
                                  data-testid="server-classification-badge"
                                  title={permitsAllClassifications(server)
                                    ? 'Permitted for all data classifications'
                                    : `Allowed data classifications: ${classificationsDisplayLabel(server, complianceLevels)}`}
                                >
                                  <Shield className="w-3 h-3" />
                                  {classificationsDisplayLabel(server, complianceLevels)}
                                </span>
                              )}
                              {/* Auth status indicator. An oauth server is connected by
                                  redirecting to the provider; the others by pasting a token. */}
                              {authState.connectable && (() => {
                                const { isOAuth, willRefresh, isAuthenticated } = authState
                                const connectTitle = isOAuth
                                  ? 'Click to connect with OAuth.'
                                  : 'Click to add token.'
                                const connectedTitle = willRefresh
                                  ? 'Connected. Access renews automatically. Click to disconnect.'
                                  : 'Authenticated. Click to disconnect.'
                                const connecting = oauthConnecting === server.server && !isAuthenticated
                                return (
                                  <button
                                    onClick={(e) => {
                                      e.stopPropagation()
                                      if (isAuthenticated) {
                                        setDisconnectServer(server.server)
                                      } else if (isOAuth) {
                                        connectWithOAuth(server.server)
                                      } else {
                                        openTokenModal(server.server)
                                      }
                                    }}
                                    type="button"
                                    disabled={connecting}
                                    className={`flex-shrink-0 p-1 rounded ${FOCUS_RING} ${
                                      connecting
                                        ? 'atlas-notice-warning cursor-wait'
                                        : isAuthenticated
                                        ? 'atlas-notice-success hover:opacity-90'
                                        : 'atlas-notice-warning hover:opacity-90'
                                    }`}
                                    title={
                                      connecting
                                        ? 'Contacting the authorization server...'
                                        : isAuthenticated
                                        ? connectedTitle
                                        : connectTitle
                                    }
                                  >
                                    {connecting ? (
                                      <Loader2 className="w-4 h-4 animate-spin" />
                                    ) : isAuthenticated ? (
                                      <ShieldCheck className="w-4 h-4" />
                                    ) : (
                                      <Key className="w-4 h-4" />
                                    )}
                                  </button>
                                )
                              })()}
                            </div>
                            
                            {/* Disabled by the selected security level, not
                                missing or broken: say which (issue #1333). */}
                            {restricted && (
                              <p
                                className="flex items-center gap-1 text-xs atlas-fg-warning mb-1"
                                data-testid="security-level-unavailable"
                              >
                                <ShieldOff className="w-3 h-3 flex-shrink-0" aria-hidden="true" />
                                {SECURITY_LEVEL_UNAVAILABLE}
                              </p>
                            )}

                            {/* Short description - always shown (compact) */}
                            {server.short_description && (
                              <p className="text-xs text-gray-400 mb-1 line-clamp-1">
                                {server.short_description}
                              </p>
                            )}
                            
                            {/* If no short_description but has description, show description (compact) */}
                            {!server.short_description && server.description && (
                              <p className="text-xs text-gray-400 mb-1 line-clamp-1">
                                {server.description}
                              </p>
                            )}
                            
                            {/* Expandable full description - only if different from short_description */}
                            {server.description && server.description !== server.short_description && (
                              <div className="mb-1">
                                {expandedDescriptions.has(server.server) ? (
                                  <>
                                    <p className="text-xs text-gray-400 mb-1">
                                      {server.description}
                                    </p>
                                    <button
                                      onClick={(e) => {
                                        e.stopPropagation()
                                        toggleDescriptionExpansion(server.server)
                                      }}
                                      className="text-xs atlas-fg-info hover:underline transition-colors"
                                    >
                                      Show less
                                    </button>
                                  </>
                                ) : (
                                  <button
                                    onClick={(e) => {
                                      e.stopPropagation()
                                      toggleDescriptionExpansion(server.server)
                                    }}
                                    className="text-xs atlas-fg-info hover:underline transition-colors"
                                  >
                                    Show more details...
                                  </button>
                                )}
                              </div>
                            )}
                            
                            {/* Author and help email info */}
                            <div className="flex items-center gap-3 mb-2 text-xs text-gray-400">
                              {server.author && (
                                <div className="flex items-center gap-1">
                                  <User className="w-3 h-3" />
                                  <span>{server.author}</span>
                                </div>
                              )}
                              {server.help_email && (
                                <div className="flex items-center gap-1">
                                  <Mail className="w-3 h-3" />
                                  <a 
                                    href={`mailto:${server.help_email}`}
                                    className="hover:text-gray-100 transition-colors"
                                    onClick={(e) => e.stopPropagation()}
                                  >
                                    {server.help_email}
                                  </a>
                                </div>
                              )}
                            </div>
                            
                            {/* Tools and Prompts - only show when not collapsed */}
                            {!isCollapsed && (
                              <>
                                {/* A server that gates discovery behind auth has
                                    nothing to list until the user connects; say
                                    so rather than showing a blank body. */}
                                {totalItems === 0 && (
                                  <p className="text-xs text-gray-400 italic mb-2">
                                    {authState.connectable && !authState.isAuthenticated
                                      ? 'Tools appear after you connect.'
                                      : 'No tools discovered yet.'}
                                  </p>
                                )}
                                {/* Tools Display */}
                                {server.tools.length > 0 && (
                                  <div className="mb-4">
                                    <div className="flex items-center gap-1 mb-1">
                                      <Wrench className="w-3 h-3 text-gray-50" />
                                      <span className="text-sm font-bold text-gray-50">Tools</span>
                                    </div>
                                    <div className="flex flex-wrap gap-1">
                {server.tools.map((tool, toolIndex) => {
                                    const toolKey = `${server.server}_${tool}`
                                    // The subagent tools sit together under
                                    // one heading and are titled by what they
                                    // do (#1141); the tool name stays visible
                                    // in the chip's tooltip and details.
                                    const toolGroup = atlasToolGroup(toolKey)
                                    const previousTool = server.tools[toolIndex - 1]
                                    const startsGroup = Boolean(toolGroup) && (
                                      toolIndex === 0
                                      || atlasToolGroup(`${server.server}_${previousTool}`) !== toolGroup
                                    )
                                    const toolLabel = subagentToolLabel(toolKey) || tool
                                    // The built-in search tool is on because the
                                    // user selected data sources (#1102). It is
                                    // shown as on and cannot be switched off
                                    // while they are selected.
                                    const autoEnabled = toolKey === SEARCH_TOOL_KEY && searchAutoEnabled
                                    const isSelected = selectedTools.has(toolKey) || autoEnabled
                                    const explicit = isSearchSelected(selectedTools)
                                    // Cannot be turned on; one still on can
                                    // only be turned off.
                                    const blocked = restricted && !isSelected
                                    const isToolExpanded = expandedTools.has(toolKey)
                                    // Find detailed tool info
                                    const toolDetail = server.tools_detailed?.find(t => t.name === tool)

                                    return (
                                      <div key={tool} className="flex flex-col gap-1 w-full">
                                        {startsGroup && (
                                          <p
                                            className="text-xs font-semibold uppercase tracking-wide text-gray-300 mt-2"
                                            data-testid={`tool-group-${toolGroup}`}
                                          >
                                            {toolGroup}
                                          </p>
                                        )}
                                        <div className="flex items-center gap-1">
                                          <button
                                            type="button"
                                            onClick={() => {
            // Toggle ONLY this specific tool. While the sources imply the
            // search tool, a click toggles the user's *own* tick -- the tool
            // stays on because the sources imply it, but the selection is
            // theirs to make and to undo.
                                            if (!blocked) toggleTool(toolKey)
                                            }}
                                            aria-pressed={isSelected}
                                            aria-disabled={restricted || undefined}
                                            className={selectionChipClass(isSelected, blocked)}
                                            title={restricted
                                              ? SECURITY_LEVEL_UNAVAILABLE
                                              : autoEnabled
                                              ? (explicit
                                                ? SEARCH_EXPLICIT_REMOVE_TITLE
                                                : SEARCH_AUTO_ENABLED_SELECT_TITLE)
                                              : `Click to ${isSelected ? 'disable' : 'enable'} ${toolLabel === tool ? tool : `${toolLabel} (${toolKey})`}`}
                                          >
                                            <SelectionMark selected={isSelected} />
                                            {toolLabel}
                                          </button>
                                          {toolDetail && (
                                            <button
                                              type="button"
                                              onClick={() => toggleToolExpansion(toolKey)}
                                              className={`p-0.5 rounded bg-gray-600 hover:bg-gray-700 transition-colors text-gray-50 ${FOCUS_RING}`}
                                              title={isToolExpanded ? 'Hide tool details' : 'Show tool details'}
                                              aria-label={`${isToolExpanded ? 'Hide' : 'Show'} details for ${tool}`}
                                              aria-expanded={isToolExpanded}
                                            >
                                              <Info className="w-3 h-3" aria-hidden="true" />
                                            </button>
                                          )}
                                        </div>
                                        {autoEnabled && (
                                          <p className="text-xs atlas-fg-info">
                                            {SEARCH_AUTO_ENABLED_NOTE}
                                          </p>
                                        )}
                                        {autoEnabled && explicit && (
                                          <p className="text-xs atlas-fg-info">
                                            {SEARCH_EXPLICIT_NOTE}
                                          </p>
                                        )}
                                        {isToolExpanded && toolDetail && (
                                          <div className="bg-gray-800 rounded p-2 text-xs space-y-2 border border-gray-600">
                                            {toolDetail.description && (
                                              <div>
                                                <p className="font-semibold text-gray-300 mb-1">Description:</p>
                                                <p className="text-gray-400">{toolDetail.description}</p>
                                              </div>
                                            )}
                                            <div>
                                              <p className="font-semibold text-gray-300 mb-1">Input Arguments:</p>
                                              {renderInputSchema(toolDetail.inputSchema)}
                                            </div>
                                          </div>
                                        )}
                                      </div>
                                    )
                                  })}
                                </div>
                              </div>
                            )}
                            
                            {/* Divider between Tools and Prompts */}
                            {server.tools.length > 0 && server.prompts.length > 0 && (
                              <div className="h-px bg-gray-500 opacity-60 my-3"></div>
                            )}
                            
                            {/* Prompts Display */}
                            {server.prompts.length > 0 && (
                              <div className="mb-2">
                                <div className="flex items-center gap-1 mb-1">
                                  <Sparkles className="w-3 h-3 text-gray-50" />
                                  <span className="text-sm font-bold text-gray-50">Prompts</span>
                                </div>
                                <div className="flex flex-wrap gap-1">
                                  {server.prompts.map(prompt => {
                                    const promptKey = `${server.server}_${prompt.name}`
                                    const isSelected = selectedPrompts.has(promptKey)
                                    const blocked = restricted && !isSelected
                                    const isPromptExpanded = expandedPrompts.has(promptKey)

                                    return (
                                      <div key={prompt.name} className="flex flex-col gap-1 w-full">
                                        <div className="flex items-center gap-1">
                                          <button
                                            type="button"
                                            onClick={() => { if (!blocked) togglePrompt(promptKey) }}
                                            aria-pressed={isSelected}
                                            aria-disabled={restricted || undefined}
                                            className={selectionChipClass(isSelected, blocked)}
                                            title={restricted
                                              ? SECURITY_LEVEL_UNAVAILABLE
                                              : `Click to ${isSelected ? 'disable' : 'enable'} ${prompt.name}`}
                                          >
                                            <SelectionMark selected={isSelected} />
                                            {prompt.name}
                                          </button>
                                          {prompt.description && (
                                            <button
                                              type="button"
                                              onClick={() => togglePromptExpansion(promptKey)}
                                              className={`p-0.5 rounded bg-gray-600 hover:bg-gray-700 transition-colors text-gray-50 ${FOCUS_RING}`}
                                              title={isPromptExpanded ? 'Hide prompt description' : 'Show prompt description'}
                                              aria-label={`${isPromptExpanded ? 'Hide' : 'Show'} description for ${prompt.name}`}
                                              aria-expanded={isPromptExpanded}
                                            >
                                              <Info className="w-3 h-3" aria-hidden="true" />
                                            </button>
                                          )}
                                        </div>
                                        {isPromptExpanded && prompt.description && (() => {
                                          const { text: truncatedDescription, isTruncated } = truncatePromptDescription(prompt.description)
                                          return (
                                            <div className="bg-gray-800 rounded p-2 text-xs space-y-2 border border-gray-600">
                                              <div>
                                                <p className="font-semibold text-gray-300 mb-1">Description:</p>
                                                <p className="text-gray-400 whitespace-pre-wrap">{truncatedDescription}</p>
                                                {isTruncated && (
                                                  <p className="text-xs atlas-fg-warning mt-2 italic">
                                                    {TRUNCATION_MESSAGE}
                                                  </p>
                                                )}
                                              </div>
                                            </div>
                                          )
                                        })()}
                                      </div>
                                    )
                                  })}
                                </div>
                              </div>
                            )}
                              </>
                            )}
                          </div>
                          
                          {/* Action Buttons */}
                          <div className="flex flex-col items-end gap-1 flex-shrink-0">
                            {/* Enable All Button. Disabled by the security
                                level it can only turn off what is still on. */}
                            <button
                              type="button"
                              onClick={() => { if (!restricted || restrictedHasSelection) toggleServerItems(server.server) }}
                              aria-disabled={(restricted && !restrictedHasSelection) || undefined}
                              className={`px-3 py-1.5 rounded text-xs font-medium transition-colors ${FOCUS_RING} ${
                                restricted && !restrictedHasSelection
                                  ? 'bg-gray-600 text-gray-400 opacity-50 cursor-not-allowed'
                                  : isServerAllSelected(server.server)
                                    ? 'bg-green-700 hover:bg-green-800 text-white'
                                    : 'bg-gray-600 hover:bg-gray-700 text-gray-50'
                              }`}
                              title={restricted
                                ? (restrictedHasSelection
                                  ? `${SECURITY_LEVEL_UNAVAILABLE} Click to turn off everything from ${server.server}`
                                  : SECURITY_LEVEL_UNAVAILABLE)
                                : isServerAllSelected(server.server)
                                  ? `Everything from ${server.server} is on. Click to turn it all off`
                                  : `Turn on every tool and prompt from ${server.server}`}
                            >
                              {restricted
                                ? (restrictedHasSelection ? 'Turn Off' : 'Unavailable')
                                : isServerAllSelected(server.server) ? 'All On' : 'Enable All'}
                            </button>
                          </div>
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
              
            </>
          )}
        </div>
        
        {/* Footer with Save/Cancel buttons */}
        <div className="flex items-center justify-end gap-3 px-4 py-3 border-t border-gray-700 flex-shrink-0">
          <button
            onClick={handleCancel}
            disabled={embedded && !hasChanges}
            className={`px-4 py-2 rounded-lg transition-colors ${
              embedded && !hasChanges
                ? 'bg-gray-600 cursor-not-allowed text-gray-50'
                : 'bg-gray-600 hover:bg-gray-700 text-gray-50'
            }`}
          >
            {embedded ? 'Discard Changes' : 'Cancel'}
          </button>
          <button
            onClick={handleSave}
            className="flex items-center gap-2 px-4 py-2 rounded-lg transition-colors font-medium bg-blue-600 hover:bg-blue-700 text-white"
          >
            <Save className="w-4 h-4" />
            Save and Close
          </button>
        </div>
    </>
  )

  const panelModals = (
    <>
      {/* Unsaved Changes Confirmation Dialog */}
      <UnsavedChangesDialog
        isOpen={showUnsavedDialog}
        title={discardOnly ? 'Discard Changes' : 'Unsaved Changes'}
        message={discardOnly
          ? 'This discards the tool and integration selections you have staged. Continue?'
          : 'You have unsaved changes to your tools and integrations. What would you like to do?'}
        onSave={discardOnly ? undefined : handleSaveAndClose}
        onDiscard={discardOnly ? handleDiscardOnly : handleDiscardAndClose}
        onCancel={handleCancelDialog}
      />

      {/* Token Input Modal for JWT/bearer auth */}
      <TokenInputModal
        isOpen={tokenModalServer !== null}
        serverName={tokenModalServer}
        onClose={() => {
          setTokenModalServer(null)
          setTokenUploadError(null)
        }}
        onUpload={handleTokenUpload}
        isLoading={tokenUploadLoading}
        error={tokenUploadError}
      />

      {/* Disconnect Confirmation Modal */}
      {disconnectServer && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="Disconnect server"
          className="fixed inset-0 bg-black bg-opacity-70 flex items-center justify-center z-[100]"
          onClick={closeDisconnectConfirm}
        >
          <div
            className="bg-gray-800 rounded-lg shadow-xl max-w-sm w-full mx-4 p-6"
            onClick={(e) => e.stopPropagation()}
          >
            <h3 className="text-lg font-semibold text-gray-100 mb-4">
              Disconnect from {disconnectServer}?
            </h3>
            <p className="text-gray-400 text-sm mb-4">
              This will remove your saved token for this server. You'll need to re-enter it to use this server again.
            </p>
            {disconnectError && (
              <div className="p-3 mb-4 border rounded-lg text-sm atlas-notice-danger">
                {disconnectError}
              </div>
            )}
            <div className="flex justify-end gap-3">
              <button
                onClick={closeDisconnectConfirm}
                className="px-4 py-2 rounded-lg bg-gray-600 hover:bg-gray-700 transition-colors text-gray-50"
              >
                Cancel
              </button>
              <button
                onClick={handleDisconnect}
                className="px-4 py-2 rounded-lg bg-red-600 hover:bg-red-700 transition-colors text-white"
              >
                Disconnect
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  )

  if (embedded) {
    return (
      <div
        role="tabpanel"
        id="settings-tabpanel-tools"
        aria-labelledby="settings-tab-tools"
        hidden={!active}
        className={`flex-1 min-h-0 flex-col ${active ? 'flex' : 'hidden'}`}
      >
        {panelBody}
        {panelModals}
      </div>
    )
  }

  return (
    <div
      className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50"
      onClick={() => handleCloseAttempt()}
    >
      <div
        className="bg-gray-800 rounded-lg shadow-xl max-w-4xl w-full max-h-[90vh] mx-4 flex flex-col"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="flex items-center justify-between px-4 py-3 border-b border-gray-700 flex-shrink-0">
          <h2 className="text-lg font-semibold text-gray-100">Tools & Integrations</h2>
          <button
            onClick={() => handleCloseAttempt()}
            className="p-1.5 rounded-lg bg-gray-700 hover:bg-gray-600 transition-colors"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {panelBody}
      </div>

      {panelModals}
    </div>
  )
}

export default memo(ToolsPanel)
