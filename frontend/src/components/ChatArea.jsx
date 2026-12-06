import { useState, useRef, useEffect, useCallback, useMemo } from 'react'
import { useChat } from '../contexts/ChatContext'
import { useAudioControls } from '../hooks/useAudioControls'
import DictationButton from './DictationButton'
import { useWS } from '../contexts/WSContext'
import { Send, Paperclip, X, Square, FileText, FileSearch, FileX, Image, Wrench, WifiOff, Sparkles } from 'lucide-react'
import Message from './Message'
import WelcomeScreen from './WelcomeScreen'
import encodeFileKeyPath from '../utils/encodeFileKeyPath'
import { autoResizeComposer, resetComposerHeight, COMPOSER_MAX_HEIGHT, COMPOSER_MAX_HEIGHT_CSS } from '../utils/composerAutoResize'
import { useComposerHeightVar } from '../hooks/useComposerHeightVar'
import { useChatTopVar } from '../hooks/useChatTopVar'
import { useShortViewport } from '../hooks/useShortViewport'
import { FOCUS_RING } from '../utils/focusRing'
import EnabledToolsIndicator from './EnabledToolsIndicator'
import PromptSelector from './PromptSelector'
import EnabledDataSourcesIndicator from './EnabledDataSourcesIndicator'
import ModelSelector from './ModelSelector'
import ToolSelector from './ToolSelector'
import WorkspaceSelector from './WorkspaceSelector'
import { withUserOrdinals } from '../utils/userMessageOrdinal'
import { searchToolAutoEnabled, isSearchSelected } from '../utils/searchToolAvailability'
import { buildCorrectionContext, flattenAvailableTools } from '../utils/captureCorrection'
import { useCaptureConsent } from '../hooks/useCaptureConsent'
import CorrectTurnModal from './CorrectTurnModal'
import AgentBusyIndicator from './AgentBusyIndicator'
import ContextUsageMeter from './ContextUsageMeter'
import { parseCompactCommand } from '../hooks/chat/useContextCompaction'
import AgentRunStatus from './AgentRunStatus'
import { openSettingsPanel } from '../utils/settingsPanelEvents'
import { useToast } from './ui/toastContext'
import { followAfterScroll, NEAR_BOTTOM_PX } from '../utils/scrollDecision'
import { currentTurnHasActiveRow, currentTurnIsSleeping } from '../utils/executionState'

const DEFAULT_MAX_FILE_SIZE_BYTES = 250 * 1024 * 1024

const formatFileSize = (bytes) => {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 MB'
  const mib = bytes / (1024 * 1024)
  if (mib >= 1) {
    return `${Number.isInteger(mib) ? mib : mib.toFixed(1)} MB`
  }
  const kib = bytes / 1024
  if (kib >= 1) {
    return `${Number.isInteger(kib) ? kib : kib.toFixed(1)} KB`
  }
  return `${bytes} bytes`
}

// The chat form wraps only the message box; Send, on the toolbar outside it,
// submits through the form attribute. There is one composer per page.
const COMPOSER_FORM_ID = 'chat-composer-form'

const ChatArea = () => {
  const [inputValue, setInputValue] = useState('')
  const [isMobile, setIsMobile] = useState(false)
  // uploadedFiles: { filename: { content: base64, extractMode: "full"|"preview"|"none" } }
  const [uploadedFiles, setUploadedFiles] = useState({})
  const [globalExtractMode, setGlobalExtractMode] = useState('full')
  const [showToolAutocomplete, setShowToolAutocomplete] = useState(false)
  const [filteredTools, setFilteredTools] = useState([])
  const [selectedToolIndex, setSelectedToolIndex] = useState(0)
  const [showFileAutocomplete, setShowFileAutocomplete] = useState(false)
  const [filteredFiles, setFilteredFiles] = useState([])
  const [selectedFileIndex, setSelectedFileIndex] = useState(0)
  const [isDragOver, setIsDragOver] = useState(false)
  // Short windows collapse the attached-file list until the user asks for it.
  const [attachedFilesOpen, setAttachedFilesOpen] = useState(false)
  const textareaRef = useRef(null)
  const messagesRef = useRef(null)
  const followBottomRef = useRef(true)
  const scrollGeometryRef = useRef(null)
  const scrollIntentRef = useRef(null)
  const fileInputRef = useRef(null)
  const dragCounterRef = useRef(0)
  const composerRef = useRef(null)
  const chatRootRef = useRef(null)
  
  const {
    messages,
    conversationNavigationVersion,
    isWelcomeVisible,
    isThinking,
    isAgentRunning,
    isSynthesizing,
    sendChatMessage,
    rewindAndResubmit,
    sendCaptureCorrection,
    currentModel,
    models,
    llmGateways,
    tools,
    selectedTools,
    toggleTool,
    sessionFiles,
    agentModeAvailable,
    agentModeEnabled,
    setAgentModeEnabled,
    currentAgentStep,
    agentPendingQuestion,
    setAgentPendingQuestion,
    stopAgent,
    stopStreaming,
    isStreaming,
    answerAgentQuestion,
    fileExtraction,
    selectedDataSources,
    effectiveDataSources,
    features,
    fileUpload,
    appName,
    user,
    followUpSuggestions,
    setFollowUpSuggestions,
    settings,
    contextCompaction,
  } = useChat()
  const { isConnected, connectionStatus, sessionEnded, authRequired, reauthenticate } = useWS()
  const audioControls = useAudioControls()
  const toast = useToast()
  // Optional onboarding copy can be switched off in Tools and Settings.
  // Warnings, state, and actions never depend on it.
  const reduceHelpText = settings?.reduceHelpText === true
  // Send a dictated draft as soon as it is transcribed (issue #1269). Off
  // unless the user turned it on.
  const autoSubmitDictation = settings?.autoSubmitDictation === true
  // The question card and the footer's "waiting for your answer" row share
  // one condition, so the row never points at a card that is not shown. It
  // does not depend on the Agent Mode toggle: that governs future sends, and
  // turning it off mid-run must not hide a live run's question. Stop, error,
  // max-steps, and completion all clear the question, so it never outlives
  // its run.
  const showAgentQuestion = !!agentPendingQuestion
  const agentRunActive = isAgentRunning || showAgentQuestion
  const maxFileSizeBytes = fileUpload?.max_file_size_bytes || DEFAULT_MAX_FILE_SIZE_BYTES

  // Selected data sources imply the built-in search tool (issue #1102), so
  // such a turn does have something for the agent loop to call -- the
  // "agent mode has nothing to act on" callout must not claim otherwise.
  const searchAutoEnabled = searchToolAutoEnabled({
    tools,
    effectiveDataSources,
    currentModel,
    models,
    selectedTools,
    searchWithOutboundTools: features?.atlas_search_with_outbound_tools,
    builtinNames: features?.atlas_builtin_tools
  })
  // The implied search tool counts only when the user did not tick it
  // themselves -- it is already in the selection if they did.
  const effectiveToolCount = (selectedTools?.size || 0)
    + (searchAutoEnabled && !isSearchSelected(selectedTools) ? 1 : 0)

  // Pair each message with its rewind ordinal once per messages change, rather
  // than re-running the two-pass scan on every render (incl. each streamed token).
  const messagesWithOrdinals = useMemo(() => withUserOrdinals(messages), [messages])
  // The marker-only replay seed (a run reopened between segments) is internal
  // reconciliation state. While a tool row or approval card of the current
  // turn already shows the run is alive, drawing it as well would stack a
  // second status indicator under that row, so it is not rendered.
  const hideReplaySeed = useMemo(() => currentTurnHasActiveRow(messages, settings), [messages, settings])
  // A seed the run has moved past (issue #1193) no longer marks an unfinished
  // answer, only a run that is still going. The agent-run status and the busy
  // row already say that for an agent run, so the seed is not drawn a third
  // time; a run with neither indicator keeps it as its one sign of life.
  const hideAdvancedSeed = isAgentRunning

  // Fine-tune capture "correct this turn" (issue #622). Only fetch consent and
  // wire the affordance when the feature flag is on; the per-message control is
  // shown only when the user has opted in (user_enabled) AND the flag is set.
  const captureFeatureEnabled = !!features?.finetune_capture
  const { fetchConsent: fetchCaptureConsent, userEnabled: captureUserEnabled } = useCaptureConsent()
  useEffect(() => {
    if (captureFeatureEnabled) fetchCaptureConsent()
  }, [captureFeatureEnabled, fetchCaptureConsent])

  const correctionsEnabled = captureFeatureEnabled && captureUserEnabled
  const correctionToolOptions = useMemo(() => flattenAvailableTools(tools), [tools])
  // Pending correction context built from the assistant turn being corrected.
  const [pendingCorrection, setPendingCorrection] = useState(null)

  // Open the correction modal for the assistant message at `messageIndex`.
  const handleOpenCorrection = useCallback((messageIndex) => {
    const ctx = buildCorrectionContext(messages, messageIndex)
    if (!ctx) return
    setPendingCorrection(ctx)
  }, [messages])
  // `Message` is memoized, but a fresh `() => handleOpenCorrection(index)` arrow
  // per render made every message's props change on every render -- so each
  // keystroke in the composer re-rendered and re-reconciled the whole transcript,
  // which is how typing ends up shifting previously rendered messages (#866).
  // Rebuild these closures only when the message list or the feature gate moves.
  const correctionHandlers = useMemo(
    () =>
      correctionsEnabled
        ? messagesWithOrdinals.map((_, index) => () => handleOpenCorrection(index))
        : [],
    [correctionsEnabled, messagesWithOrdinals, handleOpenCorrection]
  )

  const handleSubmitCorrection = useCallback((chosenTool, note) => {
    if (!pendingCorrection) return
    const sent = sendCaptureCorrection(
      pendingCorrection.userIndex,
      pendingCorrection.content,
      chosenTool,
      { note, rejected: pendingCorrection.rejected }
    )
    if (sent) {
      followBottomRef.current = true
      scrollGeometryRef.current = null
      scrollIntentRef.current = null
    }
    setPendingCorrection(null)
  }, [pendingCorrection, sendCaptureCorrection])

  // Whether the currently selected model supports vision (image) input
  const currentModelSupportsVision = models?.some(
    m => m.name === currentModel && m.supports_vision === true
  ) ?? false

  // Whether the currently selected model supports tool/function calling
  // Gateway model keys are opaque; name the model and its team instead.
  const currentModelEntry = models?.find(m => m?.name === currentModel)
  const currentModelLabel = currentModelEntry?.display_name || currentModel
  // Tri-state for the Agent Mode callout: null while the model list is still
  // loading or the stored model is not in it, so the callout never claims a
  // model "does not support tools" when that is only unknown.
  const currentModelToolSupport = currentModelEntry
    ? currentModelEntry.supports_tools !== false
    : null
  // The selected-tools warning only fires on a known "no": an empty list
  // while models load, or a stale stored model, is not evidence either way.
  const currentModelSupportsTools = currentModelToolSupport !== false

  // Auto-resize textarea. Delegated so the measurement cannot displace the
  // transcript's scroll position while the user types (#866).
  const autoResizeTextarea = () => {
    autoResizeComposer(textareaRef.current, messagesRef.current, COMPOSER_MAX_HEIGHT)
  }

  // Keep --atlas-composer-height in sync so floating controls (the feedback
  // button) can sit above the composer instead of on top of Send.
  useComposerHeightVar(composerRef)

  // Keep --atlas-chat-top in sync so phone toolbar panels, which open up
  // from the composer, stop at the chrome (header and banners) above.
  useChatTopVar(chatRootRef)

  // Short windows (issue #1135) cap the composer in CSS and collapse the
  // pieces that were stacking into a second screen of controls.
  const shortViewport = useShortViewport()
  const attachedFileCount = Object.keys(uploadedFiles).length
  const showAttachedFiles = attachedFileCount > 0 && (!shortViewport || attachedFilesOpen)

  useEffect(() => {
    if (attachedFileCount === 0 && attachedFilesOpen) setAttachedFilesOpen(false)
  }, [attachedFileCount, attachedFilesOpen])

  // Check for mobile screen size
  useEffect(() => {
    const checkMobile = () => {
      setIsMobile(window.innerWidth < 768)
    }
    
    checkMobile()
    window.addEventListener('resize', checkMobile)
    return () => window.removeEventListener('resize', checkMobile)
  }, [])

  // Focus message input on page load
  useEffect(() => {
    const focusInput = () => {
      if (textareaRef.current && !isMobile) { // Don't auto-focus on mobile to prevent keyboard popup
        textareaRef.current.focus()
      }
    }
    
    // Focus after a brief delay to ensure the component is fully rendered
    const timeoutId = setTimeout(focusInput, 200)
    return () => clearTimeout(timeoutId)
  }, [isMobile])

  // The last observed geometry lets us distinguish a resize/scroll-anchor
  // adjustment from an ordinary scroll, including a pending scroll event.
  const rememberScrollGeometry = useCallback((el) => {
    scrollGeometryRef.current = {
      top: el.scrollTop, height: el.scrollHeight, viewport: el.clientHeight,
    }
  }, [])

  // Follow state is changed by scroll direction, not by message arrival. Even a
  // small upward movement pauses following; scrolling down near the end resumes it.
  useEffect(() => {
    const el = messagesRef.current
    if (!el) return
    rememberScrollGeometry(el)
    let intentTimer
    let touchY
    let scrollbarDrag
    const noteIntent = (direction) => {
      scrollIntentRef.current = direction
      if (direction === 'up' && el.scrollTop > 0) followBottomRef.current = false
      // At the bottom a downward gesture may produce no scroll event at all.
      if (direction === 'down' && el.scrollHeight - el.clientHeight - el.scrollTop <= NEAR_BOTTOM_PX) {
        followBottomRef.current = true
      }
      clearTimeout(intentTimer)
      intentTimer = setTimeout(() => { scrollIntentRef.current = null }, 1000)
    }
    const handleScroll = () => {
      const previous = scrollGeometryRef.current
      const resized = previous && (el.scrollHeight !== previous.height || el.clientHeight !== previous.viewport)
      const movement = previous ? el.scrollTop - previous.top : 0
      const intended = (movement < -0.5 && scrollIntentRef.current === 'up') ||
        (movement > 0.5 && scrollIntentRef.current === 'down')
      if (previous && (!resized || intended)) {
        followBottomRef.current = followAfterScroll(followBottomRef.current, previous.top, el)
      }
      if (intended) scrollIntentRef.current = null
      rememberScrollGeometry(el)
    }
    // Nested panels get first use of wheel/touch scrolling. Only navigation
    // past their boundary can move the conversation and change its follow state.
    const nestedCanScroll = (target, deltaY) => {
      for (; target && target !== el; target = target.parentElement) {
        const overflow = window.getComputedStyle(target).overflowY
        if (/(auto|scroll)/.test(overflow) && target.scrollHeight > target.clientHeight &&
            (deltaY < 0 ? target.scrollTop > 0 : target.scrollTop + target.clientHeight < target.scrollHeight - 1)) return true
      }
      return false
    }
    const handleWheel = (event) => {
      if (event.deltaY && !nestedCanScroll(event.target, event.deltaY)) noteIntent(event.deltaY < 0 ? 'up' : 'down')
    }
    const handleTouchStart = (event) => { touchY = event.touches[0]?.clientY }
    const handleTouchMove = (event) => {
      const y = event.touches[0]?.clientY
      if (y != null && touchY != null && y !== touchY && !nestedCanScroll(event.target, touchY - y)) {
        noteIntent(y > touchY ? 'up' : 'down')
      }
      touchY = y
    }
    const handleKeyDown = (event) => {
      if (event.target.closest('input, textarea, select, [contenteditable="true"]')) return
      const up = ['ArrowUp', 'PageUp', 'Home'].includes(event.key) || (event.key === ' ' && event.shiftKey)
      const down = ['ArrowDown', 'PageDown', 'End'].includes(event.key) || (event.key === ' ' && !event.shiftKey)
      if ((up || down) && !nestedCanScroll(event.target, up ? -1 : 1)) noteIntent(up ? 'up' : 'down')
    }
    const handlePointerDown = (event) => {
      const rect = el.getBoundingClientRect()
      if (event.target === el && event.button === 0 &&
          (event.clientX >= rect.right - 20 || event.clientX <= rect.left + 20)) {
        scrollbarDrag = { id: event.pointerId, y: event.clientY }
      }
    }
    const handlePointerMove = (event) => {
      if (!scrollbarDrag || event.pointerId !== scrollbarDrag.id) return
      if (event.clientY !== scrollbarDrag.y) noteIntent(event.clientY < scrollbarDrag.y ? 'up' : 'down')
      scrollbarDrag.y = event.clientY
    }
    const handlePointerEnd = (event) => {
      if (scrollbarDrag?.id === event.pointerId) scrollbarDrag = null
    }
    el.addEventListener('scroll', handleScroll, { passive: true })
    el.addEventListener('wheel', handleWheel, { passive: true })
    el.addEventListener('touchstart', handleTouchStart, { passive: true })
    el.addEventListener('touchmove', handleTouchMove, { passive: true })
    el.addEventListener('keydown', handleKeyDown)
    el.addEventListener('pointerdown', handlePointerDown)
    window.addEventListener('pointermove', handlePointerMove)
    window.addEventListener('pointerup', handlePointerEnd)
    window.addEventListener('pointercancel', handlePointerEnd)
    return () => {
      el.removeEventListener('scroll', handleScroll)
      el.removeEventListener('wheel', handleWheel)
      el.removeEventListener('touchstart', handleTouchStart)
      el.removeEventListener('touchmove', handleTouchMove)
      el.removeEventListener('keydown', handleKeyDown)
      el.removeEventListener('pointerdown', handlePointerDown)
      window.removeEventListener('pointermove', handlePointerMove)
      window.removeEventListener('pointerup', handlePointerEnd)
      window.removeEventListener('pointercancel', handlePointerEnd)
      clearTimeout(intentTimer)
    }
  }, [rememberScrollGeometry])

  // Write only to the conversation viewport, instantly. If a scroll has moved
  // the viewport but its event is still queued, do not overwrite that movement.
  const scrollToBottom = useCallback(() => {
    const el = messagesRef.current
    if (!el || !followBottomRef.current) return
    const previous = scrollGeometryRef.current
    if (previous && el.scrollTop < previous.top - 0.5 &&
        el.scrollHeight === previous.height && el.clientHeight === previous.viewport) {
      followBottomRef.current = false
      rememberScrollGeometry(el)
      return
    }
    el.scrollTop = el.scrollHeight
    rememberScrollGeometry(el)
  }, [rememberScrollGeometry])

  const resumeFollowing = useCallback(() => {
    followBottomRef.current = true
    scrollGeometryRef.current = null
    scrollIntentRef.current = null
    scrollToBottom()
  }, [scrollToBottom])

  const previousNavigationRef = useRef(conversationNavigationVersion)
  useEffect(() => {
    if (previousNavigationRef.current === conversationNavigationVersion) return
    previousNavigationRef.current = conversationNavigationVersion
    resumeFollowing()
  }, [conversationNavigationVersion, resumeFollowing])

  const handleRewind = useCallback((...args) => {
    const sent = rewindAndResubmit(...args)
    if (sent) resumeFollowing()
    return sent
  }, [rewindAndResubmit, resumeFollowing])

  useEffect(() => {
    const frame = requestAnimationFrame(scrollToBottom)
    return () => cancelAnimationFrame(frame)
  }, [messages, isThinking, isSynthesizing, scrollToBottom])

  // Re-anchor on a mobile keyboard shrink only while following.
  useEffect(() => {
    const viewport = window.visualViewport
    if (!viewport) return
    let lastHeight = viewport.height
    let frame
    const handleViewportResize = () => {
      const height = viewport.height
      const shrank = height < lastHeight - 1
      lastHeight = height
      if (shrank) {
        cancelAnimationFrame(frame)
        frame = requestAnimationFrame(scrollToBottom)
      }
    }
    viewport.addEventListener('resize', handleViewportResize)
    return () => {
      viewport.removeEventListener('resize', handleViewportResize)
      cancelAnimationFrame(frame)
    }
  }, [scrollToBottom])

  // Markdown changes and late content (such as images) can resize the transcript
  // without a message update. Neither may override a reader's scroll position.
  useEffect(() => {
    const el = messagesRef.current
    if (!el) return
    const resizeObserver = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(scrollToBottom)
    resizeObserver?.observe(el)
    for (const child of el.children) resizeObserver?.observe(child)
    const observer = new MutationObserver((records) => {
      for (const record of records) {
        if (record.target !== el) continue
        for (const node of record.removedNodes) if (node.nodeType === 1) resizeObserver?.unobserve(node)
        for (const node of record.addedNodes) if (node.nodeType === 1) resizeObserver?.observe(node)
      }
      scrollToBottom()
    })
    observer.observe(el, { childList: true, subtree: true })
    return () => {
      observer.disconnect()
      resizeObserver?.disconnect()
    }
  }, [scrollToBottom])

  const handleSubmit = (e) => {
    e.preventDefault()
    return submitDraft(inputValue)
  }

  // Set while a send is awaiting @file processing, so a second Enter, a
  // click on Send or an automatic dictation send (issue #1269) in that window
  // cannot send the same draft twice.
  const submitInFlightRef = useRef(false)

  // The one send path for the composer: typed (Enter / Send) and dictated
  // drafts both go through it, with the same guards. Resolves to true only
  // when the message was handed to the connection; on any refusal the draft
  // is left in the box. It never rejects: callers do not await it.
  const submitDraft = (draft) => trySubmitDraft(draft).catch((error) => {
    console.error('Error in handleSubmit:', error)
    return false
  })

  const trySubmitDraft = async (draft) => {
    const message = draft.trim()
    // A confirmed expired login blocks sending too (issue #1266): the banner
    // asks the user to sign in, and a send now would only be refused.
    if (!message || !currentModel || !isConnected || authRequired) return false
    if (submitInFlightRef.current) return false

    // `/compact [focus]` compacts between turns (issue #877); it is never
    // sent as a chat message.
    const compactCommand = contextCompaction?.enabled ? parseCompactCommand(message) : null
    if (compactCommand) {
      if (isThinking || isStreaming || isAgentRunning || contextCompaction.isCompacting) {
        toast.error('Wait for the current response to finish before compacting.')
        return false
      }
      if (contextCompaction.compactNow(compactCommand.focus)) {
        setInputValue('')
        resetComposerHeight(textareaRef.current, messagesRef.current)
        return true
      }
      return false
    }

    // A turn that entered as a plain chat is still generating: refuse a
    // second submission rather than starting another untracked task against
    // the same session (responses and history writes would interleave, #849
    // review). An agent run is exempt -- a send while the loop runs is a
    // steering message (issue #824), not a new turn.
    if ((isThinking || isStreaming) && !isAgentRunning) {
      toast.error('Wait for the current response to finish before sending.')
      return false
    }

    submitInFlightRef.current = true
    try {
      let allFiles
      try {
        // Process @file references in the message
        const processedFiles = await processFileReferences(message)
        allFiles = { ...uploadedFiles, ...processedFiles }
      } catch (error) {
        console.error('Error in handleSubmit:', error)
        // Still try to send the message without file processing
        allFiles = uploadedFiles
      }

      // Keep the user's text if the send was rejected (e.g. disconnected) so
      // they don't lose their message. A throw counts as a refusal: retrying
      // could send the same message twice.
      let sent
      try {
        sent = sendChatMessage(message, allFiles)
      } catch (error) {
        console.error('Error in handleSubmit:', error)
        sent = false
      }
      if (!sent) return false
      resumeFollowing()
      // Clear only what was sent. Text added while this send waited on @file
      // processing (refused by the in-flight guard) stays in the box; when it
      // was appended to the sent draft, as a second dictation is, only the
      // new part stays, so the next send does not repeat the first.
      setInputValue(current => {
        if (current === draft) return ''
        if (current.startsWith(draft)) return current.slice(draft.length).replace(/^\s+/, '')
        return current
      })

      // Reset textarea height through the shared helper so the send path
      // cannot displace the transcript either (#866).
      resetComposerHeight(textareaRef.current, messagesRef.current)
      requestAnimationFrame(() => {
        if (textareaRef.current?.value) autoResizeTextarea()
      })
      return true
    } finally {
      submitInFlightRef.current = false
    }
  }
  
  // Process @file references in the message and return file content
  const processFileReferences = async (message) => {
    const fileRefs = {}
    const fileRegex = /@file\s+([^\s]+)/g
    let match
    
    // Early return if sessionFiles is not properly initialized
    if (!sessionFiles || !sessionFiles.files || !Array.isArray(sessionFiles.files)) {
      return fileRefs
    }
    
    while ((match = fileRegex.exec(message)) !== null) {
      const filename = match[1]
      
      // Find the file in session files
      const file = sessionFiles.files.find(f => f.filename === filename)
      if (file && file.s3_key) {
        try {
          // Fetch file content from S3 via API
          const response = await fetch(`/api/files/${encodeFileKeyPath(file.s3_key)}`, {
            headers: {
              'Authorization': `Bearer ${localStorage.getItem('userEmail') || 'user@example.com'}`
            }
          })
          
          if (response.ok) {
            const fileData = await response.json()
            fileRefs[filename] = fileData.content_base64
          } else {
            fileRefs[filename] = `[Error loading file: ${filename}]`
          }
        } catch (error) {
          console.error(`Error fetching @file ${filename}:`, error)
          fileRefs[filename] = `[Error loading file: ${filename}]`
        }
      } else {
        fileRefs[filename] = `[File not found: ${filename}]`
      }
    }
    
    return fileRefs
  }

  const handleKeyDown = (e) => {
    // Handle autocomplete navigation for tools
    if (showToolAutocomplete) {
      if (e.key === 'ArrowDown') {
        e.preventDefault()
        setSelectedToolIndex(prev => 
          prev < filteredTools.length - 1 ? prev + 1 : 0
        )
      } else if (e.key === 'ArrowUp') {
        e.preventDefault()
        setSelectedToolIndex(prev => 
          prev > 0 ? prev - 1 : filteredTools.length - 1
        )
      } else if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault()
        if (filteredTools[selectedToolIndex]) {
          selectTool(filteredTools[selectedToolIndex])
        }
        return
      } else if (e.key === 'Escape') {
        e.preventDefault()
        setShowToolAutocomplete(false)
        return
      }
    }
    
    // Handle autocomplete navigation for files
    if (showFileAutocomplete) {
      if (e.key === 'ArrowDown') {
        e.preventDefault()
        setSelectedFileIndex(prev => 
          prev < filteredFiles.length - 1 ? prev + 1 : 0
        )
      } else if (e.key === 'ArrowUp') {
        e.preventDefault()
        setSelectedFileIndex(prev => 
          prev > 0 ? prev - 1 : filteredFiles.length - 1
        )
      } else if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault()
        if (filteredFiles[selectedFileIndex]) {
          selectFile(filteredFiles[selectedFileIndex])
        }
        return
      } else if (e.key === 'Escape') {
        e.preventDefault()
        setShowFileAutocomplete(false)
        return
      }
    }
    
    // Normal enter handling
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      handleSubmit(e)
    }
  }

  // Dictation (issue #1251): the transcript goes into the draft at the caret
  // (replacing a selection), spaced from the text around it, and the composer
  // is focused so it can be edited. With "Automatically submit voice queries"
  // on (issue #1269) the finished draft is then sent through the same path as
  // Enter, so every send guard applies; a refused send leaves it in the box.
  // Only a successful, non-empty transcription reaches here: useDictation
  // drops empty, failed and cancelled ones. A transcript of a recording the
  // browser or device interrupted (issue #1276) is only inserted, never sent
  // automatically: it may stop mid-sentence, so the user reviews it first.
  const insertDictation = (text, { interrupted = false } = {}) => {
    const el = textareaRef.current
    // The textarea is the current draft; state may be a render behind it.
    const current = el ? el.value : inputValue
    const start = el && typeof el.selectionStart === 'number' ? Math.min(el.selectionStart, current.length) : current.length
    const end = el && typeof el.selectionEnd === 'number' ? Math.min(Math.max(el.selectionEnd, start), current.length) : start
    const before = current.slice(0, start)
    const after = current.slice(end)
    const lead = before && !/\s$/.test(before) ? ' ' : ''
    const trail = after && !/^\s/.test(after) ? ' ' : ''
    const caret = before.length + lead.length + text.length
    const draft = `${before}${lead}${text}${trail}${after}`
    setInputValue(draft)
    if (followUpSuggestions.length > 0) setFollowUpSuggestions([])
    // After React has written the new value: place the caret after the
    // inserted text and size the box to fit. Not token streaming.
    const focusDraft = () => requestAnimationFrame(() => {
      if (!textareaRef.current) return
      textareaRef.current.focus()
      textareaRef.current.setSelectionRange(caret, caret)
      autoResizeTextarea()
    })
    if (!autoSubmitDictation || interrupted) {
      focusDraft()
      return
    }
    // Sent: no focus, so a phone does not raise its keyboard for a message
    // that is already on its way. Refused: the user edits or resends it.
    submitDraft(draft).then(sent => { if (!sent) focusDraft() })
  }

  const handleInputChange = (e) => {
    const value = e.target.value
    setInputValue(value)
    autoResizeTextarea()
    if (value && followUpSuggestions.length > 0) {
      setFollowUpSuggestions([])
    }
    // Handle autocomplete for different command types
    handleAutoComplete(value)
  }

  // Get all available tools as flat list
  const getAllAvailableTools = () => {
    const allTools = []

    tools.forEach(toolServer => {
      toolServer.tools.forEach(toolName => {
        allTools.push({
          key: `${toolServer.server}_${toolName}`,
          name: toolName,
          server: toolServer.server,
          description: toolServer.description
        })
      })
    })
    return allTools
  }

  // Get all available files as flat list
  const getAllAvailableFiles = () => {
    if (!sessionFiles || !sessionFiles.files) return []
    
    return sessionFiles.files.map(file => ({
      filename: file.filename,
      type: file.type || 'other',
      size: file.size || 0,
      source: file.source || 'unknown',
      extension: file.extension || ''
    }))
  }

  // Handle autocomplete for slash commands and @file commands
  const handleAutoComplete = (value) => {
    const cursorPosition = textareaRef.current?.selectionStart || value.length
    const textBeforeCursor = value.substring(0, cursorPosition)
    
    // Find the last occurrence of @ or / before cursor
    const lastAtIndex = textBeforeCursor.lastIndexOf('@')
    const lastSlashIndex = textBeforeCursor.lastIndexOf('/')
    
    // Determine which command type is active
    let commandType = null
    let commandStart = -1
    
    if (lastAtIndex > lastSlashIndex && lastAtIndex !== -1) {
      // Check if it's @file
      if (textBeforeCursor.substring(lastAtIndex).startsWith('@file')) {
        commandType = 'file'
        commandStart = lastAtIndex
      }
    } else if (lastSlashIndex !== -1) {
      // Check if it's a tool command (starts with /)
      const textAfterSlash = textBeforeCursor.substring(lastSlashIndex)
      if (!textAfterSlash.includes(' ') || textAfterSlash.endsWith(' ')) {
        commandType = 'tool'
        commandStart = lastSlashIndex
      }
    }
    
    if (commandType === 'file') {
      handleFileCommand(textBeforeCursor, commandStart)
    } else if (commandType === 'tool') {
      handleToolCommand(textBeforeCursor, commandStart)
    } else {
      // No active command, hide both autocompletes
      setShowToolAutocomplete(false)
      setShowFileAutocomplete(false)
    }
  }
  
  const handleToolCommand = (textBeforeCursor, commandStart) => {
    const commandText = textBeforeCursor.substring(commandStart + 1) // Remove the /
    const spaceIndex = commandText.indexOf(' ')
    const query = (spaceIndex === -1 ? commandText : commandText.substring(0, spaceIndex)).toLowerCase()
    const availableTools = getAllAvailableTools()
    
    // Show autocomplete if we're still typing the command
    const showAutocomplete = spaceIndex === -1 || commandText.length === spaceIndex + 1
    
    if (showAutocomplete) {
      if (query === '') {
        setFilteredTools(availableTools)
        setShowToolAutocomplete(true)
        setSelectedToolIndex(0)
      } else {
        const filtered = availableTools.filter(tool => 
          tool.name.toLowerCase().includes(query) ||
          tool.server.toLowerCase().includes(query)
        )
        
        if (filtered.length > 0) {
          setFilteredTools(filtered)
          setShowToolAutocomplete(true)
          setSelectedToolIndex(0)
        } else {
          setShowToolAutocomplete(false)
        }
      }
    } else {
      setShowToolAutocomplete(false)
    }
    
    // Hide file autocomplete
    setShowFileAutocomplete(false)
  }
  
  const handleFileCommand = (textBeforeCursor, commandStart) => {
    const commandText = textBeforeCursor.substring(commandStart) // Include the @
    
    // Check if we have @file followed by space or partial filename
    if (commandText.startsWith('@file')) {
      const afterFile = commandText.substring(5) // Remove '@file'
      const query = afterFile.trim().toLowerCase()
      const availableFiles = getAllAvailableFiles()
      
      if (afterFile.startsWith(' ') || afterFile === '') {
        // Show file autocomplete
        if (query === '') {
          setFilteredFiles(availableFiles)
          setShowFileAutocomplete(true)
          setSelectedFileIndex(0)
        } else {
          const filtered = availableFiles.filter(file => 
            file.filename.toLowerCase().includes(query)
          )
          
          if (filtered.length > 0) {
            setFilteredFiles(filtered)
            setShowFileAutocomplete(true)
            setSelectedFileIndex(0)
          } else {
            setShowFileAutocomplete(false)
          }
        }
      } else {
        setShowFileAutocomplete(false)
      }
    } else {
      setShowFileAutocomplete(false)
    }
    
    // Hide tool autocomplete
    setShowToolAutocomplete(false)
  }

  // Check if input contains a slash command
  const hasSlashCommand = inputValue.startsWith('/') && inputValue.includes(' ')

  // Check if input contains @file references
  const hasFileReference = inputValue.includes('@file ')

  // Handle tool selection from autocomplete
  const selectTool = (tool) => {
    // Enable the tool if not already selected
    if (!selectedTools.has(tool.key)) {
      toggleTool(tool.key)
    }

    // Replace the slash command with the tool name and add a space
    setInputValue(`/${tool.name} `)
    setShowToolAutocomplete(false)

    // Focus back to textarea
    if (textareaRef.current) {
      textareaRef.current.focus()
    }
  }

  // Handle file selection from autocomplete
  const selectFile = (file) => {
    const cursorPosition = textareaRef.current?.selectionStart || inputValue.length
    const textBeforeCursor = inputValue.substring(0, cursorPosition)
    const textAfterCursor = inputValue.substring(cursorPosition)
    
    // Find the @file command position
    const lastAtIndex = textBeforeCursor.lastIndexOf('@file')
    if (lastAtIndex !== -1) {
      // Replace @file... with @file filename
      const beforeCommand = textBeforeCursor.substring(0, lastAtIndex)
      const newValue = `${beforeCommand}@file ${file.filename}${textAfterCursor}`
      setInputValue(newValue)
      
      // Position cursor after the inserted filename
      const newCursorPosition = beforeCommand.length + `@file ${file.filename}`.length
      setTimeout(() => {
        if (textareaRef.current) {
          textareaRef.current.setSelectionRange(newCursorPosition, newCursorPosition)
        }
      }, 0)
    }
    
    setShowFileAutocomplete(false)
    
    // Focus back to textarea
    if (textareaRef.current) {
      textareaRef.current.focus()
    }
  }

  // Check if a file extension supports extraction
  const canExtractFile = useCallback((filename) => {
    if (!fileExtraction?.enabled || !filename) return false
    const lastDotIndex = filename.lastIndexOf('.')
    // No extension, hidden file (dot at start), or trailing dot
    if (lastDotIndex <= 0 || lastDotIndex === filename.length - 1) {
      return false
    }
    const ext = filename.slice(lastDotIndex).toLowerCase()
    return fileExtraction.supported_extensions?.includes(ext) || false
  }, [fileExtraction])

  // 3-mode extraction cycle helpers
  const EXTRACT_MODES = ['full', 'preview', 'none']
  const nextExtractMode = (mode) => EXTRACT_MODES[(EXTRACT_MODES.indexOf(mode) + 1) % EXTRACT_MODES.length]
  const extractModeIcon = (mode) => {
    if (mode === 'full') return FileText
    if (mode === 'preview') return FileSearch
    return FileX
  }
  const extractModeLabel = (mode) => {
    if (mode === 'full') return 'Full Text'
    if (mode === 'preview') return 'Preview'
    return 'No Extract'
  }

  const sanitizeFilename = (name) => name.replace(/[^\w.-]+/g, '_')

  const rejectFileIfTooLarge = (file, displayName = file.name || 'File') => {
    if (file.size <= maxFileSizeBytes) return false
    toast.error(`${displayName} is too large. Maximum file size is ${formatFileSize(maxFileSizeBytes)}.`)
    return true
  }

  // Raster formats only — SVG is vector XML, not useful for LLM vision.
  const IMAGE_MIME_TYPES = {
    jpg: 'image/jpeg', jpeg: 'image/jpeg', png: 'image/png',
    gif: 'image/gif', webp: 'image/webp', bmp: 'image/bmp',
    tif: 'image/tiff', tiff: 'image/tiff'
  }

  const isImageFile = (filename) =>
    /\.(jpe?g|png|gif|webp|bmp|tiff?)$/i.test(filename)

  // TIFF is accepted for vision (converted to PNG server-side) but browsers
  // cannot render it in an <img>, so it gets a placeholder thumbnail instead.
  const isBrowserRenderableImage = (filename) =>
    /\.(jpe?g|png|gif|webp|bmp)$/i.test(filename)

  const getImageMimeType = (filename) => {
    const ext = filename.split('.').pop()?.toLowerCase()
    return IMAGE_MIME_TYPES[ext] || 'image/png'
  }

  const addUploadedFile = (file, rawName = file.name) => {
    if (rejectFileIfTooLarge(file, rawName)) return
    const reader = new FileReader()
    reader.onload = (e) => {
      const base64Data = e.target.result.split(',')[1] // Remove data URL prefix
      const safeName = sanitizeFilename(rawName)
      // Determine extraction mode for this file
      const mode = canExtractFile(safeName) ? globalExtractMode : 'none'
      setUploadedFiles(prev => ({
        ...prev,
        [safeName]: {
          content: base64Data,
          extractMode: mode
        }
      }))
    }
    reader.readAsDataURL(file)
  }

  const handleFileUpload = (e) => {
    const files = Array.from(e.target.files)
    files.forEach(file => addUploadedFile(file))
    // Reset file input
    if (fileInputRef.current) {
      fileInputRef.current.value = ''
    }
  }

  const removeFile = (filename) => {
    setUploadedFiles(prev => {
      const newFiles = { ...prev }
      delete newFiles[filename]
      return newFiles
    })
  }

  // Cycle extraction mode for a specific file
  const toggleFileExtraction = (filename) => {
    setUploadedFiles(prev => {
      if (!prev[filename]) return prev
      return {
        ...prev,
        [filename]: {
          ...prev[filename],
          extractMode: nextExtractMode(prev[filename].extractMode || 'none')
        }
      }
    })
  }

  const triggerFileUpload = () => {
    fileInputRef.current?.click()
  }

  const handlePaste = (e) => {
    const items = e.clipboardData?.items
    if (!items) return
    const pastedFiles = Array.from(items).filter(item => item.kind === 'file')
    if (pastedFiles.length === 0) return
    // When clipboard has both text and images (e.g. copy from Office docs),
    // default to text paste so the user gets the text they copied, not a screenshot.
    // Excludes text/uri-list which accompanies file copies from file managers.
    const allFilesAreImages = pastedFiles.every(item => item.type && item.type.startsWith('image/'))
    const hasText = Array.from(items).some(
      item => item.kind === 'string' && item.type?.startsWith('text/') && item.type !== 'text/uri-list'
    )
    if (hasText && allFilesAreImages) return
    e.preventDefault()
    pastedFiles.forEach((item, idx) => {
      const file = item.getAsFile()
      if (!file) return
      // Browsers often assign generic names (e.g. "image.png") to pasted screenshots;
      // detect those and replace with a unique timestamped name.
      const isGenericName = !file.name || /^image\.(png|jpe?g|gif|webp|bmp)$/i.test(file.name)
      const ext = file.type.includes('/') ? file.type.split('/')[1].split('+')[0] : 'bin'
      const rawName = isGenericName
        ? `pasted_image_${Date.now()}_${idx}.${ext}`
        : file.name
      addUploadedFile(file, rawName)
    })
  }

  const handleDragEnter = (e) => {
    e.preventDefault()
    e.stopPropagation()
    dragCounterRef.current++
    if (e.dataTransfer.items && e.dataTransfer.items.length > 0) {
      setIsDragOver(true)
    }
  }

  const handleDragLeave = (e) => {
    e.preventDefault()
    e.stopPropagation()
    dragCounterRef.current--
    if (dragCounterRef.current === 0) {
      setIsDragOver(false)
    }
  }

  const handleDragOver = (e) => {
    e.preventDefault()
    e.stopPropagation()
  }

  const handleDrop = (e) => {
    e.preventDefault()
    e.stopPropagation()
    setIsDragOver(false)
    dragCounterRef.current = 0

    const files = Array.from(e.dataTransfer.files)
    if (files.length === 0) return

    files.forEach(file => addUploadedFile(file))
  }

  const canSend = inputValue.trim().length > 0 && currentModel && isConnected && !authRequired
  const [agentAnswer, setAgentAnswer] = useState('')

  const showPoweredByAtlas =
    import.meta.env.VITE_FEATURE_POWERED_BY_ATLAS === 'true'

  return (
    <div 
      ref={chatRootRef}
      className="flex flex-col flex-1 min-h-0 overflow-hidden relative"
      onDragEnter={handleDragEnter}
      onDragLeave={handleDragLeave}
      onDragOver={handleDragOver}
      onDrop={handleDrop}
    >
      {/* Drag and Drop Overlay */}
      {isDragOver && (
        <div 
          className="absolute inset-0 bg-blue-500/20 border-2 border-dashed border-blue-500 z-50 flex items-center justify-center"
          data-testid="drag-overlay"
        >
          <div className="bg-gray-800 rounded-lg p-6 text-center shadow-xl">
            <Paperclip className="w-12 h-12 text-blue-400 mx-auto mb-3" />
            <p className="text-lg font-medium text-gray-200">Drop files to attach</p>
            <p className="text-sm text-gray-400 mt-1">Files will be added to your message</p>
          </div>
        </div>
      )}
      
      {/* Welcome Screen */}
      {isWelcomeVisible && <WelcomeScreen />}
      
      {/* Powered by ATLAS logo - only shown on welcome screen.
          Anchored to the live composer height for the same reason the feedback
          button is: it used to be pinned at a constant bottom-32/36/40, and the
          composer grows past that as soon as the user types a long message on
          the welcome screen, leaving the logo drawn over the composer (measured
          at 390x844, it sat 116px inside the composer footer). */}
      {isWelcomeVisible && showPoweredByAtlas && (
        <div
          style={{ bottom: 'calc(var(--atlas-composer-height, 8rem) + 1rem)' }}
          className="welcome-powered-by absolute left-0 right-0 z-10 px-4"
        >
          <div className="max-w-4xl mx-auto flex justify-end">
            <img
              src="/sandia-powered-by-atlas.png"
              alt="Powered By SNL ATLAS Logo"
              className="w-36 sm:w-44 md:w-52 lg:w-60 object-contain"
              onError={(e) => {
                e.target.style.display = 'none'
              }}
            />
          </div>
        </div>
      )}

      {/* Messages */}
      {/* Print-only metadata header */}
      <div className="hidden print:block p-4 mb-4 border-b-2 border-gray-300">
        <h1 className="text-xl font-bold mb-2">Chat Export - {appName}</h1>
        <div className="text-sm space-y-1">
          <div>Date: {new Date().toLocaleString()}</div>
          <div>User: {user}</div>
          <div>Model: {currentModel}</div>
          <div>Selected Tools: {[...selectedTools].join(', ') || 'None'}</div>
          {selectedDataSources?.size > 0 && <div>RAG Sources: {[...selectedDataSources].join(', ')}</div>}
          {agentModeEnabled && <div>Agent Mode: Enabled</div>}
          <div>Messages: {messages.length}</div>
        </div>
      </div>

      <main
        ref={messagesRef}
        className={`chat-messages overflow-y-auto overflow-x-hidden custom-scrollbar p-2 sm:p-4 space-y-4 min-h-0 ${isWelcomeVisible ? 'hidden' : 'flex-1'}`}
      >
        {/* withUserOrdinals assigns each rewindable user message its 0-based
            ordinal (null for non-rewindable rows -- assistant/tool/system and
            agent-loop answers that never enter ConversationHistory). The same
            implementation drives the truncation path so the two cannot drift.
            See utils/userMessageOrdinal and issue #142. */}
        {messagesWithOrdinals.map(({ message, userIndex }, index) => (message._seed && (hideReplaySeed || (message._stepAdvanced && hideAdvancedSeed))) ? null : (
          <Message
            key={`${index}-${message.role}-${message.content?.substring(0, 20)}`}
            message={message}
            userIndex={userIndex}
            onRewind={userIndex !== null ? handleRewind : null}
            onCorrect={correctionHandlers[index] || null}
          />
        ))}
        {showAgentQuestion && (
          <div className="flex items-start gap-0 sm:gap-3 w-full">
            <div className="w-8 h-8 rounded-full bg-purple-600 items-center justify-center text-white text-sm font-medium flex-shrink-0 hidden sm:flex">
              A
            </div>
            <div className="flex-1 min-w-0 bg-gray-800 rounded-lg p-3 sm:p-4 border border-purple-700">
              <div className="text-sm font-medium text-purple-300 mb-2">Agent needs your input</div>
              <div className="text-gray-200 mb-3">{agentPendingQuestion}</div>
              <div className="flex gap-2">
                <input
                  value={agentAnswer}
                  onChange={(e) => setAgentAnswer(e.target.value)}
                  placeholder="Type your answer..."
                  className="flex-1 px-3 py-2 bg-gray-900 border border-gray-700 rounded-lg text-gray-200"
                />
                <button
                  onClick={() => { if (agentAnswer.trim() && answerAgentQuestion(agentAnswer.trim()) !== false) { setAgentAnswer(''); setAgentPendingQuestion(null) } }}
                  className="px-4 py-2 bg-blue-600 hover:bg-blue-700 text-white rounded-lg"
                >
                  Send
                </button>
              </div>
            </div>
          </div>
        )}
        {isThinking && (
          <div className="flex items-start gap-0 sm:gap-3 w-full">
            <div className="w-8 h-8 rounded-full bg-blue-600 items-center justify-center text-white text-sm font-medium flex-shrink-0 hidden sm:flex">
              A
            </div>
            <div className="flex-1 min-w-0 bg-gray-800 rounded-lg p-3 sm:p-4">
              <div className="text-sm font-medium text-gray-300 mb-2">{appName}</div>
              <div className="flex items-center gap-2 text-gray-400">
                <svg className="w-4 h-4 spinner" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24">
                  <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4"></circle>
                  <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                </svg>
                <span>{(() => {
                  if (isSynthesizing) {
                    return 'Processing tool results...'
                  }
                  const lastTool = [...messages].reverse().find(m => m.type === 'tool_call')
                  if (lastTool && lastTool.status === 'sleeping') {
                    return 'Sleeping until the scheduled wake-up...'
                  }
                  const lastMsg = messages[messages.length - 1]
                  if (lastMsg && lastMsg.type === 'tool_call' && (lastMsg.status === 'calling' || lastMsg.status === 'in_progress')) {
                    return 'Running tool...'
                  }
                  if (lastMsg && lastMsg.type === 'tool_call' && lastMsg.status === 'completed') {
                    return 'Processing tool results...'
                  }
                  return 'Thinking...'
                })()}</span>
              </div>
            </div>
          </div>
        )}
        <AgentBusyIndicator
          isAgentRunning={isAgentRunning}
          isThinking={isThinking}
          isStreaming={isStreaming}
          currentAgentStep={currentAgentStep}
          activity={currentTurnIsSleeping(messages) ? 'sleeping' : undefined}
          appName={appName}
        />
        {/* On phones this space keeps the last message clear of the floating feedback button. */}
        <div className="chat-scroll-sentinel" />
      </main>

      {/* Follow-up suggestion buttons */}
      {followUpSuggestions.length > 0 && !isThinking && !isStreaming && (
        <div className="followup-chips px-2 sm:px-4 py-1 flex-shrink-0">
          <div className="flex gap-2 overflow-x-auto scrollbar-hide ml-0 sm:ml-11">
            {followUpSuggestions.map((question, idx) => (
              <button
                key={`${idx}-${question.substring(0, 20)}`}
                onClick={() => {
                  if (sendChatMessage(question)) {
                    resumeFollowing()
                    setFollowUpSuggestions([])
                  }
                }}
                className="text-sm px-3 py-1 bg-gray-800 hover:bg-gray-700 text-gray-300 hover:text-white border border-gray-600 hover:border-gray-500 rounded-full transition-colors whitespace-nowrap flex-shrink-0"
              >
                {question}
              </button>
            ))}
          </div>
        </div>
      )}

      {/* Input Area */}
  <footer
        ref={composerRef}
        data-testid="composer-footer"
        className="p-4 border-t border-gray-700 flex-shrink-0"
      >
        <div className="max-w-4xl mx-auto w-full composer-stack">
          <div className="composer-aux">
          {/* Blocking warnings render above the agent status. On a short
              window the aux stack is capped and scrolls; putting the
              disconnected and model-capability warnings first keeps them in
              view instead of scrolled out of sight under the status row. */}
          {/* A gateway-only deployment has no static model to default to, so
              Send stays disabled until a team model is picked -- say why
              instead of a silently dead composer (issue #1134). Shown only
              when no static model exists at all; a mixed deployment always
              has a default selected. */}
          {isConnected && !currentModel && models.length === 0 && llmGateways?.length > 0 && (
            <div
              className="mb-2 px-3 py-2 bg-blue-900/30 border border-blue-600/50 rounded-lg flex items-center gap-2 text-blue-200 text-sm"
              role="status"
              data-testid="choose-team-model-hint"
            >
              <span>
                Choose a model to start chatting: open the model selector and pick one of
                your LiteLLM teams, then a model that team may call.
              </span>
            </div>
          )}
          {(!isConnected || authRequired) && (
            <div
              className="mb-2 px-3 py-2 bg-red-900/40 border border-red-600/50 rounded-lg flex items-center gap-2 text-red-300 text-sm"
              role="status"
              data-testid="ws-disconnected-banner"
            >
              <WifiOff className="w-4 h-4 flex-shrink-0" />
              {sessionEnded ? (
                <span data-testid="session-ended-banner">
                  Your session ended.{' '}
                  <a
                    href={`/auth/oidc/login?next=${encodeURIComponent(window.location.pathname + window.location.search)}`}
                    className="underline font-medium hover:text-red-200"
                    data-testid="session-signin-link"
                    onClick={(event) => {
                      // Through the recovery action, so the open conversation
                      // is kept across the sign-in (issue #1266).
                      if (!reauthenticate) return
                      event.preventDefault()
                      reauthenticate(event.currentTarget.getAttribute('href'))
                    }}
                  >
                    Sign in again
                  </a>{' '}
                  to continue chatting.
                </span>
              ) : authRequired ? (
                // Issue #1266: the login expired and the automatic sign-in
                // redirect was held back (it already ran moments ago). The
                // conversation on screen is kept across the sign-in.
                <span data-testid="auth-required-banner">
                  Your session expired.{' '}
                  <button
                    type="button"
                    onClick={() => reauthenticate?.()}
                    className="underline font-medium hover:text-red-200"
                    data-testid="auth-signin-button"
                  >
                    Sign in again
                  </button>{' '}
                  to continue. This conversation will be kept.
                </span>
              ) : (
                <span>
                  Disconnected from server{connectionStatus ? ` (${connectionStatus})` : ''}. Messages can't be sent until the connection is restored.
                </span>
              )}
            </div>
          )}

          {/* Warning: tools selected but model doesn't support tools */}
          {selectedTools.size > 0 && !currentModelSupportsTools && (
            <div className="mb-2 px-3 py-2 bg-yellow-900/40 border border-yellow-600/50 rounded-lg flex items-center gap-2 text-yellow-300 text-sm">
              <Wrench className="w-4 h-4 flex-shrink-0" />
              <span>
                <strong>{currentModelLabel}</strong> does not support tool/function calling. Selected tools will be ignored. Switch to a tool-capable model to use tools.
              </span>
            </div>
          )}

          {/* Warning: images uploaded but model doesn't support vision */}
          {Object.keys(uploadedFiles).some(f => isImageFile(f)) && !currentModelSupportsVision && (
            <div className="mb-2 px-3 py-2 bg-yellow-900/40 border border-yellow-600/50 rounded-lg flex items-center gap-2 text-yellow-300 text-sm">
              <Image className="w-4 h-4 flex-shrink-0" />
              <span>
                <strong>{currentModelLabel}</strong> does not support vision/image input. Uploaded images will be listed as file references but cannot be visually analyzed. Switch to a vision-capable model for image analysis.
              </span>
            </div>
          )}

          {/* A running agent is easy to lose once the transcript is scrolled
              away from its newest row. This sits in the footer, which is
              always visible, and reuses the same run state and Stop handler as
              the composer controls. On a short window the status and the
              active-tools strip share one row (see index.css). */}
          <div className={shortViewport && (agentRunActive || (selectedTools?.size > 0)) ? 'composer-status-row' : undefined}>
          <AgentRunStatus
            isAgentRunning={agentRunActive}
            currentAgentStep={currentAgentStep}
            onStop={stopAgent}
            waitingForAnswer={showAgentQuestion}
            compact={shortViewport}
          />

          {/* Enabled Tools Indicator */}
          <EnabledToolsIndicator />
          </div>

          {/* Enabled data sources, as pills (issue #839 review) */}
          <EnabledDataSourcesIndicator />

          {/* Agent Mode on with nothing for the loop to act on. Sending is
              still allowed -- the backend downgrades the turn to a normal
              chat and says so in the transcript (#921 follow-up). Gated on
              availability too: the enabled flag is persisted and can outlive
              a config where the feature is off.

              The count is the *effective* one: selected data sources imply
              the built-in search tool (#1102), so such a turn does have
              something to call.

              The plain-language explanation is the point of this callout, so
              it is stronger than a passing warning row. "Reduce helper text"
              shortens the copy but keeps the state, the model requirement, and
              both actions. */}
          {agentModeAvailable && agentModeEnabled && effectiveToolCount === 0 && (
            <div
              className="mb-2 px-3 py-3 bg-amber-950/50 border-2 border-amber-500/70 rounded-lg text-amber-100"
              data-testid="agent-mode-no-tools-banner"
            >
              <div className="flex items-start gap-3">
                <Sparkles className="w-5 h-5 flex-shrink-0 mt-0.5 text-amber-300" aria-hidden="true" />
                <div className="flex-1 min-w-0">
                  {/* Only the title is announced; the explanation and buttons
                      are reachable but not re-read on every change. */}
                  <p className="text-sm font-semibold text-amber-200" role="status">
                    {features?.tools
                      ? 'Agent Mode is on, but no tools are selected'
                      : 'Agent Mode is on, but tools are disabled'}
                  </p>
                  {/* The title and actions stay put on short viewports; only the
                      explanation scrolls, so the composer never gets pushed
                      off screen and the tools action stays reachable. */}
                  <div
                    data-testid="agent-mode-no-tools-detail"
                    className="max-h-24 overflow-y-auto custom-scrollbar sm:max-h-none sm:overflow-visible"
                  >
                    {!features?.tools ? (
                      // Nothing to select and no model to switch for, so the
                      // tool and model guidance would only be noise here.
                      <p className="mt-1 text-sm text-amber-100/90">
                        Tools are disabled for this deployment, so messages run as normal chat.
                      </p>
                    ) : (
                      <>
                        {reduceHelpText ? (
                          <p className="mt-1 text-sm text-amber-100/90">
                            Select at least one tool to let the assistant take multiple steps.
                          </p>
                        ) : (
                          <p className="mt-1 text-sm text-amber-100/90">
                            Agent Mode lets the assistant take multiple steps: it calls the tools you
                            select, inspects the results, and continues until the task is done. With no
                            tools selected, this chat behaves like normal chat.
                          </p>
                        )}
                        <p className={reduceHelpText ? 'mt-1 text-sm text-amber-100/90' : 'mt-1.5 text-sm text-amber-100/90'}>
                          You also need a tool-capable model.
                          {currentModelToolSupport === true && (
                            <> <strong>{currentModelLabel}</strong> supports tools.</>
                          )}
                          {currentModelToolSupport === false && (
                            <>
                              {' '}<strong>{currentModelLabel}</strong> does not support tools, so switch
                              to a tool-capable model to use Agent Mode.
                            </>
                          )}
                        </p>
                      </>
                    )}
                  </div>
                  <div className="mt-2 flex flex-wrap items-center gap-2">
                    {features?.tools && (
                      <button
                        type="button"
                        onClick={() => openSettingsPanel({ tab: 'tools' })}
                        className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-md bg-amber-500 hover:bg-amber-400 text-gray-950 text-xs font-semibold transition-colors"
                      >
                        <Wrench className="w-3.5 h-3.5" aria-hidden="true" />
                        Choose tools
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={() => setAgentModeEnabled(false)}
                      className="px-1.5 py-1 text-xs text-amber-200 underline decoration-dotted hover:text-amber-100 transition-colors"
                    >
                      Turn off Agent Mode
                    </button>
                  </div>
                </div>
              </div>
            </div>
          )}

          {/* Uploaded Files Display. The count used to be repeated again under
              the controls; the list (or its collapse button) is the one place
              it appears. Short windows collapse the list so it does not eat
              the transcript (issue #1135). */}
          {attachedFileCount > 0 && shortViewport && (
            <button
              type="button"
              onClick={() => setAttachedFilesOpen((open) => !open)}
              aria-expanded={attachedFilesOpen}
              aria-controls="uploaded-files-panel"
              data-testid="uploaded-files-toggle"
              className={`mb-2 inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full border border-gray-600 bg-gray-800 text-sm text-gray-200 hover:bg-gray-700 ${FOCUS_RING}`}
            >
              <Paperclip className="w-3.5 h-3.5" aria-hidden="true" />
              {attachedFileCount === 1 ? '1 file attached' : `${attachedFileCount} files attached`}
            </button>
          )}
          {showAttachedFiles && (
            <div id="uploaded-files-panel" className="mb-3 p-3 bg-gray-800 rounded-lg border border-gray-600">
              <div className="flex items-center justify-between mb-2">
                <div className="text-sm text-gray-300">Uploaded Files:</div>
                {/* Global extraction mode toggle - only show if feature is enabled */}
                {fileExtraction?.enabled && (() => {
                  const GlobalIcon = extractModeIcon(globalExtractMode)
                  const modeColors = {
                    full: 'bg-green-600/20 text-green-400 hover:bg-green-600/30',
                    preview: 'bg-blue-600/20 text-blue-400 hover:bg-blue-600/30',
                    none: 'bg-gray-700 text-gray-400 hover:bg-gray-600'
                  }
                  return (
                    <button
                      onClick={() => setGlobalExtractMode(nextExtractMode(globalExtractMode))}
                      className={`flex items-center gap-1 px-2 py-1 text-xs rounded transition-colors ${modeColors[globalExtractMode]}`}
                      title={`Extraction mode for new files: ${extractModeLabel(globalExtractMode)}`}
                    >
                      <GlobalIcon className="w-3 h-3" />
                      <span>{extractModeLabel(globalExtractMode)}</span>
                    </button>
                  )
                })()}
              </div>
              <div
                className="flex flex-wrap gap-2 max-h-28 overflow-y-auto pr-1"
                data-testid="uploaded-files-list"
              >
                {Object.entries(uploadedFiles).map(([filename, fileData]) => {
                  const isImage = isImageFile(filename)
                  const showAsVisionImage = isImage && currentModelSupportsVision

                  // Vision image: show thumbnail card
                  if (showAsVisionImage) {
                    const mimeType = getImageMimeType(filename)
                    const dataUrl = `data:${mimeType};base64,${fileData.content}`
                    const canRenderThumbnail = isBrowserRenderableImage(filename)
                    return (
                      <div
                        key={filename}
                        className="relative flex flex-col items-center bg-gray-800 border border-indigo-500/50 rounded-lg p-1 gap-1"
                        style={{ maxWidth: '80px' }}
                      >
                        {canRenderThumbnail ? (
                          <img
                            src={dataUrl}
                            alt={filename}
                            className="w-16 h-16 object-cover rounded"
                            title={filename}
                          />
                        ) : (
                          <div
                            className="w-16 h-16 flex items-center justify-center bg-gray-700 rounded"
                            title={`${filename} (sent as image to vision model)`}
                          >
                            <Image className="w-6 h-6 text-indigo-400" />
                          </div>
                        )}
                        <div className="flex items-center gap-1 w-full justify-between px-1">
                          <Image className="w-3 h-3 text-indigo-400 flex-shrink-0" title="Sent as image to vision model" />
                          <span className="text-gray-300 text-xs truncate" title={filename} style={{ maxWidth: '44px' }}>{filename}</span>
                          <button
                            onClick={() => removeFile(filename)}
                            className="text-gray-400 hover:text-red-400 transition-colors flex-shrink-0"
                          >
                            <X className="w-3 h-3" />
                          </button>
                        </div>
                      </div>
                    )
                  }

                  // Non-image file (or image with non-vision model): show pill chip
                  const supportsExtraction = canExtractFile(filename)
                  const mode = fileData.extractMode || 'none'
                  const borderColors = {
                    full: 'bg-green-900/30 border border-green-600/50',
                    preview: 'bg-blue-900/30 border border-blue-600/50',
                    none: 'bg-gray-700'
                  }
                  const iconColors = {
                    full: 'text-green-400 hover:text-green-300',
                    preview: 'text-blue-400 hover:text-blue-300',
                    none: 'text-gray-500 hover:text-gray-400'
                  }
                  const ModeIcon = extractModeIcon(mode)
                  return (
                    <div
                      key={filename}
                      className={`flex items-center gap-2 px-3 py-1 rounded-full text-sm max-w-full min-w-0 ${
                        supportsExtraction ? borderColors[mode] : 'bg-gray-700'
                      }`}
                    >
                      {/* Extraction mode toggle for individual file */}
                      {fileExtraction?.enabled && supportsExtraction && (
                        <button
                          onClick={() => toggleFileExtraction(filename)}
                          className={`transition-colors ${iconColors[mode]}`}
                          title={`Extraction: ${extractModeLabel(mode)} - click to cycle`}
                        >
                          <ModeIcon className="w-3 h-3" />
                        </button>
                      )}
                      <span className="text-gray-200 min-w-0 truncate" title={filename}>{filename}</span>
                      <button
                        onClick={() => removeFile(filename)}
                        className="text-gray-400 hover:text-red-400 transition-colors flex-shrink-0"
                      >
                        <X className="w-3 h-3" />
                      </button>
                    </div>
                  )
                })}
              </div>
            </div>
          )}
          </div>

          <div className="composer-pinned">
          {/* One composer box (issue #1268), the way Claude and ChatGPT lay it
              out: the message box spans the full width on top and every
              control sits on one compact toolbar beneath it. The textarea is
              rendered once and never moves between parents -- the compact
              and the expanded look differ only in CSS (index.css,
              .composer-shell) -- so focus, the caret, the on-screen keyboard
              and a dictation in progress survive the change.
              The box answers its own width with a container query, not the
              viewport, so a narrow desktop window, a split screen or an open
              canvas get the same narrow layout as a phone.
              The <form> wraps only the message box. The toolbar is outside
              it and Send submits through its form attribute: the selectors'
              own buttons (several without type="button") and the context
              meter's compaction form must never submit the chat draft. */}
            <div
              data-testid="composer-shell"
              data-has-text={inputValue.length > 0 ? 'true' : 'false'}
              onClick={(event) => {
                // A tap on the box's own padding (not on a control) goes to
                // the message box, like a single large input.
                if (event.target === event.currentTarget) textareaRef.current?.focus()
              }}
              className={`composer-shell rounded-xl border transition-colors ${
                hasSlashCommand
                  ? 'border-yellow-500 bg-yellow-900/10 focus-within:ring-2 focus-within:ring-yellow-500'
                  : hasFileReference
                  ? 'border-green-500 bg-green-900/10 focus-within:ring-2 focus-within:ring-green-500'
                  : 'border-gray-600 bg-gray-800 focus-within:ring-2 focus-within:ring-blue-500 focus-within:border-transparent'
              }`}
            >
              <form
                id={COMPOSER_FORM_ID}
                onSubmit={handleSubmit}
                className="composer-input composer-form relative min-w-0"
              >
              <textarea
                ref={textareaRef}
                value={inputValue}
                onChange={handleInputChange}
                onKeyDown={handleKeyDown}
                onPaste={handlePaste}
                onBlur={() => {
                  // Focused, a narrow composer has a two-line minimum and the
                  // auto-resize stores that height inline. An empty box drops
                  // it on blur so it returns to one line.
                  if (!textareaRef.current?.value) resetComposerHeight(textareaRef.current, messagesRef.current)
                }}
                aria-describedby="composer-keyboard-help"
                placeholder={isMobile ? "Type a message..." : "Type a message... (/ or @ for help)"}
                aria-label="Message"
                rows={1}
                className="composer-textarea block w-full bg-transparent text-gray-200 placeholder-gray-400 resize-none focus:outline-none"
                style={{ maxHeight: COMPOSER_MAX_HEIGHT_CSS }}
              />
              {/* The visible newline hint was removed (issue #1270) so the
                  composer stays uncluttered; screen readers still hear the
                  shortcut when the message box takes focus. */}
              <span id="composer-keyboard-help" className="sr-only">
                Enter sends the message, or picks the highlighted suggestion
                when a suggestion list is open. Shift+Enter adds a new line.
              </span>
              
              {/* Tool Autocomplete Dropdown */}
              {showToolAutocomplete && filteredTools.length > 0 && (
                <div className="absolute bottom-full left-0 right-0 mb-2 bg-gray-800 border border-gray-600 rounded-lg shadow-lg max-h-64 overflow-y-auto z-50">
                  <div className="p-2 text-xs text-gray-400 bg-gray-700 border-b border-gray-600">
                    Use ↑↓ to navigate, Enter to select, Esc to cancel
                  </div>
                  {filteredTools.map((tool, index) => (
                    <div
                      key={tool.key}
                      onClick={() => selectTool(tool)}
                      className={`px-3 py-2 cursor-pointer transition-colors border-b border-gray-700 last:border-b-0 ${
                        index === selectedToolIndex 
                          ? 'bg-blue-600 text-white' 
                          : 'hover:bg-gray-700 text-gray-200'
                      }`}
                    >
                      <div className="flex items-center gap-2 flex-wrap min-w-0">
                        <span className="font-black min-w-0 break-all">/{tool.name}</span>
                        <span className="text-xs text-gray-400 min-w-0 break-all">from {tool.server}</span>
                      </div>
                    </div>
                  ))}
                </div>
              )}
              
              {/* File Autocomplete Dropdown */}
              {showFileAutocomplete && filteredFiles.length > 0 && (
                <div className="absolute bottom-full left-0 right-0 mb-2 bg-gray-800 border border-gray-600 rounded-lg shadow-lg max-h-64 overflow-y-auto z-50">
                  <div className="p-2 text-xs text-gray-400 bg-gray-700 border-b border-gray-600">
                    Files available in your session - Use ↑↓ to navigate, Enter to select, Esc to cancel
                  </div>
                  {filteredFiles.map((file, index) => (
                    <div
                      key={file.filename}
                      onClick={() => selectFile(file)}
                      className={`px-3 py-2 cursor-pointer transition-colors border-b border-gray-700 last:border-b-0 ${
                        index === selectedFileIndex 
                          ? 'bg-green-600 text-white' 
                          : 'hover:bg-gray-700 text-gray-200'
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-2 min-w-0">
                          <span className="font-medium min-w-0 truncate" title={file.filename}>@file {file.filename}</span>
                          <span className="text-xs px-2 py-1 rounded bg-gray-600 text-gray-300 flex-shrink-0">{file.type}</span>
                        </div>
                        <div className="flex items-center gap-2 text-xs text-gray-400 flex-shrink-0">
                          <span>{file.source === 'tool' ? 'generated' : 'uploaded'}</span>
                          <span>{(file.size / 1024).toFixed(1)}KB</span>
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              )}
              </form>
              {/* The toolbar under the message box. Left: attach and the chat
                  settings (model, tools, prompt, context); the settings group
                  is the flexible item and its model pill truncates, so long
                  model names and many tools never take width from the message
                  box above. Right: dictation, stop and send, where the thumb
                  is. On phones a settings panel opens from this whole row
                  (composer-toolbar-row in index.css) so it uses the full
                  width. */}
              <div className="composer-toolbar-row">
                <button
                  type="button"
                  onClick={triggerFileUpload}
                  className={`composer-icon-button bg-transparent hover:bg-gray-700 text-gray-300 ${FOCUS_RING}`}
                  title="Upload files"
                  aria-label="Upload files"
                >
                  <Paperclip className="w-5 h-5" aria-hidden="true" />
                </button>
                {/* Chat-bar controls (issue #839 review): the model, tools, and
                    prompts are all changed from where the work happens instead
                    of from the top bar. Panels open upward because the
                    composer is pinned to the bottom of the viewport and a
                    downward panel is clipped by the chat area's
                    overflow-hidden root. A wide composer lets the settings
                    wrap onto a second line rather than run into dictation and
                    Send (a long model or prompt name); a narrow one keeps
                    them on one row of compact pills that scrolls sideways as
                    a last resort (index.css). */}
                <div role="group" aria-label="Chat controls" className="composer-toolbar flex items-center gap-2 flex-wrap min-w-0 flex-1">
                  <ModelSelector />
                  <ToolSelector />
                  {/* The header already has a workspace switcher. On a short
                      window the second one is the duplicate that crowded the
                      transcript (issue #1135); tall windows keep it here
                      (issue #839). Narrow composers skip it too (CSS): the
                      one-row toolbar has no room for it. */}
                  {features?.workspaces && !shortViewport && (
                    <div className="composer-workspace hidden sm:block">
                      <WorkspaceSelector placement="up" />
                    </div>
                  )}
                  <PromptSelector />
                  {/* Context meter (issue #877) sits on this row with the
                      model and prompt. */}
                  <ContextUsageMeter
                    contextCompaction={contextCompaction}
                    disabled={!isConnected || isThinking || isStreaming || isAgentRunning}
                  />
                </div>
                <div className="composer-actions flex items-center gap-1.5 flex-shrink-0">
                  {/* Keyed on navigation: New Chat or opening another
                      conversation remounts the button, which cancels a
                      recording or a pending transcription and releases the
                      microphone. Speech meant for one conversation must not
                      land in the next one's draft. */}
                  {audioControls.stt.visible && (
                    <DictationButton
                      key={conversationNavigationVersion}
                      onTranscript={insertDictation}
                      maxDurationSeconds={audioControls.stt.max_duration_seconds}
                      maxAudioBytes={audioControls.stt.max_audio_bytes}
                      acceptedMediaTypes={audioControls.stt.accepted_media_types}
                      complianceLevel={audioControls.complianceLevel}
                    />
                  )}
                  {/* Gate on the run-in-flight signals, NOT the live
                      agentModeEnabled toggle: agent mode can be flipped off
                      mid-run (Ctrl+Alt+A / the toggle button), and the user
                      must still be able to stop a running agent.
                      isAgentRunning is only ever set on an agent-mode send and
                      agentPendingQuestion is agent-specific, so neither fires
                      during a normal chat turn.
                      On phones this is the single stop control: it is in the
                      pinned composer, so it cannot scroll out of view the way
                      the capped aux stack above can, and the status row hides
                      its own Stop there. */}
                  {agentRunActive && (
                    <button
                      type="button"
                      onClick={stopAgent}
                      className={`composer-stop-button composer-icon-button border border-red-500/70 bg-transparent hover:bg-red-900/40 text-red-300 ${FOCUS_RING}`}
                      title="Stop agent"
                      aria-label="Stop agent"
                    >
                      <Square className="w-4 h-4" aria-hidden="true" />
                    </button>
                  )}
                  {/* Same turn-shape gate as the agent Stop button above: a
                      turn that entered as an agent run (isAgentRunning) keeps
                      Send up so the next message steers the loop (#824), and
                      one that entered as a plain turn gets Stop-streaming.
                      Keyed on the mode the turn actually entered -- NOT the
                      live agentModeEnabled toggle: with agent mode defaulting
                      on, a no-tools turn runs as a plain chat, and gating on
                      the toggle here used to leave Send enabled during
                      generation, so a second submission could start another
                      untracked task against the same session (#849 review). */}
                  {(isThinking || isStreaming) && !isAgentRunning ? (
                    <button
                      type="button"
                      onClick={stopStreaming}
                      className={`composer-icon-button bg-red-700 hover:bg-red-600 text-white ${FOCUS_RING}`}
                      title="Stop streaming"
                      aria-label="Stop streaming"
                    >
                      <Square className="w-4 h-4" aria-hidden="true" />
                    </button>
                  ) : (
                    <button
                      type="submit"
                      form={COMPOSER_FORM_ID}
                      disabled={!canSend}
                      title="Send message"
                      aria-label="Send message"
                      data-testid="send-button"
                      className={`composer-icon-button ${FOCUS_RING} ${
                        canSend
                          ? 'bg-blue-600 hover:bg-blue-700 text-white'
                          : 'bg-gray-700 text-gray-400 cursor-not-allowed'
                      }`}
                    >
                      <Send className="w-5 h-5" aria-hidden="true" />
                    </button>
                  )}
                </div>
              </div>
            </div>

          {/* Hidden file input */}
          <input
            ref={fileInputRef}
            type="file"
            multiple
            onChange={handleFileUpload}
            className="hidden"
            accept=".pdf,.txt,.doc,.docx,.jpg,.jpeg,.png,.gif,.tif,.tiff,.csv,.xlsx,.xls,.json,.md,.log"
          />
          </div>
        </div>
      </footer>

      {/* Fine-tune capture "correct this turn" modal (issue #622) */}
      <CorrectTurnModal
        isOpen={!!pendingCorrection}
        toolOptions={correctionToolOptions}
        onClose={() => setPendingCorrection(null)}
        onSubmit={handleSubmitCorrection}
      />
    </div>
  )
}

export default ChatArea
