// Conversation-wide canvas history (issue #1297).
//
// Every output the canvas shows -- a direct atlas_canvas document, tool files
// (images, PDFs, HTML, plots), inline progress artifacts, injected custom UI --
// becomes one entry in an ordered list. New entries are appended, never swapped
// in over an older one, so the user can page back through everything the
// conversation produced.
//
// Selection: `selectedId === null` means "follow the newest entry". Picking an
// older entry pins it, so a new arrival does not yank the view away while the
// user is reading; picking the newest entry again resumes following.
//
// Navigation is display-only. Nothing here sends a frame, touches the
// transcript the model sees, or reruns a tool.
//
// Pure functions only; useFiles holds the state and ChatContext feeds it.

import { canvasArtifactBody, isCanvasArtifactMessage } from './canvasArtifacts'

export const EMPTY_CANVAS_HISTORY = Object.freeze({ entries: [], selectedId: null })

// A long agent run can emit many progress previews. Canvas documents (live or
// restored atlas_canvas writes) are never dropped and do not count; past this
// many previews, files and custom-UI entries, the oldest of those are dropped.
export const MAX_CANVAS_ENTRIES = 200

function str(value) {
  return value == null ? '' : String(value)
}

// One id per entry, unique within the list. A taken base gets a #n suffix so
// a provider that reuses call_0 across turns still yields separate entries.
function uniqueId(entries, base) {
  if (!entries.some(e => e.id === base)) return base
  let n = 2
  while (entries.some(e => e.id === `${base}#${n}`)) n += 1
  return `${base}#${n}`
}

function fileKey(file) {
  if (!file || typeof file !== 'object') return ''
  return str(file.s3_key || file.url || file.filename)
}

function filesSignature(files) {
  return files.map(fileKey).sort().join('|')
}

// The cap counts only entries that may be dropped, so documents -- which are
// kept without limit -- never push out the output that just arrived.
function capEntries(entries, selectedId) {
  let evictable = entries.filter(e => !isCanvasDocument(e)).length
  if (evictable <= MAX_CANVAS_ENTRIES) return entries
  const out = []
  for (const e of entries) {
    if (evictable > MAX_CANVAS_ENTRIES && !isCanvasDocument(e) && e.id !== selectedId) {
      evictable -= 1
      continue
    }
    out.push(e)
  }
  return out
}

function withEntries(history, entries) {
  const capped = capEntries(entries, history.selectedId)
  const selectedId = history.selectedId && capped.some(e => e.id === history.selectedId)
    ? history.selectedId
    : null
  return { entries: capped, selectedId }
}

// Short human label for the header selector.
export function canvasEntryLabel(entry) {
  if (!entry) return ''
  if (entry.kind === 'files') {
    const files = entry.files || []
    const current = files[entry.fileIndex || 0] || files[0]
    const name = str(current?.filename) || 'File'
    return files.length > 1 ? `${name} (+${files.length - 1} more)` : name
  }
  if (entry.kind === 'custom_ui') {
    const tool = str(entry.customUI?.toolName)
    return tool ? `Custom UI: ${tool}` : 'Custom UI'
  }
  const text = str(entry.text)
  const firstLine = text.split('\n').map(line => line.replace(/^[#>*\-\s]+/, '').trim()).find(Boolean) || 'Document'
  return firstLine.length > 60 ? `${firstLine.slice(0, 57)}...` : firstLine
}

// --- Documents (atlas_canvas writes) --------------------------------------

// A live canvas-tool frame. A tracked frame matches on invocation id; a bare
// tool_call_id matches only a write that is still open, so a reused call_0 in
// a later turn is a new document (mirrors sameCanvasArtifact in the handlers).
function findDocument(entries, ref) {
  if (ref.invocationId) {
    return entries.findIndex(e => e.kind === 'text' && e.invocationId === ref.invocationId)
  }
  if (!ref.toolCallId) return -1
  for (let i = entries.length - 1; i >= 0; i -= 1) {
    const e = entries[i]
    if (e.kind === 'text' && !e.invocationId && e.toolCallId === ref.toolCallId && e.open) return i
  }
  return -1
}

export function upsertCanvasDocument(history, { invocationId, toolCallId, toolName, text }) {
  if (!text) return history
  const ref = { invocationId: invocationId || null, toolCallId: toolCallId || null }
  const entries = history.entries
  const index = findDocument(entries, ref)
  if (index !== -1) {
    if (entries[index].text === text) return history
    // A streaming update rewrites the same entry in place.
    const next = entries.slice()
    next[index] = { ...entries[index], text }
    return { ...history, entries: next }
  }
  const base = `doc:${ref.invocationId || ref.toolCallId || 'anon'}`
  return withEntries(history, entries.concat({
    id: uniqueId(entries, base),
    kind: 'text',
    text,
    invocationId: ref.invocationId,
    toolCallId: ref.toolCallId,
    toolName: toolName || 'atlas_canvas',
    open: true,
  }))
}

// The canvas tool finished. A failed write never became the document, so it
// leaves the history; a successful one stops matching a reused bare id.
export function settleCanvasDocument(history, { invocationId, toolCallId, failed = false }) {
  const index = findDocument(history.entries, { invocationId: invocationId || null, toolCallId: toolCallId || null })
  if (index === -1) return history
  const entry = history.entries[index]
  if (failed && entry.open) {
    return withEntries(history, history.entries.filter((_, i) => i !== index))
  }
  if (!entry.open) return history
  const next = history.entries.slice()
  next[index] = { ...entry, open: false }
  return { ...history, entries: next }
}

// Document entries for the canvas_artifact rows of a stored conversation, in
// transcript order. Ids follow the live frames (`doc:<invocation or call id>`),
// so a document this tab already holds is recognised on rehydration.
export function canvasDocumentEntries(messages) {
  if (!Array.isArray(messages)) return []
  const out = []
  for (const msg of messages) {
    if (!isCanvasArtifactMessage(msg)) continue
    const text = canvasArtifactBody(msg)
    if (!text) continue
    const meta = msg.metadata && typeof msg.metadata === 'object' ? msg.metadata : {}
    const invocationId = msg.invocation_id || meta.invocation_id || null
    const toolCallId = msg.tool_call_id || meta.tool_call_id || null
    const artifactId = msg.artifact_id || meta.artifact_id || invocationId || toolCallId || null
    out.push({
      id: uniqueId(out, `doc:${artifactId || 'anon'}`),
      kind: 'text',
      text,
      invocationId,
      toolCallId,
      artifactId,
      toolName: msg.tool_name || meta.tool_name || 'atlas_canvas',
      open: false,
      restored: true,
    })
  }
  return out
}

function hasDocumentIdentity(entry) {
  return Boolean(entry.invocationId || entry.toolCallId || entry.artifactId)
}

// An atlas_canvas write, as opposed to a panel-only preview, files or custom UI.
function isCanvasDocument(entry) {
  return entry.kind === 'text' && (entry.restored || (!entry.panelId && hasDocumentIdentity(entry)))
}

// Add stored documents this history does not hold yet. A document this tab
// already holds keeps its place and its text: the stored copy of an in-flight
// run can be older than what the panel streamed. Unseen documents (written
// while the socket was down, or by another tab) are appended, so they become
// the newest entry.
//
// Identity decides, not text: two writes with the same content are two
// documents. Text only matches where one side has no write identity -- an
// unidentified stored row, or panel text a restore path showed before the
// documents were merged; such an entry takes the stored document's identity.
//
// `older`: the documents come from a snapshot of a run still in flight, which
// is behind what this tab streamed. Unseen ones go before this tab's live,
// not yet stored entries instead of after them, so they do not become the
// newest entry and pull the view back from the newer live output.
export function mergeCanvasDocuments(history, docs, { older = false } = {}) {
  if (!Array.isArray(docs) || docs.length === 0) return history
  let entries = history.entries
  let changed = false
  for (const doc of docs) {
    const known = entries.findIndex(e => e.id === doc.id)
    if (known !== -1) {
      // Keep its place and its (possibly newer, streamed) text; only record
      // that a stored copy backs it.
      if (!entries[known].restored) {
        entries = entries.slice()
        entries[known] = { ...entries[known], restored: true }
        changed = true
      }
      continue
    }
    const sameText = (e) => e.kind === 'text' && e.text === doc.text
    if (!hasDocumentIdentity(doc) && entries.some(sameText)) continue
    const anonymous = entries.findIndex(e => sameText(e) && !hasDocumentIdentity(e))
    if (anonymous !== -1) {
      const next = entries.slice()
      next[anonymous] = { ...entries[anonymous], ...doc, panelId: undefined }
      entries = next
      changed = true
      continue
    }
    const added = { ...doc, id: uniqueId(entries, doc.id) }
    const firstLive = older ? entries.findIndex(e => !e.restored) : -1
    entries = firstLive === -1
      ? entries.concat(added)
      : [...entries.slice(0, firstLive), added, ...entries.slice(firstLive)]
    changed = true
  }
  return changed ? withEntries(history, entries) : history
}

// --- Panel-only text --------------------------------------------------------

// Text with no canvas-tool identity: a tool's progress preview, or a restore
// path re-showing a stored document. Identical text already in the history is
// not a new entry. With an id, repeated frames update one entry; without one,
// a frame replaces the newest entry only when that is also anonymous text.
export function upsertCanvasText(history, text, { id = null, toolName = '' } = {}) {
  if (!text) return history
  const entries = history.entries
  if (id) {
    const index = entries.findIndex(e => e.kind === 'text' && e.panelId === id && e.open)
    if (index !== -1) {
      if (entries[index].text === text) return history
      const next = entries.slice()
      next[index] = { ...entries[index], text }
      return { ...history, entries: next }
    }
  }
  if (entries.some(e => e.kind === 'text' && e.text === text)) return history
  if (!id) {
    const last = entries[entries.length - 1]
    if (last && last.kind === 'text' && last.panelId === 'anon' && last.open) {
      const next = entries.slice()
      next[next.length - 1] = { ...last, text }
      return { ...history, entries: next }
    }
  }
  return withEntries(history, entries.concat({
    id: uniqueId(entries, `text:${id || 'anon'}`),
    kind: 'text',
    text,
    panelId: id || 'anon',
    toolName,
    open: true,
  }))
}

// --- Files ------------------------------------------------------------------

// The stages one tool output's files arrive in, earliest first.
const FILE_STAGE = { progress_artifacts: 0, files_update: 1, canvas_files: 2 }

// The entry an earlier stage of this stored output made, or -1.
//
// A stored stage after files_update matches by storage key, which is unique.
// Against an inline preview only the filename is shared, and the stored frames
// do not name the producing call, so parallel calls can both have previewed a
// file of that name. Folding then happens only when exactly one preview still
// waits for its stored copy: an ambiguous stored copy becomes its own entry,
// which may repeat a preview but never overwrites another call's.
function earlierStageIndex(entries, files, origin) {
  const keys = new Set(files.map(fileKey))
  for (let i = entries.length - 1; i >= 0; i -= 1) {
    const e = entries[i]
    if (e.kind !== 'files' || e.origin === 'progress_artifacts') continue
    if (!(FILE_STAGE[e.origin] < FILE_STAGE[origin])) continue
    if (e.files.some(f => keys.has(fileKey(f)))) return i
  }
  const names = new Set(files.map(f => str(f?.filename)))
  const previews = []
  entries.forEach((e, i) => {
    if (e.kind === 'files' && e.origin === 'progress_artifacts' && e.awaitingStored &&
        e.files.some(f => names.has(str(f?.filename)))) previews.push(i)
  })
  return previews.length === 1 ? previews[0] : -1
}

// A set of files for the panel. The same set again (a files_update followed by
// the canvas_files frame for the same output, or a progress preview that
// refreshes the same names) updates its entry instead of adding one.
//
// Stored files are named by their storage key, which is unique. Inline files
// have only a filename, and different calls reuse names (mcp_image_0.png), so
// an inline preview updates only the newest entry, and only when that entry
// came from the same producing call (a provider can reuse call_0 per turn).
export function upsertCanvasFiles(history, files, { fileIndex = 0, origin = 'canvas_files', producerId = null } = {}) {
  if (!Array.isArray(files) || files.length === 0) return history
  const inline = files.some(f => !f?.s3_key && !f?.url)
  const signature = (inline ? `${producerId || 'anon'}::` : '') + filesSignature(files)
  const entries = history.entries
  let index = -1
  if (inline) {
    const last = entries[entries.length - 1]
    if (last && last.kind === 'files' && last.signature === signature) index = entries.length - 1
  } else {
    index = entries.findIndex(e => e.kind === 'files' && e.signature === signature)
  }
  if (index === -1 && origin !== 'progress_artifacts') {
    // One tool result arrives in stages: an inline progress_artifacts
    // preview, then files_update and canvas_files with the stored copy. A
    // later stage may list a subset (only canvas-viewable files), reorder
    // them, or add an iframe; it folds into the entry an earlier stage made.
    index = earlierStageIndex(entries, files, origin)
  }
  const safeIndex = Math.min(Math.max(0, fileIndex | 0), files.length - 1)
  // An inline preview waits for its stored copy; a stored stage does not.
  const awaitingStored = origin === 'progress_artifacts'
  if (index !== -1) {
    const next = entries.slice()
    next[index] = { ...entries[index], files, signature, fileIndex: safeIndex, origin, awaitingStored }
    return { ...history, entries: next }
  }
  return withEntries(history, entries.concat({
    id: uniqueId(entries, `files:${signature || 'anon'}`),
    kind: 'files',
    files,
    signature,
    fileIndex: safeIndex,
    origin,
    awaitingStored,
  }))
}

// Move within the files of one entry (the in-panel "1 of 3" control), or of
// the newest files entry when no id is given (a display hint from the tool).
export function setCanvasEntryFileIndex(history, id, fileIndex) {
  let index = -1
  if (id) {
    index = history.entries.findIndex(e => e.id === id)
  } else {
    for (let i = history.entries.length - 1; i >= 0; i -= 1) {
      if (history.entries[i].kind === 'files') { index = i; break }
    }
  }
  if (index === -1) return history
  const entry = history.entries[index]
  if (entry.kind !== 'files') return history
  const safeIndex = Math.min(Math.max(0, fileIndex | 0), entry.files.length - 1)
  if (safeIndex === entry.fileIndex) return history
  const next = history.entries.slice()
  next[index] = { ...entry, fileIndex: safeIndex }
  return { ...history, entries: next }
}

// --- Custom UI --------------------------------------------------------------

export function upsertCanvasCustomUI(history, customUI) {
  if (!customUI || !customUI.content) return history
  const entries = history.entries
  const key = customUI.toolCallId ? `ui:${customUI.toolCallId}` : null
  if (key) {
    const index = entries.findIndex(e => e.kind === 'custom_ui' && e.key === key)
    if (index !== -1) {
      const next = entries.slice()
      next[index] = { ...entries[index], customUI }
      return { ...history, entries: next }
    }
  } else if (entries.some(e => e.kind === 'custom_ui' && e.customUI?.content === customUI.content)) {
    return history
  }
  return withEntries(history, entries.concat({
    id: uniqueId(entries, key || 'ui:anon'),
    kind: 'custom_ui',
    key,
    customUI,
  }))
}

// --- Selection --------------------------------------------------------------

export function selectedCanvasIndex(history) {
  const { entries, selectedId } = history
  if (entries.length === 0) return -1
  if (selectedId) {
    const index = entries.findIndex(e => e.id === selectedId)
    if (index !== -1) return index
  }
  return entries.length - 1
}

export function selectCanvasEntry(history, id) {
  const index = history.entries.findIndex(e => e.id === id)
  if (index === -1) return history
  // Choosing the newest entry resumes following new output.
  const selectedId = index === history.entries.length - 1 ? null : id
  if (selectedId === history.selectedId) return history
  return { ...history, selectedId }
}

export function stepCanvasEntry(history, delta) {
  const current = selectedCanvasIndex(history)
  if (current === -1) return history
  const target = Math.min(Math.max(0, current + delta), history.entries.length - 1)
  if (target === current) return history
  return selectCanvasEntry(history, history.entries[target].id)
}

export function followLatestCanvas(history) {
  return history.selectedId === null ? history : { ...history, selectedId: null }
}

// --- Conversation switch -----------------------------------------------------

// Conversations whose canvas history a tab keeps after leaving them.
export const MAX_CACHED_CANVAS_CONVERSATIONS = 20

// The view moves to another conversation. The history being left is kept in
// `cache` (live-only entries -- files, custom UI -- have no stored copy), the
// target's own history comes back, and its stored documents are merged in.
// Ids are conversation ids; null is an unsaved chat, which is not cached.
// Idempotent for the same input, so a double-invoked reducer is harmless.
export function switchCanvasConversation(history, { fromId = null, toId = null, docs = [], cache = null }) {
  if (cache && fromId && fromId !== toId && history.entries.length > 0) {
    cache.delete(fromId)
    cache.set(fromId, history)
    while (cache.size > MAX_CACHED_CANVAS_CONVERSATIONS) {
      cache.delete(cache.keys().next().value)
    }
  }
  let base = EMPTY_CANVAS_HISTORY
  if (toId && fromId === toId) base = history
  else if (toId && cache && cache.has(toId)) base = cache.get(toId)
  // Opening a conversation shows its newest output, as a fresh load would.
  return mergeCanvasDocuments({ ...base, selectedId: null }, docs)
}

// --- Reducer ----------------------------------------------------------------

export function canvasHistoryReducer(history, action) {
  switch (action.type) {
    case 'document': return upsertCanvasDocument(history, action)
    case 'settleDocument': return settleCanvasDocument(history, action)
    case 'text': return upsertCanvasText(history, action.text, action)
    case 'files': return upsertCanvasFiles(history, action.files, action)
    case 'fileIndex': return setCanvasEntryFileIndex(history, action.id, action.fileIndex)
    case 'customUI': return upsertCanvasCustomUI(history, action.customUI)
    case 'mergeDocuments': return mergeCanvasDocuments(history, action.docs, action)
    case 'select': return selectCanvasEntry(history, action.id)
    case 'step': return stepCanvasEntry(history, action.delta)
    case 'follow': return followLatestCanvas(history)
    case 'switch': return switchCanvasConversation(history, action)
    case 'restore': {
      const restored = action.history
      if (!restored || !Array.isArray(restored.entries)) return history
      return withEntries({ entries: restored.entries, selectedId: restored.selectedId ?? null }, restored.entries)
    }
    default: return history
  }
}
