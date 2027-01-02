// Handlers extracted from original ChatContext to keep provider lean

import { isCanvasTool } from '../../constants/atlasTools'
import { isOpenLegacyRow, isSleepTool, toolStatusFromEvent } from '../../utils/executionState'
import { interruptedRunNotice } from '../../utils/interruptedRunNotice'

function withIdentity(message, data) {
  const next = { ...message }
  if (data.invocation_id) next.invocation_id = data.invocation_id
  if (data.run_id) next.run_id = data.run_id
  if (data.conversation_id) next.conversation_id = data.conversation_id
  if (data.step != null) next.step = data.step
  if (typeof data.execution_revision === 'number') next.execution_revision = data.execution_revision
  return next
}

function sameApproval(row, data) {
  if (!row || row.type !== 'tool_approval_request') return false
  if (data.invocation_id && row.invocation_id) return row.invocation_id === data.invocation_id
  if (data.elicitation_id && row.elicitation_id) return row.elicitation_id === data.elicitation_id
  if (data.invocation_id || row.invocation_id) return false
  return !!data.tool_call_id && row.tool_call_id === data.tool_call_id
}

// The card a settle or unknown frame addresses. An identified frame matches
// its one card. A bare call_0 (untracked turns) matches only the most recent
// card with that id, preferring one still pending: earlier call_0 cards are
// earlier requests and keep their own outcome.
function addressedApprovalIndex(list, data) {
  if (data.invocation_id || data.elicitation_id) {
    return list.findIndex(msg => sameApproval(msg, data))
  }
  let fallback = -1
  for (let i = list.length - 1; i >= 0; i -= 1) {
    if (!sameApproval(list[i], data)) continue
    if (list[i].status === 'pending') return i
    if (fallback === -1) fallback = i
  }
  return fallback
}

const SETTLED_APPROVAL_STATUS = new Set(['approved', 'rejected', 'expired'])

function settledApprovalStatus(data) {
  if (SETTLED_APPROVAL_STATUS.has(data.status)) return data.status
  return data.approved ? 'approved' : 'rejected'
}

// A repeated request for a card already on screen. Without an invocation id
// (untracked turns: incognito, history off, local save) providers reuse
// call_0, so only a card that is still pending is the same request; a settled
// call_0 card is an earlier one, and hiding the new request would hang the
// turn until the approval timed out.
function samePendingApproval(row, data) {
  if (!sameApproval(row, data)) return false
  if (row.invocation_id || row.elicitation_id) return true
  return row.status === 'pending'
}

function sameToolStart(row, data) {
  if (!row || row.type !== 'tool_call') return false
  if (data.invocation_id && row.invocation_id) return row.invocation_id === data.invocation_id
  if (data.invocation_id || row.invocation_id) return false
  // Bare: only an open row is this call. A finished call_0 is an earlier turn's.
  return isOpenLegacyRow(row) && !!data.tool_call_id && row.tool_call_id === data.tool_call_id
}

// The document a canvas frame is carrying. A string is kept as written.
// Structured content is JSON, matching the stored artifact.
function canvasFrameText(data) {
  const raw = data.type === 'canvas_content'
    ? data.content
    : (data.arguments && typeof data.arguments === 'object' ? data.arguments.content : undefined)
  if (typeof raw === 'string') return raw
  if (raw == null) return ''
  try { return JSON.stringify(raw) } catch { return String(raw) }
}

// An identified canvas write. A tracked run matches on invocation id, so a
// reused call_0 is a new document. A bare id matches only the open write:
// a finished call_0 belongs to an earlier one.
function sameCanvasArtifact(row, data) {
  if (!row || row.type !== 'canvas_artifact') return false
  if (data.invocation_id && row.invocation_id) return row.invocation_id === data.invocation_id
  if (data.invocation_id || row.invocation_id) return false
  if (!data.tool_call_id || row.tool_call_id !== data.tool_call_id) return false
  return row.status === 'calling' || row.status === 'in_progress'
}

function nextCanvasSeq(list) {
  let max = 0
  for (const msg of list) {
    if (msg && typeof msg.canvas_seq === 'number' && msg.canvas_seq > max) max = msg.canvas_seq
  }
  return max + 1
}

// Hidden transcript row for a local save. The panel state is not serialized;
// IndexedDB writes messages, and this row is what a reopen restores.
function upsertCanvasArtifact(prev, data, text, status) {
  const list = Array.isArray(prev) ? prev : []
  const index = list.findIndex(msg => sameCanvasArtifact(msg, data))
  if (index === -1) {
    if (!text) return list
    return list.concat(withIdentity({
      role: 'system',
      content: 'Canvas artifact',
      type: 'canvas_artifact',
      artifact_id: data.invocation_id || data.tool_call_id,
      tool_call_id: data.tool_call_id,
      tool_name: data.tool_name || 'atlas_canvas',
      canvas_content: text,
      status: status || 'calling',
      canvas_seq: nextCanvasSeq(list),
      timestamp: new Date().toISOString(),
    }, data))
  }
  return list.map((msg, i) => {
    if (i !== index) return msg
    const next = { ...msg }
    if (text) {
      next.canvas_content = text
      next.canvas_seq = nextCanvasSeq(list)
    }
    if (status) next.status = status
    if (data.tool_name && !next.tool_name) next.tool_name = data.tool_name
    return next
  })
}

function noteCanvasArtifact(mapMessages, data, text, status) {
  if (typeof mapMessages !== 'function') return
  if (!data.tool_call_id && !data.invocation_id) return
  mapMessages(prev => upsertCanvasArtifact(prev, data, text, status))
}

// Existence check and append are one reducer update. A flag set inside
// mapMessages is still false when React defers the updater, so a following
// addMessage would insert a second card.
function appendOnce(mapMessages, addMessage, row, matches) {
  if (typeof mapMessages === 'function') {
    mapMessages(prev => {
      const list = Array.isArray(prev) ? prev : []
      return list.some(matches) ? list : list.concat(row)
    })
    return
  }
  addMessage(row)
}

function isToolRow(msg) {
  if (!msg) return false
  if (msg.type === 'tool_call') return true
  // Older rows and the handler fixtures identify a tool by tool_call_id
  // alone. A typed row that is not a tool call (an approval card) is not one.
  if (msg.type) return false
  return !!msg.tool_call_id
}

// Update the invocation this frame belongs to. A bare tool_call_id still
// updates legacy rows that have no invocation id. When no row matches and
// `insert` is set, the frame becomes a new row (a settlement that arrived
// before tool_start, or after a reload that dropped it).
function mapToolRows(prev, data, patch, insert) {
  const list = Array.isArray(prev) ? prev : []
  const exact = !!(data.invocation_id && list.some(
    msg => isToolRow(msg) && msg.invocation_id === data.invocation_id
  ))
  // The frame's projection revision rides along, so a later poll of an older
  // snapshot knows this row is newer than what it saw.
  if (typeof data.execution_revision === 'number') {
    patch = { ...patch, execution_revision: data.execution_revision }
  }
  if (exact) {
    return list.map(msg => (
      isToolRow(msg) && msg.invocation_id === data.invocation_id ? { ...msg, ...patch } : msg
    ))
  }
  // No exact row: fall back to the most recent open legacy row with this
  // tool_call_id. A settled call_0 belongs to an earlier turn, and an older
  // open one is not this frame's either when a newer one exists.
  let target = -1
  if (data.tool_call_id) {
    for (let i = list.length - 1; i >= 0; i -= 1) {
      const msg = list[i]
      if (isToolRow(msg) && isOpenLegacyRow(msg) && msg.tool_call_id === data.tool_call_id) {
        target = i
        break
      }
    }
  }
  if (target === -1) return insert ? list.concat(insert) : list
  return list.map((msg, i) => (i === target ? { ...msg, ...patch } : msg))
}

// Default sandbox permissions for iframes (restrictive by default)
const DEFAULT_IFRAME_SANDBOX = 'allow-scripts allow-same-origin';

// Module-level token stream state.  The handler closure is recreated by
// useMemo whenever React dependencies change (e.g. setIsThinking triggers a
// re-render).  Keeping the buffer / timer here ensures a stale timer from a
// previous handler incarnation won't create an orphaned streaming message.
let _tokenBuffer = ''
let _tokenFlushTimer = null
let _streamActive = false
const FLUSH_INTERVAL_MS = 30

// Citations for the turn currently closing, held only until they can be
// attached to an assistant message. The backend emits them after the answer
// (issue #874), but a turn whose final text is still buffered mid-flush has no
// assistant message to hang them on yet, so `response_complete` retries.
let _pendingCitations = null

/**
 * Clean up module-level streaming state. Call this when the WebSocket handler
 * is torn down (e.g. on component unmount) to prevent leaked timers.
 */
export function cleanupStreamState() {
  _streamActive = false
  _tokenBuffer = ''
  _pendingCitations = null
  if (_tokenFlushTimer) {
    clearTimeout(_tokenFlushTimer)
    _tokenFlushTimer = null
  }
}

/**
 * Create a WebSocket message handler for chat events.
 *
 * @param {Object} deps - Handler dependencies injected from ChatContext.
 * @param {Function} deps.addMessage - Add a message to the messages list.
 * @param {Function} deps.mapMessages - Transform the messages list via a mapper function.
 * @param {Function} deps.setIsThinking - Set the "thinking" indicator state.
 * @param {Function} [deps.setIsAgentRunning] - Set the agent-run-in-flight state (drives the agent Stop button).
 * @param {Function} deps.setCurrentAgentStep - Set the current agent step number.
 * @param {Function} [deps.setAgentPendingQuestion] - Set pending agent question.
 * @param {Function} [deps.setCanvasContent] - Set canvas HTML/markdown content.
 * @param {Function} [deps.setCanvasFiles] - Set canvas file list.
 * @param {Function} [deps.setCurrentCanvasFileIndex] - Set active canvas file index.
 * @param {Function} [deps.setCustomUIContent] - Set custom UI injection content.
 * @param {Function} [deps.settleCanvasDocument] - Close (or drop, on failure) the canvas history entry of a finished canvas write (issue #1297).
 * @param {Function} [deps.setIsCanvasOpen] - Toggle canvas panel visibility.
 * @param {Function} [deps.setSessionFiles] - Set session file metadata.
 * @param {Function} [deps.getFileType] - Get file type from filename extension.
 * @param {Function} [deps.triggerFileDownload] - Trigger browser file download.
 * @param {Function} [deps.addAttachment] - Add a file attachment to the session.
 * @param {Function} [deps.resolvePendingFileEvent] - Resolve a pending file event.
 * @param {Function} [deps.enqueueElicitation] - Queue an elicitation request for the user to answer.
 * @param {Function} [deps.settleElicitation] - Drop a queued elicitation request by id.
 * @param {Function} [deps.setIsSynthesizing] - Set the "synthesizing" indicator state.
 * @param {Function} [deps.setActiveConversationId] - Set the active conversation ID for chat history tracking.
 * @param {Function} deps.streamToken - Dispatch a STREAM_TOKEN action with a text chunk.
 * @param {Function} deps.streamEnd - Dispatch a STREAM_END action to finalize streaming.
 * @param {Function} [deps.getVisibleConversationId] - Returns the conversation currently on screen, used to route background run events (issue #884).
 * @param {Function} [deps.onRunStatus] - Receives run lifecycle frames (run_started / run_status / runs_snapshot).
 * @param {Function} [deps.onConversationSaved] - Called with the id when the conversation on screen is persisted.
 * @param {Function} [deps.onPromptPinState] - Called with a frame carrying the stored team-prompt pin and its revision (issue #1169).
 * @param {Function} [deps.onContextUsage] - Receives `context_usage` estimates (issue #877).
 * @param {Function} [deps.onContextCompaction] - Receives `context_compaction` progress frames (issue #877).
 * @returns {Function} A handler function that processes incoming WebSocket messages.
 */
// Runs that need no interruption notice: one already shown, and one seen to
// finish. A run that completed and is then fenced while its final snapshot is
// written (issue #1128) delivered its answer and saved it. Module level because
// the handler is rebuilt on re-render, between the two frames.
const announcedRuns = new Set()
const MAX_ANNOUNCED_RUNS = 500

// The newest live run of each conversation, so a late fence frame for an older
// run does not clear the indicators of a newer one.
const liveRunByConversation = new Map()

export function resetInterruptedRunNotices() {
  announcedRuns.clear()
  liveRunByConversation.clear()
}

/** The conversation a live run belongs to, if this connection has seen it start. */
function conversationOfRun(runId) {
  if (!runId) return null
  for (const [conversationId, liveRunId] of liveRunByConversation) {
    if (liveRunId === runId) return conversationId
  }
  return null
}

function noteLiveRun(type, run) {
  if (!run?.conversation_id || !run.run_id) return
  const live = type === 'run_started' || (run.status !== 'completed' && run.status !== 'failed' && run.status !== 'cancelled')
  if (!live) {
    // An ended run is no longer the conversation's current one.
    if (liveRunByConversation.get(run.conversation_id) === run.run_id) liveRunByConversation.delete(run.conversation_id)
    return
  }
  if (liveRunByConversation.size >= MAX_ANNOUNCED_RUNS) liveRunByConversation.clear()
  liveRunByConversation.set(run.conversation_id, run.run_id)
}

function settleRun(runId) {
  if (announcedRuns.size >= MAX_ANNOUNCED_RUNS) announcedRuns.clear()
  announcedRuns.add(runId)
}

export function createWebSocketHandler(deps) {
  const {
    addMessage,
    mapMessages,
    setIsThinking,
    setCurrentAgentStep,
  // Optional setters for extra UI state
  setIsAgentRunning,
  setAgentPendingQuestion,
    setCanvasContent,
    setCanvasFiles,
    setCurrentCanvasFileIndex,
    setCustomUIContent,
    settleCanvasDocument,
    setIsCanvasOpen,
    setSessionFiles,
    getFileType,
    triggerFileDownload,
    addAttachment,
    resolvePendingFileEvent,
    enqueueElicitation,
    settleElicitation,
    setIsSynthesizing,
    setActiveConversationId,
    streamToken,
    streamEnd,
    getVisibleConversationId,
    retrySteer,
    onRunStatus,
    onConversationSaved,
    onPromptPinState,
    onContextUsage,
    onContextCompaction,
    onAlwaysAllowResult,
  } = deps

  // A run the server ended without the user stopping it (issue #1218).
  function announceInterruptedRun(run) {
    const notice = interruptedRunNotice(run)
    // A completed run saved its turn before reporting. Any other ending (stop,
    // model failure, shutdown) reports before it commits, so only the run's
    // own `conversation_saved` frame settles it; a fence arriving after that
    // must not claim the turn was lost.
    if (run && run.status === 'completed') settleRun(run.run_id)
    if (!notice || announcedRuns.has(run.run_id)) return
    // A conversation that is not on screen shows it through the history list
    // indicator instead; a notice here would land in the wrong chat.
    if (typeof getVisibleConversationId === 'function' && run.conversation_id !== getVisibleConversationId()) return
    settleRun(run.run_id)
    // Only the conversation's current run owns the busy indicators: a newer
    // run may be executing, and its Stop button must stay.
    const current = liveRunByConversation.get(run.conversation_id)
    if (!current || current === run.run_id) {
      setIsThinking(false)
      clearAgentRunning()
      if (typeof setIsSynthesizing === 'function') setIsSynthesizing(false)
    }
    addMessage({ role: 'system', content: notice, type: 'warning', timestamp: new Date().toISOString() })
  }

  // Clear the agent-run-in-flight flag on any terminal agent event. Optional so
  // existing handler tests that don't inject the setter keep working.
  function clearAgentRunning() {
    if (typeof setIsAgentRunning === 'function') setIsAgentRunning(false)
  }

  function flushTokenBuffer() {
    if (_tokenBuffer && typeof streamToken === 'function') {
      streamToken(_tokenBuffer)
      _tokenBuffer = ''
    }
    _tokenFlushTimer = null
  }

  // Attach the held citations to the newest assistant message.
  function attachPendingCitations() {
    if (!_pendingCitations || typeof mapMessages !== 'function') return
    const citations = _pendingCitations
    mapMessages(messages => {
      const idx = messages.findLastIndex(m => m.role === 'assistant' && !m.type)
      if (idx < 0) return messages
      const updated = [...messages]
      updated[idx] = { ...messages[idx], citations }
      return updated
    })
    // Deliberately not cleared here. The mapper is dispatched, not applied
    // synchronously, so there is no way to see whether it found a message --
    // and if it did not, `response_complete` must still be able to retry.
    // Re-attaching the same list is a no-op, so running twice is harmless.
    // `response_complete` owns the clear.
  }

  function endTokenStream() {
    _streamActive = false
    if (_tokenFlushTimer) {
      clearTimeout(_tokenFlushTimer)
      _tokenFlushTimer = null
    }
    flushTokenBuffer()
    if (typeof streamEnd === 'function') streamEnd()
  }

  const handleAgentUpdate = (data) => {
    try {
      const kind = data.update_type || data.type
      switch (kind) {
        case 'agent_start':
          // Issue #849: no strategy/max-steps narration. Keep only the small
          // "Agent" badge so the transcript still marks where the run began.
          addMessage({ role: 'system', content: '', type: 'agent_status', timestamp: new Date().toISOString(), agent_mode: true })
          // The server has confirmed the turn really is an agent loop: only
          // now may the composer offer steering sends and the agent Stop
          // button. A downgraded turn (kill switch, no tools, non-tool model)
          // never sends agent_start, so its plain-turn handling stays in
          // charge (#849 review).
          if (typeof setIsAgentRunning === 'function') setIsAgentRunning(true)
          break
        case 'agent_turn_start': {
          const step = data.step || data.turn || 1
          setCurrentAgentStep(step)
          break
        }
        case 'agent_reason': {
          if (data.message) {
            addMessage({ role: 'system', content: `Agent thinking (Reason):\n\n${data.message}`, type: 'agent_reason', agent_mode: true, timestamp: new Date().toISOString() })
          }
          break
        }
        case 'agent_observe': {
          if (data.message) {
            addMessage({ role: 'system', content: `Observation (Observe):\n\n${data.message}`, type: 'agent_observe', agent_mode: true, timestamp: new Date().toISOString() })
          }
          break
        }
        case 'agent_request_input': {
          const q = data.question || 'The agent requests additional input.'
          addMessage({ role: 'system', content: `Agent needs your input:\n\n${q}`, type: 'agent_request_input', agent_mode: true, timestamp: new Date().toISOString() })
          if (typeof setAgentPendingQuestion === 'function') setAgentPendingQuestion(q)
          break
        }
        case 'agent_tool_call':
          addMessage({
            role: 'system',
            content: `**Agent Tool Call**: ${data.function_name}`,
            type: 'tool_call',
            tool_call_id: `agent_${data.step}_${data.tool_index}`,
            tool_name: data.function_name,
            server_name: 'agent_step',
            arguments: data.arguments,
            step: data.step,
            status: 'calling',
            timestamp: new Date().toISOString(),
            agent_mode: true
          })
          break
        case 'agent_completion':
          setCurrentAgentStep(0)
          setIsThinking(false)
          clearAgentRunning()
          if (typeof setIsSynthesizing === 'function') setIsSynthesizing(false)
          if (typeof setAgentPendingQuestion === 'function') setAgentPendingQuestion(null)
          // Agent mode ends here and never emits `response_complete`, so this
          // is the turn boundary that has to settle citations (issue #874).
          // Without it the list stays pending and the *next* turn's
          // `response_complete` attaches this turn's sources to a different
          // answer.
          attachPendingCitations()
          _pendingCitations = null
          // Note: Do NOT add a chat message here — the final answer already
          // arrives via token_stream / chat_response and contains step info.
          // Adding a message here caused the "agent complete appears twice" bug (#62).
          break
        case 'agent_error':
          addMessage({ role: 'system', content: `Agent Error (Step ${data.turn}): ${data.message}`, type: 'agent_error', timestamp: new Date().toISOString() })
          setIsThinking(false)
          clearAgentRunning()
          // The run is over, so a question it asked can no longer be answered.
          if (typeof setAgentPendingQuestion === 'function') setAgentPendingQuestion(null)
          if (typeof setIsSynthesizing === 'function') setIsSynthesizing(false)
          setCurrentAgentStep(0)
          break
        case 'agent_max_steps':
          addMessage({ role: 'system', content: `Agent Max Steps Reached - ${data.message}`, type: 'agent_status', timestamp: new Date().toISOString() })
          setIsThinking(false)
          clearAgentRunning()
          if (typeof setAgentPendingQuestion === 'function') setAgentPendingQuestion(null)
          if (typeof setIsSynthesizing === 'function') setIsSynthesizing(false)
          setCurrentAgentStep(0)
          break
        default:
          // ignore unknown
          break
      }
    } catch (err) {
      console.error('Error handling agent update', err, data)
    }
  }

  // Close the history entry of a finished canvas write (issue #1297).
  const settleCanvas = (data, failed) => {
    if (typeof settleCanvasDocument !== 'function') return
    if (!data.tool_call_id && !data.invocation_id) return
    settleCanvasDocument({ invocationId: data.invocation_id || null, toolCallId: data.tool_call_id || null, failed })
  }

  const handleIntermediateUpdate = (data) => {
    try {
      const updateType = data.update_type
      const updateData = data.data
      switch (updateType) {
        case 'tool_call':
          addMessage({
            role: 'system',
            content: `**Tool Call: ${updateData.tool_name}** (${updateData.server_name})`,
            type: 'tool_call',
            tool_call_id: updateData.tool_call_id,
            tool_name: updateData.tool_name,
            server_name: updateData.server_name,
            arguments: updateData.parameters || updateData.arguments || {},
            status: 'calling',
            timestamp: new Date().toISOString(),
            agent_mode: updateData.agent_mode || false
          })
          break
        case 'tool_result': {
          // A stopped call carries an explicit status: it is neither a success
          // nor a tool failure, so it must not be mapped onto either (#755).
          const stopped = updateData.status === 'interrupted'
          const label = stopped ? 'Stopped' : updateData.success ? 'Success' : 'Failed'
          const status = stopped ? 'interrupted' : updateData.success ? 'completed' : 'failed'
          mapMessages(prev => mapToolRows(prev, updateData, {
            content: `**Tool: ${updateData.tool_name}** - ${label}`,
            status,
            result: updateData.result || updateData.error || null,
          }))
          break
        }
        case 'tool_log':
          // Log message from MCP server
          if (updateData && updateData.message) {
            const logLevel = updateData.level || 'info'
            const serverName = updateData.server_name || 'unknown'
            const toolName = updateData.tool_name
            
            // Create prefix based on context
            let prefix = `[${serverName}]`
            if (toolName) {
              prefix = `[${serverName}:${toolName}]`
            }
            
            addMessage({
              role: 'system',
              content: `${prefix} ${updateData.message}`,
              type: 'tool_log',
              subtype: logLevel,
              log_level: logLevel,
              server_name: serverName,
              tool_name: toolName,
              tool_call_id: updateData.tool_call_id,
              timestamp: new Date().toISOString()
            })
          }
          break
        case 'system_message':
          // Rich system message from MCP server during tool execution
          if (updateData && updateData.message) {
            addMessage({
              role: 'system',
              content: updateData.message,
              type: 'system',
              subtype: updateData.subtype || 'info',
              tool_call_id: updateData.tool_call_id,
              tool_name: updateData.tool_name,
              timestamp: new Date().toISOString()
            })
          }
          break
        case 'progress_artifacts':
          // Handle artifacts sent during tool execution as inline canvas content
          if (updateData && updateData.artifacts) {
            const artifacts = updateData.artifacts
            const display = updateData.display || {}

            const canvasFiles = artifacts
              .filter(art => art.b64 && art.mime && art.viewer)
              .map(art => ({
                filename: art.name,
                content_base64: art.b64,
                mime_type: art.mime,
                type: art.viewer,
                description: art.description || art.name,
                // Inline artifacts are rendered from base64; no download key
                isInline: true,
              }))

            if (canvasFiles.length > 0) {
              // Inline files have no storage key; the producing call keeps
              // one call's previews apart from another's of the same name.
              setCanvasFiles(canvasFiles, {
                origin: 'progress_artifacts',
                producerId: data.invocation_id || updateData.invocation_id || updateData.tool_call_id || data.tool_call_id || null,
              })
              if (display.primary_file) {
                const idx = canvasFiles.findIndex(f => f.filename === display.primary_file)
                setCurrentCanvasFileIndex(idx >= 0 ? idx : 0)
              } else {
                setCurrentCanvasFileIndex(0)
              }
              if (display.open_canvas) {
                if (typeof setIsCanvasOpen === 'function') {
                  setIsCanvasOpen(true)
                }
                setCanvasContent('')
                setCustomUIContent(null)
              }
            }
          }
          break
        case 'canvas_content':
          if (updateData && updateData.content) {
            // A tool's progress preview. Repeated frames from one call update
            // one history entry instead of adding one per frame.
            const panelId = updateData.invocation_id || updateData.tool_call_id || null
            setCanvasContent(
              typeof updateData.content === 'string' ? updateData.content : String(updateData.content || ''),
              { panelId, toolName: updateData.tool_name || '' },
            )
          }
          break
        case 'canvas_files':
          if (updateData && Array.isArray(updateData.files)) {
            let canvasFiles = updateData.files

            // Check if display config specifies an iframe
            if (updateData.display && updateData.display.type === 'iframe' && updateData.display.url) {
              // Add iframe as a virtual canvas file
              const iframeFile = {
                filename: updateData.display.title || 'Embedded Content',
                type: 'iframe',
                url: updateData.display.url,
                sandbox: updateData.display.sandbox || DEFAULT_IFRAME_SANDBOX,
                isInline: true
              }
              canvasFiles = [iframeFile, ...canvasFiles]
            }

            setCanvasFiles(canvasFiles, { origin: 'canvas_files' })
            // If backend provided display hints, respect them (e.g., primary_file)
            if (updateData.display && updateData.display.primary_file) {
              const idx = canvasFiles.findIndex(f => f.filename === updateData.display.primary_file)
              setCurrentCanvasFileIndex(idx >= 0 ? idx : 0)
            } else {
              setCurrentCanvasFileIndex(0)
            }

            // Open canvas panel if display.open_canvas is true
            if (updateData.display && updateData.display.open_canvas && typeof setIsCanvasOpen === 'function') {
              setIsCanvasOpen(true)
            }

            setCanvasContent('')
            setCustomUIContent(null)
          }
          break
        case 'custom_ui':
          if (updateData && updateData.type === 'html_injection' && updateData.content) {
            setCustomUIContent({ type: 'html_injection', content: updateData.content, toolName: updateData.tool_name, serverName: updateData.server_name, toolCallId: updateData.invocation_id || updateData.tool_call_id || null, timestamp: Date.now() })
          }
          break
        case 'files_update':
          if (updateData) {
            setSessionFiles(() => {
              if (updateData.files && updateData.files.length > 0) {
                const viewableFiles = updateData.files.filter(f => ['png','jpg','jpeg','gif','svg','pdf','html'].includes(f.filename.toLowerCase().split('.').pop()))
                // Only auto-open canvas for tool-generated files or when explicitly requested
                // Skip auto-open for library attachments (source === 'user')
                const shouldAutoOpenCanvas = viewableFiles.length > 0 &&
                  !updateData.files.every(f => f.source === 'user')

                if (shouldAutoOpenCanvas) {
                  // A user's own attachment is not canvas output: keep it out
                  // of the canvas history (issue #1297).
                  const cFiles = viewableFiles
                    .filter(f => f.source !== 'user')
                    .map(f => ({ ...f, type: getFileType(f.filename) }))
                  setCanvasFiles(cFiles, { origin: 'files_update' })
                  setCurrentCanvasFileIndex(0)
                  setCanvasContent('')
                  setCustomUIContent(null)
                }
              }
              return updateData
            })
          }
          break
        case 'file_download':
          if (updateData && updateData.filename && updateData.content_base64) {
            triggerFileDownload(updateData.filename, updateData.content_base64)
          }
          break
        default:
          break
      }
    } catch (e) {
      console.error('Error handling intermediate update', e, data)
    }
  }

  const handleWebSocketMessage = (data) => {
    try {
      // Parallel conversation runs (issue #884). Run lifecycle frames are not
      // transcript events -- they drive the per-conversation indicators in the
      // history list, including for conversations that are not on screen.
      if (data.type === 'run_started' || data.type === 'run_status' || data.type === 'runs_snapshot') {
        if (typeof onRunStatus === 'function') onRunStatus(data)
        // Live status frames only, not a snapshot of runs that ended earlier.
        if (data.type === 'run_started') noteLiveRun('run_started', data)
        // A snapshot after a reconnect replaces what this tab knew about live runs.
        if (data.type === 'runs_snapshot') {
          liveRunByConversation.clear()
          for (const snapshotRun of data.runs || []) {
            noteLiveRun('runs_snapshot', snapshotRun)
            // A run already over when the snapshot was taken may or may not have
            // saved, and nothing here can tell. A missing notice is better than
            // a false "not saved, send again", so a later fence for it is silent.
            if (['completed', 'failed', 'cancelled'].includes(snapshotRun?.status)) settleRun(snapshotRun.run_id)
          }
        }
        if (data.type === 'run_status') {
          announceInterruptedRun(data.run)
          noteLiveRun('run_status', data.run)
        }
        // A new chat has no conversation id until the turn is saved, so the
        // server mints one when it admits the run and reports it here. Adopting
        // it now is what lets the routing below recognise this run's own events
        // as belonging to the conversation on screen.
        if (
          data.type === 'run_started' &&
          data.conversation_id &&
          typeof setActiveConversationId === 'function' &&
          typeof getVisibleConversationId === 'function' &&
          !getVisibleConversationId()
        ) {
          setActiveConversationId(data.conversation_id)
        }
        return
      }

      // Route by conversation. With several conversations executing at once,
      // an event that belongs to a background run must not be spliced into the
      // transcript the user is looking at -- that is exactly the "messages in
      // the wrong chat" failure this feature has to avoid.
      //
      // The `run_id` test is what makes this safe rather than merely
      // approximate. Every chat turn is a run (issue #1128) and tags its
      // events, and a run always has a conversation id, so a mismatch here is
      // always a background run -- including when nothing is on screen yet,
      // which is exactly when a fresh, empty chat would otherwise fill up with
      // another conversation's output. Untagged events, from older producers,
      // are always applied.
      // An approval request for a conversation that is not on screen is not
      // shown as a modal here -- a prompt about a chat the user is not looking
      // at, with no context around it, is its own kind of wrong. The run is
      // flagged as needing attention in the history list instead, and the
      // server replays the request when that conversation is opened, so the
      // frame is deferred rather than lost.
      // A steer whose owner did not answer is repeated once with its own
      // request id (issue #1128), silently. Before the routing above: the
      // user may have switched conversations while it timed out, and the
      // repeat is still owed.
      if (data.type === 'error' && typeof retrySteer === 'function' && retrySteer(data)) return

      // A save seen off-screen still settles its run (issue #1218): switching
      // back before a later fence must not show the turn as lost.
      if (data.type === 'conversation_saved') {
        // A save that rebinds the thread to a new conversation id is untagged
        // (the client must adopt the id) and names its run separately.
        const savedRunId = data.run_id || data.saved_run_id
        if (savedRunId) {
          settleRun(savedRunId)
          if (!data.run_id && typeof onRunStatus === 'function') {
            onRunStatus({ type: 'run_saved', run_id: savedRunId, conversation_id: data.saved_from_conversation_id })
          }
        }
      }

      if (data.run_id && data.conversation_id && typeof getVisibleConversationId === 'function') {
        const visible = getVisibleConversationId()
        if (visible !== data.conversation_id) {
          if (typeof onRunStatus === 'function') {
            onRunStatus({ type: 'background_activity', conversation_id: data.conversation_id, run_id: data.run_id, frame: data })
          }
          return
        }
      }

  switch (data.type) {
        // Direct tool lifecycle events (new simplified callback path)
        case 'tool_start': {
          if (isCanvasTool(data.tool_name)) {
            // No transcript bubble and no artifact yet. The arguments are a
            // draft: an approval can edit them and a denied or blocked call
            // never reaches the panel. The canvas_content frame creates the
            // hidden artifact with the text that was actually shown.
            break
          }
          appendOnce(
            mapMessages,
            addMessage,
            withIdentity({
              role: 'system',
              content: `**Tool Call: ${data.tool_name}**`,
              type: 'tool_call',
              tool_call_id: data.tool_call_id,
              tool_name: data.tool_name,
              server_name: data.server_name || 'tool',
              arguments: data.arguments || {},
              status: isSleepTool(data.tool_name) ? 'sleeping' : 'calling',
              timestamp: new Date().toISOString(),
              agent_mode: false
            }, data),
            msg => sameToolStart(msg, data),
          )
          break
        }
        case 'tool_progress': {
          // Update the in-flight tool message with progress
          const { progress, total, percentage, message } = data
          const sleeping = isSleepTool(data.tool_name)
          mapMessages(prev => mapToolRows(prev, data, {
            status: sleeping ? 'sleeping' : 'in_progress',
            progress: typeof percentage === 'number' ? percentage : undefined,
            progressRaw: { progress, total },
            progressMessage: message || ''
          }))
          break
        }
        case 'tool_task_started': {
          // The MCP server is running this call as a background task and it
          // has been going for a while. The row stays open; it only says so.
          mapMessages(prev => mapToolRows(prev, data, { backgroundTask: true }))
          break
        }
        case 'tool_task_completed': {
          // The task ended. The outcome arrives as tool_complete or tool_error.
          mapMessages(prev => mapToolRows(prev, data, { backgroundTask: false }))
          break
        }
        case 'tool_complete': {
          if (isCanvasTool(data.tool_name)) {
            noteCanvasArtifact(mapMessages, data, '', data.success ? 'completed' : 'failed')
            settleCanvas(data, !data.success)
            break
          }
          mapMessages(prev => mapToolRows(prev, data, {
            status: data.success ? 'completed' : 'failed',
            result: data.result || null,
            content: `**Tool: ${data.tool_name}** - ${data.success ? 'Success' : 'Failed'}`
          }))
          break
        }
        case 'tool_interrupted': {
          // The turn was stopped while this call was still running (#755).
          // Without this the row spins as CALLING until a reload replaces it
          // with the persisted interrupted row.
          mapMessages(prev => mapToolRows(prev, data, {
            status: 'interrupted',
            result: data.result || null,
            content: `**Tool: ${data.tool_name}** - Stopped`
          }))
          break
        }
        case 'tool_error': {
          // An elicitation timeout settles the question, not the tool: the
          // tool keeps running with a cancelled answer and reports its own
          // result. Close the dialog and leave the row alone.
          if (data.elicitation_id) {
            if (typeof settleElicitation === 'function') {
              settleElicitation(data.elicitation_id)
            }
            break
          }
          if (isCanvasTool(data.tool_name)) {
            noteCanvasArtifact(mapMessages, data, '', 'failed')
            settleCanvas(data, true)
            addMessage({
              role: 'system',
              content: `Canvas render failed: ${data.error || 'Unknown error'}`,
              type: 'canvas_error',
              timestamp: new Date().toISOString()
            })
            break
          }
          const status = toolStatusFromEvent(data, 'failed')
          mapMessages(prev => mapToolRows(prev, data, {
            status,
            result: data.error || 'Unknown error',
            content: `**Tool: ${data.tool_name}** - Failed`
          }, withIdentity({
            role: 'system',
            content: `**Tool: ${data.tool_name}** - Failed`,
            type: 'tool_call',
            tool_call_id: data.tool_call_id,
            tool_name: data.tool_name,
            server_name: data.server_name || 'tool',
            arguments: data.arguments || {},
            status,
            result: data.error || 'Unknown error',
            timestamp: new Date().toISOString(),
          }, data)))
          break
        }
        case 'tool_synthesis_start': {
          if (typeof setIsSynthesizing === 'function') setIsSynthesizing(true)
          break
        }
        case 'canvas_content': {
          if (data.content) {
            // Structured content is JSON, the same text the stored row keeps.
            const shown = canvasFrameText(data)
            // An atlas_canvas write is a document in the canvas history;
            // any other tool's frame is a panel-only preview (issue #1297).
            const isDocument = (data.tool_call_id || data.invocation_id) && isCanvasTool(data.tool_name)
            setCanvasContent(shown, isDocument
              ? { document: { invocationId: data.invocation_id || null, toolCallId: data.tool_call_id || null, toolName: data.tool_name } }
              : { panelId: data.invocation_id || data.tool_call_id || null, toolName: data.tool_name || '' })
          }
          // Progress frames from other tools stay panel-only. A tracked tool
          // stamps its own id and name on them, so the canvas tool name is
          // what marks a document write. That frame updates the hidden
          // artifact so a local save keeps the text the panel showed, in
          // display order.
          if ((data.tool_call_id || data.invocation_id) && isCanvasTool(data.tool_name)) {
            const text = canvasFrameText(data)
            if (text) noteCanvasArtifact(mapMessages, data, text)
          }
          break
        }
        case 'citations': {
          // The turn's sources, numbered and deduped server-side. Attached to
          // the assistant message rather than parsed out of its markdown: the
          // model may have searched several times, and after #862 there is no
          // single "the RAG response" to scrape (issue #874).
          if (Array.isArray(data.citations) && data.citations.length > 0) {
            _pendingCitations = data.citations
            attachPendingCitations()
          }
          break
        }
        case 'response_complete': {
          setIsThinking(false)
          clearAgentRunning()
          if (typeof setIsSynthesizing === 'function') setIsSynthesizing(false)
          endTokenStream()
          // Second chance: `citations` can land while the final answer is still
          // in the token buffer, so there was no assistant message to attach to
          // yet. endTokenStream() has just committed it.
          attachPendingCitations()
          _pendingCitations = null
          break
        }
        case 'context_usage': {
          if (typeof onContextUsage === 'function') onContextUsage(data)
          break
        }
        case 'context_compaction': {
          if (typeof onContextCompaction === 'function') onContextCompaction(data)
          // A compaction finishing in a conversation the user has left must
          // not write its checkpoint into the one on screen. The hook still
          // hears the frame, so a lock held for that compaction can release.
          const visibleId = typeof getVisibleConversationId === 'function' ? getVisibleConversationId() : null
          if (data.conversation_id && visibleId && data.conversation_id !== visibleId) break
          if (data.status === 'completed' && data.content) {
            // The live twin of the stored checkpoint row: same role, type and
            // content, so a joined-run refresh aligns the two (issue #959).
            addMessage({
              role: 'system',
              type: 'context_checkpoint',
              content: data.content,
              context_checkpoint: {
                scope: data.scope,
                trigger: data.trigger,
                summary: data.summary || null,
                before_tokens: data.before_tokens,
                after_tokens: data.after_tokens,
              },
              timestamp: new Date().toISOString(),
            })
          } else if (!data.silent && (data.status === 'failed' || (data.status === 'skipped' && data.trigger === 'manual'))) {
            // An automatic attempt that found nothing to do is not news; a
            // failure, or the user's own request coming to nothing, is.
            addMessage({
              role: 'system',
              type: 'warning',
              content: data.status === 'failed'
                ? (data.error || 'Context compaction failed.')
                : (data.reason || 'Nothing to compact.'),
              timestamp: new Date().toISOString(),
            })
          }
          break
        }
        case 'prompt_pin_state': {
          // Issue #1169: this turn committed a team-prompt pin change. The new
          // revision arrives now, not with the end-of-turn save, so the next
          // change is decided on it.
          if (typeof onPromptPinState === 'function' && 'prompt_library_pin_revision' in data) {
            onPromptPinState(data)
          }
          break
        }
        case 'conversation_saved': {
          // Preserve Sandia's run-persistence notification.
          if (data.run_id && typeof onRunStatus === 'function') {
            onRunStatus({ type: 'run_saved', run_id: data.run_id, conversation_id: data.conversation_id })
          }

          // Background saves must not replace the visible conversation.
          const visibleId = typeof getVisibleConversationId === 'function'
            ? getVisibleConversationId()
            : null
          if (
            data.conversation_id &&
            (!visibleId || data.conversation_id === visibleId) &&
            typeof setActiveConversationId === 'function'
          ) {
            setActiveConversationId(data.conversation_id)
          }

          if (data.conversation_id && typeof onConversationSaved === 'function') {
            onConversationSaved(data.conversation_id)
          }
          if (typeof onPromptPinState === 'function' && 'prompt_library_pin_revision' in data) {
            onPromptPinState(data)
          }
          break
        }
        case 'token_stream': {
          if (data.replay) {
            // Issue #957: the tokens streamed while this conversation was
            // closed are replayed on reopen, in one frame carrying the open
            // segment's text from its beginning. Replace whatever partial
            // bubble the loaded transcript seeded (it is an earlier snapshot
            // of the same segment), then let the live stream append onto it.
            _tokenBuffer = ''
            if (_tokenFlushTimer) {
              clearTimeout(_tokenFlushTimer)
              _tokenFlushTimer = null
            }
            _streamActive = true
            setIsThinking(false)
            if (data.token) streamToken(data.token, true)
            break
          }
          if (data.is_first) {
            // Reset stale state from any previous abnormal stream end
            _tokenBuffer = ''
            if (_tokenFlushTimer) {
              clearTimeout(_tokenFlushTimer)
              _tokenFlushTimer = null
            }
            _streamActive = true
            setIsThinking(false)
          }
          if (data.is_last) {
            endTokenStream()
            if (typeof setIsSynthesizing === 'function') setIsSynthesizing(false)
          } else if (data.token) {
            _tokenBuffer += data.token
            if (!_tokenFlushTimer) {
              _tokenFlushTimer = setTimeout(() => {
                if (_streamActive) {
                  flushTokenBuffer()
                } else {
                  _tokenBuffer = ''
                  _tokenFlushTimer = null
                }
              }, FLUSH_INTERVAL_MS)
            }
          }
          break
        }
        case 'chat_response':
          setIsThinking(false)
          clearAgentRunning()
          if (typeof setIsSynthesizing === 'function') setIsSynthesizing(false)
          addMessage({ role: 'assistant', content: data.message, timestamp: new Date().toISOString() })
          break
        case 'warning':
          addMessage({ role: 'system', content: `Warning: ${data.message}`, type: 'warning', timestamp: new Date().toISOString() })
          break
        // Acknowledgements of reset_session / restore_conversation. WSContext
        // matches them to the held frame; nothing else needs to react.
        case 'session_reset':
        case 'conversation_restored':
          break
        // Raised by WSContext when a New Chat or a conversation switch could not
        // be confirmed by the server (timeout, or held too long while offline).
        case 'navigation_failed':
          addMessage({
            role: 'system',
            content: `${data.message || 'The server did not confirm the change.'} The chat on screen may not match the server session; reload the page if replies look wrong.`,
            type: 'warning',
            timestamp: new Date().toISOString(),
          })
          break
        case 'error':
          // The reply to a malformed background `list_runs` poll is not about
          // anything the user did: it must neither land in the transcript nor
          // touch the running state (issue #1219).
          if (data.error_type === 'invalid_request' && typeof data.message === 'string' && data.message.startsWith('watch_end')) {
            console.warn('list_runs poll refused:', data.message)
            break
          }
          // A refused steer (issue #1042) leaves the running turn running:
          // report it without tearing down the turn's indicators. So does a
          // stop or steer for a run another server executes that could not be
          // reached (issue #1128): the run is still going there, and Stop must
          // stay available.
          if (data.steering === true || (data.error_type === 'run_control_unavailable' && data.run_id)) {
            addMessage({ role: 'system', content: `Error: ${data.message}`, timestamp: new Date().toISOString() })
            break
          }
          // A stale approval card's "no matching request" used to take the
          // generic error path and end the joined-view poll. Drop the card
          // and leave the run alone (issue #1122).
          if (data.error_type === 'unknown_tool_approval' || data.error_type === 'unknown_elicitation') {
            // The server no longer has this question (answered elsewhere or
            // expired), so a dialog still queued for it can never be answered.
            if (data.error_type === 'unknown_elicitation' && typeof settleElicitation === 'function') {
              settleElicitation(data.elicitation_id)
            }
            mapMessages(prev => {
              const list = Array.isArray(prev) ? prev : []
              const target = data.error_type === 'unknown_tool_approval'
                ? addressedApprovalIndex(list, data)
                : -1
              const kept = list.filter((msg, i) => {
                if (data.error_type === 'unknown_elicitation') {
                  return !(msg.elicitation_id && msg.elicitation_id === data.elicitation_id)
                }
                return i !== target
              })
              // A card that silently vanishes after Approve reads as success.
              // Say what happened in its place.
              if (data.error_type === 'unknown_tool_approval' && target !== -1) {
                const card = list[target]
                kept.push({
                  role: 'system',
                  content: `Approval for ${card?.tool_name || 'this tool'} is no longer active. The tool did not run from this answer.`,
                  timestamp: new Date().toISOString(),
                })
              }
              return kept
            })
            break
          }
          // The conversation's team prompt changed elsewhere (issue #1169):
          // adopt the stored selection, then report the refusal as usual.
          if (data.error_type === 'prompt_pin_conflict' && typeof onPromptPinState === 'function') {
            onPromptPinState(data)
          }
          setIsThinking(false)
          clearAgentRunning()
          if (typeof setIsSynthesizing === 'function') setIsSynthesizing(false)
          setCurrentAgentStep(0)
          if (typeof setAgentPendingQuestion === 'function') setAgentPendingQuestion(null)
          endTokenStream()
          // Whatever was pending -- a manual compaction included -- has ended,
          // except when the error is the refusal of a message sent while that
          // compaction is still running.
          if (typeof onContextCompaction === 'function' && data.error_type !== 'compaction_in_progress') {
            onContextCompaction({ status: 'failed', silent: true })
          }
          addMessage({
            role: 'system',
            content: `Error: ${data.message}`,
            timestamp: new Date().toISOString(),
            // A stored team-prompt pin blocks the conversation (issue #1169):
            // offer its owner the clear, for the conversation the server named.
            ...(data.recovery === 'clear_team_prompt' && typeof data.conversation_id === 'string' && data.conversation_id
              ? {
                  recovery: {
                    action: 'clear_team_prompt',
                    conversationId: data.conversation_id,
                    problem: data.pin_problem || null,
                    // The pin revision the refusal saw: the clear is refused if it moved since.
                    revision: Number.isInteger(data.prompt_library_pin_revision) ? data.prompt_library_pin_revision : null,
                  },
                }
              : {}),
          })
          break
        case 'agent_step_update':
          setCurrentAgentStep(data.current_step)
          break
        case 'agent_final_response':
          setIsThinking(false)
          clearAgentRunning()
          if (typeof setIsSynthesizing === 'function') setIsSynthesizing(false)
            setCurrentAgentStep(0)
            addMessage({ role: 'assistant', content: `${data.message}\n\n*Agent completed in ${data.steps_taken} steps*`, timestamp: new Date().toISOString() })
          break
        case 'file_download':
          if (data.filename && data.content_base64) {
            triggerFileDownload(data.filename, data.content_base64)
          } else if (data.error) {
            console.error('File download error:', data.error)
            addMessage({
              role: 'system',
              content: `Error: could not download ${data.filename || 'the file'} -- ${data.error}`,
              timestamp: new Date().toISOString(),
            })
          }
          break
        case 'file_attach':
          // Handle file attachment response
          if (data.success) {
            // File was successfully attached - add to attachments state
            if (typeof addAttachment === 'function' && data.s3_key) {
              addAttachment(data.s3_key)
            }

            // Try to update pending event in-place, fallback to adding new message
            if (typeof resolvePendingFileEvent === 'function' && data.s3_key) {
              resolvePendingFileEvent(data.s3_key, 'file-attached', `Added '${data.filename || 'file'}' to this session.`)
            } else {
              addMessage({
                role: 'system',
                type: 'system',
                subtype: 'file-attached',
                text: `Added '${data.filename || 'file'}' to this session.`,
                meta: { fileId: data.s3_key, fileName: data.filename, source: 'library' },
                timestamp: new Date().toISOString(),
                id: `file_attach_${Date.now()}`
              })
            }
          } else {
            // File attachment failed
            // Try to update pending event in-place, fallback to adding new message
            if (typeof resolvePendingFileEvent === 'function' && data.s3_key) {
              resolvePendingFileEvent(data.s3_key, 'file-attach-error', `Failed to add file to session: ${data.error || 'Unknown error'}`)
            } else {
              addMessage({
                role: 'system',
                type: 'system',
                subtype: 'file-attach-error',
                text: `Failed to add file to session: ${data.error || 'Unknown error'}`,
                meta: { fileId: data.s3_key, source: 'library' },
                timestamp: new Date().toISOString(),
                id: `file_attach_error_${Date.now()}`
              })
            }
          }
          break
        case 'tool_approval_request':
            // Handle tool approval request - stop thinking and add as a message in the chat.
            // Restore and a second copy of the same request must not stack cards.
            try { setIsThinking(false) } catch { /* no-op */ }
          appendOnce(
            mapMessages,
            addMessage,
            withIdentity({
              role: 'system',
              content: `Tool Approval Required: ${data.tool_name}`,
              type: 'tool_approval_request',
              tool_call_id: data.tool_call_id,
              tool_name: data.tool_name,
              arguments: data.arguments || {},
              allow_edit: data.allow_edit !== false,
              admin_required: data.admin_required || false,
              // False when the server kept this call on the gate on purpose
              // (a policy hook escalation or a launched child): the
              // auto-approve switch must not answer it. Absent from older
              // servers, which means the old behaviour.
              auto_approvable: data.auto_approvable !== false,
              // Always allow (#1310): whether the server can keep the choice,
              // and why a tool the user had allowed is asking again.
              can_always_allow: data.can_always_allow,
              asking_again: data.asking_again,
              status: 'pending',
              timestamp: new Date().toISOString()
            }, data),
            msg => samePendingApproval(msg, data),
          )
          break
        case 'tool_always_allow_result':
          if (typeof onAlwaysAllowResult === 'function') onAlwaysAllowResult(data)
          break
        case 'tool_approval_settled':
          // The request was already answered, on this tab or another. Mark the
          // card and leave the turn running.
          // An expired approval says so; it is not a rejection by the user.
          mapMessages(prev => {
            const list = Array.isArray(prev) ? prev : []
            const target = addressedApprovalIndex(list, data)
            if (target === -1) return list
            return list.map((msg, i) => (i === target ? {
              ...msg,
              status: settledApprovalStatus(data),
              already_resolved: true,
            } : msg))
          })
          break
        case 'elicitation_request': {
          // Queue the request; the dialog shows one at a time, oldest first.
          // A frame naming its run but not its conversation skipped the
          // background-run routing above. When that run belongs to a
          // conversation that is not on screen, file it the same way: the
          // server asks again when that conversation is reopened.
          const runConversation = !data.conversation_id ? conversationOfRun(data.run_id) : null
          const visibleNow = typeof getVisibleConversationId === 'function' ? getVisibleConversationId() : null
          if (runConversation && runConversation !== visibleNow) {
            if (typeof onRunStatus === 'function') {
              onRunStatus({ type: 'background_activity', conversation_id: runConversation, run_id: data.run_id, frame: data })
            }
            break
          }
          try { setIsThinking(false) } catch { /* no-op */ }
          if (typeof enqueueElicitation === 'function') {
            enqueueElicitation({
              elicitation_id: data.elicitation_id,
              tool_call_id: data.tool_call_id,
              tool_name: data.tool_name,
              message: data.message,
              response_schema: data.response_schema,
              mode: data.mode === 'url' ? 'url' : 'form',
              url: data.url,
              // What a later execution snapshot is matched against.
              run_id: data.run_id,
              execution_revision: data.execution_revision,
              // Which conversation it is shown with; see scopeElicitations.
              // A frame that names none is applied to the conversation on
              // screen (only a background run's frames are filed elsewhere),
              // so it is scoped to its run's conversation or to that one.
              conversation_id: data.conversation_id
                || conversationOfRun(data.run_id)
                || (typeof getVisibleConversationId === 'function' ? getVisibleConversationId() : null)
                || null
            })
          } else {
            console.error('enqueueElicitation is not available', {
              toolName: data && data.tool_name,
              enqueueElicitationType: typeof enqueueElicitation
            })
          }
          break
        }
        case 'elicitation_settled':
          // The question was answered (here, in another tab, or by a timeout
          // on the server). Take it out of the queue if it is still there.
          if (typeof settleElicitation === 'function' && data.elicitation_id) {
            settleElicitation(data.elicitation_id)
          }
          break
        case 'intermediate_update':
          handleIntermediateUpdate(data)
          break
        case 'agent_control':
          // Client→server message type (e.g. stop). Silently ignore if echoed back (#54).
          break
        case 'session_ended':
          // The server ended the OIDC login behind this socket and is about
          // to close it with 4401. Stop the turn cleanly instead of leaving
          // the thinking spinner running into a misleading timeout error.
          setIsThinking(false)
          clearAgentRunning()
          if (typeof setIsSynthesizing === 'function') setIsSynthesizing(false)
          setCurrentAgentStep(0)
          if (typeof setAgentPendingQuestion === 'function') setAgentPendingQuestion(null)
          endTokenStream()
          addMessage({
            role: 'system',
            content: 'Your session ended. Sign in again, then resend your message.',
            type: 'warning',
            timestamp: new Date().toISOString(),
          })
          break
        default:
          // New backend sends { type: 'agent_update', update_type: '...' }
          if (data.type === 'agent_update' && data.update_type) {
            handleAgentUpdate(data)
          } else if (data.update_type === 'agent_update' && data.data) {
            // legacy wrapping
            handleAgentUpdate(data.data)
          } else {
            console.warn('Unknown WebSocket message type:', data.type, Object.keys(data || {}))
          }
          break
      }
    } catch (e) {
      console.error('Error handling WebSocket message', e, data)
    }
  }

  return handleWebSocketMessage
}
