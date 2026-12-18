import { useEffect, useRef, useState } from 'react'
import { Search, Plus, Download, Shield, AlertTriangle } from 'lucide-react'
import { useChat } from '../contexts/ChatContext'
import { useMemory, isRetired } from '../hooks/useMemory'
import { complianceDisplayName } from '../utils/complianceDisplay'
import { memoryBlockReason, memoryDateLabel } from '../utils/memoryAvailability'
import { FOCUS_RING } from '../utils/focusRing'
import MemoryEditor from './MemoryEditor'
import MemoryTopicForm from './MemoryTopicForm'

const FIELD = 'px-3 py-2 bg-gray-800 text-gray-50 rounded-lg border border-gray-600 focus:outline-none focus:ring-2 focus:ring-blue-500 text-sm'
const SEARCH_DELAY_MS = 300

const expiryLabel = (m) => {
  if (!m.expires_at) return null
  const text = memoryDateLabel(m.expires_at)
  return m.status === 'expired' ? `Expired ${text}` : `Expires ${text}`
}

/**
 * Search box that searches as you type (after a short pause) as well as on
 * Enter, so clearing the box brings the full list back. Keyed by level by the
 * parent, so a query typed at one level never runs at another.
 */
const MemorySearch = ({ initial, onSearch }) => {
  const [q, setQ] = useState(initial)
  const sent = useRef(initial)
  useEffect(() => {
    if (q === sent.current) return undefined
    const t = setTimeout(() => { sent.current = q; onSearch({ q }) }, SEARCH_DELAY_MS)
    return () => clearTimeout(t)
  }, [q, onSearch])
  return (
    <form
      role="search"
      onSubmit={(e) => { e.preventDefault(); sent.current = q; onSearch({ q }) }}
      className="relative flex-1 min-w-[12rem]"
    >
      <Search className="w-4 h-4 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2" aria-hidden="true" />
      <input name="q" type="search" aria-label="Search memories" placeholder="Search memories" value={q} onChange={(e) => setQ(e.target.value)} className={`${FIELD} w-full pl-9`} />
    </form>
  )
}

/**
 * Settings "Memory" tab: the switch that lets the assistant use memory, plus
 * the memories stored for the current compliance level. Memories never mix
 * across levels, so with levels enforced and none selected nothing is shown or
 * requested.
 */
const MemoryTab = () => {
  const { useMemory: memoryOn = false, setUseMemory, memoryLevel = null, complianceEnabled = false, complianceLevels, saveMode } = useChat()
  const needsLevel = complianceEnabled && !memoryLevel
  const level = complianceEnabled ? memoryLevel : null
  const api = useMemory(!needsLevel, level)
  const [selectedId, setSelectedId] = useState(null)
  const [creating, setCreating] = useState(false)
  const [searchKey, setSearchKey] = useState(0)
  const listRef = useRef(null)
  const returnFocusTo = useRef(null)
  // A level change closes any open editor in the same render: the memory or
  // draft belongs to the previous level and must not stay on screen.
  const [editorLevel, setEditorLevel] = useState(level)
  if (editorLevel !== level) {
    setEditorLevel(level)
    setSelectedId(null)
    setCreating(false)
  }
  // MEMORY_READ_ONLY limits the assistant to the read tools; the owner can
  // still manage memories here.
  const assistantReadOnly = !!api.status?.read_only
  // Switched on but not usable in the open chat (not saved to the server, or
  // no level): say so here rather than let the switch look like it works.
  // The missing-level case has its own notice below, so it is not repeated.
  const blockedReason = memoryOn ? memoryBlockReason({ complianceEnabled: complianceEnabled && !needsLevel, memoryLevel, saveMode }) : null

  const levelLabel = complianceEnabled && level ? (complianceDisplayName(complianceLevels, level) || level) : null
  const filtered = !!(api.filters.q || api.filters.topic)

  const openMemory = (id) => { setCreating(false); setSelectedId(id); returnFocusTo.current = id }
  const closeEditor = () => { setSelectedId(null); setCreating(false) }
  const selected = api.memories.find((m) => m.id === selectedId) || null

  // After an editor closes, put keyboard focus back on the row it came from.
  useEffect(() => {
    if (selectedId || creating || !returnFocusTo.current) return
    const id = returnFocusTo.current
    returnFocusTo.current = null
    const row = Array.from(listRef.current?.querySelectorAll('[data-memory-id]') || []).find((el) => el.dataset.memoryId === id)
    row?.focus()
  }, [selectedId, creating])

  const clearFilters = () => {
    setSearchKey((k) => k + 1)
    api.search({ q: '', topic: '' })
  }

  return (
    <div className="space-y-4">
      <div className="bg-gray-700 rounded-lg p-4 space-y-2">
        <div className="flex items-center justify-between gap-4">
          <label htmlFor="memory-use-switch" className="text-sm font-medium text-gray-100">Use memory</label>
          <button
            type="button"
            id="memory-use-switch"
            role="switch"
            aria-checked={memoryOn === true}
            aria-describedby="memory-use-help"
            onClick={() => setUseMemory?.(!memoryOn)}
            className={`relative inline-flex h-6 w-11 flex-shrink-0 items-center rounded-full transition-colors ${FOCUS_RING} ${memoryOn ? 'bg-green-600' : 'bg-gray-600'}`}
          >
            <span className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${memoryOn ? 'translate-x-6' : 'translate-x-1'}`} />
          </button>
        </div>
        <p id="memory-use-help" className="text-xs text-gray-400">
          <strong className="text-gray-200">{memoryOn ? 'Currently on.' : 'Currently off.'}</strong>{' '}
          {memoryOn
            ? `The assistant can search and save ${levelLabel ? `${levelLabel} ` : ''}memories in your chats${assistantReadOnly ? ' (your administrator lets it read them only)' : ''}.`
            : 'The assistant does not read or save memories. You can still manage them here.'}
        </p>
        {blockedReason && (
          <p data-testid="memory-blocked" className="approval-warning-text text-xs flex items-start gap-1">
            <AlertTriangle className="w-3.5 h-3.5 mt-px flex-shrink-0" aria-hidden="true" />
            <span>{blockedReason}</span>
          </p>
        )}
      </div>

      {needsLevel ? (
        <p role="status" className="p-4 bg-gray-700 rounded-lg text-sm text-gray-300">
          Memory needs a compliance level. Select a level to see and use memories.
        </p>
      ) : (
        <>
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
            {levelLabel && (
              <span data-testid="memory-level-badge" className="inline-flex items-center gap-1 px-2 py-1 rounded bg-blue-600 text-white text-xs" title="Memories never mix across compliance levels.">
                <Shield className="w-3 h-3" aria-hidden="true" /> Showing {levelLabel} memories
              </span>
            )}
            {api.status && (
              <span className="text-xs text-gray-400">{api.status.count} of {api.status.max} memories</span>
            )}
            <div className="ml-auto flex items-center gap-2">
              <a
                href={api.exportUrl}
                download
                title={levelLabel ? `Download your ${levelLabel} memories as JSON` : 'Download your memories as JSON'}
                className={`flex items-center gap-1 px-3 py-2 rounded-lg bg-gray-600 hover:bg-gray-500 text-gray-200 text-sm transition-colors ${FOCUS_RING}`}
              >
                <Download className="w-4 h-4" aria-hidden="true" /> Export
              </a>
              <button
                type="button"
                onClick={() => { setSelectedId(null); setCreating(true) }}
                className={`flex items-center gap-1 px-3 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 text-white text-sm font-medium transition-colors ${FOCUS_RING}`}
              >
                <Plus className="w-4 h-4" aria-hidden="true" /> New memory
              </button>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <MemorySearch key={`search:${level}:${searchKey}`} initial={api.filters.q} onSearch={api.search} />
            <select
              aria-label="Filter by topic"
              value={api.filters.topic}
              onChange={(e) => api.search({ topic: e.target.value })}
              className={`${FIELD} w-full sm:w-auto sm:max-w-[14rem]`}
            >
              <option value="">All topics</option>
              {api.topics.map((t) => <option key={t.name} value={t.name}>{t.name}</option>)}
            </select>
            <label className="flex items-center gap-1 text-xs text-gray-300">
              <input type="checkbox" checked={api.filters.includeInactive} onChange={(e) => api.search({ includeInactive: e.target.checked })} />
              Show retired and expired
            </label>
          </div>

          {api.error && <p role="alert" className="text-sm text-red-300">{api.error}</p>}

          {/* Keyed by level: a draft started at one level never saves into another. */}
          {creating && <MemoryEditor key={`new:${level}`} topics={api.topics} api={api} onClose={closeEditor} />}

          {api.loading && api.memories.length === 0 ? (
            <p className="text-sm text-gray-400">Loading memories...</p>
          ) : api.memories.length === 0 ? (
            filtered ? (
              <p className="text-sm text-gray-400">
                No memories match.{' '}
                <button type="button" onClick={clearFilters} className={`underline hover:text-gray-200 ${FOCUS_RING}`}>Clear search and topic</button>
              </p>
            ) : (
              <p className="text-sm text-gray-400">
                No memories yet. {memoryOn ? 'The assistant saves durable facts here as you chat, or' : 'Turn on Use memory to let the assistant save durable facts, or'} add one with New memory.
              </p>
            )
          ) : (
            <ul ref={listRef} className="space-y-2">
              {api.memories.map((m) => (
                <li key={m.id}>
                  {/* The editor opens in place of its row, so it appears where the user clicked. */}
                  {selected && m.id === selected.id ? (
                    <MemoryEditor key={selected.id} memory={selected} topics={api.topics} api={api} onClose={closeEditor} />
                  ) : (
                    <button
                      type="button"
                      data-memory-id={m.id}
                      onClick={() => openMemory(m.id)}
                      className={`w-full text-left p-3 rounded-lg border border-gray-600 bg-gray-800 hover:bg-gray-700 transition-colors ${FOCUS_RING} ${m.disabled || isRetired(m) ? 'opacity-60' : ''}`}
                    >
                      <span className="block text-sm text-gray-100">{m.summary}</span>
                      <span className="mt-2 flex flex-wrap items-center gap-2 text-xs">
                        {(m.topics || []).map((t) => <span key={t} className="px-2 py-0.5 rounded-full bg-gray-600 text-gray-200">{t}</span>)}
                        {m.disabled && <span className="px-2 py-0.5 rounded bg-yellow-700 text-white">Disabled</span>}
                        {isRetired(m) && <span className="px-2 py-0.5 rounded bg-gray-500 text-white">Retired</span>}
                        {expiryLabel(m) && <span className="text-gray-400">{expiryLabel(m)}</span>}
                      </span>
                    </button>
                  )}
                </li>
              ))}
            </ul>
          )}
          {api.truncated && <p className="text-xs text-gray-400">Showing the first results only. Search to narrow the list.</p>}

          <MemoryTopicForm key={`topic:${level}`} onCreate={api.createTopic} />
        </>
      )}
    </div>
  )
}

export default MemoryTab
