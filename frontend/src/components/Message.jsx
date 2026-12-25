import DOMPurify from 'dompurify'
import { renderMarkdownWithMath } from '../utils/mathMarkdownRenderer'
import { useChat } from '../contexts/ChatContext'
import { memo, useEffect, useId, useRef, useState } from 'react'
import { Copy, Pencil, RotateCcw } from 'lucide-react'
import { DOMPURIFY_CONFIG } from '../utils/markdownRenderer'
import {
  extractSourceLabels,
  processCitationBadges,
  processReferencesSection,
  renderReferencesSection,
} from '../utils/ragCitations'
import { processMessageContent } from '../utils/messageContent'
import { copyMessageContent } from '../utils/clipboard'
import { useCodeBlockCopy } from '../hooks/useCodeBlockCopy'
import {
  filterArgumentsForDisplay,
  processToolResult,
  downloadReturnedFile,
} from '../utils/toolResultUtils'
import { resolveAutoApproved } from '../utils/toolApproval'
import { useIsPrinting } from '../hooks/useIsPrinting'
import ToolApprovalMessage from './ToolApprovalMessage'
import ToolElapsedTime from './ToolElapsedTime'
import ToolNameLabel from './ToolNameLabel'
import ContextCheckpointRow from './ContextCheckpointRow'
import TeamPromptRecovery from './TeamPromptRecovery'
import ReadAloudButton from './ReadAloudButton'
import { MESSAGE_ACTION_BUTTON, USER_MESSAGE_ACTION_BUTTON, HOVER_REVEAL } from '../utils/messageActionStyles'

// Feature flag: Perplexity-style inline citations & references for RAG.
// Off by default; enable at Vite build time with VITE_FEATURE_RAG_CITATIONS=true.
const ragCitationsEnabled =
  import.meta.env.VITE_FEATURE_RAG_CITATIONS === 'true'

const Message = ({ message, userIndex = null, onRewind = null, onCorrect = null }) => {
  const { appName, downloadFile, isSynthesizing, settings } = useChat()
  const debugMode = settings?.debugMode || false
  // Compact transcript (default on) renders tool/approval/system rows as dense,
  // chrome-less lines. When the user turns it off in Settings, those rows fall
  // back to the classic avatar + author-header bubble layout (#673).
  const compactMessages = settings?.compactMessages !== false
  // Stable per-message scope for citation anchor IDs — prevents collisions
  // when multiple RAG responses exist in the same conversation.
  const rawId = useId()
  const messageScope = rawId.replace(/:/g, '')

  // Collapsed tool details are mounted only while the page is being printed —
  // see the hook for why they are not simply always rendered (#774).
  const isPrinting = useIsPrinting()

  // A tool call collapses to a single summary line by default; expanding reveals
  // its input arguments and output together. Persisted to localStorage so the
  // choice sticks across reloads. Debug mode always starts expanded.
  const [toolDetailsCollapsed, setToolDetailsCollapsed] = useState(() => {
    if (debugMode) return false
    // Guard storage access: blocked storage (privacy mode) or a corrupted value
    // can throw, and this runs during render — an exception would break the message.
    try {
      const saved = localStorage.getItem('toolDetailsCollapsed')
      return saved !== null ? JSON.parse(saved) : true
    } catch {
      return true
    }
  })

  useEffect(() => {
    try {
      localStorage.setItem('toolDetailsCollapsed', JSON.stringify(toolDetailsCollapsed))
    } catch {
      /* ignore */
    }
  }, [toolDetailsCollapsed])

  const isUser = message.role === 'user'
  const isSystem = message.role === 'system'

  // "Compact" rows are everything that isn't core user/assistant prose: tool
  // calls, tool logs, agent-loop meta, tool-approval prompts, and system
  // notices. They render without the avatar / author-header / bubble chrome to
  // reclaim vertical space; the approval prompt stays fully interactive. The
  // user can opt out (compactMessages off) to restore the classic bubble look.
  const isCompactType =
    message.type === 'tool_call' ||
    message.type === 'tool_log' ||
    message.type === 'tool_approval_request' ||
    message.type === 'agent_status' ||
    message.type === 'agent_reason' ||
    message.type === 'agent_observe' ||
    isSystem
  // A compaction marker is a divider in the transcript, never a bubble.
  const isCompact = (compactMessages && isCompactType) || message.type === 'context_checkpoint'

  const handleCopyMessage = (event) => {
    event.preventDefault()
    copyMessageContent(message.content, event.currentTarget)
  }

  // Edit-and-resubmit a previous user prompt (issue #142). The pencil affordance
  // is only wired up for user messages and only when a rewind handler is passed.
  const canRewind = isUser && typeof onRewind === 'function' && userIndex !== null && !message._streaming
  // Fine-tune capture "correct this turn" affordance (issue #622). Only on plain
  // assistant text messages, and only when a correction handler is wired up
  // (which the parent gates on the feature flag + the user's capture consent).
  const canCorrect = message.role === 'assistant' && !message.type && typeof onCorrect === 'function' && !message._streaming
  // Read-aloud (issue #1251) is for finished assistant prose: not a tool or
  // status row, and not a reply that is still streaming or a replayed
  // fragment, which would be read as if it were the whole answer. A live
  // reply carries no type; the same reply reloaded from history is typed
  // 'chat'. The button decides for itself whether the capability is
  // available and shown.
  const isProse = !message.type || message.type === 'chat'
  const canReadAloud = message.role === 'assistant' && isProse && !message._streaming &&
    !message._replayed && typeof message.content === 'string' && message.content.trim().length > 0
  const [isEditing, setIsEditing] = useState(false)
  const [editValue, setEditValue] = useState('')
  const editRef = useRef(null)
  const editButtonRef = useRef(null)
  // The replay marker's live region must mount empty and fill afterwards:
  // entering the tree already populated (which is exactly what a reopen does
  // -- the seed renders streaming+replayed on its first frame) is what
  // screen readers routinely skip, leaving the incomplete answer
  // unannounced. Filling in an effect makes it a content change in an
  // existing region, which is announced.
  const [showReplayMarker, setShowReplayMarker] = useState(false)
  useEffect(() => {
    setShowReplayMarker(Boolean(message._streaming && message._replayed))
  }, [message._streaming, message._replayed])

  // The replay marker, one definition for both the full bubble and the
  // marker-only seed below. The live region stays mounted for the bubble's
  // streaming lifetime and only its contents toggle (see the effect above).
  //
  // Two different things can be true of a replayed row (issue #1193). A text
  // bubble is an answer segment that is genuinely incomplete, and says so. A
  // seed the run has already moved past (`_stepAdvanced`) is not an answer
  // at all: the view has since shown newer steps, so "it will refresh when
  // the response finishes" would call a transcript stale that is visibly
  // keeping up. It then only says the run is still going -- and ChatArea
  // drops even that when the agent-run status already does.
  const runOnlyMarker = Boolean(message._seed && message._stepAdvanced)
  const replayMarker = message._streaming && (
    <div
      className={showReplayMarker ? 'mt-2 text-xs text-gray-400 italic flex items-center gap-1.5' : 'sr-only'}
      data-testid={showReplayMarker ? (runOnlyMarker ? 'stream-replay-run-active' : 'stream-replay-in-progress') : undefined}
      role="status"
    >
      {showReplayMarker && (
        <>
          <span className="inline-block w-1.5 h-1.5 rounded-full bg-blue-400 animate-pulse" aria-hidden="true" />
          {runOnlyMarker
            ? 'Still working — new steps appear here as they finish.'
            : 'Answer in progress — it will refresh when the response finishes.'}
        </>
      )}
    </div>
  )
  // Set when the editor closes via Cancel/Esc so focus returns to the pencil
  // trigger (rather than falling back to <body>) for keyboard/screen-reader users.
  const restoreFocusRef = useRef(false)

  // Autosize the editor to its content (capped ~10 rows) so a long single-line
  // prompt is readable -- sizing by '\n' count alone ignored wrapped lines and
  // allocated a throwaway split array on every keystroke.
  const autosizeEditor = (el) => {
    if (!el) return
    el.style.height = 'auto'
    const maxPx = 10 * 24 // ~10 rows at a 24px line height
    el.style.height = `${Math.min(el.scrollHeight, maxPx)}px`
  }

  useEffect(() => {
    if (isEditing && editRef.current) {
      const el = editRef.current
      el.focus()
      // Place the caret at the end of the prefilled text.
      el.setSelectionRange(el.value.length, el.value.length)
      autosizeEditor(el)
    } else if (!isEditing && restoreFocusRef.current) {
      restoreFocusRef.current = false
      // The pencil button re-mounts once isEditing flips false; focus it now.
      editButtonRef.current?.focus()
    }
  }, [isEditing])

  const startEdit = () => {
    setEditValue(message.content || '')
    setIsEditing(true)
  }

  const cancelEdit = () => {
    restoreFocusRef.current = true
    setIsEditing(false)
    setEditValue('')
  }

  const submitEdit = () => {
    const next = editValue.trim()
    if (!next) return
    // Keep the editor open (and the edits intact) if the rewind is rejected --
    // e.g. blocked while a response is still streaming, where onRewind returns
    // false. Only close on success so the user never loses an edit to a toast.
    const accepted = onRewind(userIndex, next)
    if (accepted !== false) {
      setIsEditing(false)
      setEditValue('')
    }
  }

  const handleEditKeyDown = (event) => {
    if (event.key === 'Escape') {
      event.preventDefault()
      cancelEdit()
    } else if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault()
      submitEdit()
    }
  }

  // Delegate code-block copy clicks on this message's own container rather
  // than `document`. A document-level listener per Message multiplies the
  // handler count by the number of messages in the chat, so one click fired
  // `copyCodeBlock` N times — wasteful even when idempotent.
  const containerRef = useCodeBlockCopy()

  // Avatar and status fills are fixed palette colours, so their text is fixed
  // too (AA in every theme): white on green-700/blue-600, black on yellow-600.
  const avatarBg = isUser ? 'bg-green-700 text-white' : isSystem ? 'bg-yellow-600 text-black' : 'bg-blue-600 text-white'
  const avatarText = isUser ? 'Y' : isSystem ? 'S' : 'A'
  const authorName = isUser ? 'You' : isSystem ? 'System' : appName

  // Tool auto-approval is handled inside ToolApprovalMessage. An auto-approved
  // call gets no transcript row of its own (#762) — the tool_call row that
  // follows names the same tool a moment later — but the component still has to
  // mount, because it owns the effect that sends the approval. Rendering it
  // inside a hidden wrapper keeps it mounted while contributing no height and
  // no `space-y-4` gap to the transcript (the HTML `hidden` attribute is what
  // Tailwind's space-y selector excludes; see the early-return markup below).
  const isHiddenApprovalRow =
    message.type === 'tool_approval_request' && resolveAutoApproved(message, settings)

  const renderContent = () => {
    if (message.type === 'tool_approval_request') {
      return <ToolApprovalMessage message={message} compact={compactMessages} />
    }

    // Handle tool call messages (both regular and agent mode use same UI).
    // Collapsed to a single summary line by default; expanding reveals the
    // input arguments and output together.
    if (message.type === 'tool_call') {
      const isToolActive = message.status === 'calling' || message.status === 'in_progress' || message.status === 'sleeping'
      const argCount = message.arguments ? Object.keys(message.arguments).length : 0
      const hasDetails = argCount > 0 || message.result != null
      // A call the user stopped is not a tool error, so it gets its own
      // neutral treatment (#755). An approval that expired or was rejected
      // is a failed call with its own label. Any other unrecognized status
      // falls through to the neutral style.
      const wasInterrupted = message.status === 'interrupted'
      const expired = message.status === 'expired'
      const rejected = message.status === 'rejected'
      const failed = message.status === 'failed' || expired || rejected
      // Each terminal state is named explicitly. An unrecognized status (a
      // legacy row saved without one, or a state added later) must not claim
      // the user stopped the call, nor that it failed.
      const succeeded = message.status === 'completed'
      // A long-running call the MCP server moved to a background task.
      const inBackground = isToolActive && message.backgroundTask === true && message.status !== 'sleeping'
      const statusLabel =
        inBackground ? 'BACKGROUND TASK' :
        message.status === 'calling' ? 'CALLING' :
        message.status === 'in_progress' ? 'IN PROGRESS' :
        message.status === 'sleeping' ? 'SLEEPING' :
        succeeded ? 'SUCCESS' :
        expired ? 'EXPIRED' :
        rejected ? 'REJECTED' :
        failed ? 'FAILED' :
        wasInterrupted ? 'STOPPED' : 'NO STATUS'
      const statusColor =
        isToolActive ? 'bg-blue-600 text-white' :
        succeeded ? 'bg-green-700 text-white' :
        failed ? 'bg-red-600 text-white' : 'bg-gray-600 text-gray-100'
      // Compact rows show the outcome as a glyph rather than a text pill so the
      // whole row fits one line on a phone (#762).
      const statusGlyph =
        succeeded ? '✓' : failed ? '✗' : wasInterrupted ? '⏹' : '–'
      const statusGlyphColor =
        succeeded ? 'atlas-fg-success' : failed ? 'atlas-fg-danger' : 'text-gray-400'
      // The compact toggle controls chrome only (avatar / author-header / bubble
      // + badge sizing). The collapse behavior is shared across both modes, so
      // details start collapsed and expand on click either way — matching the
      // pre-#673 layout, where tool input/output were collapsible and defaulted
      // collapsed. (Debug mode seeds toolDetailsCollapsed=false → expanded.)
      const showDetails = !toolDetailsCollapsed
      // Collapsed rows still have to appear in the PDF (#774), but only while
      // printing: mounting every row's serialized arguments and result all the
      // time would cost a JSON.stringify and a hidden <pre> per tool call on
      // screen, and MCP results are not size-bounded.
      // `hasDetails` also guards the print path: a compact row carries the
      // server name in this block, but a classic row with no arguments and no
      // result has nothing to show, and an empty wrapper would print as a
      // band of indented whitespace.
      const printableDetails = hasDetails || (compactMessages && !!message.server_name)
      const renderDetails = showDetails || (isPrinting && printableDetails)
      return (
        <div className="text-gray-200 selectable-markdown">
          {/* Compact: single clickable summary line. Classic: static badge row. */}
          {compactMessages ? (
            /* One line at 390px (#762): triangle + status glyph + tool name.
               The server name is dropped — it is usually a prefix of the tool
               name (`basic_fns` beside `basic_fns_bash`); it moves into the
               expanded detail. The param count goes too — the triangle already
               signals that there is something to expand. */
            <button
              onClick={() => hasDetails && setToolDetailsCollapsed(!toolDetailsCollapsed)}
              className={`no-print-hide w-full min-w-0 text-left flex flex-wrap items-center gap-2 ${hasDetails ? 'cursor-pointer hover:text-gray-50' : 'cursor-default'} transition-colors`}
              type="button"
              aria-expanded={hasDetails ? !toolDetailsCollapsed : undefined}
            >
              {hasDetails && (
                <span className={`text-gray-400 text-xs flex-shrink-0 transform transition-transform duration-200 ${toolDetailsCollapsed ? 'rotate-0' : 'rotate-90'}`}>
                  ▶
                </span>
              )}
              {isToolActive ? (
                /* Active spinner: labelled for screen readers and hover so the
                   spinning state is announced as "CALLING"/"IN PROGRESS" instead
                   of nothing. Mirrors the outcome-glyph path below. */
                <svg
                  className="w-3.5 h-3.5 spinner text-blue-400 flex-shrink-0"
                  xmlns="http://www.w3.org/2000/svg"
                  fill="none"
                  viewBox="0 0 24 24"
                  role="img"
                  aria-label={statusLabel}
                  title={statusLabel}
                >
                  <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4"></circle>
                  <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                </svg>
              ) : (
                /* A colored glyph instead of a text pill — the outcome is
                   binary, and the pill cost more horizontal room than the tool
                   name it sat beside. Labelled for screen readers and hover. */
                <span
                  className={`flex-shrink-0 text-sm leading-none ${statusGlyphColor}`}
                  role="img"
                  aria-label={statusLabel}
                  title={statusLabel}
                >
                  {statusGlyph}
                </span>
              )}
              <ToolNameLabel toolName={message.tool_name} className="font-medium text-sm min-w-0 break-words" />
              {isToolActive && <ToolElapsedTime timestamp={message.timestamp} toolName={message.tool_name} arguments={message.arguments} progressRaw={message.progressRaw} />}
              {inBackground && <span className="text-xs text-blue-300 flex-shrink-0">running in the background</span>}
            </button>
          ) : (
            <button
              onClick={() => hasDetails && setToolDetailsCollapsed(!toolDetailsCollapsed)}
              className={`no-print-hide w-full min-w-0 text-left flex flex-wrap items-center gap-2 mb-3 ${hasDetails ? 'cursor-pointer hover:text-gray-50' : 'cursor-default'} transition-colors`}
              type="button"
              aria-expanded={hasDetails ? !toolDetailsCollapsed : undefined}
            >
              {hasDetails && (
                <span className={`text-gray-400 text-sm transform transition-transform duration-200 ${toolDetailsCollapsed ? 'rotate-0' : 'rotate-90'}`}>
                  ▶
                </span>
              )}
              {isToolActive && (
                <svg
                  className="w-4 h-4 spinner text-blue-400 flex-shrink-0"
                  xmlns="http://www.w3.org/2000/svg"
                  fill="none"
                  viewBox="0 0 24 24"
                  role="img"
                  aria-label={statusLabel}
                  title={statusLabel}
                >
                  <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4"></circle>
                  <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                </svg>
              )}
              <span className={`px-2 py-1 rounded text-xs font-medium flex-shrink-0 ${statusColor}`}>
                {statusLabel}
              </span>
              <ToolNameLabel toolName={message.tool_name} className="font-medium min-w-0 break-words" />
              <span className="text-gray-400 text-sm min-w-0 break-words">({message.server_name})</span>
              {isToolActive && <ToolElapsedTime timestamp={message.timestamp} toolName={message.tool_name} arguments={message.arguments} progressRaw={message.progressRaw} />}
              {inBackground && <span className="text-xs text-blue-300 flex-shrink-0">running in the background</span>}
            </button>
          )}

          {/* Progress Section (shows when in progress or progress data available) */}
          {(() => {
            const hasProgressData = (
              message.status === 'in_progress' ||
              typeof message.progress === 'number' ||
              (message.progressRaw && (typeof message.progressRaw.progress === 'number' || typeof message.progressRaw.total === 'number'))
            )
            if (!hasProgressData) return null

            let percent = null
            let label = ''
            const raw = message.progressRaw || {}

            if (typeof raw.progress === 'number' && typeof raw.total === 'number' && raw.total > 0) {
              percent = Math.round(Math.min(100, Math.max(0, (raw.progress / raw.total) * 100)))
              label = `${raw.progress}/${raw.total}`
            } else if (typeof message.progress === 'number') {
              const p = message.progress <= 1 ? Math.round(message.progress * 100) : Math.round(message.progress)
              percent = Math.min(100, Math.max(0, p))
              label = `${percent}%`
            }

            if (percent === null) return null

            return (
              <div className="mb-4">
                <div className="flex items-center justify-between mb-1">
                  <span className="text-sm text-gray-300">Progress</span>
                  <span className="text-xs text-gray-400">{label}</span>
                </div>
                <div className="w-full bg-gray-700 rounded h-2 overflow-hidden">
                  <div className="bg-blue-600 h-2" style={{ width: `${percent}%` }} />
                </div>
              </div>
            )
          })()}

          {/* File download buttons - always visible, even when details are collapsed */}
          {message.result && (() => {
            let parsedResult = message.result
            if (typeof message.result === 'string') {
              try {
                parsedResult = JSON.parse(message.result)
              } catch {
                parsedResult = message.result
              }
            }

            // Check for meta_data.output_files (tool generated files)
            const hasOutputFiles = parsedResult &&
              typeof parsedResult === 'object' &&
              parsedResult.meta_data &&
              parsedResult.meta_data.output_files &&
              Array.isArray(parsedResult.meta_data.output_files) &&
              parsedResult.meta_data.output_files.length > 0

            // Check for multiple files (legacy format)
            const hasMultipleFiles = parsedResult &&
              typeof parsedResult === 'object' &&
              parsedResult.returned_files &&
              Array.isArray(parsedResult.returned_files) &&
              parsedResult.returned_file_names &&
              parsedResult.returned_file_contents

            // Check for single file (backward compatibility)
            const hasSingleFile = parsedResult &&
              typeof parsedResult === 'object' &&
              parsedResult.returned_file_name &&
              parsedResult.returned_file_base64

            if (hasOutputFiles) {
              return (
                <div className="mt-2 ml-5">
                  <div className="text-xs text-gray-400 mb-1">
                    {parsedResult.meta_data.output_files.length} file(s) available for download:
                  </div>
                  <div className="flex flex-wrap gap-2">
                    {parsedResult.meta_data.output_files.map((filename, index) => (
                      <button
                        key={index}
                        onClick={() => downloadFile(filename)}
                        className="no-print-hide bg-blue-600 hover:bg-blue-700 text-white px-2 py-1 rounded text-sm flex items-center gap-1 transition-colors max-w-full min-w-0 break-all text-left"
                        title="Download file"
                      >
                        <svg className="w-3 h-3 flex-shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 10v6m0 0l-3-3m3 3l3-3m2 8H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z" />
                        </svg>
                        {filename}
                      </button>
                    ))}
                  </div>
                </div>
              )
            } else if (hasMultipleFiles) {
              return (
                <div className="mt-2 ml-5">
                  <div className="text-xs text-gray-400 mb-1">
                    {parsedResult.returned_files.length} file(s) available for download:
                  </div>
                  <div className="flex flex-wrap gap-2">
                    {parsedResult.returned_file_names.map((filename, index) => (
                      <button
                        key={index}
                        onClick={() => downloadReturnedFile(filename, parsedResult.returned_file_contents[index])}
                        className="no-print-hide bg-blue-600 hover:bg-blue-700 text-white px-2 py-1 rounded text-sm flex items-center gap-1 transition-colors max-w-full min-w-0 break-all text-left"
                        title="Download file"
                      >
                        <svg className="w-3 h-3 flex-shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 10v6m0 0l-3-3m3 3l3-3m2 8H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z" />
                        </svg>
                        {filename}
                      </button>
                    ))}
                  </div>
                </div>
              )
            } else if (hasSingleFile) {
              return (
                <div className="mt-2 ml-5">
                  <button
                    onClick={() => downloadReturnedFile(parsedResult.returned_file_name, parsedResult.returned_file_base64)}
                    className="no-print-hide bg-blue-600 hover:bg-blue-700 text-white px-2 py-1 rounded text-sm flex items-center gap-1 transition-colors max-w-full min-w-0 break-all text-left"
                    title="Download file"
                  >
                    <svg className="w-3 h-3 flex-shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 10v6m0 0l-3-3m3 3l3-3m2 8H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z" />
                    </svg>
                    {parsedResult.returned_file_name}
                  </button>
                </div>
              )
            }

            return null
          })()}

          {/* Expanded details: input arguments + output, revealed together.
              Also mounted while printing, so the PDF shows tool input/output
              without requiring the user to expand each row first -- collapsed
              rows keep `hidden print:block`, which stays out of the on-screen
              layout and is revealed only in the print rendering (#774). */}
          {renderDetails && (
          <div className={`mt-2 ml-5 space-y-3 ${showDetails ? '' : 'hidden print:block'}`}>
            {/* The collapsed compact row drops the server name to stay on one
                line (#762), so it lives here instead — the classic row still
                shows it inline. */}
            {compactMessages && message.server_name && (
              <div className="text-xs text-gray-400">Server: {message.server_name}</div>
            )}
            {argCount > 0 && (
              <div className="border-l-2 border-blue-500 pl-3">
                <div className="text-xs font-semibold atlas-fg-info mb-1">Input Arguments</div>
                <div className={`bg-gray-900 border border-gray-700 rounded-lg p-3 overflow-y-auto ${debugMode ? 'max-h-96' : 'max-h-64'}`}>
                  {debugMode && (
                    <div className="text-xs atlas-fg-warning mb-1 font-semibold">DEBUG: Raw Arguments</div>
                  )}
                  <pre className="text-xs text-gray-300 overflow-x-auto whitespace-pre-wrap">
                    {JSON.stringify(debugMode ? message.arguments : filterArgumentsForDisplay(message.arguments), null, 2)}
                  </pre>
                </div>
              </div>
            )}
            {message.result && (
              <div className={`border-l-2 pl-3 ${failed ? 'border-red-500' : wasInterrupted ? 'border-gray-500' : 'border-green-500'}`}>
                <div className={`text-xs font-semibold mb-1 ${failed ? 'atlas-fg-danger' : wasInterrupted ? 'text-gray-400' : 'atlas-fg-success'}`}>
                  {failed ? 'Error Details' : wasInterrupted ? 'Stopped Before Result' : 'Output Result'}
                </div>
                <div className={`bg-gray-900 border border-gray-700 rounded-lg p-3 overflow-y-auto ${debugMode ? 'max-h-96' : 'max-h-64'}`}>
                  {debugMode && (
                    <div className="text-xs atlas-fg-warning mb-1 font-semibold">DEBUG: Raw Output</div>
                  )}
                  <pre className="text-xs text-gray-300 overflow-x-auto whitespace-pre-wrap">
                    {(() => {
                      if (debugMode) {
                        return typeof message.result === 'string' ? message.result : JSON.stringify(message.result, null, 2)
                      }
                      const processedResult = processToolResult(message.result)
                      return typeof processedResult === 'string' ? processedResult : JSON.stringify(processedResult, null, 2)
                    })()}
                  </pre>
                </div>
              </div>
            )}
          </div>
          )}

          {/* Synthesis indicator - shown on completed tool messages while LLM interprets results */}
          {message.status === 'completed' && isSynthesizing && (
            <div className="mt-3 flex items-center gap-2 atlas-fg-info border-t border-gray-700 pt-3">
              <svg className="w-4 h-4 spinner flex-shrink-0" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24">
                <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4"></circle>
                <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
              </svg>
              <span className="text-sm font-medium">Interpreting results...</span>
            </div>
          )}
        </div>
      )
    }

    if (isUser || isSystem) {
      if (message.type === 'context_checkpoint') {
        return <ContextCheckpointRow message={message} />
      }

      // A refusal the conversation's owner can resolve by clearing its team
      // prompt (issue #1169). Plain text, plus the action.
      if (isSystem && message.recovery?.action === 'clear_team_prompt') {
        return (
          <div>
            <div className="text-gray-200 whitespace-pre-wrap break-words">{message.content}</div>
            <TeamPromptRecovery
              conversationId={message.recovery.conversationId}
              problem={message.recovery.problem}
              revision={message.recovery.revision}
            />
          </div>
        )
      }

      if (message.type === 'agent_status') {
        // Issue #849: the run-start marker arrives with no text, so render
        // just the small "Agent" box; other agent_status rows keep their copy.
        // role="status" announces the row's *contents*, not its aria-label,
        // so the "Agent mode started" wording lives in a visually hidden
        // span inside the live region (#849 review).
        const hasContent = Boolean(message.content)
        return (
          <div
            className="flex items-center gap-2 text-sm"
            role={hasContent ? undefined : 'status'}
          >
            <span className="px-2 py-0.5 rounded text-xs font-medium bg-purple-600 text-white uppercase flex-shrink-0">
              Agent
            </span>
            {hasContent
              ? <span className="atlas-fg-agent min-w-0 break-words">{message.content}</span>
              : <span className="sr-only">Agent mode started</span>}
          </div>
        )
      }

      if (message.type === 'agent_reason' || message.type === 'agent_observe') {
        return (
          <div className="text-sm text-gray-400 italic border-l-2 border-purple-500 pl-3">
            {message.content}
          </div>
        )
      }

      if (message.type === 'tool_log') {
        const logLevel = message.log_level || message.subtype || 'info'
        let badgeColor
        let textColor

        switch (logLevel.toLowerCase()) {
          case 'error':
          case 'critical':
          case 'emergency':
            badgeColor = 'atlas-status-red'
            textColor = 'atlas-fg-danger'
            break
          case 'warning':
          case 'warn':
            badgeColor = 'atlas-status-yellow'
            textColor = 'atlas-fg-warning'
            break
          case 'alert':
            badgeColor = 'atlas-status-orange'
            textColor = 'atlas-fg-alert'
            break
          case 'info':
          case 'notice':
            badgeColor = 'atlas-status-blue'
            textColor = 'atlas-fg-info'
            break
          case 'debug':
            badgeColor = 'atlas-status-neutral'
            textColor = 'text-gray-400'
            break
          default:
            badgeColor = 'atlas-status-blue'
            textColor = 'text-gray-200'
        }

        return (
          <div className="flex items-start gap-2">
            <span className={`px-2 py-0.5 rounded text-xs font-medium ${badgeColor} uppercase flex-shrink-0`}>
              {logLevel}
            </span>
            <div className={`${textColor} text-sm font-mono min-w-0 break-words`}>
              {message.content}
            </div>
          </div>
        )
      }

      if (message.type === 'system' && message.subtype) {
        switch (message.subtype) {
          case 'file-attaching':
            return (
              <div className="atlas-fg-info italic">
                {message.text}
              </div>
            )
          case 'file-attached':
            return (
              <div className="atlas-fg-success">
                {message.text}
              </div>
            )
          case 'file-attach-error':
            return (
              <div className="atlas-fg-danger">
                {message.text}
              </div>
            )
          default:
            return <div className="text-gray-200 whitespace-pre-wrap break-words">{message.content}</div>
        }
      }
      return <div className="text-gray-200 whitespace-pre-wrap break-words">{message.content}</div>
    }

    // Render markdown for assistant messages
    const content = processMessageContent(message.content)

    try {
      // Markdown and math in one pass (shared with CanvasPanel). While the
      // reply streams, a display block still waiting for its closing
      // delimiter is held back instead of flashing as raw TeX.
      const latexRestoredHtml = renderMarkdownWithMath(content, { streaming: Boolean(message._streaming) })
      // Two citation sources, because there are two retrieval flows.
      //
      // Tools and agent mode call `atlas_search`, and the sources come back as
      // structured data on the message (issue #874). RAG mode -- sources
      // selected with no tools -- has no model turn to spend on a tool call, so
      // it still pre-injects and still appends a `**References**` markdown
      // block, which the legacy extractor scrapes back out. Structured wins
      // when both are somehow present: it is the one that knows the numbers.
      const structuredCitations = Array.isArray(message.citations) ? message.citations : null
      const hasStructured = ragCitationsEnabled && structuredCitations?.length > 0
      const hasMarkdownReferences =
        ragCitationsEnabled && !hasStructured && latexRestoredHtml.includes('References')
      const hasReferences = hasStructured || hasMarkdownReferences

      const citationHtml = hasReferences
        ? processCitationBadges(latexRestoredHtml, messageScope)
        : latexRestoredHtml
      let referencesHtml = citationHtml
      if (hasStructured) {
        referencesHtml = citationHtml + renderReferencesSection(structuredCitations, messageScope)
      } else if (hasMarkdownReferences) {
        const sourceLabels = extractSourceLabels(latexRestoredHtml)
        referencesHtml = processReferencesSection(citationHtml, messageScope, sourceLabels)
      }
      const sanitizedHtml = DOMPurify.sanitize(referencesHtml, DOMPURIFY_CONFIG)

      return (
        <div
          className="prose prose-invert max-w-none selectable-markdown"
          dangerouslySetInnerHTML={{ __html: sanitizedHtml }}
          onClick={(e) => {
            // Citation badge clicks: scroll the referenced entry into view
            // within the chat container instead of using browser fragment nav.
            const badge = e.target.closest('[data-citation-target]')
            if (!badge) return
            e.preventDefault()
            const targetId = badge.getAttribute('data-citation-target')
            const target = document.getElementById(targetId)
            if (target) {
              target.scrollIntoView({ behavior: 'smooth', block: 'center' })
              target.classList.add('rag-ref-highlight')
              setTimeout(() => target.classList.remove('rag-ref-highlight'), 2000)
            }
          }}
        />
      )
    } catch (error) {
      console.error('Error parsing markdown content:', error)
      return (
        <div className="text-gray-200">
          {/* Every other <pre> in the transcript carries its own scroller; this
              one is exempted from `overflow-wrap: anywhere` by the pre rule in
              index.css, so without one a long unbroken token in an
              already-failing message would be clipped with no way to see it. */}
          <pre className="whitespace-pre-wrap overflow-x-auto">{content}</pre>
        </div>
      )
    }
  }

  if (message.type === 'canvas_artifact') {
    // The document lives in the canvas panel, not the transcript. An empty
    // hidden node keeps the row out of the layout (including space-y gaps)
    // without putting the script into the DOM.
    return <div hidden className="hidden" />
  }

  if (isHiddenApprovalRow) {
    // Use the HTML `hidden` attribute so Tailwind's `space-y-*` utilities
    // (`> :not([hidden]) ~ :not([hidden])`) exclude this node. The `hidden`
    // utility class alone sets display:none but is not matched by that
    // attribute selector, so a leading hidden child can still force
    // margin-top onto the following sibling.
    return (
      <div hidden className="hidden">
        <ToolApprovalMessage message={message} compact={compactMessages} />
      </div>
    )
  }

  // Compact rows (tool calls, logs, agent meta, system notices) skip the avatar,
  // author header, and bubble padding so the transcript stays dense. The left
  // padding aligns their content under the assistant column (avatar w-8 + gap-3).
  if (isCompact) {
    return (
      <div ref={containerRef} className="w-full min-w-0 pl-0 sm:pl-11 pr-2 text-sm">
        {/* Retro themes back this with a transcript plate so log, tool and
            system text never sits on raw desktop wallpaper (issue #1119). */}
        <div className="atlas-transcript-row min-w-0">
          {renderContent()}
        </div>
      </div>
    )
  }

  // A marker-only seed (issue #957): a run parked between segments gets no
  // assistant chrome at all -- avatar, author and a live Copy button around no
  // content reads as a broken reply and copies an empty string, and even a
  // bare gray bubble reads as a separate (empty) assistant message. It is a
  // status line aligned with the transcript, not a message. ChatArea skips it
  // entirely while a tool row or approval card already shows progress.
  if (message._seed) {
    return (
      <div ref={containerRef} className="w-full min-w-0 pl-0 sm:pl-11 pr-2" data-testid="stream-replay-seed">
        <div className="atlas-transcript-row min-w-0">{replayMarker}</div>
      </div>
    )
  }

  // Copy for this message. A replayed bubble holds a mid-answer fragment
  // (issue #957): copying it pastes the fragment as if it were the finished
  // reply. Copy returns when the reply completes (the flag clears on
  // STREAM_END).
  const copyButton = (extraClass, style = MESSAGE_ACTION_BUTTON) => (
    <button
      key="copy"
      onClick={handleCopyMessage}
      className={`copy-message-button ${extraClass} ${style}`}
      title="Copy message to clipboard"
      type="button"
    >
      <Copy className="w-4 h-4" aria-hidden="true" />
    </button>
  )

  // User-message actions (Edit, Copy) stay in the bubble's header row and
  // reveal on hover or focus (always on touch screens, index.css): the
  // header row is there anyway, so they cost no height, and a user prompt is
  // short enough that the top is never far away.
  const headerButtons = []
  if (isUser && !isEditing) {
    if (canRewind) {
      headerButtons.push(
        <button
          key="edit"
          ref={editButtonRef}
          onClick={startEdit}
          className={`edit-message-button ${HOVER_REVEAL} ${USER_MESSAGE_ACTION_BUTTON}`}
          title="Edit and resubmit (replaces the rest of the conversation)"
          aria-label="Edit and resubmit message"
          type="button"
        >
          <Pencil className="w-4 h-4" aria-hidden="true" />
        </button>
      )
    }
    if (!message._replayed) headerButtons.push(copyButton(HOVER_REVEAL, USER_MESSAGE_ACTION_BUTTON))
  }

  // Assistant actions sit in a row under the reply (issue #1268), where the
  // reader finishes a long answer, and are always visible -- a touch screen
  // cannot hover. Order follows the reader's likely next step: copy, listen,
  // then the rarer correction. Nothing on a reply that is still streaming:
  // its text is not final, and a row that slides down with every token is
  // noise.
  const actionButtons = []
  if (!isUser && !isSystem && !message._streaming) {
    if (!message._replayed) actionButtons.push(copyButton(''))
    if (canReadAloud) {
      actionButtons.push(<ReadAloudButton key="read-aloud" content={message.content} />)
    }
    if (canCorrect) {
      actionButtons.push(
        <button
          key="correct"
          onClick={() => onCorrect(message)}
          className={`correct-turn-button ${MESSAGE_ACTION_BUTTON}`}
          title="Correct this turn (pick the tool the assistant should have used)"
          aria-label="Correct this turn"
          type="button"
        >
          <RotateCcw className="w-4 h-4" aria-hidden="true" />
        </button>
      )
    }
  }

  return (
    <div className={`flex items-start gap-0 sm:gap-3 ${isUser ? 'flex-row-reverse' : 'w-full'} group`}>
      <div className={`w-8 h-8 rounded-full ${avatarBg} items-center justify-center text-sm font-medium flex-shrink-0 hidden sm:flex`}>
        {avatarText}
      </div>

      {/* The bubble is a flex sibling of the avatar, so it must be allowed to
          shrink (min-w-0): with the default min-width:auto a single unbroken
          token inside would push the row past the viewport. */}
      <div ref={containerRef} className={`min-w-0 ${isUser ? 'max-w-[85%] sm:max-w-[70%] user-message-bubble' : 'flex-1 bg-gray-800'} rounded-lg p-3 sm:p-4`}>
        <div className="flex items-center justify-between mb-1 sm:mb-2">
          <div className="flex items-center gap-2">
            <div className="text-sm font-medium text-gray-300">
              {authorName}
            </div>
            {/* Agent mode indicator for system messages */}
            {isSystem && message.agent_mode && (
              <span className="px-2 py-1 rounded text-xs font-medium bg-purple-600 text-white">
                AGENT
              </span>
            )}
          </div>
          {headerButtons.length > 0 && (
            <div className="flex items-center gap-1 -my-1">{headerButtons}</div>
          )}
        </div>
        {isEditing ? (
          <div className="space-y-2">
            <textarea
              ref={editRef}
              value={editValue}
              onChange={(e) => { setEditValue(e.target.value); autosizeEditor(e.target) }}
              onKeyDown={handleEditKeyDown}
              rows={2}
              className="w-full bg-gray-900 text-gray-100 border border-gray-600 rounded p-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 resize-y"
              aria-label="Edit message"
            />
            <div className="flex items-center justify-end gap-2">
              <span className="mr-auto text-xs text-gray-400">
                Resubmitting replaces the messages below. <span className="text-gray-400">Enter to send, Shift+Enter for newline, Esc to cancel.</span>
              </span>
              <button
                onClick={cancelEdit}
                className="px-3 py-1 rounded text-xs bg-gray-700 hover:bg-gray-600 border border-gray-600 text-gray-200 cursor-pointer focus:outline-none focus:ring-2 focus:ring-blue-500"
                type="button"
              >
                Cancel
              </button>
              <button
                onClick={submitEdit}
                disabled={!editValue.trim()}
                className="px-3 py-1 rounded text-xs bg-blue-600 hover:bg-blue-500 text-white cursor-pointer focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:opacity-50 disabled:cursor-not-allowed"
                type="button"
              >
                Send
              </button>
            </div>
          </div>
        ) : renderContent()}
        {message._streaming && !message._replayed && (
          // A replayed bubble (issue #957) is in a tab that receives no live
          // frames -- a live append would have cleared _replayed -- so the
          // blinking caret would animate forever over text nothing is
          // extending. The role="status" marker below is the sole indicator.
          <span className="inline-block w-2 h-4 bg-blue-400 animate-pulse ml-0.5 align-text-bottom" aria-label="Generating response..." />
        )}
        {replayMarker}
        {actionButtons.length > 0 && (
          // Code-block copy buttons stay in their own block headers.
          <div
            role="group"
            aria-label="Response actions"
            data-testid="message-actions"
            className="message-actions flex flex-wrap items-center gap-1 mt-2 -mb-1 -ml-1.5"
          >
            {actionButtons}
          </div>
        )}
      </div>
    </div>
  )
}

export default memo(Message)
