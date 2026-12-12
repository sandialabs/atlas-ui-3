/**
 * Account-level working context (issue #1306): the active workspace and the
 * current selections are stored per user on the server so they follow the
 * user to another browser or device. Browser storage is only a cache.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { renderHook, act, waitFor } from '@testing-library/react'
import { useState } from 'react'
import { useWorkingContextSync, WORKING_CONTEXT_OWNER_KEY } from '../hooks/useWorkingContextSync'
import { diffWorkingContext, revalidateWorkingContext, describeDropped } from '../utils/workingContext'

const json = (status, body) => ({ ok: status >= 200 && status < 300, status, json: async () => body })

describe('working context helpers', () => {
  it('diffs selections as sets and skips keys this client does not sync', () => {
    const baseline = { selected_tools: ['a', 'b'], rag_enabled: false }
    expect(diffWorkingContext({ selected_tools: ['b', 'a'], rag_enabled: false }, baseline)).toEqual({})
    expect(diffWorkingContext({ selected_tools: ['a'], rag_enabled: true }, baseline))
      .toEqual({ selected_tools: ['a'], rag_enabled: true })
    // A key the server never stored is always sent.
    expect(diffWorkingContext({ selected_model: 'm' }, {})).toEqual({ selected_model: 'm' })
  })

  it('drops restored references this user cannot use here and reports them', () => {
    const cfg = {
      tools: [{ server: 'calc', tools: ['add'] }],
      prompts: [{ server: 'p', prompts: [{ name: 'x' }] }],
      ragServers: [{ server: 'rag', sources: [{ id: 'docs' }] }],
      models: [{ name: 'gpt' }],
      llmGateways: [],
    }
    const { settings, dropped } = revalidateWorkingContext({
      selected_tools: ['calc_add', 'secret_tool'],
      selected_prompts: ['p_x', 'gone_y'],
      selected_data_sources: ['rag:docs', 'rag:classified'],
      selected_model: 'other-model',
      rag_enabled: true,
    }, cfg)
    expect(settings.selected_tools).toEqual(['calc_add'])
    expect(settings.selected_prompts).toEqual(['p_x'])
    expect(settings.selected_data_sources).toEqual(['rag:docs'])
    expect(settings).not.toHaveProperty('selected_model')
    expect(settings.rag_enabled).toBe(true)
    expect(describeDropped(dropped)).toMatch(/1 tool, 1 prompt, 1 data source, the selected model/)
  })

  it('does not restore an MCP active prompt this user cannot reach', () => {
    const cfg = { prompts: [{ server: 'p', prompts: [{ name: 'x' }] }] }
    const gone = revalidateWorkingContext({ active_prompt_key: 'p_removed', selected_prompts: [] }, cfg)
    expect(gone.settings.active_prompt_key).toBeNull()
    expect(describeDropped(gone.dropped)).toMatch(/1 prompt/)
    // Custom, persona and library keys are checked elsewhere and kept here.
    for (const key of ['userprompt:abc', 'persona:p1', 'libprompt:id@latest', 'p_x']) {
      expect(revalidateWorkingContext({ active_prompt_key: key }, cfg).settings.active_prompt_key).toBe(key)
    }
  })

  it('leaves a list alone when the config does not carry it', () => {
    const { settings, dropped } = revalidateWorkingContext({ selected_tools: ['x_y'] }, {})
    expect(settings.selected_tools).toEqual(['x_y'])
    expect(describeDropped(dropped)).toBeNull()
  })

  it('treats a loaded but empty catalog as an empty allowlist (canvas stays)', () => {
    const { settings, dropped } = revalidateWorkingContext(
      { selected_tools: ['x_y', 'atlas_canvas'], selected_data_sources: ['rag:a'] },
      { tools: [], ragServers: [] },
    )
    expect(settings.selected_tools).toEqual(['atlas_canvas'])
    expect(settings.selected_data_sources).toEqual([])
    expect(describeDropped(dropped)).toMatch(/1 tool, 1 data source/)
  })
})

// A minimal stand-in for ChatContext: one piece of state the hook reads and
// writes, so the tests exercise the real hydrate/write cycle.
function useHarness({ user = 'alice@example.com', enabled = true, ready = true, initial, toast } = {}) {
  const [ctx, setCtx] = useState(initial || { selected_tools: ['local_tool'], rag_enabled: false })
  const sync = useWorkingContextSync({
    enabled,
    user,
    ready,
    current: ctx,
    apply: next => setCtx(prev => ({ ...prev, ...next })),
    revalidate: s => ({ settings: s, dropped: { tools: 0, prompts: 0, sources: 0, model: false } }),
    defaults: { selected_tools: [], rag_enabled: false },
    toast,
  })
  return { ctx, setCtx, sync }
}

describe('useWorkingContextSync', () => {
  let toast
  beforeEach(() => {
    localStorage.clear()
    toast = { error: vi.fn(), info: vi.fn() }
  })
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('restores the account context saved on another device and does not write it back', async () => {
    const fetchMock = vi.fn(async () => json(200, {
      settings: { selected_tools: ['server_tool'], rag_enabled: true }, version: 4,
    }))
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['server_tool']))
    expect(result.current.ctx.rag_enabled).toBe(true)
    await new Promise(r => setTimeout(r, 900))
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'PATCH')).toHaveLength(0)
    expect(localStorage.getItem(WORKING_CONTEXT_OWNER_KEY)).toBe('alice@example.com')
  })

  it('writes later changes with the version they are based on', async () => {
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return json(200, { settings: {}, version: 5 })
      return json(200, { settings: { selected_tools: ['a'] }, version: 4 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['a']))
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['a', 'b'] })))
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 2000 })
    const patch = fetchMock.mock.calls.find(([, i]) => i?.method === 'PATCH')
    const sent = JSON.parse(patch[1].body)
    expect(sent.expected_version).toBe(4)
    expect(sent.changes.selected_tools).toEqual(['a', 'b'])
    // A key the account never stored is filled in from this browser.
    expect(sent.changes.rag_enabled).toBe(false)
  })

  it('seeds an empty account from this browser once, with version 0', async () => {
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return json(200, { settings: {}, version: 1 })
      return json(200, { settings: {}, version: 0 })
    })
    vi.stubGlobal('fetch', fetchMock)
    renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 2000 })
    const body = JSON.parse(fetchMock.mock.calls.find(([, i]) => i?.method === 'PATCH')[1].body)
    expect(body.expected_version).toBe(0)
    expect(body.changes.selected_tools).toEqual(['local_tool'])
  })

  it('does not hand another account the previous account\'s cached selections', async () => {
    localStorage.setItem(WORKING_CONTEXT_OWNER_KEY, 'bob@example.com')
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return json(200, { settings: {}, version: 1 })
      return json(200, { settings: {}, version: 0 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual([]))
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 2000 })
    const body = JSON.parse(fetchMock.mock.calls.find(([, i]) => i?.method === 'PATCH')[1].body)
    expect(body.changes.selected_tools).toEqual([])
  })

  it('on a stale write adopts the newer server values and re-sends only its own change', async () => {
    let patches = 0
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        if (patches === 1) {
          return json(409, { detail: { message: 'stale', current: {
            settings: { selected_tools: ['a'], rag_enabled: true }, version: 7,
          } } })
        }
        return json(200, { settings: {}, version: 8 })
      }
      return json(200, { settings: { selected_tools: ['a'], rag_enabled: false }, version: 4 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['a']))
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['a', 'mine'] })))
    await waitFor(() => expect(patches).toBe(2), { timeout: 2000 })
    const second = JSON.parse(fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')[1][1].body)
    expect(second).toEqual({ changes: { selected_tools: ['a', 'mine'] }, expected_version: 7 })
    // The other device's RAG change was adopted, not overwritten.
    expect(result.current.ctx.rag_enabled).toBe(true)
  })

  it('keeps an edit made while a refused save was in flight', async () => {
    let patches = 0
    let releaseFirst
    const fetchMock = vi.fn((url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        if (patches === 1) {
          return new Promise(r => { releaseFirst = () => r(json(409, { detail: { current: {
            settings: { selected_tools: ['a'], rag_enabled: false }, version: 9,
          } } })) })
        }
        return Promise.resolve(json(200, { settings: {}, version: 10 }))
      }
      return Promise.resolve(json(200, { settings: { selected_tools: ['a'], rag_enabled: false }, version: 4 }))
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['a']))
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['a', 'b'] })))
    await waitFor(() => expect(releaseFirst).toBeTypeOf('function'), { timeout: 2000 })
    // The user toggles RAG while the first save is still out.
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await act(async () => releaseFirst())
    await waitFor(() => expect(patches).toBe(2), { timeout: 2000 })
    expect(result.current.ctx.rag_enabled).toBe(true)
    const second = JSON.parse(fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')[1][1].body)
    expect(second.expected_version).toBe(9)
    expect(second.changes).toEqual({ selected_tools: ['a', 'b'], rag_enabled: true })
  })

  it('lets a losing first seed adopt the other browser\'s saved values', async () => {
    let patches = 0
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        if (patches === 1) {
          return json(409, { detail: { current: {
            settings: { selected_tools: ['other_browser'], rag_enabled: true }, version: 1,
          } } })
        }
        return json(200, { settings: {}, version: 2 })
      }
      return json(200, { settings: {}, version: 0 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['other_browser']), { timeout: 2000 })
    expect(result.current.ctx.rag_enabled).toBe(true)
    await new Promise(r => setTimeout(r, 900))
    // The stale cache was not re-sent over the saved selections.
    expect(patches).toBe(1)
  })

  it('backs off before retrying a failed save', async () => {
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return json(503, { detail: 'down' })
      return json(200, { settings: { selected_tools: ['a'] }, version: 1 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['a']))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    const patchCount = () => fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH').length
    await waitFor(() => expect(patchCount()).toBe(1), { timeout: 2000 })
    await new Promise(r => setTimeout(r, 1200))
    expect(patchCount()).toBe(1)
    await waitFor(() => expect(patchCount()).toBe(2), { timeout: 3000 })
    expect(toast.error).toHaveBeenCalledTimes(1)
  })

  it('reports a failed save instead of silently keeping it local', async () => {
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return json(503, { detail: 'Settings storage is unavailable; your change was not saved.' })
      return json(200, { settings: { selected_tools: ['a'] }, version: 1 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['a']))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await waitFor(() => expect(toast.error).toHaveBeenCalled(), { timeout: 2000 })
    expect(toast.error.mock.calls[0][0]).toMatch(/could not be saved to your account: Settings storage is unavailable/)
    expect(result.current.sync.status).toBe('error')
  })

  it('never writes when the saved context could not be loaded', async () => {
    const fetchMock = vi.fn(async () => json(503, { detail: 'Workspace and settings storage failed to initialize' }))
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(toast.error.mock.calls[0][0]).toMatch(/could not be loaded/)
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await new Promise(r => setTimeout(r, 900))
    expect(fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')).toHaveLength(0)
  })

  it('keeps a choice made before the saved context arrived and writes it', async () => {
    let resolveGet
    const fetchMock = vi.fn((url, init) => {
      if (init?.method === 'PATCH') return Promise.resolve(json(200, { settings: {}, version: 3 }))
      return new Promise(r => { resolveGet = r })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(resolveGet).toBeTypeOf('function'))
    act(() => {
      result.current.sync.noteLocalChange()
      result.current.setCtx(prev => ({ ...prev, selected_tools: ['conversation_tool'] }))
    })
    await act(async () => resolveGet(json(200, { settings: { selected_tools: ['saved'] }, version: 2 })))
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 2000 })
    expect(result.current.ctx.selected_tools).toEqual(['conversation_tool'])
    const body = JSON.parse(fetchMock.mock.calls.find(([, i]) => i?.method === 'PATCH')[1].body)
    expect(body.expected_version).toBe(2)
    expect(body.changes.selected_tools).toEqual(['conversation_tool'])
  })

  it('an early edit by a new account does not save the previous account\'s cache', async () => {
    localStorage.setItem(WORKING_CONTEXT_OWNER_KEY, 'alice@example.com')
    let resolveGet
    const fetchMock = vi.fn((url, init) => {
      if (init?.method === 'PATCH') return Promise.resolve(json(200, { settings: {}, version: 3 }))
      return new Promise(r => { resolveGet = r })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({
      toast, user: 'bob@example.com',
      initial: { selected_tools: ['alice_tool'], rag_enabled: false },
    }))
    await waitFor(() => expect(resolveGet).toBeTypeOf('function'))
    act(() => {
      result.current.sync.noteLocalChange()
      result.current.setCtx(prev => ({ ...prev, rag_enabled: true }))
    })
    await act(async () => resolveGet(json(200, { settings: {}, version: 2 })))
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 2000 })
    expect(result.current.ctx.selected_tools).toEqual([])
    expect(result.current.ctx.rag_enabled).toBe(true)
    const body = JSON.parse(fetchMock.mock.calls.find(([, i]) => i?.method === 'PATCH')[1].body)
    expect(body.changes).toEqual({ rag_enabled: true })
  })

  it('keeps an edit made before hydration even started', async () => {
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return json(200, { settings: {}, version: 5 })
      return json(200, { settings: { selected_tools: ['saved'], rag_enabled: false }, version: 4 })
    })
    vi.stubGlobal('fetch', fetchMock)
    // Not ready yet (full config still loading): the user toggles RAG.
    const { result, rerender } = renderHook(({ ready }) => useHarness({ toast, ready }), { initialProps: { ready: false } })
    act(() => {
      result.current.sync.noteLocalChange()
      result.current.setCtx(prev => ({ ...prev, rag_enabled: true }))
    })
    rerender({ ready: true })
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['saved']))
    expect(result.current.ctx.rag_enabled).toBe(true)
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 2000 })
    const body = JSON.parse(fetchMock.mock.calls.find(([, i]) => i?.method === 'PATCH')[1].body)
    expect(body).toEqual({ changes: { rag_enabled: true }, expected_version: 4 })
  })

  it('a failed seed still yields to another browser on retry', async () => {
    let patches = 0
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        if (patches === 1) return json(503, { detail: 'down' })
        if (patches === 2) {
          return json(409, { detail: { current: { settings: { selected_tools: ['winner'] }, version: 1 } } })
        }
        return json(200, { settings: {}, version: 2 })
      }
      return json(200, { settings: {}, version: 0 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['winner']), { timeout: 5000 })
    await new Promise(r => setTimeout(r, 900))
    // Later writes may fill keys the winner never stored, but never re-send
    // the stale cached tools over the winner's.
    const later = fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH').slice(2)
      .map(c => JSON.parse(c[1].body))
    for (const body of later) {
      expect(body.expected_version).toBeGreaterThan(0)
      expect(body.changes).not.toHaveProperty('selected_tools')
    }
  }, 10000)

  it('a seed that loses keeps edits made after hydration', async () => {
    let patches = 0
    let releaseFirst
    const fetchMock = vi.fn((url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        if (patches === 1) {
          return new Promise(r => { releaseFirst = () => r(json(409, { detail: { current: {
            settings: { selected_tools: ['winner'], rag_enabled: false }, version: 1,
          } } })) })
        }
        return Promise.resolve(json(200, { settings: {}, version: 2 }))
      }
      return Promise.resolve(json(200, { settings: {}, version: 0 }))
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(releaseFirst).toBeTypeOf('function'), { timeout: 2000 })
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await act(async () => releaseFirst())
    await waitFor(() => expect(patches).toBe(2), { timeout: 2000 })
    expect(result.current.ctx.selected_tools).toEqual(['winner'])
    const second = JSON.parse(fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')[1][1].body)
    expect(second).toEqual({ changes: { rag_enabled: true }, expected_version: 1 })
  })

  it('drops another account\'s cache even when loading fails', async () => {
    localStorage.setItem(WORKING_CONTEXT_OWNER_KEY, 'alice@example.com')
    vi.stubGlobal('fetch', vi.fn(async () => json(503, { detail: 'down' })))
    const { result } = renderHook(() => useHarness({
      toast, user: 'bob@example.com', initial: { selected_tools: ['alice_tool'], rag_enabled: true },
    }))
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(result.current.ctx.selected_tools).toEqual([])
    expect(result.current.ctx.rag_enabled).toBe(false)
  })

  it('does nothing when the deployment has not enabled it', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    renderHook(() => useHarness({ toast, enabled: false }))
    await new Promise(r => setTimeout(r, 50))
    expect(fetchMock).not.toHaveBeenCalled()
  })
})
