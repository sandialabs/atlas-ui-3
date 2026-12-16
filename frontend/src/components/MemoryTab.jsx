import { useState } from 'react'
import { Search, Plus, Download, Shield } from 'lucide-react'
import { useChat } from '../contexts/ChatContext'
import { useMemory, isRetired } from '../hooks/useMemory'
import { complianceDisplayName } from '../utils/complianceDisplay'
import MemoryEditor from './MemoryEditor'
import MemoryTopicForm from './MemoryTopicForm'

const INPUT = 'w-full px-3 py-2 bg-gray-800 text-gray-50 rounded-lg border border-gray-600 focus:outline-none focus:ring-2 focus:ring-blue-500 text-sm'

const expiryLabel = (m) => {
  if (!m.expires_at) return null
  const d = new Date(m.expires_at)
  const text = Number.isNaN(d.getTime()) ? m.expires_at : d.toLocaleDateString()
  return m.status === 'expired' ? `Expired ${text}` : `Expires ${text}`
}

/**
 * Settings "Memory" tab: the switch that lets the assistant use memory, plus
 * the memories stored for the current compliance level. Memories never mix
 * across levels, so with levels enforced and none selected nothing is shown or
 * requested.
 */
const MemoryTab = () => {
  const { useMemory: memoryOn = false, setUseMemory, memoryLevel = null, complianceEnabled = false, complianceLevels } = useChat()
  const needsLevel = complianceEnabled && !memoryLevel
  const level = complianceEnabled ? memoryLevel : null
  const api = useMemory(!needsLevel, level)
  const [selectedId, setSelectedId] = useState(null)
  const [creating, setCreating] = useState(false)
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

  const levelLabel = complianceEnabled && level ? (complianceDisplayName(complianceLevels, level) || level) : null

  const closeEditor = () => { setSelectedId(null); setCreating(false) }
  const selected = api.memories.find((m) => m.id === selectedId) || null

  return (
    <div className="space-y-4">
      <div className="bg-gray-700 rounded-lg p-4 flex items-start justify-between gap-4">
        <div>
          <label htmlFor="memory-use-switch" className="text-sm font-medium text-gray-100">Use memory</label>
          <p className="text-xs text-gray-400 mt-1">
            When on, the assistant can search and save memories in your chats. Off by default.
          </p>
        </div>
        <input
          id="memory-use-switch"
          type="checkbox"
          role="switch"
          checked={memoryOn === true}
          onChange={(e) => setUseMemory?.(e.target.checked)}
          className="mt-1 h-5 w-5 flex-shrink-0"
        />
      </div>

      {needsLevel ? (
        <p role="status" className="p-4 bg-gray-700 rounded-lg text-sm text-gray-300">
          Memory needs a compliance level. Select a level to see and use memories.
        </p>
      ) : (
        <>
          <div className="flex flex-wrap items-center gap-3">
            {levelLabel && (
              <span data-testid="memory-level-badge" className="inline-flex items-center gap-1 px-2 py-1 rounded bg-blue-600 text-white text-xs">
                <Shield className="w-3 h-3" aria-hidden="true" /> Showing {levelLabel} memories
              </span>
            )}
            {api.status && (
              <span className="text-xs text-gray-400">{api.status.count} of {api.status.max} memories{assistantReadOnly ? ' (the assistant can only read them)' : ''}</span>
            )}
            <a
              href={api.exportUrl}
              download
              className="ml-auto flex items-center gap-1 px-3 py-2 rounded-lg bg-gray-600 hover:bg-gray-500 text-gray-200 text-sm transition-colors"
            >
              <Download className="w-4 h-4" /> Export
            </a>
            <button
              type="button"
              onClick={() => { setSelectedId(null); setCreating(true) }}
              className="flex items-center gap-1 px-3 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 text-white text-sm font-medium transition-colors"
            >
              <Plus className="w-4 h-4" /> New memory
            </button>
          </div>

          <form
            key={`search:${level}`}
            role="search"
            onSubmit={(e) => { e.preventDefault(); api.search({ q: e.currentTarget.elements.q.value }) }}
            className="flex flex-wrap items-center gap-2"
          >
            <div className="relative flex-1 min-w-[12rem]">
              <Search className="w-4 h-4 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2" aria-hidden="true" />
              <input name="q" type="search" aria-label="Search memories" placeholder="Search memories" defaultValue={api.filters.q} className={`${INPUT} pl-9`} />
            </div>
            <select
              aria-label="Filter by topic"
              value={api.filters.topic}
              onChange={(e) => api.search({ topic: e.target.value })}
              className={`${INPUT} w-auto`}
            >
              <option value="">All topics</option>
              {api.topics.map((t) => <option key={t.name} value={t.name}>{t.name}</option>)}
            </select>
            <label className="flex items-center gap-1 text-xs text-gray-300">
              <input type="checkbox" checked={api.filters.includeInactive} onChange={(e) => api.search({ includeInactive: e.target.checked })} />
              Show retired and expired
            </label>
          </form>

          {api.error && <p role="alert" className="text-sm text-red-300">{api.error}</p>}

          {/* Keyed by level: a draft started at one level never saves into another. */}
          {creating && <MemoryEditor key={`new:${level}`} topics={api.topics} api={api} onClose={closeEditor} />}
          {selected && <MemoryEditor key={selected.id} memory={selected} topics={api.topics} api={api} onClose={closeEditor} />}

          {api.loading && api.memories.length === 0 ? (
            <p className="text-sm text-gray-400">Loading memories...</p>
          ) : api.memories.length === 0 ? (
            <p className="text-sm text-gray-400">No memories yet.</p>
          ) : (
            <ul className="space-y-2">
              {api.memories.map((m) => (
                <li key={m.id}>
                  <button
                    type="button"
                    onClick={() => { setCreating(false); setSelectedId(m.id) }}
                    aria-pressed={m.id === selectedId}
                    className={`w-full text-left p-3 rounded-lg border transition-colors ${m.id === selectedId ? 'border-blue-500 bg-gray-700' : 'border-gray-600 bg-gray-800 hover:bg-gray-700'} ${m.disabled || isRetired(m) ? 'opacity-60' : ''}`}
                  >
                    <span className="block text-sm text-gray-100">{m.summary}</span>
                    <span className="mt-2 flex flex-wrap items-center gap-2 text-xs">
                      {(m.topics || []).map((t) => <span key={t} className="px-2 py-0.5 rounded-full bg-gray-600 text-gray-200">{t}</span>)}
                      {m.disabled && <span className="px-2 py-0.5 rounded bg-yellow-700 text-white">Disabled</span>}
                      {isRetired(m) && <span className="px-2 py-0.5 rounded bg-gray-500 text-white">Retired</span>}
                      {expiryLabel(m) && <span className="text-gray-400">{expiryLabel(m)}</span>}
                    </span>
                  </button>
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
