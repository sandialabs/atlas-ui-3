/**
 * useComplianceLevels reports when the level definitions have settled, so a
 * saved security level is only restored once it can be checked against them
 * (issue #1306). A failed load settles too, or account sync would never start.
 */
import { describe, it, expect, vi, afterEach } from 'vitest'
import { renderHook, waitFor } from '@testing-library/react'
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

  it('settles on a failed load as well', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: false, status: 503, json: async () => ({}) })))
    const { result } = renderHook(() => useComplianceLevels(true))
    await waitFor(() => expect(result.current.loaded).toBe(true))
    expect(result.current.complianceLevels).toEqual([])
  })
})
