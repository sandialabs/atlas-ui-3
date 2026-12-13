import { useEffect, useRef, useState } from 'react'
import { Plus, Pencil, Trash2, Check, X, Sparkles, BookPlus, Save } from 'lucide-react'
import { useChat } from '../contexts/ChatContext'
import { userPromptKey, isUserPromptKey, userPromptIdFromKey } from '../hooks/chat/useSelections'
import PromptLibraryPanel from './PromptLibraryPanel'

/**
 * Prompt library manager (issue #153) — lives in the Settings "Prompts" tab.
 *
 * Users create, edit, and delete reusable custom prompts here. Picking which
 * one is active for a chat happens in the prompt selector above the chat input;
 * this panel is the management surface and also lets you activate one directly.
 *
 * `intent` lets a caller open straight into an editor -- the prompt selector's
 * per-prompt "edit" and "new system prompt" buttons use it (issue #836).
 * Shape: `{ type: 'create' }` or `{ type: 'edit', id }`. `onIntentConsumed`
 * fires once the intent has opened its editor, so the caller can drop it --
 * otherwise leaving and re-entering this tab would yank the editor back to the
 * originally-clicked prompt. `onDirtyChange` reports an in-progress draft so
 * the host panel can guard its close the way it does for tool selections.
 * `onSaveAndClose` adds a "Save and Close" to the editor (issue #1309): it
 * fires only after the prompt was saved, so a failed save keeps the editor --
 * and the host panel -- open with the error showing.
 */
const emptyDraft = { title: '', content: '' }

const PromptManager = ({ intent = null, onIntentConsumed = null, onDirtyChange = null, onSaveAndClose = null }) => {
  const {
    userPrompts = [],
    userPromptsLoading,
    userPromptsError,
    createUserPrompt,
    updateUserPrompt,
    deleteUserPrompt,
    activePromptKey,
    makePromptActive,
    clearActivePrompt,
    promptLibrary = null,
  } = useChat()
  const [libraryNotice, setLibraryNotice] = useState(null)

  // Copy a private custom prompt into the team library as a new private entry
  // (issue #1169). The original stays where it is; nothing is shared until the
  // owner shares the library copy.
  const saveToLibrary = async (prompt) => {
    setLibraryNotice(null)
    try {
      await promptLibrary.createPrompt({ title: prompt.title, content: prompt.content })
      setLibraryNotice({ ok: true, text: `Saved "${prompt.title}" to the team library as a private draft.` })
    } catch (e) {
      setLibraryNotice({ ok: false, text: e.message })
    }
  }

  // editingId: null = not editing; 'new' = creating; otherwise an existing id
  const [editingId, setEditingId] = useState(null)
  const [draft, setDraft] = useState(emptyDraft)
  const [saving, setSaving] = useState(false)
  // The host's close callback is read when the save resolves, not when it
  // started: while a slow request is in flight the user can dirty another tab,
  // and a callback captured at click time would close over the old dirty
  // flags and skip that tab's guard.
  const onSaveAndCloseRef = useRef(onSaveAndClose)
  onSaveAndCloseRef.current = onSaveAndClose
  // Set when the last save of the open editor failed, so the error shows next
  // to the editor rather than only at the top of a possibly long list.
  const [saveFailed, setSaveFailed] = useState(false)
  // Each intent object is applied at most once so a later prompt-list refresh
  // never re-opens the editor over what the user is typing.
  const appliedIntentRef = useRef(null)

  useEffect(() => {
    if (!intent || appliedIntentRef.current === intent) return
    if (intent.type === 'create') {
      appliedIntentRef.current = intent
      setEditingId('new')
      setDraft(emptyDraft)
      onIntentConsumed?.()
      return
    }
    if (intent.type === 'edit') {
      const target = userPrompts.find(p => p.id === intent.id)
      if (!target) {
        // Still loading: wait for the list. Resolved without the target -- the
        // prompt was deleted between the click and the panel opening -- means
        // the intent can never apply, so retire it rather than leaving it live
        // to fire at the next unrelated list refresh.
        if (!userPromptsLoading) {
          appliedIntentRef.current = intent
          onIntentConsumed?.()
        }
        return
      }
      appliedIntentRef.current = intent
      setEditingId(target.id)
      setDraft({ title: target.title, content: target.content })
      onIntentConsumed?.()
    }
  }, [intent, userPrompts, userPromptsLoading, onIntentConsumed])

  // Once the user has opened an editor themselves, a still-pending intent has
  // been overtaken: applying it later would replace whatever they are typing.
  const claimIntent = () => {
    if (intent && appliedIntentRef.current !== intent) {
      appliedIntentRef.current = intent
      onIntentConsumed?.()
    }
  }

  // Let a host panel guard its close: an editor open on text that differs from
  // what is stored (or anything at all, when creating) is unsaved work.
  const original = editingId && editingId !== 'new'
    ? userPrompts.find(p => p.id === editingId)
    : null
  const isDirty = editingId !== null && (
    editingId === 'new'
      ? draft.title.trim().length > 0 || draft.content.trim().length > 0
      : !original || draft.title !== original.title || draft.content !== original.content
  )
  useEffect(() => {
    onDirtyChange?.(isDirty)
  }, [isDirty, onDirtyChange])
  // Stop reporting dirty once this unmounts, so a stale flag cannot block a close.
  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange])

  const activeId = isUserPromptKey(activePromptKey) ? userPromptIdFromKey(activePromptKey) : null
  const canSave = draft.title.trim().length > 0 && draft.content.trim().length > 0

  const startCreate = () => {
    claimIntent()
    setEditingId('new')
    setDraft(emptyDraft)
    setSaveFailed(false)
  }

  const startEdit = (prompt) => {
    claimIntent()
    setEditingId(prompt.id)
    setDraft({ title: prompt.title, content: prompt.content })
    setSaveFailed(false)
  }

  const cancelEdit = () => {
    setEditingId(null)
    setDraft(emptyDraft)
    setSaveFailed(false)
  }

  // Resolves true once the draft is stored. A failed request leaves the
  // editor open on the draft, with the error shown beside it.
  const commitDraft = async () => {
    if (!canSave || saving) return false
    setSaving(true)
    setSaveFailed(false)
    let result
    if (editingId === 'new') {
      result = await createUserPrompt(draft.title.trim(), draft.content)
    } else {
      result = await updateUserPrompt(editingId, draft.title.trim(), draft.content)
    }
    setSaving(false)
    if (!result) {
      setSaveFailed(true)
      return false
    }
    cancelEdit()
    return true
  }

  // Plain Save stays in the tab: the library is a management surface where
  // several prompts are often written in one sitting.
  const handleSave = async () => {
    await commitDraft()
  }

  const handleSaveAndClose = async () => {
    if (await commitDraft()) onSaveAndCloseRef.current?.()
  }

  const handleDelete = async (prompt) => {
    if (!window.confirm(`Delete prompt "${prompt.title}"? This cannot be undone.`)) return
    const ok = await deleteUserPrompt(prompt.id)
    // Only fall back to the default prompt once the delete actually succeeds —
    // otherwise a failed request would silently drop the still-existing prompt.
    if (ok && activeId === prompt.id && clearActivePrompt) clearActivePrompt()
  }

  const toggleActive = (prompt) => {
    if (activeId === prompt.id) {
      clearActivePrompt?.()
    } else {
      makePromptActive?.(userPromptKey(prompt.id))
    }
  }

  const renderEditor = () => (
    <div className="bg-gray-700 rounded-lg p-4 space-y-3 border border-gray-600">
      <input
        type="text"
        value={draft.title}
        onChange={(e) => setDraft(d => ({ ...d, title: e.target.value }))}
        placeholder="Prompt title (e.g. Concise code reviewer)"
        maxLength={200}
        className="w-full px-3 py-2 bg-gray-800 text-gray-50 rounded-lg border border-gray-600 focus:outline-none focus:ring-2 focus:ring-blue-500"
      />
      <textarea
        value={draft.content}
        onChange={(e) => setDraft(d => ({ ...d, content: e.target.value }))}
        placeholder="System prompt text. This fully replaces the default system prompt when active."
        rows={8}
        className="w-full px-3 py-2 bg-gray-800 text-gray-50 rounded-lg border border-gray-600 focus:outline-none focus:ring-2 focus:ring-blue-500 font-mono text-sm resize-y"
      />
      {saveFailed && (
        <div role="alert" className="p-3 atlas-notice-danger border rounded-lg text-sm">
          {userPromptsError || 'The prompt could not be saved.'}
        </div>
      )}
      <div className="flex items-center justify-end gap-2">
        <button
          onClick={cancelEdit}
          className="flex items-center gap-1 px-3 py-2 rounded-lg bg-gray-600 hover:bg-gray-700 transition-colors text-sm text-gray-50"
        >
          <X className="w-4 h-4" /> Cancel
        </button>
        <button
          onClick={handleSave}
          disabled={!canSave || saving}
          className={`flex items-center gap-1 px-3 py-2 rounded-lg transition-colors text-sm font-medium ${
            canSave && !saving ? 'bg-blue-600 hover:bg-blue-700 text-white' : 'bg-gray-600 cursor-not-allowed text-gray-50'
          }`}
        >
          <Check className="w-4 h-4" /> {saving ? 'Saving…' : 'Save'}
        </button>
        {onSaveAndClose && (
          <button
            onClick={handleSaveAndClose}
            disabled={!canSave || saving}
            className={`flex items-center gap-1 px-3 py-2 rounded-lg transition-colors text-sm font-medium ${
              canSave && !saving ? 'bg-blue-600 hover:bg-blue-700 text-white' : 'bg-gray-600 cursor-not-allowed text-gray-50'
            }`}
          >
            <Save className="w-4 h-4" /> Save and Close
          </button>
        )}
      </div>
    </div>
  )

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <div>
          <h3 className="text-gray-50 font-medium">Custom Prompts</h3>
          <p className="text-sm text-gray-400 mt-1">
            Save reusable system prompts. When you select one in the prompt picker
            (above the chat box), it replaces the default system prompt.
          </p>
        </div>
        {editingId !== 'new' && (
          <button
            onClick={startCreate}
            className="flex items-center gap-1 px-3 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 transition-colors text-sm font-medium flex-shrink-0 text-white"
          >
            <Plus className="w-4 h-4" /> New Prompt
          </button>
        )}
      </div>

      {libraryNotice && (
        <div role="status" className={`p-3 rounded-lg text-sm border ${libraryNotice.ok ? 'atlas-notice-success' : 'atlas-notice-danger'}`}>
          {libraryNotice.text}
        </div>
      )}

      {userPromptsError && (
        <div className="p-3 atlas-notice-danger border rounded-lg text-sm">
          {userPromptsError}
        </div>
      )}

      {editingId === 'new' && renderEditor()}

      {userPromptsLoading && userPrompts.length === 0 && (
        <div className="text-sm text-gray-400">Loading prompts…</div>
      )}

      {!userPromptsLoading && userPrompts.length === 0 && editingId !== 'new' && (
        <div className="p-6 bg-gray-700 rounded-lg text-center text-gray-400 text-sm">
          No custom prompts yet. Create one to get started.
        </div>
      )}

      <div className="space-y-3">
        {userPrompts.map((prompt) => (
          editingId === prompt.id ? (
            <div key={prompt.id}>{renderEditor()}</div>
          ) : (
            <div key={prompt.id} className="bg-gray-700 rounded-lg p-4">
              <div className="flex items-start justify-between gap-3">
                <div className="flex-1 min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="font-medium text-gray-100 truncate">{prompt.title}</span>
                    {activeId === prompt.id && (
                      <span className="text-xs atlas-fg-success flex items-center gap-1 flex-shrink-0">
                        <Sparkles className="w-3 h-3" /> active
                      </span>
                    )}
                  </div>
                  <p className="text-sm text-gray-400 mt-1 whitespace-pre-wrap line-clamp-3">
                    {prompt.content}
                  </p>
                </div>
                <div className="flex items-center gap-1 flex-shrink-0">
                  <button
                    onClick={() => toggleActive(prompt)}
                    title={activeId === prompt.id ? 'Deactivate' : 'Use this prompt'}
                    className={`px-2 py-1 rounded text-xs font-medium transition-colors ${
                      activeId === prompt.id
                        ? 'bg-emerald-700 hover:bg-emerald-800 text-white'
                        : 'bg-gray-600 hover:bg-gray-700 text-gray-50'
                    }`}
                  >
                    {activeId === prompt.id ? 'Active' : 'Use'}
                  </button>
                  <button
                    onClick={() => startEdit(prompt)}
                    title="Edit"
                    className="p-1.5 rounded bg-gray-600 hover:bg-gray-700 transition-colors text-gray-50"
                  >
                    <Pencil className="w-4 h-4" />
                  </button>
                  {promptLibrary && (
                    <button
                      onClick={() => saveToLibrary(prompt)}
                      title="Save to team library"
                      aria-label={`Save ${prompt.title} to team library`}
                      className="p-1.5 rounded bg-gray-600 hover:bg-gray-500 text-gray-200 transition-colors"
                    >
                      <BookPlus className="w-4 h-4" />
                    </button>
                  )}
                  <button
                    onClick={() => handleDelete(prompt)}
                    title="Delete"
                    className="p-1.5 rounded bg-gray-600 hover:bg-red-600 transition-colors text-gray-50"
                  >
                    <Trash2 className="w-4 h-4" />
                  </button>
                </div>
              </div>
            </div>
          )
        ))}
      </div>

      {promptLibrary && (
        <div className="pt-4 border-t border-gray-700">
          <PromptLibraryPanel />
        </div>
      )}
    </div>
  )
}

export default PromptManager
