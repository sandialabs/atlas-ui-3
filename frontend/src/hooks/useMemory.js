import { useState, useCallback, useEffect, useRef } from 'react'

const BASE = '/api/memory'
const EMPTY = Object.freeze([])
const DEFAULT_FILTERS = Object.freeze({ q: '', topic: '', includeInactive: false })

// A memory the assistant can no longer use and that the user cannot edit.
export const isRetired = (m) => m?.status === 'invalidated' || m?.status === 'superseded'

// Turn a failed response into an Error carrying the server's `detail` text, so
// policy messages (400) and conflicts (409) can be shown to the user verbatim.
async function failure(res, fallback) {
  let detail = null
  try {
    const data = await res.json()
    if (typeof data?.detail === 'string') detail = data.detail
  } catch {
    /* body was not JSON */
  }
  const err = new Error(detail || `${fallback} (${res.status})`)
  err.status = res.status
  return err
}

/**
 * Built-in memory client for the Settings Memory tab.
 *
 * Memories are partitioned by compliance level, so every request carries the
 * level (`classification`) when one is known. When the level changes, in-flight
 * requests are aborted and the list and topics are cleared before refetching:
 * rows from a previous level are never shown under a new one, and a late
 * response for the old level is discarded.
 *
 * `enabled` false means no requests at all (feature off, or compliance levels
 * are enforced and no level is selected yet).
 *
 * Action methods (create, update, ...) resolve with the result and reject with
 * an Error whose message is the server's detail, for inline display.
 */
export function useMemory(enabled = true, level = null) {
  const [memories, setMemories] = useState([])
  const [truncated, setTruncated] = useState(false)
  const [topics, setTopics] = useState([])
  const [status, setStatus] = useState(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(null)
  // Filters belong to a level too: a topic picked at one level may not exist
  // at the next, so a level change starts from the defaults.
  const [filters, setFilters] = useState(DEFAULT_FILTERS)
  // The level the stored rows belong to. Rows are shown only while it matches
  // the level being rendered, so a level change never paints the previous
  // level's rows, topics or status, even for the one render before the reset
  // effect below runs.
  const scopeKey = enabled ? `level:${level ?? ''}` : null
  const [dataKey, setDataKey] = useState(null)

  const ctlRef = useRef(null)
  // Generation of the latest list request: an older search that finishes
  // late must not overwrite newer results.
  const listGenRef = useRef(0)
  const filtersRef = useRef(filters)
  filtersRef.current = filters

  const url = useCallback((path = '', params = {}) => {
    const sp = new URLSearchParams()
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== '') sp.set(k, String(v))
    })
    if (level) sp.set('classification', level)
    const qs = sp.toString()
    return `${BASE}${path}${qs ? `?${qs}` : ''}`
  }, [level])

  const exportUrl = url('/export')

  // One request bound to the current level's controller. Resolves to
  // { stale: true } when the level changed meanwhile, so callers skip state writes.
  const call = useCallback(async (path, { method = 'GET', body, params, fallback = 'Request failed' } = {}) => {
    const ctl = ctlRef.current
    const res = await fetch(url(path, params), {
      method,
      headers: body !== undefined ? { 'Content-Type': 'application/json' } : undefined,
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal: ctl?.signal,
    })
    if (!res.ok) throw await failure(res, fallback)
    const data = await res.json()
    return { data, stale: !!ctl?.signal.aborted }
  }, [url])

  const loadList = useCallback(async (next = filtersRef.current) => {
    if (!enabled) return
    const gen = ++listGenRef.current
    setLoading(true)
    setError(null)
    try {
      const { data, stale } = await call('', {
        params: {
          q: next.q,
          topic: next.topic,
          include_invalidated: next.includeInactive ? 'true' : 'false',
          include_expired: next.includeInactive ? 'true' : 'false',
          scope: 'full',
          limit: 100,
        },
        fallback: 'Failed to load memories',
      })
      if (stale || gen !== listGenRef.current) return
      setMemories(Array.isArray(data.results) ? data.results : [])
      setTruncated(!!data.truncated)
      setLoading(false)
    } catch (e) {
      if (e.name === 'AbortError' || gen !== listGenRef.current) return
      setError(e.message)
      setLoading(false)
    }
  }, [enabled, call])

  const loadTopics = useCallback(async () => {
    if (!enabled) return
    try {
      const { data, stale } = await call('/topics', { fallback: 'Failed to load topics' })
      if (!stale) setTopics(Array.isArray(data.topics) ? data.topics : [])
    } catch (e) {
      if (e.name !== 'AbortError') setError(e.message)
    }
  }, [enabled, call])

  const loadStatus = useCallback(async () => {
    if (!enabled) return
    try {
      const { data, stale } = await call('/status', { fallback: 'Failed to load memory status' })
      if (!stale) setStatus(data)
    } catch (e) {
      if (e.name !== 'AbortError') setError(e.message)
    }
  }, [enabled, call])

  // Level (or availability) changed: drop everything from the old level first,
  // then fetch for the new one.
  useEffect(() => {
    const ctl = new AbortController()
    ctlRef.current = ctl
    setDataKey(scopeKey)
    setMemories([])
    setTruncated(false)
    setTopics([])
    setStatus(null)
    setError(null)
    setLoading(false)
    setFilters(DEFAULT_FILTERS)
    filtersRef.current = DEFAULT_FILTERS
    if (enabled) {
      loadList(DEFAULT_FILTERS)
      loadTopics()
      loadStatus()
    }
    return () => ctl.abort()
    // loadList/loadTopics/loadStatus change only with enabled and level.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, level])

  const search = useCallback((next) => {
    const merged = { ...filtersRef.current, ...next }
    setFilters(merged)
    return loadList(merged)
  }, [loadList])

  const refresh = useCallback(() => Promise.all([loadList(), loadTopics(), loadStatus()]), [loadList, loadTopics, loadStatus])

  const act = useCallback(async (path, opts) => {
    const { data, stale } = await call(path, opts)
    if (!stale) refresh()
    return data
  }, [call, refresh])

  const read = useCallback(async (id) => (await call(`/${encodeURIComponent(id)}`, { fallback: 'Failed to load memory' })).data.memory, [call])
  const create = useCallback(async (fields) => (await act('', { method: 'POST', body: fields, fallback: 'Failed to save memory' })).memory, [act])
  const update = useCallback(async (id, fields) => (await act(`/${encodeURIComponent(id)}`, { method: 'PATCH', body: fields, fallback: 'Failed to update memory' })).memory, [act])
  const disable = useCallback(async (id) => (await act(`/${encodeURIComponent(id)}/disable`, { method: 'POST', fallback: 'Failed to disable memory' })).memory, [act])
  const enable = useCallback(async (id) => (await act(`/${encodeURIComponent(id)}/enable`, { method: 'POST', fallback: 'Failed to enable memory' })).memory, [act])
  const invalidate = useCallback(async (id, reason) => (await act(`/${encodeURIComponent(id)}/invalidate`, { method: 'POST', body: { reason }, fallback: 'Failed to retire memory' })).memory, [act])
  const remove = useCallback(async (id) => { await act(`/${encodeURIComponent(id)}`, { method: 'DELETE', fallback: 'Failed to delete memory' }); return true }, [act])
  const createTopic = useCallback(async (fields) => (await act('/topics', { method: 'POST', body: fields, fallback: 'Failed to create topic' })).topic, [act])
  const deleteTopic = useCallback(async (name) => { await act(`/topics/${encodeURIComponent(name)}`, { method: 'DELETE', fallback: 'Failed to delete topic' }); return true }, [act])

  const current = dataKey !== null && dataKey === scopeKey
  return {
    memories: current ? memories : EMPTY,
    truncated: current && truncated,
    topics: current ? topics : EMPTY,
    status: current ? status : null,
    loading: current ? loading : enabled,
    error: current ? error : null,
    filters: current ? filters : DEFAULT_FILTERS,
    exportUrl,
    search, refresh, read, create, update, disable, enable, invalidate, remove, createTopic, deleteTopic,
  }
}
