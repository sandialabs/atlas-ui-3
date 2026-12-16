import { useEffect, useState } from 'react'
import { calculateBackoffDelay } from '../usePollingWithBackoff'

const RETRY_BASE_MS = 2000
const RETRY_MAX_MS = 60000

/**
 * Compliance level definitions from /api/compliance-levels.
 *
 * Lives in the chat context (not the marketplace) because the chat context
 * owns the selections the compliance filter has to prune and the payload it
 * has to gate; the marketplace reads the same list from useChat().
 */
export function useComplianceLevels(enabled) {
  const [complianceLevels, setComplianceLevels] = useState([])
  const [complianceMode, setComplianceMode] = useState('explicit_allowlist')
  // The level a session starts on when the deployment requires one
  // (features.compliance_level_required); null otherwise.
  const [defaultComplianceLevel, setDefaultComplianceLevel] = useState(null)
  // True once the definitions have loaded. Restoring a saved level must wait
  // for it: before then an undefined level cannot be told apart from a
  // defined one. A failed load does not count -- an empty list would make
  // every saved level look undefined -- so it is retried with backoff.
  const [loaded, setLoaded] = useState(false)

  useEffect(() => {
    if (!enabled) return
    let cancelled = false
    let timer = null
    let failures = 0
    const load = () => {
      fetch('/api/compliance-levels')
        .then(res => {
          if (!res.ok) throw new Error(`HTTP ${res.status}`)
          return res.json()
        })
        .then(data => {
          if (cancelled) return
          setComplianceLevels(Array.isArray(data?.levels) ? data.levels : [])
          setComplianceMode(data?.mode || 'explicit_allowlist')
          setDefaultComplianceLevel(data?.default_level || null)
          setLoaded(true)
        })
        .catch(err => {
          if (cancelled) return
          console.error('Failed to load compliance levels:', err)
          failures += 1
          timer = setTimeout(load, calculateBackoffDelay(failures, RETRY_BASE_MS, RETRY_MAX_MS))
        })
    }
    load()
    return () => { cancelled = true; if (timer) clearTimeout(timer) }
  }, [enabled])

  return { complianceLevels, complianceMode, defaultComplianceLevel, loaded }
}
