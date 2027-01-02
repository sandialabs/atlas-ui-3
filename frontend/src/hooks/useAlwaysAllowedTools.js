import { useCallback, useEffect, useRef, useState } from 'react'
import { ALWAYS_ALLOW_CHANGED_EVENT } from '../utils/toolApproval'

/**
 * The signed-in user's Always allowed tools (issue #1310).
 *
 * The list lives on the server, per user. Nothing is cached in the browser,
 * so a shared browser shows each person their own list and an old tab holds
 * nothing it could put back. This hook reads the list and removes from it;
 * a tool is only ever added by answering its approval card.
 *
 * Endpoints:
 *   GET    /api/tool-approvals -> { available, tools: [{ tool_name, approved_at }] }
 *   DELETE /api/tool-approvals/{tool_name}
 *   DELETE /api/tool-approvals
 *
 * `active` is true while the list is on screen: it loads each time it opens,
 * and again when an approval card adds a tool.
 */
const ENDPOINT = '/api/tool-approvals'
const LOAD_FAILED = 'Your always allowed tools could not be loaded.'
const REMOVE_FAILED = 'The server did not confirm the removal, so the tool may still be allowed. Try again.'

export function useAlwaysAllowedTools(active) {
  const [tools, setTools] = useState([])
  const [error, setError] = useState(null)
  // False only when the server said it has nowhere to keep approvals.
  const [available, setAvailable] = useState(true)
  // Only the latest request may write: a slow load must not put back a tool
  // removed while it was on its way.
  const requestRef = useRef(0)

  const load = useCallback(async () => {
    const request = ++requestRef.current
    try {
      const response = await fetch(ENDPOINT)
      if (!response.ok) throw new Error(`HTTP ${response.status}`)
      const data = await response.json()
      if (request !== requestRef.current) return
      setAvailable(data?.available !== false)
      setTools(Array.isArray(data?.tools) ? data.tools.map(tool => tool.tool_name) : [])
      setError(null)
    } catch (err) {
      if (request !== requestRef.current) return
      console.error('Failed to load always allowed tools:', err)
      setError(LOAD_FAILED)
    }
  }, [])

  const remove = useCallback(async (toolName = null) => {
    // Outdates a load already on its way.
    requestRef.current += 1
    try {
      const url = toolName === null ? ENDPOINT : `${ENDPOINT}/${encodeURIComponent(toolName)}`
      const response = await fetch(url, { method: 'DELETE' })
      if (!response.ok) throw new Error(`HTTP ${response.status}`)
      setTools(current => (toolName === null ? [] : current.filter(name => name !== toolName)))
      setError(null)
      return true
    } catch (err) {
      console.error('Failed to remove an always allowed tool:', err)
      setError(REMOVE_FAILED)
      return false
    }
  }, [])

  useEffect(() => {
    if (!active) return undefined
    load()
    window.addEventListener(ALWAYS_ALLOW_CHANGED_EVENT, load)
    return () => {
      window.removeEventListener(ALWAYS_ALLOW_CHANGED_EVENT, load)
      // Whoever opens it next sees their own list, never this one.
      requestRef.current += 1
      setTools([])
      setError(null)
    }
  }, [active, load])

  return { tools, error, available, remove, reload: load }
}

export default useAlwaysAllowedTools
