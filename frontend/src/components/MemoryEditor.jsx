import { useEffect, useRef, useState, useCallback } from 'react'
import { Check, X, Archive, Trash2, Power } from 'lucide-react'
import { useDialog } from './ui/toastContext'
import { isRetired } from '../hooks/useMemory'
import { FOCUS_RING } from '../utils/focusRing'

const INPUT = 'w-full px-3 py-2 bg-gray-800 text-gray-50 rounded-lg border border-gray-600 focus:outline-none focus:ring-2 focus:ring-blue-500 text-sm'
const BTN = `flex items-center gap-1 px-3 py-2 rounded-lg transition-colors text-sm ${FOCUS_RING}`
const CONFIDENCE = ['observed', 'stated', 'inferred']

const dateOnly = (value) => (value ? String(value).slice(0, 10) : '')
const when = (value) => {
  if (!value) return ''
  const d = new Date(value)
  return Number.isNaN(d.getTime()) ? String(value) : d.toLocaleString()
}

function draftFrom(memory) {
  return {
    summary: memory?.summary || '',
    body: memory?.body || '',
    topics: memory?.topics || [],
    expires: dateOnly(memory?.expires_at),
    confidence: memory?.confidence || 'stated',
  }
}

/**
 * Create or edit one memory. `memory` null means a new memory; otherwise it is
 * the list row, and the full record (body, history) is read on mount.
 * Server policy messages (400/409) are shown inline, verbatim.
 */
const MemoryEditor = ({ memory = null, topics = [], api, onClose }) => {
  const dialog = useDialog()
  const id = memory?.id || null
  const [full, setFull] = useState(null)
  const [draft, setDraft] = useState(() => draftFrom(memory))
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(null)
  const { read } = api
  const headingRef = useRef(null)

  // Opening an editor moves keyboard focus into it and brings it into view,
  // so keyboard and screen-reader users land on what they just opened.
  useEffect(() => {
    const el = headingRef.current
    if (!el) return
    el.focus({ preventScroll: true })
    el.closest('section')?.scrollIntoView?.({ block: 'nearest' })
  }, [])

  const load = useCallback(async () => {
    if (!id) return
    try {
      const m = await read(id)
      setFull(m)
      setDraft(draftFrom(m))
    } catch (e) {
      if (e.name !== 'AbortError') setErr(e.message)
    }
  }, [id, read])

  useEffect(() => { load() }, [load])

  const current = full || memory
  const retired = isRetired(current)
  // An existing memory stays read-only until its full record arrives: the
  // load replaces the draft, so anything typed before then would be lost.
  const pending = !!id && !full
  const locked = retired || pending
  const set = (patch) => setDraft((d) => ({ ...d, ...patch }))
  const toggleTopic = (name) => set({
    topics: draft.topics.includes(name) ? draft.topics.filter((t) => t !== name) : [...draft.topics, name],
  })
  // Existing topics first; keep any topic the memory already has that the list lacks.
  const topicNames = [...new Set([...topics.map((t) => t.name), ...draft.topics])]

  const run = async (fn) => {
    setBusy(true)
    setErr(null)
    try {
      return await fn()
    } catch (e) {
      if (e.name !== 'AbortError') setErr(e.message)
      return undefined
    } finally {
      setBusy(false)
    }
  }

  const save = () => run(async () => {
    if (!id) {
      const body = { summary: draft.summary, body: draft.body, topics: draft.topics, confidence: draft.confidence }
      if (draft.expires.trim()) body.expires_at = draft.expires.trim()
      await api.create(body)
      onClose()
      return
    }
    // Edits are checked against the loaded revision; Save stays disabled
    // until it arrives, and this guards a call that slips through.
    if (!full) return
    const base = draftFrom(full)
    const patch = {}
    if (draft.summary !== base.summary) patch.summary = draft.summary
    if (draft.body !== base.body) patch.body = draft.body
    if (draft.confidence !== base.confidence) patch.confidence = draft.confidence
    if (draft.topics.join('\n') !== base.topics.join('\n')) patch.topics = draft.topics
    if (draft.expires.trim() !== base.expires) patch.expires_at = draft.expires.trim() || null
    if (Object.keys(patch).length === 0) { onClose(); return }
    await api.update(id, { ...patch, expected_revision: full.revision })
    await load()
  })

  const toggleDisabled = () => run(async () => {
    await (current.disabled ? api.enable(id) : api.disable(id))
    await load()
  })

  const retire = () => run(async () => {
    const reason = await dialog.prompt({
      title: 'Retire memory',
      label: 'Reason (at least 10 characters). The memory is kept for history but never used again.',
      okText: 'Retire',
    })
    if (reason === null || reason === undefined) return
    if (reason.length < 10) { setErr('Give a reason of at least 10 characters.'); return }
    await api.invalidate(id, reason)
    await load()
  })

  const del = () => run(async () => {
    const ok = await dialog.confirm({
      title: 'Delete memory',
      message: 'Delete this memory permanently? Use Disable to hide it reversibly. This cannot be undone.',
      okText: 'Delete',
      destructive: true,
    })
    if (!ok) return
    await api.remove(id)
    onClose()
  })

  const canSave = !busy && (!id || !!full) && draft.summary.trim() && draft.body.trim() && draft.topics.length >= 2

  return (
    <section aria-label={id ? 'Memory details' : 'New memory'} className="bg-gray-700 rounded-lg p-4 space-y-3 border border-gray-600">
      <h3 ref={headingRef} tabIndex={-1} className="text-sm font-medium text-gray-200 focus:outline-none">{id ? 'Memory' : 'New memory'}</h3>
      {id && current?.disabled && <p className="text-xs text-yellow-300">Disabled: hidden from the assistant until enabled.</p>}
      {pending && !err && <p role="status" className="text-xs text-gray-400">Loading memory...</p>}
      {retired && (
        <p className="text-xs text-gray-300">
          Retired ({current.status}){current.invalidation_reason ? `: ${current.invalidation_reason}` : ''}. Kept for history only.
        </p>
      )}
      <label className="block text-xs text-gray-300">
        Summary (one complete sentence ending with a period)
        <input value={draft.summary} onChange={(e) => set({ summary: e.target.value })} disabled={locked} className={`${INPUT} mt-1`} />
      </label>
      <label className="block text-xs text-gray-300">
        Details
        <textarea value={draft.body} onChange={(e) => set({ body: e.target.value })} disabled={locked} rows={6} className={`${INPUT} mt-1 font-mono resize-y whitespace-pre-wrap`} />
      </label>
      <fieldset className="text-xs text-gray-300">
        <legend>Topics (choose at least 2)</legend>
        <div className="flex flex-wrap gap-2 mt-1">
          {topicNames.length === 0 && <span className="text-gray-400">No topics yet. Create one below.</span>}
          {topicNames.map((name) => (
            <label key={name} className="flex items-center gap-1 px-2 py-1 rounded-full bg-gray-800 border border-gray-600">
              <input type="checkbox" checked={draft.topics.includes(name)} onChange={() => toggleTopic(name)} disabled={locked} />
              {name}
            </label>
          ))}
        </div>
      </fieldset>
      <div className="flex flex-wrap gap-3">
        <label className="block text-xs text-gray-300 flex-1 min-w-[10rem]">
          Expires (for example 30d or 2026-12-31; empty for never)
          <input value={draft.expires} onChange={(e) => set({ expires: e.target.value })} disabled={locked} className={`${INPUT} mt-1`} />
        </label>
        <label className="block text-xs text-gray-300 flex-1 min-w-[10rem]">
          Confidence
          <select value={draft.confidence} onChange={(e) => set({ confidence: e.target.value })} disabled={locked} className={`${INPUT} mt-1`}>
            {CONFIDENCE.map((c) => <option key={c} value={c}>{c}</option>)}
          </select>
        </label>
      </div>
      {err && <p role="alert" className="text-sm text-red-300">{err}</p>}
      <div className="flex flex-wrap items-center gap-2">
        {/* Lifecycle actions on the left, away from Save, so Delete is never
            the button next to the one the user meant to press. */}
        {id && (
          <>
            {!retired && (
              <>
                <button type="button" onClick={toggleDisabled} disabled={busy} className={`${BTN} bg-gray-600 hover:bg-gray-500 text-gray-200`}>
                  <Power className="w-4 h-4" /> {current?.disabled ? 'Enable' : 'Disable'}
                </button>
                <button type="button" onClick={retire} disabled={busy} className={`${BTN} bg-gray-600 hover:bg-gray-500 text-gray-200`}>
                  <Archive className="w-4 h-4" /> Retire
                </button>
              </>
            )}
            <button type="button" onClick={del} disabled={busy} className={`${BTN} bg-red-600 hover:bg-red-700 text-white`}>
              <Trash2 className="w-4 h-4" /> Delete
            </button>
          </>
        )}
        <span className="flex-1" aria-hidden="true" />
        <button type="button" onClick={onClose} className={`${BTN} bg-gray-600 hover:bg-gray-500 text-gray-200`}>
          <X className="w-4 h-4" /> {id ? 'Close' : 'Cancel'}
        </button>
        {!retired && (
          <button
            type="button"
            onClick={save}
            disabled={!canSave}
            className={`${BTN} font-medium ${canSave ? 'bg-blue-600 hover:bg-blue-700 text-white' : 'bg-gray-600 text-gray-400 cursor-not-allowed'}`}
          >
            <Check className="w-4 h-4" /> {busy ? 'Saving...' : 'Save'}
          </button>
        )}
      </div>
      {id && full?.history?.length > 0 && (
        <div>
          <h4 className="text-xs font-medium text-gray-300 mb-1">History</h4>
          <ul className="space-y-1 text-xs text-gray-300">
            {full.history.map((h) => (
              <li key={`${h.revision}-${h.changed_at}`} className="flex flex-wrap gap-x-2">
                <span className="text-gray-400">r{h.revision}</span>
                <span>{h.actor === 'user' ? 'You' : 'Assistant'}</span>
                <span>{h.change_kind}</span>
                <span className="text-gray-400">{when(h.changed_at)}</span>
                {h.note && <span className="text-gray-400">{h.note}</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  )
}

export default MemoryEditor
