/**
 * useComplianceLevels reports when the level definitions have settled, so a
 * saved security level is only restored once it can be checked against them
 * (issue #1306). A failed load is not "loaded": it is retried until it succeeds.
 */
import { describe, it, expect, vi, afterEach } from 'vitest'
import { act, renderHook, waitFor } from '@testing-library/react'
import { useComplianceLevels } from '../hooks/chat/useComplianceLevels'

describe('useComplianceLevels loaded flag', () => {
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

  it('is false until the definitions arrive, then true', async () => {
    let release
    vi.stubGlobal('fetch', vi.fn(() => new Promise(r => {
      release = () => r({ ok: true, json: async () => ({ levels: [{ name: 'CUI' }], mode: 'explicit_allowlist' }) })
    })))
    const { result } = renderHook(() => useComplianceLevels(true))
    expect(result.current.loaded).toBe(false)
    await waitFor(() => expect(release).toBeTypeOf('function'))
    release()
    await waitFor(() => expect(result.current.loaded).toBe(true))
    expect(result.current.complianceLevels).toEqual([{ name: 'CUI' }])
  })

  it('does not count a failed load as loaded, and retries until it succeeds', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    vi.spyOn(console, 'error').mockImplementation(() => {})
    let calls = 0
    vi.stubGlobal('fetch', vi.fn(async () => {
      calls += 1
      return calls === 1
        ? { ok: false, status: 503, json: async () => ({}) }
        : { ok: true, json: async () => ({ levels: [{ name: 'CUI' }], mode: 'explicit_allowlist' }) }
    }))
    try {
      const { result } = renderHook(() => useComplianceLevels(true))
      await waitFor(() => expect(calls).toBe(1))
      // An empty list after a failure is not "the deployment defines no
      // levels": restoring a saved level must keep waiting.
      await act(async () => { await Promise.resolve() })
      expect(result.current.loaded).toBe(false)
      await act(async () => { vi.advanceTimersByTime(5000) })
      await waitFor(() => expect(result.current.loaded).toBe(true))
      expect(calls).toBe(2)
      expect(result.current.complianceLevels).toEqual([{ name: 'CUI' }])
    } finally {
      vi.useRealTimers()
    }
  })
})
