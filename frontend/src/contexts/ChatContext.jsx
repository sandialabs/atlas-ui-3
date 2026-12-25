// Slim ChatContext (clean refactor)
import { createContext, useContext, useEffect, useState, useCallback, useMemo, useRef } from 'react'
import { useWS } from './WSContext'
import { useOptionalTheme } from './ThemeContext'
import { themeWorkingContext, THEME_SETTINGS_DEFAULTS } from '../themes/themeWorkingContext'
import { useToast } from '../components/ui/toastContext'
import { useChatConfig } from '../hooks/chat/useChatConfig'
import { useSelections, isUserPromptKey, userPromptIdFromKey, isPersonaKey, personaIdFromKey, personaSurvivesComplianceFilter, isLibraryPromptKey, isLibraryDraftKey, libraryPromptKey } from '../hooks/chat/useSelections'
import { useComplianceLevels } from '../hooks/chat/useComplianceLevels'
import { withGatewayModel } from '../utils/gatewayModels'
import { isComplianceAccessible, classificationsOf, complianceLevelsReady, keysExcludedByCompliance, isModelComplianceAccessible, firstCompliantModel, COMPLIANCE_EXEMPT } from '../utils/complianceAccess'
import { complianceDisplayName } from '../utils/complianceDisplay'
import { useUserPrompts } from '../hooks/useUserPrompts'
import { usePromptLibrary } from '../hooks/usePromptLibrary'
import { resolveLibrarySelection } from '../utils/libraryPromptSelection'
import { usePersonas } from '../hooks/usePersonas'
import { useWorkspaces, isStaleWorkspacePointer } from '../hooks/useWorkspaces'
import { useWorkingContextSync } from '../hooks/useWorkingContextSync'
import { revalidateWorkingContext, selectionWorkingContext, WORKING_CONTEXT_OWNER_KEY, WORKSPACE_CONTEXT_KEYS } from '../utils/workingContext'
import { useAgentMode } from '../hooks/chat/useAgentMode'
import { useMessages } from '../hooks/chat/useMessages'
import { useFiles } from '../hooks/chat/useFiles'
import { useSettings } from '../hooks/useSettings'
import { newRequestId, rememberSteerFrame, takeSteerRetry } from '../utils/steerRetry'
import { usePersistentState } from '../hooks/chat/usePersistentState'
import { createWebSocketHandler, cleanupStreamState } from '../handlers/chat/websocketHandlers'
import { useConversationRuns, isRunActive } from '../hooks/chat/useConversationRuns'
import { interruptedRunNotice } from '../utils/interruptedRunNotice'
import { useContextCompaction } from '../hooks/chat/useContextCompaction'
import { usePollingWithBackoff } from '../hooks/usePollingWithBackoff'
import { saveConversation as saveLocalConv } from '../utils/localConversationDB'
import { alignTranscript, isLiveOnlyRow } from '../utils/transcriptAlignment'
import { canvasSeen, createSeenCanvas, isCanvasArtifactMessage, latestCanvasArtifactContent, messagesForRestore, noteCanvasSeen } from '../utils/canvasArtifacts'
import { canvasDocumentEntries } from '../utils/canvasHistory'
import { isTerminalRun, liveInvocationCount, reconcileExecution } from '../utils/executionState'
import { buildPromptInfoByKey, resolvePromptInfo, buildExportConversation, buildPersistedMessage, isReplayPlaceholder, formatToolCallForText, openBlobInNewTab } from '../utils/chatExport'
import { findServerConfigForMcpKey } from '../utils/mcpKeys'
import { userMessageSliceIndex } from '../utils/userMessageOrdinal'
import { classificationOf, classificationRefusal } from '../utils/conversationClassification'
import { resolveTurnDataSources } from '../utils/ragSources'
import { SEARCH_TOOL, ATLAS_SERVER, CANVAS_TOOL, migrateToolName } from '../constants/atlasTools'
import { isKnownUser } from '../utils/userStorage'
import { normalizeSaveMode } from '../utils/saveModeConfig'
import { clientMayAutoApprove } from '../utils/toolApproval'
import {
	enqueueElicitation as enqueueElicitationRequest,
	settleElicitation as settleElicitationRequest,
	reconcileElicitations,
	scopeElicitations,
	unplacedElicitations,
} from '../utils/elicitationQueue'
import { authRecovery, PROBE_OK } from '../utils/authRecovery'
import { discardReauthSnapshot, hasReauthSnapshot, peekReauthSnapshot, saveReauthSnapshot, serverRecordCoversSnapshot } from '../utils/reauthConversationSnapshot'

// Safety timeout for stuck thinking state (no backend response)
// How long to wait for a `conversation_saved` after a joined run ends before
// reloading anyway (a run that failed before saving never sends one).
const RUN_END_RELOAD_GRACE_MS = 2500
// A socket on a replica that does not own a run gets no frames for it. While
// the tracker holds such a run (`detached`), ask for the run list this often
// so its end, or the owner's loss, reaches the view (issue #1219).
const REMOTE_RUN_POLL_MS = 4000
// Reads of the conversation record after a reconnect or a remote run's end
// are retried with this backoff instead of giving up on the first failure
// (a replica that has not seen the save yet answers 404).
const RECORD_RETRY_BASE_MS = 1000
const RECORD_RETRY_MAX_MS = 8000
const RECORD_RETRY_ATTEMPTS = 6
// Rounds of those reads after a run's end, each round waiting longer, so a
// store that is down for a while is still read once it is back.
const RECORD_RETRY_ROUNDS = 6
const RECORD_ROUND_BASE_MS = 5000
const RECORD_ROUND_MAX_MS = 30000
// How many times the joined-run refresh will re-arm for a conversation whose
// record still reports itself in flight. Bounded so an untracked run cannot
// turn the refresh into an open-ended poll; after this the caller's full
// reload takes over.
const MAX_JOINED_RUN_REARMS = 4
// While a conversation is open whose run this tab did not start, the run's
// tool rows and narration land in its own session and nowhere this view can
// see until the run ends. Poll the live record on this cadence and append what
// has appeared, so `atlas_sleep`'s row and its siblings show up while the
// agent is still working instead of only after the final reload.
const LIVE_REFRESH_INTERVAL_MS = 3000
// The server copy of a conversation reopened after sign-in (issue #1266) must
// answer within this long; otherwise the copy kept in the tab is shown.
const REAUTH_RESTORE_FETCH_TIMEOUT_MS = 10000
// Shown when a server-saved conversation comes back from the tab's own copy
// because the server's copy could not be reopened or lacks the latest turns.
const REAUTH_DISPLAY_ONLY_NOTE = 'Restored the messages shown before you signed in again. The saved copy of this conversation could not be reopened or is missing some of them, so the assistant may not have them in context -- re-state anything it needs.'
// A poll request that hangs must not stall the refresh with no feedback: it is
// aborted after this long, which surfaces as a failure and backs off.
const LIVE_REFRESH_FETCH_TIMEOUT_MS = 15000
// Cap the live poll's backoff well below the hook's 5-minute default: a
// temporary server outage should recover within a conversation, not after it.
const LIVE_REFRESH_MAX_BACKOFF_MS = 30000
const THINKING_TIMEOUT_MS = 5 * 60 * 1000 // 5 minutes

// Read one conversation record. The reconnect resync and the joined-run live
// poll hit the same endpoint under the same hang guard, so the timeout -- and
// any caller-supplied abort signal -- live in one place. `AbortSignal.any`
// combines them when available; otherwise the caller's signal wins, since a
// stale response from a view that moved on is the more important one to cut.
const fetchConversationRecord = async (id, { signal } = {}) => {
	const timeoutSignal = typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function'
		? AbortSignal.timeout(LIVE_REFRESH_FETCH_TIMEOUT_MS)
		: undefined
	const signals = [signal, timeoutSignal].filter(Boolean)
	const combined = signals.length === 0
		? undefined
		: signals.length === 1
			? signals[0]
			: (typeof AbortSignal.any === 'function' ? AbortSignal.any(signals) : signals[0])
	const res = await fetch(`/api/conversations/${id}`, combined ? { signal: combined } : undefined)
	if (!res.ok) throw new Error(`conversation refresh failed: ${res.status}`)
	return res.json()
}

// How many user and assistant turns a stored record holds. A run's save grows
// it; the tool rows another replica projects into a live record do not count.
const savedChatTurns = (record) => (
	(Array.isArray(record?.messages) ? record.messages : [])
		.filter(m => (m.role === 'user' || m.role === 'assistant') && (m.message_type || 'chat') === 'chat')
)
// What a stored record looked like before a run's save: its turn count and the
// last turn's identity. A run's save changes either (an edit-and-resubmit can
// shorten the conversation, so growth alone is not the test).
const savedChatMark = (record) => {
	const turns = savedChatTurns(record)
	const last = turns[turns.length - 1]
	return { count: turns.length, lastTimestamp: last?.timestamp ?? null, lastContent: last?.content ?? null }
}
const savedChatChanged = (record, mark) => {
	const now = savedChatMark(record)
	return now.count !== mark.count || now.lastTimestamp !== mark.lastTimestamp || now.lastContent !== mark.lastContent
}

// Stored metadata is data the store round-tripped, some of it shaped by a
// model's tool output. The renderer's own flags all start with an underscore
// (`_streaming`, `_replayed`, `_transcriptRefresh`, `_agentInput`, `_seed`,
// `_seedProgress`, `_stepAdvanced`),
// and a persisted key of that shape would let stored content hide, reorder or
// drop rows in the view. Strip them on the way in; nothing legitimately
// persists them.
const withoutInternalFlags = (metadata) => {
	if (!metadata) return {}
	const out = {}
	for (const [k, v] of Object.entries(metadata)) {
		if (k.startsWith('_')) continue
		out[k] = v
	}
	return out
}

// Generate cryptographically secure random string
const generateSecureRandomString = (length = 9) => {
  const array = new Uint8Array(length)
  crypto.getRandomValues(array)
  return Array.from(array, byte => byte.toString(36)).join('').slice(0, length)
}

const ChatContext = createContext(null)

// eslint-disable-next-line react-refresh/only-export-components
export const useChat = () => {
	const ctx = useContext(ChatContext)
	if (!ctx) throw new Error('useChat must be used within a ChatProvider')
	return ctx
}

// Every selection action that changes what the user has chosen. A queued
// workspace restore must lose to any of them (issue #829); see `guarded` below.
const MUTATING_SELECTION_ACTIONS = [
	'toggleTool', 'addTools', 'removeTools',
	'togglePrompt', 'addPrompts', 'removePrompts', 'setSinglePrompt',
	'makePromptActive', 'clearActivePrompt', 'clearToolsAndPrompts',
	'toggleDataSource', 'addDataSources', 'removeDataSources', 'clearDataSources',
	'setRagEnabled', 'toggleRagEnabled',
]

// The working-context keys each selection action decides (issue #1306). They
// are named as explicit choices, so re-picking what is already shown (say,
// "Default Prompt" while it is active) still outranks a late load of the
// account's saved context.
const SELECTION_ACTION_KEYS = {
	toggleTool: ['selected_tools'],
	addTools: ['selected_tools'],
	removeTools: ['selected_tools'],
	togglePrompt: ['selected_prompts'],
	addPrompts: ['selected_prompts'],
	removePrompts: ['selected_prompts'],
	setSinglePrompt: ['selected_prompts', 'active_prompt_key'],
	makePromptActive: ['active_prompt_key'],
	clearActivePrompt: ['active_prompt_key'],
	clearToolsAndPrompts: ['selected_tools', 'selected_prompts', 'active_prompt_key'],
	toggleDataSource: ['selected_data_sources'],
	addDataSources: ['selected_data_sources'],
	removeDataSources: ['selected_data_sources'],
	clearDataSources: ['selected_data_sources'],
	setRagEnabled: ['rag_enabled'],
	toggleRagEnabled: ['rag_enabled'],
}

// Reconnect announcements of the auto-approve switch retry with backoff up to
// this many sends; the next connection owes the announcement again.
const AUTO_APPROVE_ANNOUNCE_MAX_TRIES = 8

export const ChatProvider = ({ children }) => {
	// State slices
	const config = useChatConfig()
	const selections = useSelections(config.user)
	// Latest selections for callbacks that must stay stable (no re-creation per render).
	const selectionsRef = useRef(selections)
	selectionsRef.current = selections
	const complianceEnabled = !!config.features?.compliance_levels
	const { complianceLevels, complianceMode, defaultComplianceLevel, loaded: complianceLevelsLoaded = true } = useComplianceLevels(complianceEnabled)
	// Required-level mode: there is no "All Levels" state; a session always
	// carries a defined level and the server refuses a turn without one.
	const complianceRequired = complianceEnabled && !!config.features?.compliance_level_required
	const customPromptsEnabled = !!config.features?.custom_prompts
	// User-authored custom prompt library (issue #153)
	const userPrompts = useUserPrompts(customPromptsEnabled)
	// Team-shared prompt library (issue #1169): its own flag (features.prompt_library,
	// off by default), on top of custom prompts. When it is off nothing is
	// fetched and the library UI is hidden; the server refuses library references.
	const promptLibraryEnabled = customPromptsEnabled && !!config.features?.prompt_library
	const promptLibrary = usePromptLibrary(promptLibraryEnabled)
	// Admin-preconfigured personas loaded from markdown files (issue #880).
	// Always available: they need no chat history and no per-user storage.
	const personas = usePersonas()
	// Workspaces: saved bundles of prompt + RAG source + tool selections
	const workspacesEnabled = !!config.features?.workspaces
	// Scoped to the signed-in account: a switch drops the previous list.
	const workspaces = useWorkspaces(workspacesEnabled, config.user)
	// Pass through dynamic availability from backend config
		const agent = useAgentMode(config.agentModeAvailable)
	const files = useFiles()
	const { messages, addMessage, bulkAdd, mapMessages, updateToolResult, resetMessages, streamToken, streamEnd, discardReplayPlaceholders, refreshAppend } = useMessages()
	const { settings, updateSettings, isLoaded: settingsLoaded, readLatestSettings } = useSettings()

	// A replayed placeholder (issue #957) is not this tab streaming: it marks a
	// run whose frames go to another socket, and a live append would have
	// cleared _replayed. Counting it would show Stop and hide Send for the
	// whole run in a tab that can do neither -- the run's own Stop affordance
	// is driven off run state (isAgentRunning includes it).
	const isStreaming = messages.some(m => m._streaming === true && !m._replayed)

	const [isWelcomeVisible, setIsWelcomeVisible] = useState(true)
	const [isThinking, setIsThinking] = useState(false)
	// Tracks an in-flight agent-mode run end to end. Unlike isThinking (which the
	// native agentic loop clears the moment token streaming begins) this stays
	// true for the whole run -- tool calls, streamed segments, and the final
	// answer -- so the agent Stop button remains visible until the run actually
	// ends. Cleared on the terminal agent events (see websocketHandlers) and on
	// an explicit stop.
	const [isAgentRunning, setIsAgentRunning] = useState(false)
	// Issue #884: a conversation opened while its run was still executing.
	// The run streams into the view it started in, so this one is stale by
	// construction; once the run ends the Sidebar reloads it from the store.
	const joinedRunConversationRef = useRef(null)
	// Last execution revision applied for each conversation. A snapshot with
	// an older revision must not replace the view (issue #1122).
	const executionRevisionRef = useRef({})
	const joinedRunTimerRef = useRef(null)
	const rearmCountRef = useRef({ id: null, n: 0 })
	const [runEndedConversationId, setRunEndedConversationId] = useState(null)
	const clearRunEndedConversation = useCallback(() => setRunEndedConversationId(null), [])
	// Take the refresh obligation back after an accepted refresh found the
	// record still in flight. A bare ref write is not enough: if that run
	// already reached a terminal status while the fetch was outstanding,
	// `runsByConversation` never changes again, so the run-end effect -- which
	// only fires on a map change -- would never re-fire and the final rows
	// would never arrive. Re-check synchronously and schedule the same delayed
	// refresh directly when it is already terminal.
	// Whether another re-arm is still allowed for this conversation. Bounded:
	// when this tab never hears about the run writing into it, each pass comes
	// back to the same state, and re-arming forever would poll the conversation
	// endpoint (and run a full alignment pass) every grace period for the run's
	// whole duration. Checked *before* the refresh commits to appending, so
	// that once the budget is spent the refresh refuses and the caller's full
	// reload takes the store's copy -- a jumped scroll, but a correct
	// transcript. Returning `true` after giving up would strand it instead:
	// nothing would re-arm and nothing would reload.
	const canRearmJoinedRun = useCallback((id) => (
		rearmCountRef.current.id !== id || rearmCountRef.current.n < MAX_JOINED_RUN_REARMS
	), [])
	const rearmJoinedRun = useCallback((id) => {
		if (rearmCountRef.current.id !== id) rearmCountRef.current = { id, n: 0 }
		rearmCountRef.current.n += 1
		joinedRunConversationRef.current = id
		if (joinedRunTimerRef.current) {
			clearTimeout(joinedRunTimerRef.current)
			joinedRunTimerRef.current = null
		}
		if (isRunActive(runsByConversationRef.current[id])) return
		// The tracker has no active run for this conversation, yet the record
		// says otherwise -- this tab has not heard of the run writing into it.
		// Ask, so the next pass can hand the obligation to the run-end effect
		// instead of coming back here: without this the refresh is a blind poll
		// for as long as that run lasts.
		sendMessageRef.current?.({ type: 'list_runs', conversation_id: id })
		joinedRunTimerRef.current = setTimeout(() => {
			joinedRunTimerRef.current = null
			finishJoinedRunRef.current(id)
		}, RUN_END_RELOAD_GRACE_MS)
	}, [])
	const finishJoinedRun = useCallback((id) => {
		if (!id || joinedRunConversationRef.current !== id) return
		joinedRunConversationRef.current = null
		if (joinedRunTimerRef.current) {
			clearTimeout(joinedRunTimerRef.current)
			joinedRunTimerRef.current = null
		}
		setRunEndedConversationId(id)
	}, [])
	// rearmJoinedRun is defined above finishJoinedRun and calls it from a
	// timer; the ref keeps that one-way dependency from becoming a cycle.
	const finishJoinedRunRef = useRef(finishJoinedRun)
	finishJoinedRunRef.current = finishJoinedRun
	const [isSynthesizing, setIsSynthesizing] = useState(false)
	// Bumped by every New Chat, including one pressed while the view already
	// shows an unsaved chat (the active id stays null, so nothing else
	// changes). The history list uses it to drop a conversation open that New
	// Chat superseded (#1014).
	const [newChatCount, setNewChatCount] = useState(0)
	// Navigation is distinct from receiving the first saved id or refreshing a
	// transcript, neither of which should change the reader's scroll position.
	const [conversationNavigationVersion, setConversationNavigationVersion] = useState(0)
	const [sessionId, setSessionId] = useState(null)
	const [attachments, setAttachments] = useState(new Set())
	const [, setPendingFileEvents] = useState(new Map())
	// Elicitation requests waiting for an answer, oldest first. One dialog is
	// shown at a time (the head); see utils/elicitationQueue.js.
	const [elicitationQueue, setElicitationQueue] = useState([])
	const elicitationQueueRef = useRef(elicitationQueue)
	elicitationQueueRef.current = elicitationQueue
	const pendingElicitation = elicitationQueue[0] || null
	const enqueueElicitation = useCallback(
		request => setElicitationQueue(queue => enqueueElicitationRequest(queue, request)),
		[]
	)
	const settleElicitation = useCallback(
		elicitationId => setElicitationQueue(queue => settleElicitationRequest(queue, elicitationId)),
		[]
	)
	const [followUpSuggestions, setFollowUpSuggestions] = useState([])

	// Chat history: 3-state save mode persists across refreshes via localStorage
	// 'none' = not saved, 'local' = browser IndexedDB, 'server' = backend DB.
	// Coerce stored values before they reach the UI or the WebSocket payload.
	const [storedSaveMode, setStoredSaveMode] = usePersistentState('chatui-save-mode', 'none')
	const saveMode = normalizeSaveMode(storedSaveMode)
	const setSaveMode = useCallback((next) => {
		setStoredSaveMode(previous => normalizeSaveMode(
			typeof next === 'function' ? next(previous) : next
		))
	}, [setStoredSaveMode])
	const [activeConversationId, setActiveConversationId] = useState(null)

	// Parallel conversation runs (issue #884). Keyed by conversation so a run in
	// a conversation the user is not looking at still has somewhere to live --
	// and so the history list can mark it as still working.
	const runs = useConversationRuns()
	const handleRunFrameRef = useRef(runs.handleRunFrame)
	handleRunFrameRef.current = runs.handleRunFrame
	// The delayed joined-run refresh fires from a setTimeout closure, which
	// would otherwise read the run map as it was when the timer was armed. Read
	// the live map through a ref so the timer can re-check whether the run is
	// still going before it declares the obligation discharged.
	const runsByConversationRef = useRef(runs.runsByConversation)
	runsByConversationRef.current = runs.runsByConversation
	// Read by the websocket handler to route incoming events. A ref, not the
	// state value: the handler is registered once and must always see the
	// conversation that is on screen *now*, not the one that was on screen when
	// it was built.
	const activeConversationIdRef = useRef(null)
	activeConversationIdRef.current = activeConversationId
	// Adopt a conversation id the server announced (`run_started`, or
	// `conversation_saved`) so the routing sees it at once. The ref above only
	// catches up when React next renders, and the run's first tagged frames can
	// arrive before that: they would not match the still-empty id, be filed as
	// background activity, and leave a new chat's answer out of the transcript
	// (issue #1216).
	const adoptConversationId = useCallback((id) => {
		activeConversationIdRef.current = id
		setActiveConversationId(id)
	}, [])
	// Canvas documents this tab has shown for the open conversation. A
	// reconnect or joined poll compares the stored artifact with this, not
	// with the panel text, which a file view clears (issue #1157).
	const seenCanvasRef = useRef(createSeenCanvas())
	useEffect(() => {
		if (files.canvasContent) noteCanvasSeen(seenCanvasRef.current, activeConversationIdRef.current, files.canvasContent)
	}, [files.canvasContent])
	const reconnectResyncGenerationRef = useRef(0)
	const localSaveTimerRef = useRef(null)
	// Which account a local conversation belongs to (issue #1050): a
	// mid-session account change must not file the previous user's open
	// conversation under the new owner.
	const localConvOwnerRef = useRef(null)

	// Method to add a file to attachments
	const addAttachment = useCallback((fileId) => {
		setAttachments(prev => new Set([...prev, fileId]))
	}, [])

	// Methods to manage pending file events
	const addPendingFileEvent = useCallback((fileKey, eventId) => {
		setPendingFileEvents(prev => new Map(prev.set(fileKey, eventId)))
	}, [])

	const resolvePendingFileEvent = useCallback((fileKey, newSubtype, newText) => {
		setPendingFileEvents(prev => {
			const eventId = prev.get(fileKey)
			if (eventId) {
				// Update the message in-place
				mapMessages(messages => messages.map(msg =>
					msg.id === eventId
						? { ...msg, subtype: newSubtype, text: newText }
						: msg
				))
				// Remove from pending
				const next = new Map(prev)
				next.delete(fileKey)
				return next
			}
			return prev
		})
	}, [mapMessages])

		const { sendMessage, addMessageHandler, isConnected, navigationState } = useWS()
	const toast = useToast()
	const { currentModel } = config

	// Context meter and compaction (issue #877). The request fields are read
	// through a ref so a compaction sent later carries the then-current model,
	// conversation and classification, exactly as a chat frame would.
	const contextRequestFieldsRef = useRef(null)
	contextRequestFieldsRef.current = {
		model: currentModel,
		conversation_id: activeConversationId || undefined,
		compliance_level_filter: selections.complianceLevelFilter,
		save_mode: saveMode,
		incognito: saveMode !== 'server',
	}
	// Chat frames by request id, so a steer the owner did not answer can be
	// repeated once with the same id (issue #1128).
	const steerRetryRef = useRef(new Map())
	const buildContextRequestFields = useCallback(() => ({ ...contextRequestFieldsRef.current }), [])
	const contextCompaction = useContextCompaction({
		config: config.contextCompaction,
		activeConversationId,
		sendMessage,
		buildRequestFields: buildContextRequestFields,
	})
	const clearPendingCompaction = contextCompaction.clearPending
	const { selectedTools, selectedPrompts, activePrompts, activePromptKey, clearActivePrompt, selectedDataSources, ragEnabled } = selections

	// Compliance level of a selection key, for the compliance filter: null when
	// the resource is untagged, undefined when the key cannot be placed (see
	// keysExcludedByCompliance). The built-in server is exempt.
	const mcpKeyLevel = useCallback(
		servers => key => {
			const server = findServerConfigForMcpKey(key, servers)
			if (!server) return undefined
			if (server.server === ATLAS_SERVER) return COMPLIANCE_EXEMPT
			return classificationsOf(server)
		},
		[]
	)
	const ragKeyLevel = useCallback(key => {
		const sep = key.indexOf(':')
		if (sep < 0) return undefined
		const server = config.ragServers.find(s => s.server === key.slice(0, sep))
		const source = server?.sources?.find(src => src.id === key.slice(sep + 1))
		return source ? classificationsOf(source) : undefined
	}, [config.ragServers])
	// The filter level that actually applies: none when the feature is off.
	const activeComplianceFilter = complianceEnabled ? selections.complianceLevelFilter : null

	// A persisted filter naming a level the deployment no longer defines would
	// hide every resource (an unknown level allows nothing) while the header
	// select, having no such option, displays "All Levels". Drop it once the
	// definitions are known so what the selector shows is what applies.
	// When a level is required there is no "no filter" state to drop to: an
	// unset or undefined level is replaced with the deployment's default (a
	// defined level), or the first defined level if the default is not one.
	const { complianceLevelFilter: storedComplianceFilter, setComplianceLevelFilter: storeComplianceFilter } = selections
	useEffect(() => {
		if (complianceLevels.length === 0) return
		if (storedComplianceFilter && complianceLevels.some(l => l.name === storedComplianceFilter)) return
		if (complianceRequired) {
			const fallback = complianceLevels.some(l => l.name === defaultComplianceLevel)
				? defaultComplianceLevel
				: complianceLevels[0].name
			storeComplianceFilter(fallback)
		} else if (storedComplianceFilter) {
			storeComplianceFilter(null)
		}
	}, [storedComplianceFilter, complianceLevels, complianceRequired, defaultComplianceLevel, storeComplianceFilter])

	useEffect(() => {
		if (!config.configReady) return

		const unavailableUserPrompt =
			!customPromptsEnabled && isUserPromptKey(activePromptKey)
		const unavailableLibraryPrompt =
			!promptLibraryEnabled &&
			(isLibraryPromptKey(activePromptKey) || isLibraryDraftKey(activePromptKey))

		if (unavailableUserPrompt || unavailableLibraryPrompt) {
			clearActivePrompt()
		}
	}, [config.configReady, customPromptsEnabled, promptLibraryEnabled, activePromptKey, clearActivePrompt])

	// A draft under test lives in memory only; after a reload the persisted key
	// has nothing behind it. Clearing it here is safe: the draft was never a
	// saved selection, and the send path refuses rather than falls back.
	// The owner's way out of a conversation whose team-prompt pin blocks it
	// (issue #1169): the prompt is unavailable to them, or the stored pin is
	// damaged. DELETE /api/prompts/pins/{id} -- the same route CLI users call --
	// is deliberately not gated on the library flag. It acts on the conversation
	// the server named, never on whatever is on screen; only when that is the
	// conversation shown does the local selection follow the cleared pin, and
	// the caller tells the user so.
	// The open conversation's stored team-prompt pin, { promptId, versionId }
	// or null (issue #1169): what its next turn runs when the picker names the
	// same entry without a version. The version history uses it so "latest"
	// never claims a version this conversation will not run.
	const [conversationTeamPin, setConversationTeamPinState] = useState(null)
	const setConversationTeamPin = useCallback(pin => {
		setConversationTeamPinState(
			(pin && typeof pin.prompt_id === 'string' && typeof pin.version_id === 'string')
				? { promptId: pin.prompt_id, versionId: pin.version_id }
				: null,
		)
	}, [])
	const clearConversationTeamPrompt = useCallback(async (conversationId, expectedRevision = null) => {
		if (typeof conversationId !== 'string' || !conversationId) throw new Error('No conversation to clear.')
		// With the revision the refusal saw, a pin changed since (another tab)
		// is not cleared: the server answers 409 instead.
		const query = Number.isInteger(expectedRevision) ? `?expected_revision=${expectedRevision}` : ''
		const res = await fetch(`/api/prompts/pins/${encodeURIComponent(conversationId)}${query}`, { method: 'DELETE' })
		let data = null
		try { data = await res.json() } catch { data = null }
		if (!res.ok) {
			const message = res.status === 404
				? "Only this conversation's owner can clear its team prompt (or the conversation no longer exists)."
				: (data && typeof data.detail === 'string' ? data.detail : `Could not clear the team prompt (${res.status}).`)
			const error = new Error(message)
			error.status = res.status
			if (
				res.status === 409 && data && 'prompt_library' in data
				&& Number.isInteger(data.prompt_library_pin_revision)
				&& conversationId === activeConversationIdRef.current
				// A newer revision already arrived (a turn's prompt_pin_state
				// overtook this answer): the 409 is older news, adopt nothing.
				&& !(Number.isInteger(libraryPinRevisionRef.current)
					&& data.prompt_library_pin_revision < libraryPinRevisionRef.current)
			) {
				// The pin changed since the refusal (another window). As with a
				// pin conflict on a turn, show the stored pin first and only then
				// adopt its revision: the retry and the next message then act on
				// the pin the user can see, never on one they did not. Only for
				// the conversation on screen -- elsewhere nothing is shown, so the
				// retry keeps the old revision and is refused again (safe).
				error.currentRevision = data.prompt_library_pin_revision
				const pin = data.prompt_library
				const key = (pin && typeof pin.prompt_id === 'string' && typeof pin.version_id === 'string')
					? libraryPromptKey(pin.prompt_id, pin.version_id)
					: null
				conversationLibraryPinRef.current = key
				setConversationTeamPin(pin)
				// The conversation's stored pin is a local context change, even
				// when it is already the active prompt.
				noteLocalContextChangeRef.current(['active_prompt_key'])
				if (key) selectionsRef.current?.makePromptActive?.(key)
				else selectionsRef.current?.clearActivePrompt?.()
				libraryPinRevisionRef.current = data.prompt_library_pin_revision
			}
			throw error
		}
		if (conversationId === activeConversationIdRef.current) {
			conversationLibraryPinRef.current = null
			setConversationTeamPin(null)
			// Follow the revision the clear stored, so the next pin change is
			// decided on it (not refused as a change made elsewhere).
			if (Number.isInteger(data?.prompt_library_pin_revision)) libraryPinRevisionRef.current = data.prompt_library_pin_revision
			const key = selectionsRef.current?.activePromptKey
			if (isLibraryPromptKey(key) || isLibraryDraftKey(key)) selectionsRef.current.clearActivePrompt()
		}
		return { cleared: !!data?.cleared, recovered: !!data?.recovered, classificationUnknown: !!data?.classification_unknown }
	}, [setConversationTeamPin])
	const testDraft = promptLibrary.testDraft
	useEffect(() => {
		if (isLibraryDraftKey(activePromptKey) && !testDraft) clearActivePrompt()
	}, [activePromptKey, testDraft, clearActivePrompt])

	// A persisted persona key can outlive the persona itself: the admin deleted or
	// renamed the file, or the user lost access to its group. Only clear it once a
	// successful load has actually told us the persona is gone -- clearing while
	// the fetch is in flight (or after it failed) would drop the selection on
	// every refresh and silently fall back to the default prompt.
	useEffect(() => {
		if (!personas.loaded || personas.loading || personas.error) return
		if (!isPersonaKey(activePromptKey)) return
		if (personas.personas.some(p => p.id === personaIdFromKey(activePromptKey))) return
		clearActivePrompt()
	}, [personas.loaded, personas.loading, personas.error, personas.personas, activePromptKey, clearActivePrompt])

	// Which workspace the current selections came from. Persisted so a refresh
	// keeps showing the workspace whose selections are still loaded.
	const [activeWorkspaceId, setActiveWorkspaceId] = usePersistentState('chatui-active-workspace', null)
	const { applyWorkspace, snapshotSelections, makePromptActive } = selections
	const { workspaces: workspaceList, updateWorkspace: updateWorkspaceApi, deleteWorkspace: deleteWorkspaceApi } = workspaces

	// Drop a stale pointer: the workspace may have been deleted in another tab,
	// or the feature turned off, and a dangling id would light up the switcher
	// with a name that no longer exists. Gated on `configReady` and `loaded` so a
	// page refresh does not clear the pointer against defaults that have not been
	// replaced by the real config and workspace list yet.
	const workspacesLoaded = workspaces.loaded
	useEffect(() => {
		if (isStaleWorkspacePointer({
			activeWorkspaceId,
			configReady: config.configReady,
			enabled: workspacesEnabled,
			loaded: workspacesLoaded,
			workspaces: workspaceList,
		})) {
			setActiveWorkspaceId(null)
		}
	}, [activeWorkspaceId, config.configReady, workspacesEnabled, workspacesLoaded, workspaceList, setActiveWorkspaceId])

	// A conversation load can ask for a workspace restore before the workspace
	// list -- or the config that gates the feature -- has arrived. The request is
	// parked here and applied once both are ready. Every explicit user action
	// (switching, clearing or deleting a workspace, starting a new chat) cancels
	// it, so a late restore can never overwrite a deliberate choice.
	const pendingWorkspaceRestoreRef = useRef(null)
	// Set below once the working-context sync exists: tells it the user (or a
	// conversation restore) chose something, so a late server copy is not
	// applied over that choice (issue #1306).
	const noteLocalContextChangeRef = useRef(() => {})
	// Set once publishAutoApprove is defined below; restoring the saved context
	// announces a restored auto-approval choice through it.
	const publishAutoApproveRef = useRef(null)
	// The team-library prompt key pinned by the conversation being opened
	// (issue #1169), or null. A workspace restore triggered by that load --
	// immediate or deferred until the workspace list arrives -- re-asserts it
	// after applying the workspace, so the workspace's saved prompt can never
	// replace the exact version the conversation ran with. An explicit
	// workspace switch by the user is not a restore and is not affected.
	const conversationLibraryPinRef = useRef(null)
	// The stored team-prompt pin revision this client last saw for the
	// conversation on screen (issue #1169); sent with each turn so a pin
	// change decided on an older view is refused rather than applied. Null
	// for a chat the server has not stored yet.
	const libraryPinRevisionRef = useRef(null)

	// restoreUndoSnapshot is declared after loadSavedConversation, which it
	// delegates to; clearChat's Undo action reaches it through this ref rather
	// than reordering the callbacks.
	const restoreUndoSnapshotRef = useRef(null)
	const buildViewSnapshotRef = useRef(null)

	// clearChat needs the full transcript to build its Undo snapshot, but must
	// not take `messages` as a dependency: its identity would then change on
	// every streamed token, and Header re-registers its Ctrl+Alt+N keydown
	// listener whenever clearChat changes. Read the latest value from a ref
	// instead, and keep depending on messages.length for the emptiness check.
	const latestMessagesRef = useRef(messages)
	latestMessagesRef.current = messages

	// The Undo offer currently on screen: { token, toastId }. Undo is only valid
	// while the chat it cleared into is still empty and untouched. The moment
	// anything replaces it -- the user sends a turn, loads a conversation from
	// history, or clears again -- restoring the snapshot would destroy that
	// replacement, which in incognito mode is not persisted anywhere and would
	// be gone for good. So the offer is invalidated and its toast dismissed.
	const undoOfferRef = useRef(null)

	const invalidateUndoOffer = useCallback(() => {
		const offer = undoOfferRef.current
		if (!offer) return
		undoOfferRef.current = null
		toast.dismiss(offer.toastId)
	}, [toast])

	// The workspace this conversation is bound to, as opposed to the one that
	// happens to be active right now. Only a load (which reads it from the saved
	// metadata) or the user actually sending a turn updates it, so the local
	// autosave cannot silently re-bind a conversation just because it was opened
	// while a different workspace was active.
	const conversationWorkspaceIdRef = useRef(null)
	// The data classification this conversation was created under (issue
	// #1042), for the local autosave: set by the first turn of a new chat or
	// read from the loaded record, never re-derived from the active level, so a
	// level switch cannot relabel a locally saved conversation. The server keeps
	// its own record; this mirrors it for client-held history.
	// null: no conversation yet; { recorded: false }: legacy/unreadable record.
	const conversationClassificationRef = useRef(null)
	// The same record as state, for the shell-level classification banner
	// (issue #1045): the banner must follow the open conversation's recorded
	// classification, not the possibly-stale global selector, and re-render as
	// conversations are opened, reset or bound on their first turn.
	// { state, level } mirroring classificationOf(), or null with no conversation.
	const [activeConversationClassification, setActiveConversationClassification] = useState(null)
	// Whether the open conversation was loaded from history (so it exists
	// regardless of what this tab has sent).
	const conversationLoadedRef = useRef(false)

	const switchWorkspace = useCallback(workspaceId => {
		const ws = workspaceList.find(w => w.id === workspaceId)
		if (!ws) return false
		// An explicit switch supersedes any queued restore.
		pendingWorkspaceRestoreRef.current = null
		noteLocalContextChangeRef.current(WORKSPACE_CONTEXT_KEYS)
		applyWorkspace(ws.config)
		setActiveWorkspaceId(ws.id)
		return true
	}, [workspaceList, applyWorkspace, setActiveWorkspaceId])

	const saveCurrentAsWorkspace = useCallback(async (name, description = null) => {
		const created = await workspaces.createWorkspace(name, snapshotSelections(), description)
		if (created) {
			// Activating the new workspace is the user's choice: a slow load of
			// the saved context must not replace it.
			noteLocalContextChangeRef.current(['active_workspace_id'])
			setActiveWorkspaceId(created.id)
		}
		return created
	}, [workspaces, snapshotSelections, setActiveWorkspaceId])

	const updateActiveWorkspace = useCallback(async () => {
		if (!activeWorkspaceId) return null
		return updateWorkspaceApi(activeWorkspaceId, { config: snapshotSelections() })
	}, [activeWorkspaceId, updateWorkspaceApi, snapshotSelections])

	const renameWorkspace = useCallback(
		(workspaceId, name) => updateWorkspaceApi(workspaceId, { name }),
		[updateWorkspaceApi]
	)

	const deleteWorkspace = useCallback(async workspaceId => {
		const deleted = await deleteWorkspaceApi(workspaceId)
		// Deleting the tracked workspace only drops the pointer; the selections it
		// applied stay put so the user does not lose their context mid-chat.
		if (deleted && workspaceId === activeWorkspaceId) setActiveWorkspaceId(null)
		// Never restore into a workspace that has just been deleted.
		if (deleted && pendingWorkspaceRestoreRef.current === workspaceId) {
			pendingWorkspaceRestoreRef.current = null
		}
		return deleted
	}, [deleteWorkspaceApi, activeWorkspaceId, setActiveWorkspaceId])

	const clearActiveWorkspace = useCallback(() => {
		// Explicitly dropping the workspace also cancels a restore that has not
		// fired yet, which would otherwise re-apply it moments later.
		pendingWorkspaceRestoreRef.current = null
		noteLocalContextChangeRef.current(['active_workspace_id'])
		setActiveWorkspaceId(null)
	}, [setActiveWorkspaceId])

	// Restoring a conversation (issue #829) re-enables the workspace it was tied
	// to, and says so: the switch replaces the tools, prompt and RAG sources the
	// user may have hand-picked, and a workspace that has since been deleted
	// would otherwise leave the header asserting an unrelated one.
	const applyWorkspaceRestore = useCallback(workspaceId => {
		// Resolve first, *before* the already-active check: a workspace can be
		// deleted while its id is still the active pointer, and short-circuiting
		// on the pointer alone would report success and never tell the user.
		const ws = workspaceList.find(w => w.id === workspaceId)
		if (!ws) {
			// Safe to say it is gone: both callers gate on `workspacesLoaded`, which
			// only a *successful* list fetch sets, so reaching here means we hold an
			// authoritative list rather than one that failed to arrive. (Checking
			// `workspaces.error` instead would be wrong -- it is shared with the CRUD
			// calls and sticky, so an unrelated earlier failure would silence this
			// notification for the rest of the session.)
			toast.info('This conversation\'s workspace is no longer available. Your current selections were kept.')
			return false
		}
		// Already on it: deliberately do not re-apply. Re-applying would discard
		// selection edits the user made on top of this workspace, and the
		// conversation is already bound to it, so nothing is lost by skipping.
		if (workspaceId === activeWorkspaceId) return true
		switchWorkspace(workspaceId)
		if (conversationLibraryPinRef.current) makePromptActive(conversationLibraryPinRef.current)
		toast.info(`Switched to the "${ws.name}" workspace this conversation was saved with.`)
		return true
	}, [activeWorkspaceId, workspaceList, switchWorkspace, toast, makePromptActive])

	const restoreWorkspace = useCallback(workspaceId => {
		if (!workspaceId) {
			// A conversation with no workspace cancels any deferred restore queued
			// by an earlier load: without this, opening conversation A before the
			// list loaded, then conversation B (no workspace), would still apply
			// A's workspace to B once the list arrived.
			pendingWorkspaceRestoreRef.current = null
			return
		}
		// A conversation's own workspace outranks the account's saved context,
		// even when it is already the active one (nothing changes value then).
		noteLocalContextChangeRef.current(WORKSPACE_CONTEXT_KEYS)
		// `workspacesEnabled` reads a config that is fetched asynchronously and is
		// false for everyone until it lands, so "config not ready" means "not known
		// yet" -- defer, or an early open would throw the id away permanently.
		if (!config.configReady) {
			pendingWorkspaceRestoreRef.current = workspaceId
			return
		}
		if (!workspacesEnabled) {
			pendingWorkspaceRestoreRef.current = null
			return
		}
		if (!workspacesLoaded) {
			pendingWorkspaceRestoreRef.current = workspaceId
			return
		}
		pendingWorkspaceRestoreRef.current = null
		applyWorkspaceRestore(workspaceId)
	}, [config.configReady, workspacesEnabled, workspacesLoaded, applyWorkspaceRestore])

	// Apply a deferred restore once the config and the workspace list are both in.
	useEffect(() => {
		const pending = pendingWorkspaceRestoreRef.current
		if (!pending || !config.configReady) return
		if (!workspacesEnabled) {
			pendingWorkspaceRestoreRef.current = null
			return
		}
		if (!workspacesLoaded) return
		pendingWorkspaceRestoreRef.current = null
		applyWorkspaceRestore(pending)
	}, [config.configReady, workspacesEnabled, workspacesLoaded, applyWorkspaceRestore])

	// A queued restore must lose to any deliberate selection the user makes while
	// it waits. Workspace actions already cancel it; so must editing the tools,
	// prompt, or RAG sources directly, or a slow config/workspace fetch would
	// silently overwrite those picks seconds later.
	const cancelPendingWorkspaceRestore = useCallback((keys) => {
		pendingWorkspaceRestoreRef.current = null
		noteLocalContextChangeRef.current(keys)
	}, [])

	const withRestoreCancelled = useCallback((fn, keys) => (...args) => {
		cancelPendingWorkspaceRestore(keys)
		return fn(...args)
	}, [cancelPendingWorkspaceRestore])

	// Guarded once, at the boundary, rather than action by action: every mutating
	// selection action is wrapped by name, so a new one added to this list is
	// covered by default instead of silently becoming another way for a queued
	// restore to overwrite the user. `applyWorkspace` is deliberately absent --
	// it is how a restore applies, and wrapping it would cancel the restore
	// mid-flight.
	const guarded = useMemo(
		() => Object.fromEntries(
			MUTATING_SELECTION_ACTIONS
				.filter(name => typeof selections[name] === 'function')
				.map(name => [name, withRestoreCancelled(selections[name], SELECTION_ACTION_KEYS[name])])
		),
		[selections, withRestoreCancelled]
	)

	// Account-level working context (issue #1306): the active workspace and
	// the current selections are saved per user on the server so they follow
	// the user to another browser or device. See useWorkingContextSync for
	// the precedence between defaults, the saved context and local choices.
	const workingContextSyncEnabled = !!config.features?.user_settings_sync
	const { selectedTheme, customization, applyThemeSettings, subscribeThemeEdits } = useOptionalTheme() || {}
	const memoryFeatureOn = !!config.features?.memory
	const workingContext = useMemo(() => {
		// A library draft under test is left out (see selectionWorkingContext).
		const ctx = selectionWorkingContext({
			selectedTools: selections.selectedTools,
			selectedPrompts: selections.selectedPrompts,
			selectedDataSources: selections.selectedDataSources,
			ragEnabled: selections.ragEnabled,
			activePromptKey: selections.activePromptKey,
		})
		// Only what this deployment lets the user choose here is synced from
		// it: a hidden control must not overwrite another device's choice.
		if (workspacesEnabled) ctx.active_workspace_id = activeWorkspaceId || null
		// Only a model the user picked roams; one Atlas chose (a configured
		// default or fallback) keeps following the deployment's default.
		if (config.currentModel && !config.currentModelAuto) ctx.selected_model = config.currentModel
		if (agent.agentModeAvailable) ctx.agent_mode_enabled = !!agent.agentModeEnabled
		// The level that decides which of these selections may be used roams
		// with them (only where the deployment offers levels).
		if (complianceEnabled) ctx.compliance_level_filter = selections.complianceLevelFilter || null
		// Where conversations are kept is the user's choice and roams too.
		ctx.save_mode = saveMode
		ctx.auto_approve_tools = settings?.autoApproveTools === true
		// Whether the assistant may use memory: a security choice like
		// auto-approval, so turning it off on one device turns it off on all.
		// Synced only where the deployment offers memory.
		if (memoryFeatureOn) ctx.use_memory = selections.useMemory === true
		// Sync the saved choice, not a light/dark fallback rendered under retro policy.
		if (customization) Object.assign(ctx, themeWorkingContext(selectedTheme, customization))
		return ctx
	}, [memoryFeatureOn, selections.useMemory, saveMode, settings?.autoApproveTools, selections.selectedTools, selections.selectedPrompts, selections.selectedDataSources, selections.ragEnabled, selections.activePromptKey, selections.complianceLevelFilter, complianceEnabled, workspacesEnabled, activeWorkspaceId, config.currentModel, config.currentModelAuto, agent.agentModeAvailable, agent.agentModeEnabled, selectedTheme, customization])
	const { applyWorkingContext } = selections
	const autoApproveOnRef = useRef(false)
	autoApproveOnRef.current = settings?.autoApproveTools === true
	const memoryOnRef = useRef(false)
	memoryOnRef.current = selections.useMemory === true
	const { setUseMemory: setUseMemoryRaw } = selections
	const { setCurrentModel: setConfigModel, resetCurrentModelToDefault, currentModelAuto } = config
	const { setAgentModeEnabled, agentModeAvailable } = agent
	const applyServerWorkingContext = useCallback(incoming => {
		// A draft under test is not part of the synced context, so a saved or
		// adopted active prompt must not end the test from under the user.
		const ctx = { ...incoming }
		if (isLibraryDraftKey(selectionsRef.current.activePromptKey)) delete ctx.active_prompt_key
		applyWorkingContext(ctx)
		if (workspacesEnabled && 'active_workspace_id' in ctx) setActiveWorkspaceId(ctx.active_workspace_id || null)
		// Applied even when it equals the shown model: a saved model is an
		// explicit choice, and an automatic default must not replace it later.
		if (typeof ctx.selected_model === 'string' && ctx.selected_model) {
			setConfigModel(ctx.selected_model)
		} else if (ctx.selected_model === null && !currentModelAuto) {
			// The account's preference was cleared: follow the deployment
			// default again rather than re-saving this browser's old pick.
			resetCurrentModelToDefault?.()
		}
		if (agentModeAvailable && typeof ctx.agent_mode_enabled === 'boolean') setAgentModeEnabled(ctx.agent_mode_enabled)
		// Applied in the same update as the selections, so the compliance
		// pruning effect sees the account's level, not this browser's old one.
		// A required level has no "all levels" state to restore.
		if (complianceEnabled && 'compliance_level_filter' in ctx) {
			const level = ctx.compliance_level_filter
			if (typeof level === 'string' && level) storeComplianceFilter(level)
			else if (level === null && !complianceRequired) storeComplianceFilter(null)
		}
		if (typeof ctx.save_mode === 'string') setSaveMode(ctx.save_mode)
		applyThemeSettings?.(ctx)
		if (typeof ctx.auto_approve_tools === 'boolean') {
			updateSettings({ autoApproveTools: ctx.auto_approve_tools })
			// The server-side run state follows the restored choice at once.
			publishAutoApproveRef.current?.(ctx.auto_approve_tools)
		}
		if (memoryFeatureOn && typeof ctx.use_memory === 'boolean') setUseMemoryRaw?.(ctx.use_memory)
	}, [memoryFeatureOn, setUseMemoryRaw, updateSettings, applyWorkingContext, workspacesEnabled, setActiveWorkspaceId, setConfigModel, resetCurrentModelToDefault, currentModelAuto, agentModeAvailable, setAgentModeEnabled, complianceEnabled, complianceRequired, storeComplianceFilter, setSaveMode, applyThemeSettings])
	const revalidateServerWorkingContext = useCallback(ctx => {
		const result = revalidateWorkingContext(ctx, {
			tools: config.tools,
			prompts: config.prompts,
			ragServers: config.ragServers,
			models: config.models,
			llmGateways: config.llmGateways,
			complianceLevels,
			complianceRequired,
			customPromptsEnabled,
			promptLibraryEnabled,
			chatHistoryEnabled: !!config.features?.chat_history,
		})
		// Tool auto-approval runs tools without asking. A saved "on" never
		// turns it on by itself on a browser where it is off (a shared or
		// unattended session would start approving tools silently): it is held
		// back, the user is told, and it goes on here only when they turn it
		// on in Settings. A saved "off" always applies.
		if (result.settings.auto_approve_tools === true && !autoApproveOnRef.current) {
			delete result.settings.auto_approve_tools
			result.dropped = { ...result.dropped, autoApprove: true }
		}
		// Memory lets the assistant read and save the account's memories. Like
		// auto-approval, a saved "on" never turns it on by itself where it is
		// off here (it is held back and the user is told); a saved "off"
		// always applies, so turning memory off anywhere turns it off here.
		if (result.settings.use_memory === true && !memoryOnRef.current) {
			delete result.settings.use_memory
			result.dropped = { ...result.dropped, memory: true }
		}
		// Selections the level in effect here excludes would be pruned right
		// after the restore, and that shorter list saved over the account. They
		// are left out now instead, so they are held back like any other entry
		// this device cannot use (and stay saved for devices that can). The
		// level in effect is the restored one, or, when that is held back, the
		// one this browser keeps.
		// A saved persona is judged against this deployment's catalog. Until
		// the catalog has loaded it is held back silently (and restored once it
		// loads, see reconsiderHeldBack); a persona the loaded catalog does not
		// offer is held back too, so the stale-persona clear never runs on it
		// and is never saved over the account.
		const savedPrompt = result.settings.active_prompt_key
		if (typeof savedPrompt === 'string' && isPersonaKey(savedPrompt)) {
			if (personas.loaded === false) {
				delete result.settings.active_prompt_key
			} else if (!personas.personas.some(p => p.id === personaIdFromKey(savedPrompt))) {
				delete result.settings.active_prompt_key
				result.dropped = { ...result.dropped, prompts: (result.dropped?.prompts || 0) + 1 }
			}
		}
		if (!complianceEnabled) return result
		const settings = result.settings
		const level = 'compliance_level_filter' in settings
			? settings.compliance_level_filter
			: selectionsRef.current?.complianceLevelFilter
		if (!level || !complianceLevelsReady(complianceLevels, level)) return result
		const dropped = { ...result.dropped }
		const keep = (key, levelOf, counter) => {
			if (!Array.isArray(settings[key])) return
			const excluded = new Set(keysExcludedByCompliance(settings[key], complianceLevels, level, levelOf))
			if (!excluded.size) return
			settings[key] = settings[key].filter(k => !excluded.has(k))
			dropped[counter] += excluded.size
		}
		keep('selected_tools', mcpKeyLevel(config.tools || []), 'tools')
		keep('selected_prompts', mcpKeyLevel(config.prompts || []), 'prompts')
		keep('selected_data_sources', ragKeyLevel, 'sources')
		// The active prompt and the model the same way, with the prune effect's
		// rules: left out, so this device keeps its own and the account keeps
		// the saved one.
		const allowed = l => isComplianceAccessible(complianceLevels, level, l)
		const prompt = settings.active_prompt_key
		if (typeof prompt === 'string' && prompt && !isUserPromptKey(prompt)
				&& !isLibraryPromptKey(prompt) && !isLibraryDraftKey(prompt)) {
			// Until the persona list has loaded its level is unknown: held back
			// rather than restored on a guess.
			const hidden = isPersonaKey(prompt)
				? (personas.loaded === false || !personaSurvivesComplianceFilter(personas.personas.find(p => p.id === personaIdFromKey(prompt)), level, allowed))
				: keysExcludedByCompliance([prompt], complianceLevels, level, mcpKeyLevel(config.prompts || [])).length > 0
			if (hidden) {
				delete settings.active_prompt_key
				dropped.prompts += 1
			}
		}
		// A saved gateway model is not in the model list unless it is the one
		// shown, and an unknown model passes the check: its entry (with the
		// gateway's level for it) is built first, so an excluded one is held
		// back rather than applied and then replaced by the pruning effect.
		if (typeof settings.selected_model === 'string' && settings.selected_model
				&& !isModelComplianceAccessible(
					withGatewayModel(config.models || [], settings.selected_model, config.llmGateways, config.user),
					complianceLevels, level, settings.selected_model)) {
			delete settings.selected_model
			dropped.model = true
		}
		return { settings, dropped }
	}, [config.tools, config.prompts, config.ragServers, config.models, config.llmGateways, config.user, complianceLevels, complianceRequired, customPromptsEnabled, promptLibraryEnabled, config.features?.chat_history, complianceEnabled, mcpKeyLevel, ragKeyLevel, personas.personas, personas.loaded])
	// A save mode stored by a browser with no owner marker predates roaming
	// settings: it is kept (and saved as the account's) rather than reset,
	// which would silently stop saving conversations for every upgrading
	// user. A brand-new browser (nothing stored) and a cache marked as another
	// account's start from "not saved", which is never saved as a choice.
	// The legacy value belongs to the first account this tab signs in as
	// (decided during render, before sync marks the cache as that account's):
	// another account signing in later in the same tab starts from "not
	// saved" instead of inheriting it.
	const legacySaveModeOwnerRef = useRef(undefined)
	if (legacySaveModeOwnerRef.current === undefined && isKnownUser(config.user)) {
		let legacy = false
		try {
			legacy = localStorage.getItem(WORKING_CONTEXT_OWNER_KEY) === null
				&& localStorage.getItem('chatui-save-mode') !== null
		} catch { legacy = false }
		legacySaveModeOwnerRef.current = legacy ? config.user : null
	} else if (legacySaveModeOwnerRef.current && isKnownUser(config.user)
			&& legacySaveModeOwnerRef.current !== config.user) {
		// Once another account has used this tab, the browser's save mode is
		// no longer the legacy one: it is never handed back either.
		legacySaveModeOwnerRef.current = null
	}
	const legacyWorkingContextCache = !!legacySaveModeOwnerRef.current
		&& legacySaveModeOwnerRef.current === config.user
	const workingContextDefaults = useMemo(() => ({
		active_workspace_id: null,
		selected_tools: [CANVAS_TOOL],
		selected_prompts: [],
		selected_data_sources: [],
		rag_enabled: false,
		active_prompt_key: null,
		agent_mode_enabled: true,
		compliance_level_filter: null,
		// Off unless this account turned it on: a cache from before roaming
		// settings (or another account) never carries it over.
		auto_approve_tools: false,
		// Memory is off unless this account turned it on (same reasoning).
		use_memory: false,
		...(legacyWorkingContextCache ? {} : { save_mode: 'none' }),
	}), [legacyWorkingContextCache])
	const workingContextSync = useWorkingContextSync({
		enabled: workingContextSyncEnabled,
		user: config.user,
		// The saved security level is checked against the deployment's level
		// definitions, which load separately: wait for them, or an undefined
		// saved level would be applied, normalized away, and written back.
		ready: config.fullConfigLoaded && (!complianceEnabled || complianceLevelsLoaded),
		current: workingContext,
		apply: applyServerWorkingContext,
		revalidate: revalidateServerWorkingContext,
		defaults: workingContextDefaults,
		// The theme is this browser's look until the account saves one: it is
		// never reset to a default, and never pushed over an existing record
		// merely because this browser loaded first (see keepLocal in the hook).
		keepLocal: applyThemeSettings ? THEME_SETTINGS_DEFAULTS : undefined,
		toast,
	})
	noteLocalContextChangeRef.current = workingContextSync.noteLocalChange
	useEffect(() => subscribeThemeEdits?.(keys => noteLocalContextChangeRef.current(keys)), [subscribeThemeEdits])
	// Saved values this device held back are looked at again whenever what it
	// can use changes: the persona list loading (a saved persona's level is
	// unknown before then), the security level changing, or the catalogs
	// reloading. One usable now is restored, unless the user has picked
	// another value for that key in the meantime; a held tool, prompt or
	// source goes back into the selection, so deselecting it is then saved.
	const reconsiderHeldBack = workingContextSync.reconsiderHeldBack
	useEffect(() => {
		if (workingContextSync.status === 'ready') reconsiderHeldBack?.()
	}, [personas.loaded, activeComplianceFilter, revalidateServerWorkingContext, workingContextSync.status, reconsiderHeldBack])
	// The user-facing model and agent-mode setters count as local choices, so
	// a slow load of the saved context cannot undo them; applying the server
	// copy above uses the raw setters.
	const userSetCurrentModel = useCallback(model => {
		noteLocalContextChangeRef.current(['selected_model'])
		setConfigModel(model)
	}, [setConfigModel])
	// The header's security-level picker is a local choice too; restoring the
	// saved context uses the raw setter (storeComplianceFilter).
	const userSetComplianceLevelFilter = useCallback(level => {
		noteLocalContextChangeRef.current(['compliance_level_filter'])
		storeComplianceFilter(level)
	}, [storeComplianceFilter])
	// The header's save-mode choice is a local choice; a restore uses the raw
	// setter.
	const userSetSaveMode = useCallback(next => {
		noteLocalContextChangeRef.current(['save_mode'])
		setSaveMode(next)
	}, [setSaveMode])
	// The Use memory switches (Settings and the Active Tools strip) are local
	// choices; a restore uses the raw setter.
	const userSetUseMemory = useCallback(value => {
		noteLocalContextChangeRef.current(['use_memory'])
		setUseMemoryRaw?.(value)
	}, [setUseMemoryRaw])
	const userSetAgentModeEnabled = useCallback(value => {
		noteLocalContextChangeRef.current(['agent_mode_enabled'])
		setAgentModeEnabled(value)
	}, [setAgentModeEnabled])

	const triggerFileDownload = useCallback((filename, base64Content) => {
		try {
			const bytes = atob(base64Content).split('').map(c => c.charCodeAt(0))
			const blob = new Blob([new Uint8Array(bytes)], { type: 'application/octet-stream' })
			const url = URL.createObjectURL(blob)
			const a = document.createElement('a')
			a.href = url; a.download = filename
			document.body.appendChild(a); a.click(); document.body.removeChild(a)
			setTimeout(() => URL.revokeObjectURL(url), 100)
		} catch (e) { console.error('File download error', e) }
	}, [])

	useEffect(() => {
				const handler = createWebSocketHandler({
			addMessage,
			mapMessages,
			setIsThinking,
			setIsAgentRunning,
			setIsSynthesizing,
				setCurrentAgentStep: agent.setCurrentAgentStep,
					setAgentPendingQuestion: agent.setAgentPendingQuestion,
			setCanvasContent: files.setCanvasContent,
			setCanvasFiles: files.setCanvasFiles,
			setCurrentCanvasFileIndex: files.setCurrentCanvasFileIndex,
			setCustomUIContent: files.setCustomUIContent,
			settleCanvasDocument: files.settleCanvasDocument,
			setIsCanvasOpen: config.setIsCanvasOpen,
			setSessionFiles: files.setSessionFiles,
			getFileType: files.getFileType,
			triggerFileDownload,
			addAttachment,
			resolvePendingFileEvent,
			enqueueElicitation,
			settleElicitation,
			setActiveConversationId: adoptConversationId,
			streamToken,
			streamEnd,
			getVisibleConversationId: () => activeConversationIdRef.current,
			// One repeat of a steer whose owner did not answer, with the same
			// request id: the owner applies it at most once (issue #1128).
			retrySteer: (errorFrame) => {
				const frame = takeSteerRetry(steerRetryRef.current, errorFrame)
				return !!frame && !!sendMessageRef.current && !!sendMessageRef.current(frame)
			},
			onRunStatus: (data) => {
				if (data?.type === 'run_started' && !activeConversationIdRef.current) {
					// The run was just admitted for the chat on screen, which has no
					// saved conversation yet. Remember its first prompt so the
					// history list can name it after the user navigates away. The
					// server title wins when it has one (an attachment-only prompt
					// produces no client-side title to fall back on).
					const firstUser = latestMessagesRef.current.find(m => m.role === 'user')
					data = { ...data, title: data.title || (firstUser?.content || '').substring(0, 200) || null }
				}
				if (data?.type === 'background_activity' && data.frame?.type === 'tool_approval_request') {
					// Auto-approve is a client behaviour, and the row that performs
					// it only renders for the conversation on screen. A background
					// run would otherwise sit on every tool call until the user
					// happened to open it -- the opposite of running unattended.
					// Scoped to runs the user started: a child conversation the
					// model launched (atlas_launch_subagent) runs on model-chosen
					// arguments, and an on/off toggle must not silently broaden
					// to approving those unattended.
					// The server also marks a request it kept on the gate on
					// purpose (`auto_approvable: false`): a hook escalation, or
					// a launched child that has no parent_run_id because its
					// parent turn was not a tracked run.
					const frame = data.frame
					const childRun = runs.getRun(frame.conversation_id)?.parent_run_id
					// Latest persisted settings, not render state: another tab may
					// have turned the switch off since this one last rendered.
					const latestSettings = readLatestSettingsRef.current?.() || settingsRef.current
					if (
						clientMayAutoApprove(frame, latestSettings) &&
						!childRun &&
						sendMessageRef.current
					) {
						const sent = sendMessageRef.current({
							type: 'tool_approval_response',
							tool_call_id: frame.tool_call_id,
							approved: true,
							arguments: frame.arguments,
							run_id: frame.run_id,
							conversation_id: frame.conversation_id,
						})
						if (!sent) {
							// The answer would be dropped; leaving the run parked with
							// no signal turns an unattended run into a silent stall.
							toast.error('Could not auto-approve a background tool call: not connected')
						}
					}
				}
				if (
					data?.type === 'run_status' &&
					data.run &&
					!isRunActive(data.run) &&
					data.run.conversation_id &&
					data.run.conversation_id === activeConversationIdRef.current
				) {
					// A run that ends on screen must not leave the turn looking busy:
					// one that fails before any token (a start-up failure) sends no
					// other frame to clear it. Skipped when the tracker holds a
					// different run for this conversation -- a newer turn is live and
					// the terminal frame belongs to the older one.
					const tracked = runs.getRun(data.run.conversation_id)
					if (!tracked || !tracked.run_id || tracked.run_id === data.run.run_id) {
						setIsThinking(false)
						setIsAgentRunning(false)
						setIsSynthesizing(false)
					}
				}
				runs.handleRunFrame(data)
			},
			// The joined conversation's turn is on disk: reload now rather than
			// on the run's terminal status, which a stopped run reports before
			// its interrupted turn is persisted.
			onConversationSaved: finishJoinedRun,
			onPromptPinState: (data) => {
				const shown = activeConversationIdRef.current
				const conflict = data?.error_type === 'prompt_pin_conflict'
				if (conflict || data?.type === 'prompt_pin_state') {
					// prompt_pin_state is only sent for a stored conversation
					// (never a new chat's first turn), so it too must name the
					// conversation on screen: a late frame from a conversation
					// the user has left must not land in the new one.
					// A conflict replaces the user's selection, so it must name
					// the conversation on screen. One that names none, or another
					// conversation (the user switched, or started a new chat,
					// while the turn was in flight), belongs elsewhere: applying
					// it here would change an unrelated conversation's prompt.
					if (!data.conversation_id || data.conversation_id !== shown) return
				} else if (data?.conversation_id && shown && data.conversation_id !== shown) {
					// conversation_saved for another conversation. (A new chat's
					// first save names the id it is about to adopt: shown is
					// still empty then, and the revision is this chat's.)
					return
				}
				if (!Number.isInteger(data?.prompt_library_pin_revision)) return
				libraryPinRevisionRef.current = data.prompt_library_pin_revision
				if ('prompt_library' in data) {
					setConversationTeamPin(data.prompt_library)
					// Keep the saved-pin reference synchronized with server
					// updates, not only with conversation loads and conflicts.
					// A feature-flag change must not silently unpin a prompt
					// established during this session.
					const pin = data.prompt_library
					conversationLibraryPinRef.current =
						(pin && typeof pin.prompt_id === 'string' && typeof pin.version_id === 'string')
							? libraryPromptKey(pin.prompt_id, pin.version_id)
							: null
				}
				if (!conflict) return
				// Another window changed this conversation's team prompt: show
				// the stored selection so the next send is an informed one.
				const pin = data.prompt_library
				const key = (pin && typeof pin.prompt_id === 'string' && typeof pin.version_id === 'string')
					? libraryPromptKey(pin.prompt_id, pin.version_id)
					: null
				conversationLibraryPinRef.current = key
				// The conversation's stored pin is a local context change, even
				// when it is already the active prompt.
				noteLocalContextChangeRef.current(['active_prompt_key'])
				if (key) selections.makePromptActive(key)
				else selections.clearActivePrompt()
			},
			onContextUsage: contextCompaction.handleUsage,
			onContextCompaction: contextCompaction.handleCompaction,
		})
		return addMessageHandler(handler)
	// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [addMessageHandler, addMessage, mapMessages, agent.setCurrentAgentStep, files, triggerFileDownload, addAttachment, addPendingFileEvent, resolvePendingFileEvent, adoptConversationId, streamToken, streamEnd, runs.handleRunFrame])

	// Refs so the message handler above (rebuilt only when its deps change)
	// sees the current settings and socket without re-subscribing per change.
	const settingsRef = useRef(settings)
	settingsRef.current = settings
	const sendMessageRef = useRef(sendMessage)
	sendMessageRef.current = sendMessage
	// Leaving a conversation takes its questions off screen (the server asks
	// them again when it is reopened). A question tied to no conversation
	// cannot come back that way, so it is cancelled now: its tool resumes
	// instead of waiting out the elicitation timeout behind a hidden prompt.
	const scopeElicitationsTo = useCallback((conversationId) => {
		for (const request of unplacedElicitations(elicitationQueueRef.current)) {
			try {
				sendMessageRef.current?.({
					type: 'elicitation_response',
					elicitation_id: request.elicitation_id,
					action: 'cancel',
				})
			} catch { /* best effort: the server times the question out */ }
		}
		setElicitationQueue(queue => scopeElicitations(queue, conversationId))
	}, [])
	// A toggle that could not be sent (socket down) is retried on reconnect.
	// The UI already shows the new value; dropping the frame would leave a
	// run on this replica approving tools the user just turned off. The
	// pending ref does not survive a reload, so a fresh connection also
	// sends the value saved in settings. The server applies it to the user's
	// runs on its own replica and routes it to the runs other replicas own.
	const pendingAutoApproveRef = useRef(null)
	const readLatestSettingsRef = useRef(readLatestSettings)
	readLatestSettingsRef.current = readLatestSettings
	const autoApproveNeedsAnnounceRef = useRef(true)
	// The value this connection last delivered, so a change that arrives from
	// another tab (a storage event) is forwarded on this tab's socket too.
	const lastPublishedAutoApproveRef = useRef(null)

	// The run a joined conversation was opened under has ended. Its save
	// normally arrives first (see onConversationSaved); this is the fallback
	// for a run that ended without one, after a grace period so a stop --
	// which reports `cancelled` before the interrupted turn is written --
	// does not reload a transcript the save is about to change.
	useEffect(() => {
		const id = joinedRunConversationRef.current
		if (!id || joinedRunTimerRef.current) return
		const run = runs.runsByConversation[id]
		if (run && !isRunActive(run)) {
			joinedRunTimerRef.current = setTimeout(() => {
				joinedRunTimerRef.current = null
				finishJoinedRun(id)
			}, RUN_END_RELOAD_GRACE_MS)
		}
	}, [runs.runsByConversation, finishJoinedRun])

	// Ask the server which runs are still in flight whenever the socket comes
	// up. This is what makes a run survive the browser closing in a way the
	// user can see: reopening the app repopulates the indicators instead of
	// showing a history list with no sign that an agent is still working.
	// Gated on the chat-history feature because that is also what gates a run
	// being created at all -- without it there is never anything to list.
	useEffect(() => {
		if (isConnected && sendMessage && config.features?.chat_history) {
			// Naming the open conversation lets the server replay whatever that
			// conversation's run is blocked on (a tool approval it sent while we
			// were away), which is the only way that request can still be answered.
			sendMessage({ type: 'list_runs', conversation_id: activeConversationIdRef.current || undefined })
		}
	}, [isConnected, sendMessage, config.features?.chat_history])

	// Safety timeout: if isThinking stays true for too long without any response
	// from the backend, reset it and show an error so the user is not stuck forever.
	const thinkingTimeoutRef = useRef(null)

	useEffect(() => {
		if (isThinking) {
			thinkingTimeoutRef.current = setTimeout(() => {
				setIsThinking(false)
				setIsAgentRunning(false)
				setIsSynthesizing(false)
				agent.setCurrentAgentStep(0)
				addMessage({
					role: 'system',
					content: 'Error: The request timed out without a response from the server. Please try again or select a different model.',
					timestamp: new Date().toISOString()
				})
			}, THINKING_TIMEOUT_MS)
		} else {
			if (thinkingTimeoutRef.current) {
				clearTimeout(thinkingTimeoutRef.current)
				thinkingTimeoutRef.current = null
			}
		}
		return () => {
			if (thinkingTimeoutRef.current) {
				clearTimeout(thinkingTimeoutRef.current)
				thinkingTimeoutRef.current = null
			}
		}
	// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [isThinking])

	// Fetch follow-up suggestions after a response completes
	const prevIsThinkingRef = useRef(false)
	const prevIsStreamingRef = useRef(false)

	useEffect(() => {
		const wasThinking = prevIsThinkingRef.current
		const wasStreaming = prevIsStreamingRef.current

		// Detect when the response has fully completed:
		// - streaming mode: streaming transitions from true to false
		// - non-streaming mode: thinking transitions from true to false (with no streaming)
		const responseCompleted =
			(wasStreaming && !isStreaming && !isThinking) ||
			(wasThinking && !isThinking && !isStreaming && !wasStreaming)

		if (responseCompleted && config.features?.followup_suggestions) {
			const convMessages = messages
				.filter(m => (m.role === 'user' || m.role === 'assistant') && m.content)
				.map(m => ({ role: m.role, content: m.content }))

			const lastAssistant = convMessages.findLast(m => m.role === 'assistant')
			if (lastAssistant && config.currentModel) {
				fetch('/api/suggest_followups', {
					method: 'POST',
					headers: { 'Content-Type': 'application/json' },
					body: JSON.stringify({ messages: convMessages, model: config.currentModel }),
				})
					.then(r => (r.ok ? r.json() : null))
					.then(data => {
						if (data?.questions?.length > 0) {
							setFollowUpSuggestions(data.questions)
						}
					})
					.catch(e => console.debug('Follow-up suggestions unavailable:', e))
			}
		}

		prevIsThinkingRef.current = isThinking
		prevIsStreamingRef.current = isStreaming
	// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [isThinking, isStreaming])

	// Validate persisted data sources against current config and remove stale ones
	useEffect(() => {
		if (!config.ragServers || config.ragServers.length === 0) return

		// Build set of valid data source IDs from current config
		const validSourceIds = new Set(
			config.ragServers.flatMap(server =>
				server.sources.map(source => `${server.server}:${source.id}`)
			)
		)

		// Find any selected sources that no longer exist in config
		const staleSourceIds = [...selectedDataSources].filter(id => !validSourceIds.has(id))

		if (staleSourceIds.length > 0) {
			// Remove stale data sources that no longer exist in config
			// Remove stale sources by keeping only valid ones
			const validSelections = [...selectedDataSources].filter(id => validSourceIds.has(id))
			selections.clearDataSources()
			if (validSelections.length > 0) {
				selections.addDataSources(validSelections)
			}
		}
	// Only run when ragServers config changes, not on every selectedDataSources change
	// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [config.ragServers])

	// Validate persisted tool selections against current config and remove stale ones
	useEffect(() => {
		if (!config.tools || config.tools.length === 0) return

		// Build set of valid tool keys from current config
		const validToolKeys = new Set(
			config.tools.flatMap(server =>
				server.tools.map(tool => `${server.server}_${tool}`)
			)
		)

		// Find any selected tools that no longer exist in config
		const staleToolKeys = [...selectedTools].filter(key => !validToolKeys.has(key))

		if (staleToolKeys.length > 0) {
			// Remove stale tools that no longer exist in config
			selections.removeTools(staleToolKeys)
		}
	// Only run when tools config changes, not on every selectedTools change
	// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [config.tools])

	// Validate persisted prompt selections against current config and remove stale ones
	useEffect(() => {
		if (!config.prompts || config.prompts.length === 0) return

		// Build set of valid prompt keys from current config
		const validPromptKeys = new Set(
			config.prompts.flatMap(server =>
				server.prompts.map(p => `${server.server}_${p.name}`)
			)
		)

		// Find any selected prompts that no longer exist in config
		const stalePromptKeys = [...selectedPrompts].filter(key => !validPromptKeys.has(key))

		if (stalePromptKeys.length > 0) {
			// Remove stale prompts that no longer exist in config
			selections.removePrompts(stalePromptKeys)
		}

		// Clear active prompt if it no longer exists in config. User-authored
		// prompts (issue #153) live outside config.prompts (they're fetched
		// separately), so they must be exempt here or a persisted active user
		// prompt would be cleared on every config load — reverting to Default
		// after a refresh.
		if (
			selections.activePromptKey &&
			!isUserPromptKey(selections.activePromptKey) &&
			!isPersonaKey(selections.activePromptKey) &&
			!isLibraryPromptKey(selections.activePromptKey) &&
			!isLibraryDraftKey(selections.activePromptKey) &&
			!validPromptKeys.has(selections.activePromptKey)
		) {
			// Clear stale active prompt that no longer exists in config
			selections.clearActivePrompt()
		}
	// Only run when prompts config changes, not on every selectedPrompts change
	// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [config.prompts])

	// A bulk select/deselect cancels a queued restore just like a single toggle.
	// The cancel is on the *action*, not on whether any key actually changed:
	// "Deselect All" with nothing selected is still the user saying what they
	// want, and it should not be quietly undone by a restore a second later.
	const selectAllServerTools = useCallback((server) => {
		cancelPendingWorkspaceRestore(['selected_tools'])
		const group = config.tools.find(t => t.server === server); if (!group) return
		group.tools.forEach(tool => { const key = `${server}_${tool}`; if (!selectedTools.has(key)) guarded.toggleTool(key) })
	}, [config.tools, selectedTools, guarded, cancelPendingWorkspaceRestore])

	const deselectAllServerTools = useCallback((server) => {
		cancelPendingWorkspaceRestore(['selected_tools'])
		const group = config.tools.find(t => t.server === server); if (!group) return
		group.tools.forEach(tool => { const key = `${server}_${tool}`; if (selectedTools.has(key)) guarded.toggleTool(key) })
	}, [config.tools, selectedTools, guarded, cancelPendingWorkspaceRestore])

	const selectAllServerPrompts = useCallback((server) => {
		cancelPendingWorkspaceRestore(['selected_prompts'])
		const group = config.prompts.find(p => p.server === server); if (!group) return
		group.prompts.forEach(p => { const key = `${server}_${p.name}`; if (!selectedPrompts.has(key)) guarded.togglePrompt(key) })
	}, [config.prompts, selectedPrompts, guarded, cancelPendingWorkspaceRestore])

	const deselectAllServerPrompts = useCallback((server) => {
		cancelPendingWorkspaceRestore(['selected_prompts'])
		const group = config.prompts.find(p => p.server === server); if (!group) return
		group.prompts.forEach(p => { const key = `${server}_${p.name}`; if (selectedPrompts.has(key)) guarded.togglePrompt(key) })
	}, [config.prompts, selectedPrompts, guarded, cancelPendingWorkspaceRestore])

	// Flatten ragServers into a list of all available data source IDs (qualified with server name)
	const getAllRagSourceIds = useCallback(() => {
		return config.ragServers.flatMap(server =>
			server.sources.map(source => `${server.server}:${source.id}`)
		)
	}, [config.ragServers])

	// The compliance filter drops what it excludes, so nothing it excludes may
	// go out -- not in the tool list, and not in the data source list.
	const dropExcluded = useCallback((keys, levelOf) => {
		if (!activeComplianceFilter) return keys
		const levelsReady = complianceLevelsReady(complianceLevels, activeComplianceFilter)
		return keys.filter(k => {
			const level = levelOf(k)
			if (level === COMPLIANCE_EXEMPT) return true
			if (level === undefined || !levelsReady) return false
			return isComplianceAccessible(complianceLevels, activeComplianceFilter, level)
		})
	}, [activeComplianceFilter, complianceLevels])

	// The data sources a turn would carry: the selected ones, or every
	// reachable source when the RAG toggle is on and none were picked, minus
	// the ones the active compliance level excludes.
	//
	// The tool panels read this so the built-in search tool's automatic state
	// matches what the server will really offer (#1102): a source the level
	// excludes never reaches the turn, so it cannot imply the search tool.
	//
	// Two terms are deliberately left out, and the helper documents both:
	// the RAG toggle (a stale flag -- the toggle is gone from the UI -- would
	// lock the search chip on with no way to unlock it) and the search
	// tool's own selection (ticking it would lock it on and it could never
	// be unticked). The wire payload keeps them: they decide what the turn
	// may read, not what the panel shows.
	const effectiveDataSources = useMemo(() => resolveTurnDataSources({
		selectedDataSources,
		ragEnabled: false,
		searchToolSelected: false,
		allSourceIds: getAllRagSourceIds(),
		dropExcluded: keys => dropExcluded(keys, ragKeyLevel),
	}), [selectedDataSources, getAllRagSourceIds, dropExcluded, ragKeyLevel])

	const sendChatMessage = useCallback((content, extraFiles = {}, { rewindToUserIndex = null, selectedToolsOverride = null, captureCorrection = null } = {}) => {
		if (!content.trim() || !currentModel) return false
		// Every send path (composer, suggestion chips, retries) stops here while
		// the login is known to have expired (issue #1266): the banner asks the
		// user to sign in, and the turn would only be refused.
		if (authRecovery.isAuthRequired?.()) {
			toast.error('Your session expired. Sign in again to continue.')
			return false
		}
		if (contextCompaction.isManualCompacting) {
			toast.error('The conversation is being compacted. Send your message once it has finished.')
			return false
		}
		// A turn in the replacement chat retires any outstanding Undo: restoring
		// the old snapshot now would discard this exchange, which in incognito
		// mode is not saved anywhere and could not be recovered.
		invalidateUndoOffer()
		// Don't allow sending while the WebSocket is disconnected -- the message
		// would never reach the backend and the UI would hang on "Thinking...".
		if (!isConnected) {
			toast.error('Not connected. Waiting to reconnect before sending.')
			return false
		}
		// Agent mode with no tools selected is allowed but warned about
		// (issue #921 follow-up): the composer shows a persistent warning
		// banner, and the backend downgrades the turn to a normal chat with
		// its own in-chat note. Nothing to call is not worth blocking the
		// send over -- the user keeps their typed message either way.
		//
		// A fine-tune correction (issue #622) narrows the turn to exactly one tool
		// via selectedToolsOverride, so honor that list for the outgoing payload
		// instead of the persisted selection.
		// The compliance filter hides what it excludes, so nothing it excludes
		// may go out either: a selection persisted from before the filter, one
		// restored from a workspace, or one whose server changed level would
		// otherwise ride along invisibly. The MCP tool path has no server-side
		// compliance check, so this is the boundary for tools.
		// Under a filter only what can be placed *and* is allowed goes out. A
		// key whose server or source is not known yet (config still loading)
		// is left to the stale-key and prune effects, but is not sent
		// unjudged. If the level definitions are unavailable (fetch failed
		// or in flight) the pickers deny everything, so only exempt keys go.
		// Required-level mode: a turn without a level would be refused by the
		// server, so refuse it here with a reason the user can act on. Reached
		// only before the level definitions load (or if they failed to load);
		// the effect above picks a level as soon as they are known.
		if (complianceRequired && !activeComplianceFilter) {
			// With no definitions the header has no selector to point at.
			toast.error(complianceLevels.length === 0
				? 'A security level is required, but the security levels could not be loaded. Reload the page or contact an administrator.'
				: 'A security level is required. Select a security level before sending.')
			return false
		}
		// The open conversation keeps the level it was recorded at (issue
		// #1042). The server refuses a mismatched turn on its own; refusing it
		// here too keeps the prompt out of the transcript, where the local
		// autosave would otherwise persist it under the recorded level.
		// Only once the server has accepted a turn of this conversation (it is
		// saved, loaded, or has a reply): a first turn the server refused left
		// nothing behind, so the next send may pick a level.
		// A `local_*` id is the browser autosave's own, not the server's word.
		const accepted = conversationLoadedRef.current ||
			(!!activeConversationId && !String(activeConversationId).startsWith('local_')) ||
			latestMessagesRef.current.some(m => m.role === 'assistant')
		const bound = accepted ? conversationClassificationRef.current : null
		if (bound) {
			const refusal = classificationRefusal(
				bound.recorded
					? { data_classification_state: bound.level === null ? 'unclassified' : 'classified', data_classification: bound.level }
					: { data_classification_state: bound.invalid ? 'invalid' : 'legacy', data_classification: null },
				{ complianceEnabled, activeLevel: activeComplianceFilter, levels: complianceLevels },
			)
			if (refusal) {
				toast.error(refusal)
				return false
			}
		}
		const levelsReady = complianceLevelsReady(complianceLevels, activeComplianceFilter)
		// Never send a turn to a model the active level excludes. The picker
		// flags it; this is reached only when no allowed model exists to
		// switch to (the prune effect moves off it otherwise).
		if (levelsReady && !isModelComplianceAccessible(config.models, complianceLevels, activeComplianceFilter, currentModel)) {
			toast.error(`${currentModel} is outside the ${complianceDisplayName(complianceLevels, activeComplianceFilter) || activeComplianceFilter} security level. Choose an allowed model or change the security level.`)
			return false
		}
		// Team prompt library (issue #1169): only a reference goes out, and a
		// selection that is no longer available is refused here rather than
		// silently replaced by the default prompt.
		// Omitting library_prompt preserves the server's stored pin. Unlike
		// explicit null, omission allows the server to return a recoverable
		// refusal and display the clear-team-prompt action in chat.
		const disabledPinnedConversation =
			!promptLibraryEnabled && !!conversationLibraryPinRef.current
		const staleDisabledLibrarySelection = !promptLibraryEnabled &&
			(isLibraryPromptKey(selections.activePromptKey) ||
			 isLibraryDraftKey(selections.activePromptKey))
		if (staleDisabledLibrarySelection) {
			clearActivePrompt()
			if (!disabledPinnedConversation) {
				toast.error('The team prompt library is disabled. Choose another prompt before sending.')
				return false
			}
		}
		const librarySelection = disabledPinnedConversation
			? { kind: 'none' }
			: resolveLibrarySelection(selections.activePromptKey, promptLibrary, conversationLibraryPinRef.current)
		if (librarySelection.kind === 'blocked') {
			toast.error(librarySelection.message)
			return false
		}
		const toolsToSend = dropExcluded(
			selectedToolsOverride != null ? selectedToolsOverride : [...selectedTools],
			mcpKeyLevel(config.tools)
		)
		const tagged = files.getTaggedFilesContent()

		// Determine data sources to send:
		// RAG is activated when either of these are true:
		//   1. The RAG toggle is on (ragEnabled)
		//   2. One or more data sources are selected (hasSelectedSources)
		//   3. The built-in search tool is selected for this turn (#855). The
		//      magnifying-glass toggle is gone; selecting `atlas_search` is how a
		//      user turns search on, and an empty source selection then means
		//      "everything I can reach" rather than "nothing".
		const hasSelectedSources = selectedDataSources.size > 0
		const searchToolSelected = toolsToSend.some(t => migrateToolName(t) === SEARCH_TOOL)
		const ragActivated = ragEnabled || hasSelectedSources || searchToolSelected
		const dataSourcesToSend = resolveTurnDataSources({
			selectedDataSources,
			ragEnabled,
			// Ticking the search tool on its own means "search everything I
			// can reach", so the turn has to carry the sources for it.
			searchToolSelected,
			allSourceIds: getAllRagSourceIds(),
			dropExcluded: keys => dropExcluded(keys, ragKeyLevel),
		})
		const dataSourcesAuto = ragActivated && !hasSelectedSources

		// A user-authored custom prompt (issue #153) replaces the default system
		// prompt and is sent as custom_system_prompt — never as an MCP prompt.
		// The selected_prompts exclusion is gated purely on the key type and stays
		// unconditional even when the feature is disabled: a stale userprompt:* key
		// persisted from when the feature was on must never leak into the MCP
		// selected_prompts payload (the clear-stale-key effect runs after render, so
		// a send could otherwise race ahead of it). Resolving the prompt content is
		// the part gated on the feature flag; if it no longer resolves we fall back
		// to the default system prompt.
		const activeKey = selections.activePromptKey
		const activeKeyIsUserPrompt = isUserPromptKey(activeKey)
		const activeUserPrompt = (customPromptsEnabled && activeKeyIsUserPrompt)
			? userPrompts.prompts.find(p => p.id === userPromptIdFromKey(activeKey))
			: null

		// A preconfigured persona (issue #880) also replaces the system prompt and
		// is never an MCP prompt, but only its *id* goes on the wire: the server
		// resolves the text from its own persona folder after re-checking the
		// access group, so personas work regardless of the custom-prompt flag and
		// a client can never substitute its own text for one. The id comes from
		// the active key, not the fetched list: after a reload (or a failed
		// /api/personas fetch) the list can be empty while the persisted key is
		// still valid, and sending no id would silently run the default prompt.
		// If the persona is genuinely gone or gated away, the server resolves it
		// to None and the default prompt applies -- fail closed on the side that
		// owns the folder.
		const activeKeyIsPersona = isPersonaKey(activeKey)

		// Every chat frame carries a fresh request id: if it lands as a steer,
		// the run's owner applies it at most once, so the single retry below
		// (same id) cannot queue the message twice (issue #1128).
		const requestId = newRequestId()
		const chatFrame = {
			type: 'chat',
			request_id: requestId,
			content,
			model: currentModel,
			selected_tools: toolsToSend,
			selected_prompts: (activeKeyIsUserPrompt || activeKeyIsPersona || staleDisabledLibrarySelection || librarySelection.kind !== 'none') ? [] : dropExcluded(activePrompts, mcpKeyLevel(config.prompts)),
			custom_system_prompt: librarySelection.kind === 'draft'
				? librarySelection.content
				: (activeUserPrompt ? activeUserPrompt.content : undefined),
			// A library draft under test is team text: the server runs it below
			// the platform system prompt, as the published version will run.
			custom_system_prompt_source: librarySelection.kind === 'draft' ? 'library_draft' : undefined,
			library_draft_title: librarySelection.kind === 'draft' ? (librarySelection.title || undefined) : undefined,
			// Explicit null (not omitted) when no library prompt is selected:
			// the server keeps a conversation's pinned version only while the
			// client keeps naming it, so choosing another prompt unpins.
			...(disabledPinnedConversation ? {} : { library_prompt: librarySelection.kind === 'library' ? librarySelection.ref : null }),
			library_prompt_revision: typeof libraryPinRevisionRef.current === 'number' ? libraryPinRevisionRef.current : undefined,
			persona_id: activeKeyIsPersona ? personaIdFromKey(activeKey) : undefined,
			selected_data_sources: dataSourcesToSend,
			data_sources_auto: dataSourcesAuto,
			// Memory is on only when the deployment offers it and the user opted in.
			use_memory: !!config.features?.memory && selections.useMemory === true,
			user: config.user,
			files: { ...extraFiles, ...tagged },
			// Gate the wire flag on availability as well: useAgentMode already derives
// the effective flag, but this is the transmission boundary, so the default-on
// preference must not leak a live agent_mode even if the hook's inputs drift
// (issue #849 review).
agent_mode: agent.agentModeAvailable && agent.agentModeEnabled,
			// The payload clamp only applies once a live config response
			// confirmed the ceiling: a stale cache (or the fallback 10) can sit
			// *below* the deployment's real ceiling, and the server can only
			// clamp down -- an early turn would lose the user's intended
			// headroom (#849 review). Until then the raw preference goes out
			// and the authoritative server clamp bounds it.
			agent_max_steps: config.agentCeilingConfirmed
				? Math.min(settings.maxIterations || agent.agentMaxSteps, config.agentMaxStepsLimit || 10)
				: (settings.maxIterations || agent.agentMaxSteps),
			temperature: settings.llmTemperature || 0.7,
			// User-level auto-approve. The server stores this on the run and
			// applies it itself, so closing the browser cannot leave a tool
			// call parked on the approval gate. Only a real boolean true opts in.
			// Read from the latest persisted settings, as the announcement and
			// the cross-tab forward do: render state can lag another tab's
			// off-toggle and would admit the run with the older bit.
			auto_approve_tools: (readLatestSettingsRef.current?.() || settings)?.autoApproveTools === true,
			compliance_level_filter: selections.complianceLevelFilter,
			save_mode: saveMode,
			// Backward compat: backend still checks incognito for older clients
			incognito: saveMode !== 'server',
			conversation_id: activeConversationId || undefined,
			// Rewind/edit-and-resubmit (issue #142): when set, the backend drops
			// this user prompt and everything after it before running the turn.
			rewind_to_user_index: rewindToUserIndex ?? undefined,
			// Fine-tune capture correction (issue #622): when present, the backend
			// records a (rejected, chosen) training pair for the re-run turn.
			capture_correction: captureCorrection ?? undefined,
			// Active workspace (issue #829): persisted with the conversation so
			// reopening it from history can re-enable the workspace it was tied
			// to. A restore that has not fired yet means the *conversation's*
			// workspace is the queued one, not the pointer still showing the
			// previous selections -- sending the pointer here would overwrite the
			// stored binding (usually with null) and lose it for good.
			// Explicitly null -- not undefined -- when there is genuinely no
			// workspace: `undefined` is dropped by JSON.stringify, and the backend
			// treats an omitted field as "leave the binding alone", so a user who
			// cleared their workspace could never unbind the conversation.
			workspace_id: pendingWorkspaceRestoreRef.current ?? activeWorkspaceId ?? null,
			// Per-conversation automatic compaction (issue #877).
			auto_compact: contextCompaction.enabled ? contextCompaction.autoCompact : undefined,
		}
		const sent = sendMessage(chatFrame)
		// Guard against a stale isConnected: if the socket dropped between the
		// check above and the send, bail out without mutating the UI so we don't
		// hang on "Thinking...".
		if (!sent) {
			const navState = typeof navigationState === 'function' ? navigationState() : null
			if (navState === 'pending') {
				toast.error('Waiting for the server to confirm the conversation switch. Send your message again in a moment.')
			} else if (navState === 'failed') {
				toast.error('The server did not confirm the conversation switch, so this message was not sent. Start a new chat or reopen the conversation.')
			} else {
				toast.error('Not connected. Waiting to reconnect before sending.')
			}
			return false
		}
		rememberSteerFrame(steerRetryRef.current, requestId, chatFrame)
		// A reconnect snapshot fetched before this turn must not erase it.
		reconnectResyncGenerationRef.current += 1
		// Sending a turn is the only user action that re-binds a conversation to
		// the active workspace; opening one must not. Only once the frame is
		// actually on the wire -- a send that failed must not leave a durable
		// re-binding in the local record. Mirrors the frame: a queued restore
		// means the conversation's binding is the queued one.
		conversationWorkspaceIdRef.current =
			pendingWorkspaceRestoreRef.current ?? activeWorkspaceId ?? null
		if (conversationClassificationRef.current === null || !accepted) {
			// Levels disabled: nothing is recorded, as on the server, so the
			// conversation stays migratable if levels are enabled later.
			conversationClassificationRef.current = complianceEnabled
				? { recorded: true, level: activeComplianceFilter ?? null }
				: { recorded: false }
			setActiveConversationClassification(complianceEnabled
				? { state: activeComplianceFilter ? 'classified' : 'unclassified', level: activeComplianceFilter ?? null }
				: { state: 'legacy', level: null })
		}
		// A turn is a deliberate action too, and it has just told the server which
		// workspace this conversation belongs to. Letting a queued restore fire
		// afterwards would swap the selections out from under the turn the user
		// just sent, and contradict the binding that turn wrote.
		cancelPendingWorkspaceRestore()
		// Only mutate the UI once the message is actually on the wire.
		if (isWelcomeVisible) setIsWelcomeVisible(false)
		setFollowUpSuggestions([])
		// Discard a replay placeholder left over from a reopened in-flight
		// conversation (issue #957): in a tab that receives no further frames
		// nothing else ends that stream, and STREAM_TOKEN's append lookup
		// targets the last _streaming row -- without this the new turn's reply
		// would accumulate into the stale bubble above the user's message.
		// Discard, not streamEnd: a placeholder is a transient fragment the
		// run's stored transcript supersedes, and closing it would clear
		// _replayed and let the persistence paths write the partial text into
		// history as if it were the finished reply. Scoped to placeholders:
		// ending a genuinely live bubble here (a steering send mid-run) would
		// split the segment into two bubbles.
		discardReplayPlaceholders()
		// Rewind/edit-and-resubmit (issue #142): now that the send is confirmed on
		// the wire, drop the targeted prompt and everything after it so the new
		// message takes its place. Done here -- after the early returns and the
		// `sent` guard -- so a failed or disconnected send can never truncate the
		// visible transcript while the backend history stays intact (which would
		// desync the two and misaddress the next rewind). The dispatch order
		// (truncate, then add) composes via the reducer's functional updates.
		if (rewindToUserIndex != null) {
			mapMessages(msgs => {
				const cut = userMessageSliceIndex(msgs, rewindToUserIndex)
				return cut === -1 ? msgs : msgs.slice(0, cut)
			})
		}
		addMessage({
			role: 'user',
			content,
			timestamp: new Date().toISOString(),
			_activePromptKey: selections.activePromptKey || null,
		})
		setIsThinking(true)
		setIsSynthesizing(false)
		// The agent-run flag is deliberately untouched here. It is armed only
		// by the server's `agent_start` acknowledgement and cleared on
		// terminal events, so a fresh turn starts from the previous run's
		// settled state -- and a send into an already acknowledged run is
		// steering (issue #824): the server queues it into the live channel
		// without another `agent_start`, so clearing the flag would drop the
		// agent Stop button and block further steering mid-run (#849 review).
		return true
	}, [addMessage, mapMessages, currentModel, selectedTools, activePrompts, selectedDataSources, ragEnabled, config, selections, agent, files, isWelcomeVisible, isConnected, toast, sendMessage, settings, getAllRagSourceIds, saveMode, activeConversationId, customPromptsEnabled, userPrompts.prompts, activeWorkspaceId, cancelPendingWorkspaceRestore, invalidateUndoOffer, discardReplayPlaceholders, complianceLevels, complianceRequired, activeComplianceFilter, complianceEnabled, mcpKeyLevel, ragKeyLevel, dropExcluded, navigationState, contextCompaction.enabled, contextCompaction.autoCompact, contextCompaction.isManualCompacting, promptLibrary, promptLibraryEnabled, clearActivePrompt])

	// Rewind to a previous user prompt and resubmit it (optionally edited).
	// Overwrite-in-place: the targeted prompt and everything after it are dropped
	// from the transcript, then the (edited) content is sent as a fresh turn.
	// userIndex is the 0-based ordinal of the message among user messages, which
	// the backend uses to truncate its own history (see truncate_at_user_index).
	const rewindAndResubmit = useCallback((userIndex, newContent) => {
		const content = (newContent ?? '').trim()
		if (!content) return false
		// Don't rewind while a response is streaming -- cancel first to avoid
		// interleaving the in-flight reply with the new turn.
		if (isThinking || isSynthesizing || isStreaming) {
			toast.error('Wait for the current response to finish before editing.')
			return false
		}
		// The local transcript truncation happens inside sendChatMessage, but only
		// after the send is confirmed on the wire, so a failed/disconnected send
		// never drops the visible tail of the conversation.
		return sendChatMessage(content, {}, { rewindToUserIndex: userIndex })
	}, [sendChatMessage, isThinking, isSynthesizing, isStreaming, toast])

	// Fine-tune capture correction (issue #622). Re-runs a previous turn forcing the
	// chosen tool so the backend records a (rejected, chosen) training pair. Built on
	// the same rewind/edit-and-resubmit path: it resubmits the original user prompt
	// (`content`) at its 0-based ordinal (`userIndex`), narrows the turn to exactly
	// one tool, and attaches the rejected assistant text/tool calls.
	const sendCaptureCorrection = useCallback((userIndex, content, chosenTool, { note = '', rejected = null } = {}) => {
		const text = (content ?? '').trim()
		if (text === '' || userIndex == null || !chosenTool) return false
		if (isThinking || isSynthesizing || isStreaming) {
			toast.error('Wait for the current response to finish before correcting.')
			return false
		}
		const captureCorrection = {
			rejected_turn_id: null,
			note: note || '',
			rejected: rejected || { assistant_message: '', tool_calls: [] },
		}
		return sendChatMessage(text, {}, {
			rewindToUserIndex: userIndex,
			selectedToolsOverride: [chosenTool],
			captureCorrection,
		})
	}, [sendChatMessage, isThinking, isSynthesizing, isStreaming, toast])

	// What the view would lose: the transcript, canvas and the conversation's
	// bindings. Undo (New Chat) and the sign-in round trip (issue #1266) put it
	// back through restoreUndoSnapshot. Rebuilt every render, read through a
	// ref so callbacks always see the current view.
	buildViewSnapshotRef.current = () => ({
		id: activeConversationId || null,
		// Replayed placeholder bubbles (issue #957) are transient -- a
		// mid-answer fragment the run's stored transcript supersedes --
		// so they are not part of what Undo puts back.
		messages: latestMessagesRef.current.filter(m => !isReplayPlaceholder(m)).map(m => buildPersistedMessage(m)),
		canvasContent: files.canvasContent || '',
		metadata: {
			workspace_id: conversationWorkspaceIdRef.current || null,
			// The conversation's recorded classification (issue #1042):
			// Undo reloads through loadSavedConversation, which reads it
			// back, so the restored view keeps its level instead of being
			// read as legacy (and the local autosave keeps the record).
			...(conversationClassificationRef.current?.recorded
				? { data_classification: conversationClassificationRef.current.level }
				// An unreadable record stays unreadable (any non-string,
				// non-null value reads back as invalid), never legacy.
				: conversationClassificationRef.current?.invalid ? { data_classification: { invalid: true } } : {}),
		},
	})

	const clearChat = useCallback(({ skipConfirm = false } = {}) => {
		const isGenerating = isThinking || isSynthesizing || isStreaming
		// Issue #884: when the current conversation is a tracked run, New Chat is
		// pure navigation -- the run keeps going in the background and shows up
		// as an indicator in history. Only an untracked turn still has to be
		// stopped, because nothing else can own it once the view is cleared.
		// (A plain turn is a run too, issue #1128, but it ends with the view's
		// session, so it is not a background run.)
		const currentRun = runs.getRun(activeConversationId)
		const hasBackgroundRun = isRunActive(currentRun) && !currentRun?.connection_bound
		const mustStopCurrentTurn = isGenerating && !hasBackgroundRun
		const hasContent = messages.length > 0
		// The conversation being left; its canvas history is kept for this tab.
		const leavingConversationId = activeConversationIdRef.current
		// Snapshot what the view is about to lose. Held
		// in a ref rather than state: nothing renders from it, and it must not
		// retrigger the autosave effect.
		// `id` is the REAL conversation id or nothing. Fabricating one would be
		// worse than useless: handle_restore_conversation rejects any id the
		// configured repository does not know (service.py, "Rejected restore
		// for conversation ... not found"), so a made-up id produces an error
		// frame and no re-seed while the UI happily shows the transcript back.
		// With no id we skip the backend round-trip entirely and say so.
		// The canvas history rides along in memory only (issue #1297): an
		// unsaved chat has no cache entry to come back to, and files and
		// custom UI have no stored row. Not part of the shared view snapshot,
		// which the sign-in round trip writes to storage.
		const undoSnapshot = (!skipConfirm && hasContent && !mustStopCurrentTurn)
			? { ...buildViewSnapshotRef.current(), canvasHistory: files.canvasHistory || null }
			: null

		// A second New Chat supersedes any offer still on screen.
		invalidateUndoOffer()
		setNewChatCount(n => n + 1)

		// If generation is in progress, tell the backend to cancel it *before* we
		// ask for a new session. Otherwise the in-flight task keeps streaming
		// tokens and they get appended to the fresh, empty chat (the bug users
		// see where "the first amount of the output is removed from view").
		if (sendMessage && mustStopCurrentTurn) {
			if (agent?.agentModeEnabled) {
				sendMessage({ type: 'agent_control', action: 'stop' })
			}
			sendMessage({ type: 'stop_streaming' })
		}

		// Fully reset local UI state so the centered logo reappears and no stale
		// thinking / agent indicators linger.
		cleanupStreamState()
		streamEnd()
		resetMessages()
		setConversationNavigationVersion(n => n + 1)
		setIsThinking(false)
		setIsSynthesizing(false)
		// The visible turn's flags belong to the conversation being left. A
		// tracked run keeps going, but its completion frames are filed as
		// background activity and never reach the flag clears, so the fresh
		// chat would otherwise inherit a Stop button and a busy indicator.
		setIsAgentRunning(false)
		joinedRunConversationRef.current = null
		if (joinedRunTimerRef.current) {
			clearTimeout(joinedRunTimerRef.current)
			joinedRunTimerRef.current = null
		}
		if (agent?.setCurrentAgentStep) agent.setCurrentAgentStep(0)
		if (agent?.setAgentPendingQuestion) agent.setAgentPendingQuestion(null)
		setIsWelcomeVisible(true)
		// Through the adopt helper so frames from the abandoned conversation
		// that land before the next render are not routed to the fresh chat.
		adoptConversationId(null)
		// A question of the conversation left behind is asked again when it
		// is reopened; it must not sit over the new chat.
		scopeElicitationsTo(null)
		setFollowUpSuggestions([])
		// A deferred workspace restore queued by a previous load must not
		// fire into the fresh chat once the workspace list finishes loading.
		pendingWorkspaceRestoreRef.current = null
		conversationLibraryPinRef.current = null
		libraryPinRevisionRef.current = null
		setConversationTeamPin(null)
		conversationWorkspaceIdRef.current = null
		conversationClassificationRef.current = null
		setActiveConversationClassification(null)
		conversationLoadedRef.current = false
		files.setCanvasContent('')
		seenCanvasRef.current = createSeenCanvas()
		files.setCustomUIContent(null)
		files.switchCanvasConversation?.(leavingConversationId, null, [])
		files.setSessionFiles({ total_files: 0, files: [], categories: { code: [], image: [], data: [], document: [], other: [] } })

		// Notify backend to create a new session
		if (sendMessage) {
			sendMessage({ type: 'reset_session' })
		}
		if (mustStopCurrentTurn) {
			toast.info('Response stopped. New chat started.')
		}

		// Offer Undo. The token guards against a stale toast surviving whatever
		// invalidated it (a dismiss that lost a race, a toast kept open by the
		// user): restoring here would wipe out the chat that replaced this one.
		if (undoSnapshot) {
			const token = {}
			const toastId = toast.info('New chat started.', {
				duration: 8000,
				action: {
					label: 'Undo',
					onClick: () => {
						if (undoOfferRef.current?.token !== token) return
						undoOfferRef.current = null
						const restore = restoreUndoSnapshotRef.current
						if (!restore) return
						Promise.resolve(restore(undoSnapshot)).then(() => {
							if (undoSnapshot.canvasContent) files.setCanvasContent(undoSnapshot.canvasContent)
							// Put the canvas history back exactly as New Chat left it.
							if (undoSnapshot.canvasHistory) files.restoreCanvasHistory?.(undoSnapshot.canvasHistory)
						})
					},
				},
			})
			undoOfferRef.current = { token, toastId }
		}
		return true
	}, [resetMessages, files, sendMessage, isThinking, isSynthesizing, isStreaming, messages.length, agent, streamEnd, runs, activeConversationId, toast, invalidateUndoOffer, adoptConversationId, setConversationTeamPin, scopeElicitationsTo])

	// Load a saved conversation from history into the chat view
	const loadSavedConversation = useCallback(async (conversationData, { origin = 'open' } = {}) => {
		if (!conversationData || !conversationData.messages) return
		// A reconnect resync is not navigation: the same conversation stays on
		// screen, so it must not dismiss a pending undo offer, wipe canvas /
		// custom-UI / session files, drop an agent's pending question, re-bind
		// the workspace, or ask for a run snapshot the socket's own
		// `runs_snapshot` already carries. It only replaces the transcript and
		// re-arms the joined view.
		const reconnecting = origin === 'reconnect'
		const refreshFallback = origin === 'refresh'

		// Whatever was on offer refers to a chat that is no longer on screen.
		if (!reconnecting) invalidateUndoOffer()

		// Clear current state. The per-turn flags and the token buffer belong
		// to the conversation being left: a run there continues (issue #884),
		// but nothing it emits from here on is applied to this view, so the
		// flags would never clear on their own and a buffered token fragment
		// would be flushed into the transcript loaded below.
		cleanupStreamState()
		streamEnd()
		resetMessages()
		setIsThinking(false)
		setIsSynthesizing(false)
		setIsAgentRunning(false)
		if (agent?.setCurrentAgentStep) agent.setCurrentAgentStep(0)
		if (agent?.setAgentPendingQuestion && !reconnecting) agent.setAgentPendingQuestion(null)
		// Opened while its run is executing: the live stream is not replayed,
		// so remember to reload from the store once the run ends. The record's
		// own `in_flight` flag decides this, not the run tracker: the snapshot
		// that would carry the run may still be in flight in this tab (another
		// tab, a reload), and a null here would leave the partial view stale
		// forever. It is a refresh obligation in its own right, too: the run can
		// reach a terminal state while this fetch is in the air, leaving the
		// snapshot missing the run's final rows even though no run-end event
		// will arrive afterwards.
		if (joinedRunTimerRef.current) {
			clearTimeout(joinedRunTimerRef.current)
			joinedRunTimerRef.current = null
		}
		rearmCountRef.current = { id: null, n: 0 }
		const runRecord = runs.getRun(conversationData.id)
		const runInFlight = isRunActive(runRecord) || conversationData.in_flight === true
		joinedRunConversationRef.current = runInFlight ? conversationData.id : null
		if (runInFlight) {
			// Ask for a fresh run snapshot: this tab may not have received
			// `run_started`/`run_status` for a run its tracker has never seen,
			// and the reload-on-run-end below keys off that tracker. A reconnect
			// is the exception: the socket answers the new connection with its
			// own `runs_snapshot`, so asking again would be a duplicate.
			if (!reconnecting) sendMessage?.({ type: 'list_runs', conversation_id: conversationData.id })
			// The run already ended while the view was being loaded: schedule the
			// same delayed refresh the run-end path runs, so the store's final
			// rows are appended once the save has settled.
			//
			// `runRecord` is also undefined for a run this tab has simply never
			// heard of, which is indistinguishable here from one that has ended --
			// so the timer re-checks before it fires. The `list_runs` asked for
			// just above answers in the meantime; if it reports the run still
			// going, discharging the obligation now would refresh against a
			// mid-run store and clear `joinedRunConversationRef`, leaving the
			// run-end effect with nothing to fire on. Leave it to that effect
			// instead, which is watching the same map.
			//
			// The grace period is counted from the *load*, not from the run going
			// terminal, so a run that ends late in this window would be aligned
			// against a store that has not been written yet and its answer would be
			// lost until a manual reload. If the run's status changed while the
			// timer was in the air, re-arm once to give the save the same grace the
			// run-end path gives it, and only then discharge.
			if (!isRunActive(runRecord)) {
				const armedStatus = runRecord?.status ?? null
				let rearmed = false
				const tick = () => {
					joinedRunTimerRef.current = null
					const now = runsByConversationRef.current[conversationData.id]
					// Still going: the run-end effect is watching the same map and
					// owns the obligation from here.
					if (isRunActive(now)) return
					const status = now?.status ?? null
					if (!rearmed && status !== armedStatus) {
						rearmed = true
						joinedRunTimerRef.current = setTimeout(tick, RUN_END_RELOAD_GRACE_MS)
						return
					}
					finishJoinedRun(conversationData.id)
				}
				joinedRunTimerRef.current = setTimeout(tick, RUN_END_RELOAD_GRACE_MS)
			}
		}
		if (!reconnecting) {
			// The panel is React state. A saved canvas_artifact is the only
			// copy of the document after a reload (issue #1157).
			const restored = latestCanvasArtifactContent(conversationData.messages)
			seenCanvasRef.current = createSeenCanvas(conversationData.id, restored)
			// Every stored canvas document, not only the newest, plus what
			// this tab kept of the conversation when it last left it (#1297).
			// Before the panel write below, so that text is already an entry.
			files.switchCanvasConversation?.(
				activeConversationIdRef.current,
				conversationData.id,
				canvasDocumentEntries(conversationData.messages),
			)
			files.setCanvasContent(restored)
			files.setCustomUIContent(null)
			files.setSessionFiles({ total_files: 0, files: [], categories: { code: [], image: [], data: [], document: [], other: [] } })
		} else if (conversationData.in_flight !== true) {
			// A socket blip must not clear the panel. An idle conversation
			// can still pick up a document that was saved while this tab was
			// disconnected. An in-flight run is ahead of the flushed snapshot:
			// the panel may already show a newer canvas that has not been
			// written to history yet, and this reload must not put the older
			// one back. A document this tab already showed is not news either:
			// the user may have moved on to a file view since.
			// Documents saved while the socket was down join the history; ones
			// it already holds keep their place (issue #1297).
			files.mergeCanvasDocuments?.(canvasDocumentEntries(conversationData.messages))
			const restored = latestCanvasArtifactContent(conversationData.messages)
			if (restored && !canvasSeen(seenCanvasRef.current, conversationData.id, restored)) {
				noteCanvasSeen(seenCanvasRef.current, conversationData.id, restored, { applied: true })
				files.setCanvasContent(restored)
			}
		}

		// Track the loaded conversation. The ref is set synchronously too: the
		// replay frame answering the restore below is tagged with the run's ids
		// and the routing gate reads the ref, so a frame that arrives before
		// the next render must already see this conversation as visible --
		// otherwise the replay is filed as background activity and dropped.
		activeConversationIdRef.current = conversationData.id
		setActiveConversationId(conversationData.id)
		// Questions of another conversation leave the screen; the restore
		// below has the server send this conversation's own again.
		scopeElicitationsTo(conversationData.id)
		setIsWelcomeVisible(false)

		// Load messages into the chat view
		let loadedMessages = conversationData.messages.map(msg => ({
			...withoutInternalFlags(msg.metadata),
			role: msg.role,
			content: msg.content || '',
			timestamp: msg.timestamp,
			type: msg.message_type || 'chat',
		}))
		const loadedExecution = conversationData.execution
		if (loadedExecution && typeof loadedExecution.revision === 'number') {
			const reconciled = reconcileExecution(
				loadedMessages, loadedExecution, executionRevisionRef.current[conversationData.id],
			)
			if (reconciled) {
				loadedMessages = reconciled
				setElicitationQueue(queue => reconcileElicitations(queue, loadedExecution))
				executionRevisionRef.current[conversationData.id] = {
					revision: loadedExecution.revision,
					run_id: loadedExecution.run_id || null,
				}
			}
		}
		if (loadedMessages.length > 0) {
			bulkAdd(loadedMessages)
		}

		// Issue #957: the run executing in this conversation has streamed text
		// this client never saw -- it was dropped as background activity while
		// another conversation was on screen, or this tab was not the one the
		// run streams into. Seed the open bubble with what the run holds so
		// the reply starts at its first word, not the token that happened to
		// be current when the user came back. The restore below replays the
		// same segment again (a newer snapshot), which replaces this seed, and
		// the live stream continues from there. The placeholder itself lasts
		// until the turn ends -- the mid-run poll is gated on it and fills it
		// with each later segment -- but its "in progress" notice does not
		// (issue #1193): that describes one unfinished answer segment, not the
		// run. A text bubble keeps it while its segment is open; the reducer
		// marks an empty seed `_stepAdvanced` as soon as the transcript moves
		// past the snapshot loaded here, and the notice goes with it.
		if (conversationData.streaming_text) {
			streamToken(conversationData.streaming_text, true)
		} else if (conversationData.in_flight === true) {
			// No open segment right now -- the run is between steps (executing
			// tools, parked on an approval). The transcript still needs a sign
			// of life: an empty bubble carrying the marker, which the next
			// segment's first token fills in this run's own tab, and the
			// run-end reload replaces everywhere. The marker is for this
			// first view only; the next step the view shows retires it.
			streamToken('', true)
		}

		// Notify backend to restore this conversation's context
		// Sends the conversation_id and messages so the LLM has prior context.
		// Display-only rows (persisted tool_call messages, issue #684, and
		// agent_intermediate narration, issue #957) are excluded: they exist
		// purely to re-render the transcript. A bare role:'tool' row with no
		// preceding tool_calls would be rejected as an orphan tool message by
		// some providers, and with no conversation repository configured the
		// client payload is canonical, so a narration row would replay as a
		// second assistant turn and break strict alternation.
		// The conversation's recorded classification is authoritative on load
		// (issues #1042/#1044): a saved conversation is bound to its level, so
		// the restore frame carries that level rather than the possibly-stale
		// global value, and the selector is synced to it below. A reconnect
		// keeps the level already bound.
		const recorded = reconnecting ? null : classificationOf(conversationData)
		const recordedBound = !!recorded &&
			(recorded.state === 'classified' || recorded.state === 'unclassified')
		const restoreLevel = recordedBound ? recorded.level : (activeComplianceFilter ?? null)
		if (sendMessage) {
			sendMessage({
				type: 'restore_conversation',
				conversation_id: conversationData.id,
				// Canvas rows ride along so a repository-less session still
				// has the document. Other display-only rows stay out: a bare
				// tool row is an orphan, and a narration row is a second
				// assistant turn. When a repository is configured the server
				// ignores this list and loads the stored conversation.
				messages: messagesForRestore(conversationData.messages),
				// The conversation's level (null for none): the server refuses a
				// conversation recorded under another classification (#1042).
				compliance_level_filter: restoreLevel ?? null,
			})
		}

		// Re-enable the workspace this conversation was tied to (issue #829).
		// Best effort: a workspace that has since been deleted is silently
		// skipped, and if the list has not loaded yet the switch is deferred
		// until it does. A conversation with no recorded workspace leaves the
		// currently active workspace untouched. A reconnect skips this whole
		// block: the conversation did not change, and a transient socket blip
		// must not yank the user back to the stored workspace after they
		// deliberately switched or cleared it.
		const meta = conversationData.metadata || {}
		if (!reconnecting) {
			// Remember the binding as loaded so the local autosave re-persists *this*
			// conversation's workspace rather than whatever is active at save time.
			conversationWorkspaceIdRef.current = meta.workspace_id || null
			conversationLoadedRef.current = true
			conversationClassificationRef.current = (recorded.state === 'classified' || recorded.state === 'unclassified')
				? { recorded: true, level: recorded.level }
				: { recorded: false, invalid: recorded.state === 'invalid' }
			setActiveConversationClassification(recorded)
			// The recorded level is authoritative on load (#1044): sync the
			// selector to it, so the locked value and the value outbound frames
			// use agree. Without this, an Undo restore at a different global
			// level would show the conversation's level but keep refusing every
			// continuation under the stale one.
			if (complianceEnabled && recordedBound) {
				// A conversation restore outranks a late load of the saved context,
				// even when the recorded level equals the one already shown.
				noteLocalContextChangeRef.current(['compliance_level_filter'])
				selections.setComplianceLevelFilter(recorded.level)
			}
			// The exact team-library version this conversation ran with (issue
			// #1169) becomes the active prompt, so continuing it keeps that
			// version rather than whatever the picker last held. Recorded before
			// the workspace restore so that restore (now or deferred) keeps it.
			const pin = meta.prompt_library
			setConversationTeamPin(pin)
			libraryPinRevisionRef.current = Number.isInteger(meta.prompt_library_pin_revision)
				? meta.prompt_library_pin_revision
				: 0
			conversationLibraryPinRef.current =
				(pin && typeof pin.prompt_id === 'string' && typeof pin.version_id === 'string')
					? libraryPromptKey(pin.prompt_id, pin.version_id)
					: null
			// The conversation's pinned prompt outranks the account's saved
			// context too, with or without a workspace. Noted directly rather
			// than through the guarded setter, which would also cancel the
			// workspace restore queued just above.
			if (conversationLibraryPinRef.current) noteLocalContextChangeRef.current(['active_prompt_key'])
			restoreWorkspace(meta.workspace_id)
			if (conversationLibraryPinRef.current) {
				selections.makePromptActive(conversationLibraryPinRef.current)
			}
		}
		if (!reconnecting && !refreshFallback) setConversationNavigationVersion(n => n + 1)
		// Stable members only: `runs` and `agent` are unmemoised objects that a
		// new token frame rebuilds, so the objects themselves would tear this
		// callback down -- and re-subscribe everything that depends on it -- on
		// every streaming frame.
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [resetMessages, files, sendMessage, bulkAdd, restoreWorkspace, invalidateUndoOffer, streamEnd, streamToken, agent.setCurrentAgentStep, agent.setAgentPendingQuestion, runs.getRun, finishJoinedRun, activeComplianceFilter, scopeElicitationsTo])

	// A new socket cannot receive the old run's stream. Reuse the reopen path
	// to replace missed rows and arm the joined view's polling/final refresh --
	// but only when the store may actually differ from what is on screen, and
	// without the navigation-only resets (canvas, session files, workspace,
	// pending undo and agent prompts) that a socket blip must not trigger.
	const loadSavedConversationRef = useRef(loadSavedConversation)
	loadSavedConversationRef.current = loadSavedConversation
	// refreshJoinedConversation must not list `files` as a dependency: that
	// object is new every render and would rebuild the poll callback on every
	// token. The setter identity from useState is stable; the ref keeps the
	// callback stable even if it is not.
	const setCanvasContentRef = useRef(files.setCanvasContent)
	setCanvasContentRef.current = files.setCanvasContent
	const canvasContentRef = useRef(files.canvasContent)
	canvasContentRef.current = files.canvasContent
	const mergeCanvasDocumentsRef = useRef(files.mergeCanvasDocuments)
	mergeCanvasDocumentsRef.current = files.mergeCanvasDocuments
	// `hasConnectedRef` separates the first connection from a reconnect:
	// `wasConnectedRef` alone starts `false`, so a conversation opened before
	// the first connect would be treated as a reconnect and reloaded at once.
	const hasConnectedRef = useRef(false)
	const wasConnectedRef = useRef(isConnected)
	// Does the fetched record hold anything the view does not already show? An
	// idle conversation that matches what is on screen should not pay for a
	// full transcript replacement and a `restore_conversation` re-upload on
	// every reconnect. A tracked or reported in-flight run always qualifies,
	// because its streaming bubble and rows move without a message-count
	// change. Otherwise compare the stored transcript to the on-screen one
	// (live-only and streaming rows have no stored counterpart).
	const reconnectSnapshotChanged = useCallback((data, id) => {
		const execution = data?.execution
		const previous = executionRevisionRef.current[id]
		if (execution && typeof execution.revision === 'number' && previous && typeof previous.revision === 'number') {
			const sameRun = !previous.run_id || !execution.run_id || previous.run_id === execution.run_id
			if (sameRun && execution.revision < previous.revision) return false
		}
		const liveInvocations = liveInvocationCount(latestMessagesRef.current, execution?.run_id)
		const storedInvocations = Array.isArray(execution?.invocations) ? execution.invocations.length : 0
		// Only a running snapshot can lag the view. A finished one carries no
		// rows to compare, and the stored transcript decides below.
		if (execution && !isTerminalRun(execution) && liveInvocations > storedInvocations) return false
		if (isRunActive(runsByConversationRef.current[id])) return true
		if (data.in_flight === true) return true
		// A canvas artifact is not a transcript row (isLiveOnlyRow is true for
		// it). Counting it here would make every reconnect after a canvas
		// write look like a longer transcript and resync forever. A document
		// this tab has not shown is still a real change: the frame that filled
		// the panel may have been missed while the socket was down. Compare
		// with what was shown, not the panel text, which a file view clears.
		const rawStored = Array.isArray(data.messages) ? data.messages : []
		const storedCanvas = latestCanvasArtifactContent(rawStored)
		// An active run's panel can be newer than the flushed artifact. Only
		// an idle conversation treats a different stored canvas as a change.
		const runActive = isRunActive(runsByConversationRef.current[id]) || data.in_flight === true
		if (!runActive && storedCanvas && storedCanvas !== (canvasContentRef.current || '') && !canvasSeen(seenCanvasRef.current, id, storedCanvas)) return true
		const stored = rawStored.filter(msg => !isCanvasArtifactMessage(msg))
		const current = latestMessagesRef.current.filter(m => !isLiveOnlyRow(m) && !m._streaming)
		if (stored.length !== current.length) return true
		const lastStored = stored[stored.length - 1]
		if (!lastStored) return false
		const lastCurrent = current[current.length - 1]
		return (lastStored.timestamp ?? null) !== (lastCurrent?.timestamp ?? null)
	}, [])
	useEffect(() => {
		const reconnected = hasConnectedRef.current && !wasConnectedRef.current && isConnected
		wasConnectedRef.current = isConnected
		if (isConnected) hasConnectedRef.current = true
		if (!reconnected || !config.features?.chat_history || saveMode !== 'server' || !activeConversationId) return
		let cancelled = false
		const id = activeConversationId
		const generation = reconnectResyncGenerationRef.current
		const controller = new AbortController()
		let retryTimer = null
		const wait = (ms) => new Promise(resolve => { retryTimer = setTimeout(resolve, ms) })
		const resync = async () => {
			for (let attempt = 0; attempt < RECORD_RETRY_ATTEMPTS && !cancelled; attempt++) {
				try {
					const data = await fetchConversationRecord(id, { signal: controller.signal })
					if (cancelled || reconnectResyncGenerationRef.current !== generation ||
						activeConversationIdRef.current !== id || data?.id !== id || data.error) return
					if (data.run_elsewhere === true) {
						// The run lives on another replica, so this record is the last
						// saved turn, not the live one. Replacing the view with it would
						// drop the prompt and rows on screen. Keep the view, mark the
						// run active and let the remote-run poll report its end.
						handleRunFrameRef.current?.({
							type: 'run_status',
							run: {
								run_id: data.run_id,
								conversation_id: id,
								status: data.run_status || 'running',
								detached: true,
							},
						})
						return
					}
					if (!reconnectSnapshotChanged(data, id)) return
					await loadSavedConversationRef.current(data, { origin: 'reconnect' })
					return
				} catch (error) {
					if (cancelled) return
					console.error('Could not resync conversation after reconnect:', error)
				}
				await wait(Math.min(RECORD_RETRY_BASE_MS * 2 ** attempt, RECORD_RETRY_MAX_MS))
			}
		}
		resync()
		return () => { cancelled = true; controller.abort(); if (retryTimer) clearTimeout(retryTimer) }
	}, [isConnected, config.features?.chat_history, saveMode, activeConversationId, reconnectSnapshotChanged])

	// A run another replica owns (issue #1219). This socket gets none of its
	// frames, so its end is learned by asking: while the tracker holds a
	// `detached` active run, re-send `list_runs` (naming the open conversation
	// and asking for its ended run) on an interval. The reply replaces the
	// tracker; a remote run that has ended is then terminal or absent.
	const hasRemoteRun = Object.values(runs.runsByConversation).some(r => isRunActive(r) && r.detached === true)
	const pollRemoteRuns = useCallback(async () => {
		// `watch_end` names the conversation whose ended run to keep, and the
		// server refuses it without one. The open conversation when it holds the
		// remote run, otherwise the conversation of a remote run this tab tracks;
		// with none, a plain list.
		const tracked = runsByConversationRef.current
		const isRemote = (conversationId) => (
			!!conversationId && isRunActive(tracked[conversationId]) && tracked[conversationId].detached === true
		)
		const open = activeConversationIdRef.current
		const watched = isRemote(open) ? open : Object.keys(tracked).find(isRemote)
		const sent = sendMessageRef.current?.(
			watched
				? { type: 'list_runs', conversation_id: watched, watch_end: true }
				: { type: 'list_runs', conversation_id: open || undefined },
		)
		// An unsent frame is a failed attempt: the hook backs off with jitter.
		if (!sent) throw new Error('list_runs not sent')
	}, [])
	usePollingWithBackoff(pollRemoteRuns, {
		normalInterval: REMOTE_RUN_POLL_MS,
		backoffBase: REMOTE_RUN_POLL_MS,
		maxBackoffDelay: LIVE_REFRESH_MAX_BACKOFF_MS,
		pauseWhenHidden: true,
		enabled: !!(isConnected && hasRemoteRun && config.features?.chat_history),
		deps: [],
	})

	// The remote run on screen ended: stop the running state, close tool rows
	// that never reported, and read the stored conversation. The saved turn can
	// lag the run's end on the replica that answers, so the read is retried.
	const remoteWatchRef = useRef(null)
	const remoteBaselineRef = useRef(null)
	const remoteBaselineLoadingRef = useRef(false)
	// The watch's waits and retries stop with the provider: nothing it started
	// may reload a view the user has left.
	const unmountedRef = useRef(false)
	const remoteTimersRef = useRef(new Set())
	useEffect(() => {
		const timers = remoteTimersRef.current
		unmountedRef.current = false
		return () => {
			unmountedRef.current = true
			timers.forEach(clearTimeout)
			timers.clear()
		}
	}, [])
	const waitRemote = useCallback((ms) => new Promise(resolve => {
		const timer = setTimeout(() => { remoteTimersRef.current.delete(timer); resolve() }, ms)
		remoteTimersRef.current.add(timer)
	}), [])
	useEffect(() => {
		const id = activeConversationId
		const run = id ? runs.runsByConversation[id] : null
		if (id && isRunActive(run) && run.detached === true) {
			const watching = remoteWatchRef.current
			if (!watching || watching.id !== id || watching.runId !== run.run_id) {
				remoteWatchRef.current = { id, runId: run.run_id }
				remoteBaselineRef.current = null
			}
			// What the store holds while the run is live: the turns before it. A
			// failed or too-late read is tried again on the next run-list reply,
			// so the guard below is not left without a baseline.
			if (remoteBaselineRef.current == null && !remoteBaselineLoadingRef.current) {
				remoteBaselineLoadingRef.current = true
				fetchConversationRecord(id).then(data => {
					// Only a response that still reports the run live predates its save.
					if (remoteWatchRef.current?.id === id && data?.id === id && data.run_elsewhere === true) {
						remoteBaselineRef.current = savedChatMark(data)
					}
				}).catch(() => {}).finally(() => { remoteBaselineLoadingRef.current = false })
			}
			return
		}
		// Still running, now tracked by this socket (it reconnected to the
		// owner): a handoff, not an end.
		if (id && isRunActive(run)) {
			remoteWatchRef.current = null
			return
		}
		const watched = remoteWatchRef.current
		if (!watched) return
		remoteWatchRef.current = null
		if (watched.id !== id) return
		// A terminal status for the watched run that arrived as this socket's
		// own `run_status` frame is handled by the frame handlers (including the
		// interrupted-run notice). Anything else in the slot -- nothing, or an
		// older finished run this tab still holds -- means the watched run left
		// the list, which is its end.
		if (run && run.run_id === watched.runId && run.detached !== true) return
		// The record of how it ended only counts when it is the watched run's.
		const endedRun = run && run.run_id === watched.runId ? run : null
		const baseline = remoteBaselineRef.current
		const hasNewTurn = (record) => {
			// No baseline (its read never answered): a record counts only when it
			// holds a turn the screen does not already show.
			const shown = new Set(latestMessagesRef.current.map(m => `${m.role}\u0000${m.content}`))
			return savedChatTurns(record).some(m => !shown.has(`${m.role}\u0000${m.content}`))
		}
		// Sending a turn bumps this; a read that predates it must not replace
		// the transcript the new turn is building.
		const generation = reconnectResyncGenerationRef.current
		const finish = async () => {
			cleanupStreamState()
			streamEnd()
			setIsThinking(false)
			setIsSynthesizing(false)
			setIsAgentRunning(false)
			mapMessages(prev => prev.map(m => (
				m.type === 'tool_call' && (m.status === 'calling' || m.status === 'in_progress')
					? { ...m, status: 'interrupted' }
					: m
			)))
			// The same notice a run's own socket shows for a fenced run, else a
			// plain one for any other failure; a stop by the user needs none.
			if (endedRun && endedRun.status === 'failed') {
				addMessage({
					role: 'system',
					content: interruptedRunNotice(endedRun)
						|| 'This response was interrupted before it finished. Send your message again to retry.',
					type: 'warning',
					timestamp: new Date().toISOString(),
				})
			}
			// A stopped or failed run reports its status before the owner has
			// written the interrupted turn; give that save time to land, as the
			// joined-run reload does.
			// A completed run can also be reported before its save is readable
			// on the replica that answers, so every end waits.
			await waitRemote(RUN_END_RELOAD_GRACE_MS)
			// The finish stays pending until the record loads: rounds of reads, each
			// round backed off further, so a store outage that outlasts one round is
			// still covered once the store is back (bounded, and stopped by unmount, a
			// newer turn or leaving the conversation).
			for (let round = 0; round < RECORD_RETRY_ROUNDS; round++) {
				for (let attempt = 0; attempt < RECORD_RETRY_ATTEMPTS; attempt++) {
					if (unmountedRef.current) return
					try {
						const data = await fetchConversationRecord(id)
						if (unmountedRef.current || reconnectResyncGenerationRef.current !== generation ||
							activeConversationIdRef.current !== id || data?.id !== id || data.error) return
						// A newer turn already holds the conversation: its own tracking
						// takes over, and this record is not the final one.
						if (data.in_flight === true) return
						if (data.run_elsewhere === true) {
							// A different run: its own tracking takes over. The same run
							// still reported live: the shared record has not caught up with
							// the end yet, so ask again.
							if (!watched.runId || data.run_id !== watched.runId) {
								handleRunFrameRef.current?.({
									type: 'run_status',
									run: {
										run_id: data.run_id,
										conversation_id: id,
										status: data.run_status || 'running',
										detached: true,
									},
								})
								return
							}
							throw new Error('run still reported live')
						}
						// The record must hold the run's own save. One that still has only
						// the turns from before the run is the store lagging the end.
						if (baseline != null ? !savedChatChanged(data, baseline) : !hasNewTurn(data)) {
							throw new Error('record predates the run save')
						}
						// This is now the newest read: an older reconnect read still in
						// the air must not replace it with an earlier turn.
						reconnectResyncGenerationRef.current += 1
						await loadSavedConversationRef.current(data, { origin: 'reconnect' })
						return
					} catch (error) {
						console.error('Could not load conversation after its run ended:', error)
					}
					await waitRemote(Math.min(RECORD_RETRY_BASE_MS * 2 ** attempt, RECORD_RETRY_MAX_MS))
				}
				await waitRemote(Math.min(RECORD_ROUND_BASE_MS * 2 ** round, RECORD_ROUND_MAX_MS))
				if (unmountedRef.current || reconnectResyncGenerationRef.current !== generation ||
					activeConversationIdRef.current !== id) return
			}
			// Gave up without the final record. The run state was already cleared,
			// so ask the server again: a run still live is tracked again, and one
			// that ended is reported as ended, instead of being forgotten until a
			// manual reload.
			if (!unmountedRef.current && reconnectResyncGenerationRef.current === generation &&
				activeConversationIdRef.current === id) {
				sendMessageRef.current?.({ type: 'list_runs', conversation_id: id, watch_end: true })
			}
		}
		finish()
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [runs.runsByConversation, activeConversationId, waitRemote])

	const refreshJoinedConversation = useCallback((conversationData, { live = false } = {}) => {
		if (!conversationData || !conversationData.messages) return false
		// Only ever reconcile against the transcript actually on screen. The
		// current caller checks this before it calls, but this is exported on the
		// context: without the guard a second caller could splice one
		// conversation's rows into another's view.
		if (conversationData.id !== activeConversationIdRef.current) return false
		// The fetched record is itself mid-run: another run is writing into this
		// conversation (a second turn started here while the first was settling),
		// so what came back is a snapshot, not the final transcript. Appending it
		// and returning would discharge the obligation against a moving target and
		// the new run's answer would never reach the view. Append what it does
		// have -- the reader keeps their place -- but re-arm the obligation so the
		// run-end path refreshes again when this run finishes.
		const stillInFlight = conversationData.in_flight === true
		// A live pass is the periodic mid-run reconcile, not the run-end
		// reconcile: it must not spend the bounded re-arm budget (whose whole
		// purpose is to stop an *untracked* run from turning the refresh into an
		// open-ended poll) nor claim the run-end obligation, which the load-time
		// path already armed and the run-end effect is watching.
		if (!live && stillInFlight && !canRearmJoinedRun(conversationData.id)) return false
		// Metadata is spread first: it is stored data, and a stray `role`,
		// `content` or `type` in it must not decide how an appended row renders.
		// Canvas artifacts are not transcript rows. Leaving them in this list
		// makes alignment fail against a view that correctly hides them, and
		// the next poll would full-reload. The panel is filled from the
		// unfiltered record after the freshness check below.
		const stored = conversationData.messages
			.filter(msg => !isCanvasArtifactMessage(msg))
			.map(msg => ({
				...withoutInternalFlags(msg.metadata),
				role: msg.role,
				content: msg.content || '',
				timestamp: msg.timestamp,
				type: msg.message_type || 'chat',
			}))
		// Re-seed the backend session from the store. It was seeded from the
		// run's snapshot when the view was opened and does not have the run's
		// final turn, so the next message here would lose that context.
		// Display-only rows (persisted tool_call messages, issue #684, and
		// agent_intermediate narration, issue #957) are excluded, exactly as in
		// loadSavedConversation: a bare role:'tool' row replays as an orphan tool
		// message and a narration row as a second assistant turn, either of which
		// breaks strict alternation in the re-seeded session.
		const restoreContext = () => {
			if (!sendMessage) return
			// A still-running record is a snapshot the run is about to extend, and
			// the refresh that follows its end re-seeds from the final transcript
			// anyway. Seeding from the snapshot now would only be undone.
			if (stillInFlight) return
			sendMessage({
				type: 'restore_conversation',
				conversation_id: conversationData.id,
				messages: messagesForRestore(conversationData.messages),
				compliance_level_filter: activeComplianceFilter ?? null,
			})
		}
		// Live-only rows and agent-loop answers have no stored counterpart;
		// aligning past them keeps the match alive. So does any open streaming
		// bubble. The replay placeholder (issue #957) is one: opening a
		// conversation while its run executes seeds a bubble -- half-streamed, or
		// empty between steps -- that `isLiveOnlyRow` does not skip. But
		// `_replayed` is not enough to find them: STREAM_TOKEN clears it on the
		// first live token (useMessages.js), so a bubble this tab is genuinely
		// streaming into looks like an ordinary assistant row holding a partial
		// answer. Compared against the stored finished answer it would never
		// match, and the refresh would refuse -- the full reload and scroll jump
		// this exists to remove. Every `_streaming` row is transient by
		// construction: the stored rows supersede it, so it is settled with the
		// append rather than matched.
		let viewMessages = latestMessagesRef.current
		const execution = conversationData.execution
		if (execution && typeof execution.revision === 'number') {
			const reconciled = reconcileExecution(
				viewMessages, execution, executionRevisionRef.current[conversationData.id],
			)
			if (reconciled === null) {
				// A stale replica answered. Keep the view, and keep polling: the
				// next answer may be current.
				if (stillInFlight && !live) rearmJoinedRun(conversationData.id)
				return true
			}
			if (reconciled !== viewMessages) {
				mapMessages(() => reconciled)
				viewMessages = reconciled
			}
			// A question answered in another tab never settles here by frame.
			setElicitationQueue(queue => reconcileElicitations(queue, execution))
			executionRevisionRef.current[conversationData.id] = {
				revision: execution.revision,
				run_id: execution.run_id || null,
			}
		}
		// The joined tab never received the owning socket's canvas frames.
		// Refill the panel from the stored artifact even when the transcript
		// alignment below refuses, and only when there is text to show so an
		// idle poll does not clear a document the user is looking at.
		// This stays after the execution-revision check: a delayed snapshot
		// from an older replica must not replace a newer document, and
		// reconcileExecution does not undo a panel write.
		// An in-flight poll must not replace a document already on screen.
		// That write closes the files panel, and the stored row can be older
		// than what this tab is showing. An empty panel still takes the
		// stored document. A document this tab already showed is left alone,
		// so a file view that cleared the panel is not replaced by it.
		// Every stored document the joined tab has not seen joins the canvas
		// history; one it already holds is left alone (issue #1297). An
		// in-flight snapshot is behind the live stream, so what it adds is
		// filed as older and does not take the view from newer live output.
		mergeCanvasDocumentsRef.current?.(canvasDocumentEntries(conversationData.messages), { older: stillInFlight })
		const restoredCanvas = latestCanvasArtifactContent(conversationData.messages)
		const panelNow = canvasContentRef.current || ''
		if (restoredCanvas && restoredCanvas !== panelNow && !canvasSeen(seenCanvasRef.current, conversationData.id, restoredCanvas) && !(stillInFlight && panelNow)) {
			noteCanvasSeen(seenCanvasRef.current, conversationData.id, restoredCanvas, { applied: true })
			setCanvasContentRef.current(restoredCanvas)
		}
		const current = viewMessages.filter(m => !isLiveOnlyRow(m) && !m._streaming)

		// Walk both lists together; everything must line up one-to-one or the
		// refresh refuses. The rule itself lives in utils/transcriptAlignment so
		// the vitest suite and the Python mirror can be driven from one shared
		// case table instead of each restating it.
		const storedIdx = alignTranscript(current, stored)
		if (storedIdx === null) return false

		// This reconcile is the transcript-replacement path: any reconnect
		// snapshot still in the air was fetched before these rows and must not
		// overwrite them (nor the live bubble updated below). Bumping here, not
		// only on a send, covers the rows the run-end refresh and the live poll
		// commit while a reconnect fetch is outstanding.
		reconnectResyncGenerationRef.current += 1

		// A live pass keeps the open bubble showing the segment the run is
		// streaming now, or the marker-only seed while it is between segments.
		// A segment that has closed empties its bubble into a seed that is
		// already past its notice (useMessages.js, issue #1193): the run being
		// in flight is not the same as this answer segment being incomplete.
		// It runs only here -- after the active-conversation guard above and a
		// successful alignment -- because a stale poll that resolves after the
		// user switched conversations (or a diverged record) must not touch the
		// view. Skipping the dispatch when the text has not moved keeps an idle
		// poll from rebuilding the message list on every tick.
		//
		// Only ever *update* an existing placeholder, never create one: the
		// poll is gated on a placeholder, so a live pass that finds none means
		// the view moved on while this response was in the air -- the run-end
		// reload settled the transcript, say. Creating a bubble then would
		// strand an "in progress" fragment nothing clears, because the run
		// whose segment this text belongs to has already ended. `findLast`
		// targets the same row the reducer's replace branch does.
		if (live) {
			const placeholder = latestMessagesRef.current.findLast(m => m._streaming && m._replayed)
			const segment = conversationData.streaming_text || ''
			if (placeholder && placeholder.content !== segment) {
				streamToken(segment, true)
			}
		}

		// The store had nothing beyond what the view already shows.
		if (storedIdx >= stored.length) {
			// Nothing to append. An open bubble is NOT settled here: with no
			// stored rows to supersede it, dropping it would throw away tokens
			// already received for a run that has just started writing. It is
			// settled by the refresh that follows that run's end, which will have
			// rows to put in its place. Dispatching nothing also keeps every row
			// identity intact, so React does not remount the expanded tool rows
			// and scroll anchor this refresh exists to preserve.
			restoreContext()
			if (stillInFlight && !live) rearmJoinedRun(conversationData.id)
			return true
		}

		// The view ran out first: whatever the store still holds from here on
		// is what the view is missing -- the run's output that reached the
		// transcript it was streaming into, not this one. Mark the appended
		// tail so the message list treats it as a refresh rather than a new
		// answer: ChatArea must not force the scroll to the bottom over a user
		// who is scrolled up reading.
		const missing = stored.slice(storedIdx)
		const appended = missing.map((msg, i) => (
			i === missing.length - 1 ? { ...msg, _transcriptRefresh: true } : msg
		))
		// One dispatch: the tail lands and any open bubble is settled together,
		// so the list never renders a half-written answer beside the whole one.
		// A still-running record keeps its bubble -- the run is genuinely
		// mid-answer -- but after the appended rows, not above them.
		refreshAppend(appended, stillInFlight)
		restoreContext()
		if (stillInFlight && !live) rearmJoinedRun(conversationData.id)
		return true
	}, [sendMessage, refreshAppend, rearmJoinedRun, canRearmJoinedRun, streamToken, activeComplianceFilter, mapMessages])

	// Mid-run refresh for a conversation this tab joined (issue: parallel-run
	// tool-call visibility). A joined view holds the snapshot the run had when
	// it was opened and receives none of the frames the run goes on to emit --
	// they stay bound to the socket that started it -- so a tool call that
	// lands afterwards (the `atlas_sleep` next to the `basic_fns_bash` already
	// on screen) is invisible until the run ends and the final reload runs.
	// Poll the run's live record and append what has appeared since, using the
	// same reconciliation the run-end reload uses, so rows already on screen
	// keep their identity and the reader's scroll position stands.
	//
	// Gated on the replay placeholder: only a joined view has one. The tab that
	// owns the stream receives these rows live over the socket, so polling
	// there would only race the frames it is already applying.
	const liveJoinedConversationId = (
		config.features?.chat_history &&
		saveMode === 'server' &&
		activeConversationId &&
		isRunActive(runs.runsByConversation[activeConversationId]) &&
		messages.some(m => m._streaming && m._replayed)
	) ? activeConversationId : null

	const fetchLiveJoinedConversation = useCallback(async () => {
		if (!liveJoinedConversationId) return
		// The shared helper carries the hang guard and throws on a non-OK
		// response, so usePollingWithBackoff backs off on a flaky server rather
		// than hammering it every interval.
		const data = await fetchConversationRecord(liveJoinedConversationId)
		// The run settled between polls: the run-end path owns the final
		// transcript, and applying a stored record here could discharge the
		// obligation early.
		if (!data || data.error || data.in_flight !== true) return
		// A response can resolve after the view moved on -- the user switched
		// conversations or started a new chat. `usePollingWithBackoff` clears
		// only its timer when polling is disabled, not the in-flight request,
		// so re-check here before anything below touches state. The reconcile
		// below makes the same check; this keeps even a stale read from being
		// applied, and keeps the bubble inside that guard.
		if (activeConversationIdRef.current !== liveJoinedConversationId) return
		// The run can also settle between the fetch and this response without
		// the view changing: the tracker already holds the terminal status the
		// run-end path is working from, and the record in hand is the run's
		// session as it stood at fetch time -- a snapshot, not the final
		// transcript. Leave the view to that path.
		if (!isRunActive(runsByConversationRef.current[liveJoinedConversationId])) return
		// The reconcile is idempotent when the record has not moved: the
		// alignment matches, there is no tail to append, and the bubble is
		// already on the segment. It is left to run every pass because a cheap
		// signature cannot see an in-place row change (a tool row gaining its
		// result, say) and would defer it until the next row or segment.
		refreshJoinedConversation(data, { live: true })
	}, [liveJoinedConversationId, refreshJoinedConversation])

	usePollingWithBackoff(fetchLiveJoinedConversation, {
		normalInterval: LIVE_REFRESH_INTERVAL_MS,
		// A failing server must not be retried faster than the healthy
		// cadence: the hook's 1s default backoff base would poll a 503 every
		// second against a 3s healthy interval.
		backoffBase: LIVE_REFRESH_INTERVAL_MS,
		// A temporary outage recovers within the conversation, not after the
		// hook's 5-minute default.
		maxBackoffDelay: LIVE_REFRESH_MAX_BACKOFF_MS,
		// A hidden tab gains nothing from these rows; stop downloading the
		// run's session until it is shown again.
		pauseWhenHidden: true,
		enabled: !!liveJoinedConversationId,
		deps: [liveJoinedConversationId],
	})

	// Undo's restore. Two shapes, because the backend cannot re-seed a
	// conversation it has never stored:
	//
	//   - With a real conversation id, go through loadSavedConversation, which
	//     sends restore_conversation. The server reloads the conversation from
	//     its repository (the canonical, non-forgeable copy) into the session
	//     history, so the next turn has the full prior context.
	//   - Without one -- incognito, the default mode, where the conversation
	//     exists only in this tab -- there is nothing on the server to restore
	//     from, and the session was already reset. Put the transcript back
	//     locally and say plainly in the timeline that the assistant no longer
	//     has the earlier messages, rather than letting Undo look like a full
	//     recovery when it is not.
	const restoreUndoSnapshot = useCallback((snapshot) => {
		if (snapshot.id) {
			return loadSavedConversation({
				id: snapshot.id,
				messages: snapshot.messages,
				metadata: snapshot.metadata,
			})
		}

		resetMessages()
		setIsWelcomeVisible(false)
		const restored = snapshot.messages.map(msg => ({
			role: msg.role,
			content: msg.content || '',
			timestamp: msg.timestamp,
			type: msg.message_type || 'chat',
			...(msg.metadata || {}),
		}))
		if (restored.length > 0) bulkAdd(restored)
		// Restore the classification for the recovered view (issue #1044). This
		// no-id path is a local, display-only recovery -- no server history is
		// implied -- but the conversation was begun under a level, so its record
		// is restored and the header stays locked to it rather than showing an
		// empty, selectable state beside a classified transcript.
		const recovered = classificationOf({ metadata: snapshot.metadata || {} })
		conversationClassificationRef.current = (recovered.state === 'classified' || recovered.state === 'unclassified')
			? { recorded: true, level: recovered.level }
			: { recorded: false, invalid: recovered.state === 'invalid' }
		setActiveConversationClassification(recovered)
		if (complianceEnabled && (recovered.state === 'classified' || recovered.state === 'unclassified')) {
			noteLocalContextChangeRef.current(['compliance_level_filter'])
			selections.setComplianceLevelFilter(recovered.level)
		}
		// Message.jsx renders an unrecognised system subtype from `content`, not
		// `text` -- set both so the row is actually visible. A note nobody can
		// read is worse than no note: it would leave Undo looking like a full
		// recovery, which is the thing this row exists to prevent.
		const undoNote = typeof snapshot.note === 'string' && snapshot.note
			? snapshot.note
			: 'Restored the previous messages. This conversation is not saved anywhere, so the assistant does not have them in context -- re-state anything it needs.'
		addMessage({
			role: 'system',
			type: 'system',
			subtype: 'info',
			content: undoNote,
			text: undoNote,
			meta: {},
			timestamp: new Date().toISOString(),
			id: `system_${Date.now()}_${generateSecureRandomString()}`,
		})
		return Promise.resolve()
	}, [loadSavedConversation, resetMessages, bulkAdd, addMessage, complianceEnabled, selections])

	restoreUndoSnapshotRef.current = restoreUndoSnapshot

	// Issue #1266: signing in again is a full-page navigation. Keep the open
	// conversation in this tab's sessionStorage just before it, for this user
	// only (see reauthConversationSnapshot.js).
	const reauthUserRef = useRef(config.user)
	reauthUserRef.current = config.user
	// The user this page was loaded for is the identity baseline: a later
	// probe naming someone else reloads the page (see authRecovery).
	useEffect(() => {
		// Only a server-reported user: 'Unknown' and 'Unauthenticated' are the
		// hook's placeholders before (or instead of) a config response.
		if (config.user && config.user !== 'Unknown' && config.user !== 'Unauthenticated') {
			authRecovery.setBaselineUser?.(config.user)
		}
	}, [config.user])
	const reauthSaveModeRef = useRef(saveMode)
	reauthSaveModeRef.current = saveMode
	useEffect(() => authRecovery.onBeforeReauth(() => {
		if (!latestMessagesRef.current?.length || !buildViewSnapshotRef.current) return
		const kept = saveReauthSnapshot({
			...buildViewSnapshotRef.current(),
			// Only a server-saved conversation can be reopened by id: in the
			// other modes the id has no record behind it and a restore by id
			// would be refused, leaving the navigation unconfirmed.
			serverStored: reauthSaveModeRef.current === 'server' && !!activeConversationIdRef.current,
		}, reauthUserRef.current)
		// Storage full or disabled: the sign-in still goes ahead, but say so,
		// since the banner told the user the conversation would be kept.
		if (!kept) console.warn('[auth] Could not keep the open conversation in this tab before signing in again (storage full or unavailable); it will not be restored.')
	}), [])

	// ...and put it back once the tab returns signed in. The identity is the
	// server's answer to the session probe, not the cached config, so a
	// different person signing in on the same tab never sees it. Retried each
	// time the socket (re)connects, so a probe that failed right after the
	// sign-in does not lose the conversation; a conversation the user started
	// in the meantime wins, and the stored copy is dropped.
	const reauthRestoreBusyRef = useRef(false)
	const restoreAfterReauth = useCallback(async () => {
		if (reauthRestoreBusyRef.current || !hasReauthSnapshot()) return
		if (latestMessagesRef.current.length > 0) {
			discardReauthSnapshot()
			return
		}
		reauthRestoreBusyRef.current = true
		try {
			const { result, user } = await authRecovery.probe()
			if (result !== PROBE_OK || !user) return
			// Read without removing: the stored copy is dropped only once the
			// conversation is back on screen, so a restore that fails part-way
			// is retried on the next (re)connect instead of losing it.
			const snapshot = peekReauthSnapshot(user)
			if (!snapshot) return
			if (latestMessagesRef.current.length > 0) {
				discardReauthSnapshot()
				return
			}
			if (snapshot.serverStored && snapshot.id) {
				// A run may have finished while the user was signing in: open
				// the server's current copy, as the sidebar would. Bounded, so a
				// stalled response cannot hold the restore (and its busy flag)
				// for the life of the tab.
				const level = snapshot.metadata?.data_classification
				const query = typeof level === 'string' ? `?${new URLSearchParams({ compliance_level: level })}` : ''
				const controller = new AbortController()
				const timer = setTimeout(() => controller.abort(), REAUTH_RESTORE_FETCH_TIMEOUT_MS)
				try {
					const res = await fetch(`/api/conversations/${encodeURIComponent(snapshot.id)}${query}`, { signal: controller.signal })
					if (res.ok) {
						const fullConv = await res.json()
						// Only a record that actually holds the conversation replaces
						// the kept copy; an empty or blank one falls back to it.
						const usable = Array.isArray(fullConv?.messages) && fullConv.messages.some(
							(m) => typeof m?.content === 'string' ? m.content.trim() !== '' : m?.content != null
						)
						if (!usable) throw new Error('the saved record holds no messages')
						// ...and only one that holds every turn the kept copy has. The
						// turn that met the expired login may never have been saved;
						// reopening the record would then drop the only copy of it.
						if (!serverRecordCoversSnapshot(fullConv, snapshot.messages)) {
							throw new Error('the saved record is missing turns the tab still has')
						}
						// Awaited: the stored copy goes only once the reopen has
						// actually succeeded. A reopen that fails falls back to it.
						if (latestMessagesRef.current.length === 0) await loadSavedConversationRef.current(fullConv)
						discardReauthSnapshot()
						return
					}
				} catch (error) {
					// Fall back to the copy kept in the tab.
					console.warn('[auth] Could not reopen the saved conversation after sign-in; showing the copy kept in the tab:', error)
				} finally {
					clearTimeout(timer)
				}
			}
			if (latestMessagesRef.current.length > 0) {
				discardReauthSnapshot()
				return
			}
			const restore = restoreUndoSnapshotRef.current
			if (!restore) return
			// Everything that was not reopened from the server comes back
			// display-only. Without a fetched record there is no proof the id
			// exists (the save mode may have been switched to server after the
			// conversation started), and a restore by an unknown id is refused,
			// leaving navigation out of sync.
			await Promise.resolve(restore({
				...snapshot,
				id: null,
				// The default note says the conversation is not saved anywhere,
				// which is wrong for one the server holds (a shorter copy of).
				...(snapshot.serverStored ? { note: REAUTH_DISPLAY_ONLY_NOTE } : {}),
			}))
			if (snapshot.canvasContent) files.setCanvasContent(snapshot.canvasContent)
			discardReauthSnapshot()
		} catch (error) {
			console.error('[auth] Could not restore the conversation after sign-in; will retry on reconnect:', error)
		} finally {
			reauthRestoreBusyRef.current = false
		}
	// Stable on purpose: it probes, so it must run on (re)connect only, never
	// on every render.
	// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [])
	useEffect(() => {
		restoreAfterReauth()
	}, [isConnected, restoreAfterReauth])

	// Ask the backend for the file by name and let it answer. The name a chat
	// or canvas download control carries is the one the tool advertised, while
	// the session file list is keyed by the sanitized name storage assigned --
	// so a client-side "is it in sessionFiles?" guard silently swallowed every
	// download of a file whose name storage had to rewrite. The backend matches
	// the two names and reports a real miss, which the handler surfaces.
	// `s3Key` is optional: a control that knows which stored file it stands for
	// passes it, and the backend answers by key. Two files can carry names that
	// reduce to the same stored name, so a row that has the key must not have
	// its bytes chosen by name matching.
	const downloadFile = useCallback((filename, s3Key) => {
		if (!filename && !s3Key) return
		// Name the conversation (and its run, when one is live). The backend
		// searches the connection session first and then this user's run
		// sessions newest-first, so an unaddressed frame could answer from a
		// different parallel conversation that produced a file of the same
		// name; naming the conversation puts its own session at the front.
		const run = runs.getRun(activeConversationId)
		sendMessage({
			type: 'download_file',
			filename,
			s3_key: s3Key || undefined,
			user: config.user,
			conversation_id: activeConversationId || undefined,
			run_id: run?.run_id || undefined,
		})
	}, [sendMessage, config.user, runs, activeConversationId])

		// Agent controls
		// Stop addresses one run (issue #884). Naming the conversation -- and the
		// run id when we have one -- is what keeps stopping conversation A from
		// stopping whatever is running in B.
		const clearAgentQuestion = agent.setAgentPendingQuestion
		const stopAgent = useCallback(() => {
			// Hide the Stop button immediately; the backend stop is best-effort and
			// the terminal agent_completion event will also clear this. A question
			// the stopped run asked goes with it, or the waiting row and Stop
			// would stay up with nothing left to answer.
			if (sendMessage) {
				const run = runs.getRun(activeConversationId)
				const sent = sendMessage({
					type: 'agent_control',
					action: 'stop',
					conversation_id: activeConversationId || undefined,
					run_id: run?.run_id || undefined,
				})
				// A dropped Stop leaves the run going on the server (issue #1223):
				// keep the Stop control up so it can be pressed again.
				if (sent !== true) {
					toast.error('Stop was not sent: not connected. Press Stop again once the connection is back.')
					return
				}
			}
			setIsAgentRunning(false)
			clearAgentQuestion(null)
		}, [sendMessage, runs, activeConversationId, clearAgentQuestion, toast])

		// Stop non-agent streaming
		const stopStreaming = useCallback(() => {
			if (sendMessage) {
				const run = runs.getRun(activeConversationId)
				const sent = sendMessage({
					type: 'stop_streaming',
					conversation_id: activeConversationId || undefined,
					run_id: run?.run_id || undefined,
				})
				if (sent !== true) {
					toast.error('Stop was not sent: not connected. Press Stop again once the connection is back.')
					return
				}
			}
			cleanupStreamState()
			streamEnd()
			setIsThinking(false)
			clearPendingCompaction()
		}, [sendMessage, streamEnd, runs, activeConversationId, clearPendingCompaction, toast])

			const answerAgentQuestion = useCallback((content) => {
			if (!content || !content.trim()) return false
				// Show immediately in UI. _agentInput marks this as an agent-loop
				// answer: the backend consumes it inside the transient agent loop and
				// never appends it to ConversationHistory, so it must NOT count toward
				// the rewind ordinal (see utils/userMessageOrdinal). #142
				// Send first: an answer that never reached the server must not
				// look delivered, and the question stays open for a retry.
				if (!sendMessage || sendMessage({ type: 'agent_user_input', content }) !== true) {
					toast.error('Your answer was not sent: not connected. Try again once the connection is back.')
					return false
				}
				addMessage({ role: 'user', content, timestamp: new Date().toISOString(), _agentInput: true })
				return true
			}, [sendMessage, addMessage, toast])

	const deleteFile = useCallback((filename) => {
		if (!confirm(`Delete ${filename}?`)) return
		files.setSessionFiles(prev => {
			const newFiles = prev.files.filter(f => f.filename !== filename)
			const categories = {}
			Object.keys(prev.categories).forEach(cat => { categories[cat] = newFiles.filter(f => f.type === cat) })
			return { total_files: newFiles.length, files: newFiles, categories }
		})
	}, [files])

	const openTranscriptInTab = useCallback((asText) => {
		if (!messages.length) { alert('No chat history to open'); return }
		const ragEnabled = config.features?.rag
		const ragSourcesDisplay = ragEnabled
			? ([...selectedDataSources].join(', ') || 'None selected')
			: 'None (RAG disabled)'

		const promptInfoByKey = buildPromptInfoByKey(config.prompts, userPrompts.prompts, personas.personas)
		const activePromptInfo = resolvePromptInfo(selections.activePromptKey, promptInfoByKey)
		const exportConversation = buildExportConversation(messages, promptInfoByKey)

		if (asText) {
			let promptLine
			if (activePromptInfo) {
				const serverPart = activePromptInfo.server ? ` (from ${activePromptInfo.server})` : ''
				const descPart = activePromptInfo.description ? ` — ${activePromptInfo.description}` : ''
				const previewPart = activePromptInfo.preview ? `\nPrompt preview:\n${activePromptInfo.preview}` : ''
				promptLine = `Active Custom Prompt: ${activePromptInfo.name}${serverPart}${descPart}${previewPart}\n`
			} else {
				promptLine = 'Active Custom Prompt: Default\n'
			}
			let text = `Chat Export - ${config.appName}\nDate: ${new Date().toLocaleString()}\nUser: ${config.user}\nModel: ${currentModel}\nSelected Tools: ${[...selectedTools].join(', ') || 'None'}\nSelected RAG Sources: ${ragSourcesDisplay}\nAgent Mode: ${agent.agentModeEnabled ? 'Enabled' : 'Disabled'}\n${promptLine}\n${'='.repeat(50)}\n\n`
			exportConversation.forEach(m => {
				// The document is the CANVAS CONTENT footer below, not a
				// "SYSTEM: Canvas artifact" line that hides the script.
				if (isCanvasArtifactMessage(m)) return
				const toolBlock = formatToolCallForText(m)
				if (toolBlock) {
					text += `${toolBlock}\n\n`
				} else {
					text += `${m.role.toUpperCase()}:\n${m.content}\n\n`
				}
			})
			// A file view clears the panel; the saved artifact still holds the document.
			const exportCanvas = files.canvasContent || latestCanvasArtifactContent(messages)
			if (exportCanvas) text += `${'='.repeat(50)}\nCANVAS CONTENT:\n${exportCanvas}\n`
			const blob = new Blob([text], { type: 'text/plain' })
			const ts = new Date().toISOString().replace(/[:.]/g,'-').slice(0,19)
			openBlobInNewTab(blob, `chat-export-${ts}.txt`)
		} else {
			const data = {
				metadata: {
					exportDate: new Date().toISOString(),
					appName: config.appName,
					user: config.user,
					model: currentModel,
					selectedTools: [...selectedTools],
					activePrompt: activePromptInfo,
					ragEnabled: ragEnabled,
					selectedRagSources: ragEnabled ? [...selectedDataSources] : null,
					agentModeEnabled: agent.agentModeEnabled,
					agentMaxSteps: agent.agentMaxSteps,
					messageCount: messages.length,
					exportVersion: '1.3'
				},
				conversation: exportConversation,
				canvasContent: files.canvasContent || latestCanvasArtifactContent(messages) || null
			}
			const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })
			const ts = new Date().toISOString().replace(/[:.]/g,'-').slice(0,19)
			openBlobInNewTab(blob, `chat-export-${ts}.json`)
		}
	}, [messages, config.appName, config.user, config.features, config.prompts, currentModel, selectedTools, selectedDataSources, agent.agentModeEnabled, agent.agentMaxSteps, selections.activePromptKey, files.canvasContent, userPrompts.prompts, personas.personas])

	const openChat = useCallback(() => openTranscriptInTab(false), [openTranscriptInTab])
	const openChatAsText = useCallback(() => openTranscriptInTab(true), [openTranscriptInTab])

	// Keep every selection inside the active compliance filter, with the same
	// membership rule as the pickers (utils/complianceAccess): a level keeps
	// everything its panels still show (resources listing it) and drops
	// everything they hide, untagged resources included -- a hidden selection
	// cannot be seen or deselected in its panel, yet would still be used.
	// Runs on a level switch and also on load (a persisted filter meeting
	// persisted selections), after a workspace restore, and whenever the
	// config changes a resource's level. Keys that cannot be placed yet
	// (config still loading) are left alone; the send path holds them back.
	const { removeTools: pruneTools, removePrompts: prunePrompts, removeDataSources: pruneDataSources } = selections
	const { models: configModels, setCurrentModel: configSetCurrentModel } = config
	useEffect(() => {
		if (!activeComplianceFilter || !complianceLevelsReady(complianceLevels, activeComplianceFilter)) return
		const excluded = (keys, levelOf) =>
			keysExcludedByCompliance(keys, complianceLevels, activeComplianceFilter, levelOf)
		pruneTools(excluded(selectedTools, mcpKeyLevel(config.tools)))
		prunePrompts(excluded(selectedPrompts, mcpKeyLevel(config.prompts)))
		pruneDataSources(excluded(selectedDataSources, ragKeyLevel))

		// The active prompt: an MCP prompt the level hides, or a persona it
		// hides (the server refuses to resolve one, so keeping it selected
		// would silently run the default prompt).
		if (activePromptKey && !isUserPromptKey(activePromptKey) && !isLibraryPromptKey(activePromptKey) && !isLibraryDraftKey(activePromptKey)) {
			if (isPersonaKey(activePromptKey)) {
				const persona = personas.personas.find(p => p.id === personaIdFromKey(activePromptKey))
				const allowed = level => isComplianceAccessible(complianceLevels, activeComplianceFilter, level)
				if (!personaSurvivesComplianceFilter(persona, activeComplianceFilter, allowed)) clearActivePrompt()
			} else if (excluded([activePromptKey], mcpKeyLevel(config.prompts)).length > 0) {
				clearActivePrompt()
			}
		}

		// The model: move to one the level allows. With none available it stays
		// selected, flagged in the picker, and the send path refuses the turn.
		if (!isModelComplianceAccessible(configModels, complianceLevels, activeComplianceFilter, currentModel)) {
			const replacement = firstCompliantModel(configModels, complianceLevels, activeComplianceFilter)
			if (replacement) {
				configSetCurrentModel(replacement)
				const levelLabel = complianceDisplayName(complianceLevels, activeComplianceFilter) || activeComplianceFilter
				toast.info(`Switched model to ${replacement} for the ${levelLabel} security level`)
			}
		}
	}, [activeComplianceFilter, complianceLevels, config.tools, config.prompts, selectedTools, selectedPrompts, selectedDataSources, mcpKeyLevel, ragKeyLevel, pruneTools, prunePrompts, pruneDataSources, activePromptKey, personas.personas, clearActivePrompt, configModels, configSetCurrentModel, currentModel, toast])


	// Flatten ragServers into a single list of data source objects for easier consumption
	const ragSources = config.ragServers.flatMap(server =>
		server.sources.map(source => ({
			...source,
			serverName: server.server,
			serverDisplayName: server.displayName,
			serverComplianceLevel: server.complianceLevel,
			serverClassifications: classificationsOf(server),
		}))
	)

	// ensureSession: ensures a session exists, returns sessionId once ready
	const ensureSession = useCallback(() => {
		return new Promise((resolve) => {
			if (sessionId) {
				resolve(sessionId)
				return
			}

			// Create a temporary session ID for frontend tracking
			const tempSessionId = `session_${Date.now()}_${generateSecureRandomString()}`
			setSessionId(tempSessionId)

			// Send reset_session to create a new session on backend
			sendMessage({ type: 'reset_session', user: config.user })

			// For now, resolve immediately since backend handles session creation
			// In a more robust implementation, we'd wait for session confirmation
			resolve(tempSessionId)
		})
	}, [sessionId, sendMessage, config.user])

	// Local autosave keys off message count. An in-place canvas update does
	// not change that count, so the display sequence is part of the
	// dependency list and a local save still picks up the shown document.
	const localCanvasSaveKey = (messages || []).reduce((key, m) => (
		m && m.type === 'canvas_artifact' ? `${key}|${m.canvas_seq || 0}:${m.status || ''}` : key
	), '')

	// Auto-save to browser IndexedDB when saveMode is 'local'
	useEffect(() => {
		if (saveMode !== 'local') return
		// An unreadable local record (issue #1042) cannot be continued, and
		// rewriting it would drop the record and turn it into a legacy one.
		if (conversationClassificationRef.current?.invalid) return
		// Local records belong to the signed-in user (issue #1050); with no
		// one known yet there is no owner to save under.
		const owner = config.user
		if (!isKnownUser(owner)) return
		// A local conversation belongs to the account that opened it: after an
		// account change, keep saving the open conversation under its original
		// owner rather than filing it under the new one.
		const attributed = localConvOwnerRef.current
		if (attributed && attributed.id === activeConversationId && attributed.owner !== owner) return
		localConvOwnerRef.current = { id: activeConversationId, owner }
		const userMessages = messages.filter(m => m.role === 'user')
		if (userMessages.length === 0) return

		if (localSaveTimerRef.current) clearTimeout(localSaveTimerRef.current)
		localSaveTimerRef.current = setTimeout(() => {
			const convId = activeConversationId || `local_${Date.now()}_${generateSecureRandomString()}`
			if (!activeConversationId) setActiveConversationId(convId)
			const firstUserMsg = userMessages[0]?.content || ''
			saveLocalConv({
				id: convId,
				title: firstUserMsg.substring(0, 200) || 'Untitled',
				model: currentModel,
				created_at: messages[0]?.timestamp || new Date().toISOString(),
				// Replayed placeholder bubbles (issue #957) are transient: they
				// hold a mid-answer fragment the run's stored transcript will
				// supersede, so persisting one would write the fragment into
				// local history as if it were the finished reply.
				messages: messages.filter(m => !isReplayPlaceholder(m)).map(m => buildPersistedMessage(m)),
				tags: [],
				// Persist the active workspace so a locally saved conversation
				// restores it on reload (issue #829), mirroring the server save
				// path which stores it in conversation metadata.
				// The conversation's own binding -- not `activeWorkspaceId`, which would
				// rewrite the stored workspace ~1s after merely opening the
				// conversation and destroy the binding with no user action.
				metadata: {
					agent_mode: !!agent?.agentModeEnabled,
					workspace_id: conversationWorkspaceIdRef.current || null,
					// The conversation's recorded classification (issue #1042); a
					// legacy record stays unlabelled rather than being stamped.
					...(conversationClassificationRef.current?.recorded
						? { data_classification: conversationClassificationRef.current.level }
						: {}),
				},
			}, owner).catch(e => console.error('Failed to save conversation locally:', e))
		}, 1000)

		return () => {
			if (localSaveTimerRef.current) clearTimeout(localSaveTimerRef.current)
		}
	// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [messages?.length, localCanvasSaveKey, saveMode, activeConversationId, currentModel, config.user])

	// addSystemEvent: adds a system event message to the chat timeline
	const addSystemEvent = useCallback((subtype, text, meta = {}) => {
		const eventId = `system_${Date.now()}_${generateSecureRandomString()}`
		addMessage({
			role: 'system',
			type: 'system',
			subtype,
			text,
			meta,
			timestamp: new Date().toISOString(),
			id: eventId
		})
		return eventId
	}, [addMessage])

	// Whether the server has accepted a turn of the open conversation (issue
	// #1044): a new chat is unbound until the server replies or assigns a real
	// id, so a first turn it refuses leaves the classification selector open for
	// the user to correct the level without discarding the chat. Mirrors the
	// acceptance test in sendChatMessage; a `local_*` id is the browser
	// autosave's own, not the server's word.
	const conversationAccepted = conversationLoadedRef.current ||
		(!!activeConversationId && !String(activeConversationId).startsWith('local_')) ||
		messages.some(m => m.role === 'assistant')

	// Estimate the context of a conversation as soon as it is on screen (and
	// again when the model changes the window it is measured against), so the
	// meter does not wait for the next turn. Debounced past the restore frame
	// that loads the conversation into the server session.
	const requestContextUsage = contextCompaction.requestUsage
	useEffect(() => {
		if (!isConnected) clearPendingCompaction()
	}, [isConnected, clearPendingCompaction])
	useEffect(() => {
		if (!isConnected || !currentModel || !activeConversationId) return
		const timer = setTimeout(() => requestContextUsage(), 400)
		return () => clearTimeout(timer)
	}, [activeConversationId, currentModel, isConnected, requestContextUsage])

	// Tell the server when the switch changes, so a run already in flight
	// picks it up before the user navigates away. The chat frame carries the
	// same bit at admission; this covers the toggle with no new message.
	// A failed send stays pending. A reload drops that ref, so each new
	// connection also sends the saved setting and retries until the socket
	// accepts it. Either way the frame only updates runs on this process.
	const publishAutoApprove = useCallback((enabled) => {
		const sent = sendMessageRef.current?.({
			type: 'auto_approve_tools',
			enabled: enabled === true,
		}) === true
		pendingAutoApproveRef.current = sent ? null : enabled === true
		if (sent) lastPublishedAutoApproveRef.current = enabled === true
		return sent
	}, [])
	publishAutoApproveRef.current = publishAutoApprove
	const updateSettingsAndPublish = useCallback((patch) => {
		const autoApprove = patch && Object.prototype.hasOwnProperty.call(patch, 'autoApproveTools')
		// The user's auto-approval choice roams with the account (#1306); a
		// restore of the saved context uses the raw setter.
		if (autoApprove) noteLocalContextChangeRef.current(['auto_approve_tools'])
		const next = updateSettings(patch)
		if (autoApprove) publishAutoApprove(patch.autoApproveTools === true)
		return next
	}, [updateSettings, publishAutoApprove])
	useEffect(() => {
		if (!isConnected) {
			autoApproveNeedsAnnounceRef.current = true
			return undefined
		}
		// Wait for the saved setting. Sending the default first would turn
		// the switch off on the server for a user who had it on.
		if (!settingsLoaded || !autoApproveNeedsAnnounceRef.current) return undefined
		let cancelled = false
		let timer = null
		let tries = 0
		const attempt = () => {
			if (cancelled) return
			// The latest persisted choice, not this tab's state: another tab
			// may have turned the switch off since this one last rendered,
			// and announcing the older value would turn it back on.
			const latest = readLatestSettingsRef.current?.() || settingsRef.current
			const enabled = latest?.autoApproveTools === true
			if (publishAutoApprove(enabled)) {
				autoApproveNeedsAnnounceRef.current = false
				return
			}
			// Exponential backoff with jitter, capped. After the last try the
			// announcement stays owed and the next reconnect sends it.
			tries += 1
			if (tries >= AUTO_APPROVE_ANNOUNCE_MAX_TRIES) return
			const base = Math.min(250 * 2 ** (tries - 1), 10000)
			timer = window.setTimeout(attempt, base / 2 + Math.random() * (base / 2))
		}
		attempt()
		return () => {
			cancelled = true
			if (timer != null) window.clearTimeout(timer)
		}
	}, [isConnected, settingsLoaded, publishAutoApprove])
	// Another tab changed the switch: useSettings adopted it from the storage
	// event, but only that tab's socket was told. Forward it on this socket so
	// an untracked turn on this connection's session follows it too. A change
	// made in this tab was already sent, so it matches and nothing goes out.
	// The value sent is the latest persisted one, as for the announcement,
	// so a render that lags behind another tab's off-toggle cannot send the
	// older bit back.
	const autoApproveSetting = settings?.autoApproveTools === true
	useEffect(() => {
		if (!isConnected || !settingsLoaded || autoApproveNeedsAnnounceRef.current) return
		if (lastPublishedAutoApproveRef.current === null) return
		const latest = readLatestSettingsRef.current?.() || settingsRef.current
		const enabled = latest?.autoApproveTools === true
		if (lastPublishedAutoApproveRef.current === enabled) return
		publishAutoApprove(enabled)
	}, [autoApproveSetting, isConnected, settingsLoaded, publishAutoApprove])

	const value = {
		// Context meter and compaction controls (issue #877).
		contextCompaction,
		// Parallel conversation runs (issue #884): conversation_id -> run record,
		// including conversations that are not on screen.
		runsByConversation: runs.runsByConversation,
		backgroundSaves: runs.backgroundSaves,
		runEndedConversationId,
		clearRunEndedConversation,
		// Whether the conversation on screen has work in flight. Derived from
		// the run snapshot as well as the transient streaming flags, so a user
		// who reopens the browser onto a still-running conversation gets the
		// Stop control back rather than an indicator they cannot act on.
		isConversationRunActive: isRunActive(runs.runsByConversation[activeConversationId]),
		activeRunCount: runs.activeRunCount,
		maxConcurrentRuns: runs.maxConcurrentRuns,
		getConversationRun: runs.getRun,
		appName: config.appName,
		user: config.user,
		models: config.models,
		llmGateways: config.llmGateways,
		modelPickerOrder: config.modelPickerOrder,
		tools: config.tools,
		prompts: config.prompts,
		dataSources: config.dataSources,
		ragServers: config.ragServers, // Expose rich server structure
		ragSources, // Expose flattened list of sources
		features: config.features,
		setFeatures: config.setFeatures,
		// How the Help page gets its content (issue #1107): the local
		// Markdown, a remotely hosted document, or an external link.
		help: config.help,
		// Dictation and read-aloud availability and limits (issue #1251).
		audio: config.audio,
		currentModel: config.currentModel,
		setCurrentModel: userSetCurrentModel,
		selectedTools: selections.selectedTools,
		toggleTool: guarded.toggleTool,
		selectAllServerTools,
		deselectAllServerTools,
		selectedPrompts: selections.selectedPrompts,
		togglePrompt: guarded.togglePrompt,
		addTools: guarded.addTools,
		removeTools: guarded.removeTools,
		addPrompts: guarded.addPrompts,
		setSinglePrompt: guarded.setSinglePrompt,
		removePrompts: guarded.removePrompts,
		makePromptActive: guarded.makePromptActive,
		clearActivePrompt: guarded.clearActivePrompt,
		activePromptKey: selections.activePromptKey,
		// Admin-preconfigured personas (issue #880)
		personas: personas.personas,
		personasLoading: personas.loading,
		personasError: personas.error,
		fetchPersonas: personas.fetchPersonas,
		// User-authored custom prompt library (issue #153)
		// Team-shared prompt library (issue #1169)
		promptLibrary: promptLibraryEnabled ? promptLibrary : null,
		clearConversationTeamPrompt,
		conversationTeamPin,
		libraryPrompts: promptLibraryEnabled ? promptLibrary.entries : [],
		userPrompts: userPrompts.prompts,
		userPromptsLoading: userPrompts.loading,
		userPromptsError: userPrompts.error,
		fetchUserPrompts: userPrompts.fetchPrompts,
		createUserPrompt: userPrompts.createPrompt,
		updateUserPrompt: userPrompts.updatePrompt,
		deleteUserPrompt: userPrompts.deletePrompt,
		selectAllServerPrompts,
		deselectAllServerPrompts,
		// Workspaces
		workspaces: workspaceList,
		workspacesLoading: workspaces.loading,
		workspacesError: workspaces.error,
		workspacesLoaded: workspaces.loaded,
		getWorkspacesError: workspaces.getLastError,
		refreshWorkspaces: workspaces.fetchWorkspaces,
		activeWorkspaceId,
		switchWorkspace,
		saveCurrentAsWorkspace,
		updateActiveWorkspace,
		renameWorkspace,
		deleteWorkspace,
		clearActiveWorkspace,
		selectedDataSources: selections.selectedDataSources,
		// The sources a turn would really carry (issue #1102): the tool
		// panels read this to decide whether the built-in search tool is
		// automatically on.
		effectiveDataSources,
		toggleDataSource: guarded.toggleDataSource,
		addDataSources: guarded.addDataSources,
		clearDataSources: guarded.clearDataSources,
		ragEnabled,
		toggleRagEnabled: guarded.toggleRagEnabled,
		clearToolsAndPrompts: guarded.clearToolsAndPrompts,
		complianceLevelFilter: selections.complianceLevelFilter,
		setComplianceLevelFilter: userSetComplianceLevelFilter,
		// The level that actually applies (null when the feature is off), and
		// whether levels are enforced -- for conversation classification checks.
		activeComplianceFilter,
		complianceEnabled,
		// Built-in memory: the per-browser switch and the compliance level whose
		// memories apply (the open conversation's locked level, else the filter).
		useMemory: selections.useMemory === true,
		setUseMemory: userSetUseMemory,
		memoryLevel: activeConversationClassification?.level ?? activeComplianceFilter ?? null,
		complianceLevels,
		complianceMode,
		complianceRequired,
		// The open conversation's recorded classification ({ state, level }), or
		// null with no conversation; drives the shell classification banner (#1045).
		activeConversationClassification,
		// Whether the server has accepted a turn of the open conversation; the
		// header locks the classification selector only once it has (#1044).
		conversationAccepted,
		agentModeEnabled: agent.agentModeEnabled,
		setAgentModeEnabled: userSetAgentModeEnabled,
		agentMaxSteps: agent.agentMaxSteps,
		setAgentMaxSteps: agent.setAgentMaxSteps,
		agentModeAvailable: agent.agentModeAvailable,
		agentMaxStepsLimit: config.agentMaxStepsLimit,
		// True only once a live config response confirmed the ceiling; the
		// cache alone must not drive persisted clamps (#849 review).
		agentCeilingConfirmed: config.agentCeilingConfirmed,
		currentAgentStep: agent.currentAgentStep,
		agentPendingQuestion: agent.agentPendingQuestion,
		setAgentPendingQuestion: agent.setAgentPendingQuestion,
		isInAdminGroup: config.isInAdminGroup,
		fileExtraction: config.fileExtraction,
		fileUpload: config.fileUpload,
		messages,
		updateToolResult,
		isWelcomeVisible,
		isThinking,
		// A run rediscovered after a reconnect has no streaming state behind it,
		// but it is still running and must still be stoppable (issue #884).
		// A plain turn is a run too (issue #1128), but it ends with the socket,
		// so it is never rediscovered and keeps the plain Stop-streaming control.
		isAgentRunning: isAgentRunning || (
			isRunActive(runs.runsByConversation[activeConversationId])
			&& !runs.runsByConversation[activeConversationId]?.connection_bound
		),
		isSynthesizing,
		sendChatMessage,
		rewindAndResubmit,
		sendCaptureCorrection,
		clearChat,
		newChatCount,
		conversationNavigationVersion,
		stopAgent,
		stopStreaming,
		isStreaming,
		answerAgentQuestion,
		openChat,
		openChatAsText,
		canvasContent: files.canvasContent,
		setCanvasContent: files.setCanvasContent,
		canvasFiles: files.canvasFiles,
		setCanvasFiles: files.setCanvasFiles,
		currentCanvasFileIndex: files.currentCanvasFileIndex,
		setCurrentCanvasFileIndex: files.setCurrentCanvasFileIndex,
		customUIContent: files.customUIContent,
		// Conversation-wide canvas history (issue #1297).
		canvasHistory: files.canvasHistory,
		selectCanvasEntry: files.selectCanvasEntry,
		stepCanvasEntry: files.stepCanvasEntry,
		followLatestCanvas: files.followLatestCanvas,
		setCanvasEntryFileIndex: files.setCanvasEntryFileIndex,
		setCustomUIContent: files.setCustomUIContent,
		sessionFiles: files.sessionFiles,
		downloadFile,
		deleteFile,
		taggedFiles: files.taggedFiles,
		toggleFileTag: files.toggleFileTag,
		clearTaggedFiles: files.clearTaggedFiles,
		sessionId,
		attachments,
		addAttachment,
		addPendingFileEvent,
		resolvePendingFileEvent,
		ensureSession,
		addSystemEvent,
		settings,
		updateSettings: updateSettingsAndPublish,
		sendMessage,
		sendApprovalResponse: sendMessage,
		pendingElicitation,
		settleElicitation,
		refreshConfig: config.refreshConfig,
		configReady: config.configReady,
		saveMode,
		setSaveMode: userSetSaveMode,
		activeConversationId,
		loadSavedConversation,
		refreshJoinedConversation,
		followUpSuggestions,
		setFollowUpSuggestions,
	}

	return <ChatContext.Provider value={value}>{children}</ChatContext.Provider>
}

export default ChatContext
