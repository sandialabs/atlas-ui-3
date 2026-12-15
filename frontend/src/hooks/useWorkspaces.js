import { useState, useCallback, useEffect, useRef } from 'react'

/**
 * Whether a persisted active-workspace id should be dropped.
 *
 * The pointer survives refreshes in localStorage, but both facts it is checked
 * against arrive asynchronously, and treating either as known too early wipes
 * the pointer on every page load:
 *
 * - `configReady` -- feature flags default to off until the config payload
 *   lands, so an early check reads the feature as disabled.
 * - `loaded` -- the workspace list is empty until the fetch resolves, so
 *   "not in the list" is meaningless before then.
 */
/**
 * The error a failed workspace request should report: the server's own
 * detail when it sent one (e.g. "Workspace storage is unavailable; your
 * change was not saved..."), so the user learns the save did not happen and
 * why, rather than a bare status code (issue #1306).
 */
export async function workspaceRequestError(res, action) {
  let detail = null
  try {
    const body = await res.json()
    if (typeof body?.detail === 'string') detail = body.detail
  } catch { /* no JSON body */ }
  return new Error(detail ? `${action}: ${detail}` : `${action} (${res.status})`)
}

export function isStaleWorkspacePointer({
  activeWorkspaceId,
  configReady,
  enabled,
  loaded,
  workspaces,
}) {
  if (!activeWorkspaceId) return false
  if (!configReady) return false
  if (!enabled) return true
  if (!loaded) return false
  return !(workspaces || []).some(w => w.id === activeWorkspaceId)
}

/**
 * Manages the per-user workspace library.
 *
 * A workspace is a named bundle of chat-context selections (active prompt, RAG
 * data sources, MCP tools) persisted server-side via /api/workspaces, so a user
 * can switch between contexts like work/home/project-A in one click. Applying a
 * workspace is purely client-side -- see useSelections.applyWorkspace.
 *
 * CRUD here keeps the local list in sync without re-fetching, mirroring
 * useUserPrompts.
 */
export function useWorkspaces(enabled = true, user = undefined) {
  const [workspaces, setWorkspaces] = useState([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(null)
  // False until a list has actually come back. An empty `workspaces` before the
  // first fetch is indistinguishable from "this user has none", so consumers
  // need this to avoid acting on a list that has not loaded yet.
  const [loaded, setLoaded] = useState(false)
  // The latest error, readable right after an awaited call (state would
  // still hold the previous render's value in the caller's closure).
  const errorRef = useRef(null)
  // Bumped whenever the signed-in account (or the feature) changes. Every
  // request captures it and drops its result if it moved, so a late response
  // for the previous account can never land in this one's list.
  const generationRef = useRef(0)
  const fail = useCallback(e => {
    errorRef.current = e.message
    setError(e.message)
  }, [])
  const clearError = useCallback(() => {
    errorRef.current = null
    setError(null)
  }, [])
  const getLastError = useCallback(() => errorRef.current, [])

  const fetchWorkspaces = useCallback(async ({ quiet = false } = {}) => {
    if (!enabled) {
      setWorkspaces([])
      setLoading(false)
      setError(null)
      setLoaded(false)
      return
    }
    const generation = generationRef.current
    const stale = () => generationRef.current !== generation
    // A quiet refresh only replaces the list when it succeeds; it neither
    // shows a loading state nor replaces the error the caller is reporting.
    if (!quiet) {
      setLoading(true)
      clearError()
    }
    try {
      const res = await fetch('/api/workspaces')
      if (!res.ok) throw await workspaceRequestError(res, 'Failed to load workspaces')
      const data = await res.json()
      if (stale()) return
      setWorkspaces(Array.isArray(data.workspaces) ? data.workspaces : [])
      // Only a successful response counts as loaded: a failed fetch must not
      // let consumers treat the empty list as authoritative.
      setLoaded(true)
    } catch (e) {
      if (!quiet && !stale()) fail(e)
    } finally {
      if (!quiet && !stale()) setLoading(false)
    }
  }, [enabled, fail, clearError])

  const createWorkspace = useCallback(async (name, config, description = null) => {
    if (!enabled) return null
    const generation = generationRef.current
    clearError()
    try {
      const res = await fetch('/api/workspaces', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, config, description }),
      })
      if (!res.ok) {
        // The server could not confirm the save: it may exist already, so
        // the list is re-read rather than inviting a duplicate retry.
        if (res.headers?.get?.('X-Atlas-Commit-Uncertain')) fetchWorkspaces({ quiet: true })
        throw await workspaceRequestError(res, 'Failed to create workspace')
      }
      const data = await res.json()
      if (generationRef.current !== generation) return null
      setWorkspaces(prev => [data.workspace, ...prev])
      return data.workspace
    } catch (e) {
      if (generationRef.current === generation) fail(e)
      return null
    }
  }, [enabled, fail, clearError, fetchWorkspaces])

  const updateWorkspace = useCallback(async (id, updates) => {
    if (!enabled) return null
    const generation = generationRef.current
    clearError()
    try {
      const res = await fetch(`/api/workspaces/${id}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(updates),
      })
      if (!res.ok) {
        if (res.headers?.get?.('X-Atlas-Commit-Uncertain')) fetchWorkspaces({ quiet: true })
        throw await workspaceRequestError(res, 'Failed to update workspace')
      }
      const data = await res.json()
      if (generationRef.current !== generation) return null
      setWorkspaces(prev => prev.map(w => (w.id === id ? data.workspace : w)))
      return data.workspace
    } catch (e) {
      if (generationRef.current === generation) fail(e)
      return null
    }
  }, [enabled, fail, clearError, fetchWorkspaces])

  const deleteWorkspace = useCallback(async (id) => {
    if (!enabled) return false
    const generation = generationRef.current
    clearError()
    try {
      const res = await fetch(`/api/workspaces/${id}`, { method: 'DELETE' })
      if (!res.ok) {
        if (res.headers?.get?.('X-Atlas-Commit-Uncertain')) fetchWorkspaces({ quiet: true })
        throw await workspaceRequestError(res, 'Failed to delete workspace')
      }
      if (generationRef.current !== generation) return false
      setWorkspaces(prev => prev.filter(w => w.id !== id))
      return true
    } catch (e) {
      if (generationRef.current === generation) fail(e)
      return false
    }
  }, [enabled, fail, clearError, fetchWorkspaces])

  // The list belongs to the signed-in account: when the account changes, the
  // previous one's workspaces are dropped at once (so none of them can be
  // shown or applied) and this account's list is fetched.
  const identityRef = useRef(user)
  useEffect(() => {
    if (identityRef.current !== user) {
      identityRef.current = user
      generationRef.current += 1
      setWorkspaces([])
      setLoaded(false)
      errorRef.current = null
      setError(null)
    }
    fetchWorkspaces()
  }, [fetchWorkspaces, user])

  return {
    workspaces,
    loading,
    loaded,
    error,
    getLastError,
    fetchWorkspaces,
    createWorkspace,
    updateWorkspace,
    deleteWorkspace,
  }
}

export default useWorkspaces
