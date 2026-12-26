import { useCallback, useEffect, useReducer, useRef, useState } from 'react'
import { canvasHistoryReducer, EMPTY_CANVAS_HISTORY } from '../../utils/canvasHistory'
import { IMAGE_EXTENSIONS } from '../../utils/imageTypes'

const initialSessionFiles = {
  total_files: 0,
  files: [],
  categories: { code: [], image: [], data: [], document: [], other: [] }
}

function getFileType(filename) {
  const extension = filename.toLowerCase().split('.').pop()
  if ([...IMAGE_EXTENSIONS, 'tif', 'tiff'].includes(extension)) return 'image'
  if (extension === 'pdf') return 'pdf'
  if (extension === 'html') return 'html'
  return 'other'
}

export function useFiles() {
  const [sessionFiles, setSessionFiles] = useState(initialSessionFiles)
  // The latest value of each kind. These drive the auto-open of the panel and
  // the #1157 restore checks; what the panel shows comes from canvasHistory.
  const [canvasContent, setCanvasContentState] = useState('')
  const [canvasFiles, setCanvasFilesState] = useState([])
  const [currentCanvasFileIndex, setCurrentCanvasFileIndexState] = useState(0)
  const [customUIContent, setCustomUIContentState] = useState(null)
  // Every output the canvas has shown in the open conversation (issue #1297).
  const [canvasHistory, dispatchCanvas] = useReducer(canvasHistoryReducer, EMPTY_CANVAS_HISTORY)
  // Histories of conversations this tab left, so switching back keeps the
  // file and custom-UI entries that are not stored with the conversation.
  const canvasCacheRef = useRef(new Map())
  const [taggedFiles, setTaggedFiles] = useState(new Set())

  // load tagged files
  useEffect(() => {
    try {
      const saved = localStorage.getItem('chatui-tagged-files')
      if (saved) setTaggedFiles(new Set(JSON.parse(saved)))
    } catch {/* ignore */}
  }, [])

  const toggleFileTag = useCallback(filename => {
    setTaggedFiles(prev => {
      const next = new Set(prev)
      next.has(filename) ? next.delete(filename) : next.add(filename)
      localStorage.setItem('chatui-tagged-files', JSON.stringify([...next]))
      return next
    })
  }, [])

  const clearTaggedFiles = useCallback(() => {
    setTaggedFiles(new Set())
    localStorage.removeItem('chatui-tagged-files')
  }, [])

  const getTaggedFilesContent = useCallback(() => {
    const fileContents = {}
    for (const filename of taggedFiles) {
      if (sessionFiles.files.some(f => f.filename === filename)) {
        fileContents[filename] = `[File: ${filename} - included for context]`
      }
    }
    return fileContents
  }, [taggedFiles, sessionFiles.files])

  // Setters the websocket handlers and restore paths call. Each non-empty
  // value is also recorded in the history; clearing a value only clears the
  // latest-of-kind state, never a history entry.
  //
  // meta.document marks an atlas_canvas write ({ invocationId, toolCallId,
  // toolName }); meta.panelId groups repeated progress frames of one tool.
  const setCanvasContent = useCallback((value, meta = {}) => {
    setCanvasContentState(value)
    if (typeof value !== 'string' || !value) return
    if (meta && meta.document) {
      dispatchCanvas({ type: 'document', ...meta.document, text: value })
    } else {
      dispatchCanvas({ type: 'text', text: value, id: meta?.panelId || null, toolName: meta?.toolName || '' })
    }
  }, [])

  const setCanvasFiles = useCallback((files, meta = {}) => {
    setCanvasFilesState(files)
    if (Array.isArray(files) && files.length > 0) {
      dispatchCanvas({
        type: 'files',
        files,
        fileIndex: meta?.fileIndex || 0,
        origin: meta?.origin || 'canvas_files',
        producerId: meta?.producerId || null,
      })
    }
  }, [])

  // A display hint (primary_file) for the files that just arrived.
  const setCurrentCanvasFileIndex = useCallback((index) => {
    setCurrentCanvasFileIndexState(index)
    if (typeof index === 'number') dispatchCanvas({ type: 'fileIndex', id: null, fileIndex: index })
  }, [])

  const setCustomUIContent = useCallback((value) => {
    setCustomUIContentState(value)
    if (value && value.type === 'html_injection' && value.content) {
      dispatchCanvas({ type: 'customUI', customUI: value })
    }
  }, [])

  // The canvas tool call finished: a failure drops its entry, a success stops
  // a reused bare call id from rewriting it.
  const settleCanvasDocument = useCallback((ref) => {
    dispatchCanvas({ type: 'settleDocument', ...ref })
  }, [])

  const mergeCanvasDocuments = useCallback((docs, options = {}) => {
    dispatchCanvas({ type: 'mergeDocuments', docs, older: Boolean(options?.older) })
  }, [])

  const selectCanvasEntry = useCallback((id) => dispatchCanvas({ type: 'select', id }), [])
  const stepCanvasEntry = useCallback((delta) => dispatchCanvas({ type: 'step', delta }), [])
  const followLatestCanvas = useCallback(() => dispatchCanvas({ type: 'follow' }), [])
  const setCanvasEntryFileIndex = useCallback((id, fileIndex) => {
    dispatchCanvas({ type: 'fileIndex', id, fileIndex })
  }, [])

  // The view moves to another conversation. The history of the one being left
  // is kept for this tab session (live-only entries have no stored copy), the
  // target's own history comes back, and its stored documents are merged in.
  // Ids are conversation ids; null is an unsaved chat, which is not cached.
  // Undo of New Chat: the history exactly as it was left.
  const restoreCanvasHistory = useCallback((history) => {
    dispatchCanvas({ type: 'restore', history })
  }, [])

  const switchCanvasConversation = useCallback((fromId, toId, docs = []) => {
    dispatchCanvas({ type: 'switch', fromId, toId, docs, cache: canvasCacheRef.current })
  }, [])

  return {
    // session / files
    sessionFiles, setSessionFiles,
    canvasContent, setCanvasContent,
    canvasFiles, setCanvasFiles,
    currentCanvasFileIndex, setCurrentCanvasFileIndex,
    customUIContent, setCustomUIContent,
    canvasHistory,
    settleCanvasDocument,
    mergeCanvasDocuments,
    selectCanvasEntry,
    stepCanvasEntry,
    followLatestCanvas,
    setCanvasEntryFileIndex,
    switchCanvasConversation,
    restoreCanvasHistory,
    taggedFiles, toggleFileTag, clearTaggedFiles,
    getTaggedFilesContent,
    getFileType
  }
}
