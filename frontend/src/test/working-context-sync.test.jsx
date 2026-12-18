/**
 * Account-level working context (issue #1306): the active workspace and the
 * current selections are stored per user on the server so they follow the
 * user to another browser or device. Browser storage is only a cache.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { renderHook, act, waitFor } from '@testing-library/react'
import { useState } from 'react'
import { useWorkingContextSync, WORKING_CONTEXT_OWNER_KEY, REQUEST_TIMEOUT_MS } from '../hooks/useWorkingContextSync'
import { diffWorkingContext, revalidateWorkingContext, describeDropped, rebaseEdits, selectionWorkingContext } from '../utils/workingContext'

// Saves are debounced (700 ms), so waits allow generous headroom for a
// loaded CI runner; they still resolve as soon as the condition holds.
vi.setConfig({ testTimeout: 15000 })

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
    // Unavailable here: returned to the default rather than left to a cached pick.
    expect(settings.selected_model).toBeNull()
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

  it('leaves the model alone when the config carries no model catalog, like the lists', () => {
    const kept = revalidateWorkingContext({ selected_model: 'gpt' }, {})
    expect(kept.settings.selected_model).toBe('gpt')
    expect(kept.dropped.model).toBe(false)
    const gone = revalidateWorkingContext({ selected_model: 'gpt' }, { models: [] })
    expect(gone.settings.selected_model).toBeNull()
    expect(gone.dropped.model).toBe(true)
  })

  it('keeps an explicitly cleared model preference as null', () => {
    for (const cleared of [null, '']) {
      const { settings, dropped } = revalidateWorkingContext({ selected_model: cleared }, { models: [{ name: 'gpt' }] })
      expect(settings.selected_model).toBeNull()
      expect(dropped.model).toBe(false)
    }
    // A malformed value is not a choice and is dropped.
    expect(revalidateWorkingContext({ selected_model: 42 }, {}).settings).not.toHaveProperty('selected_model')
  })

  it('moves only the edited delta of a list onto new defaults', () => {
    const pristine = { selected_tools: ['alice_a', 'alice_b'], rag_enabled: false }
    const current = { selected_tools: ['alice_a', 'alice_b', 'bob_x'], rag_enabled: true }
    expect(rebaseEdits(current, pristine, { selected_tools: ['atlas_canvas'], rag_enabled: false }))
      .toEqual({ selected_tools: ['atlas_canvas', 'bob_x'], rag_enabled: true })
    // A removal is a removal from the new base too; untouched keys are absent.
    expect(rebaseEdits({ selected_tools: ['alice_a'], rag_enabled: false }, pristine, { selected_tools: ['alice_b', 'c'] }))
      .toEqual({ selected_tools: ['c'] })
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

  it('leaves the active prompt out while a library draft is under test, so it never clears the saved one', () => {
    const base = { selectedTools: new Set(['a']), selectedPrompts: new Set(), selectedDataSources: new Set(), ragEnabled: false }
    const draft = selectionWorkingContext({ ...base, activePromptKey: 'libdraft:p1' })
    expect(draft).not.toHaveProperty('active_prompt_key')
    // Against a baseline holding the saved prompt, testing a draft changes nothing.
    expect(diffWorkingContext(draft, { selected_tools: ['a'], selected_prompts: [], selected_data_sources: [],
      rag_enabled: false, active_prompt_key: 'libprompt:p1@latest' })).toEqual({})
    // A real choice (including clearing it) is still synced.
    expect(selectionWorkingContext({ ...base, activePromptKey: 'libprompt:p1@latest' }).active_prompt_key).toBe('libprompt:p1@latest')
    expect(selectionWorkingContext({ ...base, activePromptKey: null }).active_prompt_key).toBeNull()
  })

  it('holds back a custom or library active prompt whose feature is off here', () => {
    const off = { customPromptsEnabled: false, promptLibraryEnabled: false }
    for (const key of ['userprompt:p1', 'libprompt:p2@latest']) {
      // Not applied (so it is never cleared and saved back as null) ...
      expect(revalidateWorkingContext({ active_prompt_key: key }, off).settings).not.toHaveProperty('active_prompt_key')
      // ... and restored where the feature is on.
      expect(revalidateWorkingContext({ active_prompt_key: key }, { customPromptsEnabled: true, promptLibraryEnabled: true })
        .settings.active_prompt_key).toBe(key)
    }
    // Only the library being off holds back only library prompts.
    expect(revalidateWorkingContext({ active_prompt_key: 'userprompt:p1' }, { customPromptsEnabled: true, promptLibraryEnabled: false })
      .settings.active_prompt_key).toBe('userprompt:p1')
  })

  it('holds back an "all levels" preference where a level is required', () => {
    const complianceLevels = [{ name: 'UUR' }, { name: 'CUI' }]
    expect(revalidateWorkingContext({ compliance_level_filter: null }, { complianceLevels, complianceRequired: true }).settings)
      .not.toHaveProperty('compliance_level_filter')
    expect(revalidateWorkingContext({ compliance_level_filter: 'CUI' }, { complianceLevels, complianceRequired: true }).settings)
      .toEqual({ compliance_level_filter: 'CUI' })
  })

  it('restores a save mode only when it is one of ours and usable here', () => {
    expect(revalidateWorkingContext({ save_mode: 'server' }, { chatHistoryEnabled: true }).settings).toEqual({ save_mode: 'server' })
    expect(revalidateWorkingContext({ save_mode: 'local' }, { chatHistoryEnabled: false }).settings).toEqual({ save_mode: 'local' })
    // Server saving where chat history is off: held back, kept for the account.
    expect(revalidateWorkingContext({ save_mode: 'server' }, { chatHistoryEnabled: false }).settings).not.toHaveProperty('save_mode')
    expect(revalidateWorkingContext({ save_mode: 'cloud' }, {}).settings).not.toHaveProperty('save_mode')
    expect(diffWorkingContext({ save_mode: 'server' }, { save_mode: 'none' })).toEqual({ save_mode: 'server' })
  })

  it('restores the security-level filter only when this deployment defines it', () => {
    const complianceLevels = [{ name: 'UUR' }, { name: 'CUI' }]
    expect(revalidateWorkingContext({ compliance_level_filter: 'CUI' }, { complianceLevels }).settings)
      .toEqual({ compliance_level_filter: 'CUI' })
    // "All levels" is a choice too.
    expect(revalidateWorkingContext({ compliance_level_filter: null }, { complianceLevels }).settings)
      .toEqual({ compliance_level_filter: null })
    // Unknown here: this browser keeps its own level; nothing is overwritten.
    expect(revalidateWorkingContext({ compliance_level_filter: 'SECRET' }, { complianceLevels }).settings)
      .not.toHaveProperty('compliance_level_filter')
    // Levels not loaded yet: nothing to check against.
    expect(revalidateWorkingContext({ compliance_level_filter: 'CUI' }, {}).settings.compliance_level_filter).toBe('CUI')
    // It is synced like any other key.
    expect(diffWorkingContext({ compliance_level_filter: 'UUR' }, { compliance_level_filter: 'CUI' }))
      .toEqual({ compliance_level_filter: 'UUR' })
  })
})

// A minimal stand-in for ChatContext: one piece of state the hook reads and
// writes, so the tests exercise the real hydrate/write cycle.
function useHarness({ user = 'alice@example.com', enabled = true, ready = true, initial, toast, revalidate, defaults, apply } = {}) {
  const [ctx, setCtx] = useState(initial || { selected_tools: ['local_tool'], rag_enabled: false })
  const sync = useWorkingContextSync({
    enabled,
    user,
    ready,
    current: ctx,
    apply: apply ? next => apply(next, setCtx) : next => setCtx(prev => ({ ...prev, ...next })),
    revalidate: revalidate || (s => ({ settings: s, dropped: { tools: 0, prompts: 0, sources: 0, model: false } })),
    defaults: defaults || { selected_tools: [], rag_enabled: false },
    toast,
  })
  return { ctx, setCtx, sync }
}

describe('useWorkingContextSync', () => {
  let toast
  beforeEach(() => {
    localStorage.clear()
    // By default the browser cache is the signed-in account's own.
    localStorage.setItem(WORKING_CONTEXT_OWNER_KEY, 'alice@example.com')
    toast = { error: vi.fn(), info: vi.fn() }
  })
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('stays inert unless roaming settings are enabled: no load, no save, no cache marking', async () => {
    localStorage.clear()
    const fetchMock = vi.fn(async () => json(200, { settings: { selected_tools: ['server_tool'] }, version: 4 }))
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast, enabled: false }))
    act(() => result.current.sync.noteLocalChange(['selected_tools']))
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['edited'] })))
    act(() => result.current.sync.reconsiderHeldBack())
    window.dispatchEvent(new Event('pagehide'))
    await new Promise(r => setTimeout(r, 1000))
    expect(fetchMock).not.toHaveBeenCalled()
    expect(result.current.sync.status).toBe('idle')
    expect(result.current.ctx.selected_tools).toEqual(['edited'])
    expect(localStorage.getItem(WORKING_CONTEXT_OWNER_KEY)).toBeNull()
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
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 5000 })
    const patch = fetchMock.mock.calls.find(([, i]) => i?.method === 'PATCH')
    const sent = JSON.parse(patch[1].body)
    expect(sent.expected_version).toBe(4)
    expect(sent.changes.selected_tools).toEqual(['a', 'b'])
    // A key the account never stored is not filled in with its default.
    expect(sent.changes).not.toHaveProperty('rag_enabled')
  })

  it('rehydrating a saved account never sends a key the record lacks at its default', async () => {
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return json(200, { settings: {}, version: 2 })
      return json(200, { settings: { selected_tools: ['a'] }, version: 1 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const defaults = { selected_tools: [], rag_enabled: false, save_mode: 'none', auto_approve_tools: false }
    // This browser's cache: save mode and auto-approval at their defaults,
    // RAG turned on (a real choice the account does not hold yet).
    const initial = { selected_tools: [], rag_enabled: true, save_mode: 'none', auto_approve_tools: false }
    const { result } = renderHook(() => useHarness({ toast, defaults, initial }))
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['a']))
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['a', 'b'] })))
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 5000 })
    const sent = JSON.parse(fetchMock.mock.calls.find(([, i]) => i?.method === 'PATCH')[1].body).changes
    expect(sent).toEqual({ selected_tools: ['a', 'b'], rag_enabled: true })
  })

  it('seeds an empty account from this browser once, with version 0', async () => {
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return json(200, { settings: {}, version: 1 })
      return json(200, { settings: {}, version: 0 })
    })
    vi.stubGlobal('fetch', fetchMock)
    renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 5000 })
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
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    // The defaults it now shows are not this account's choices: nothing is
    // saved, so a later change of a default still reaches the user.
    await new Promise(r => setTimeout(r, 900))
    expect(fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')).toHaveLength(0)
    // Only what the user then changes is written.
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 5000 })
    const body = JSON.parse(fetchMock.mock.calls.find(([, i]) => i?.method === 'PATCH')[1].body)
    expect(body).toEqual({ changes: { rag_enabled: true }, expected_version: 0 })
  })

  it('on a stale write re-sends only its own change and does not push the other device\'s values into the tab', async () => {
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
    await waitFor(() => expect(patches).toBe(2), { timeout: 5000 })
    const second = JSON.parse(fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')[1][1].body)
    expect(second).toEqual({ changes: { selected_tools: ['a', 'mine'] }, expected_version: 7 })
    // The other device's RAG change is neither overwritten (not re-sent)
    // nor pushed into this open tab; it appears on the next load.
    await new Promise(r => setTimeout(r, 900))
    expect(result.current.ctx.rag_enabled).toBe(false)
    expect(patches).toBe(2)
  })

  it('does not switch an open tab\'s model or security level when another device saved first', async () => {
    let patches = 0
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        if (patches === 1) {
          return json(409, { detail: { current: { settings: {
            selected_tools: ['a'], selected_model: 'other-model', compliance_level_filter: 'SOC2',
          }, version: 5 } } })
        }
        return json(200, { settings: {}, version: 6 })
      }
      return json(200, { settings: { selected_tools: ['a'], selected_model: 'm1', compliance_level_filter: 'CUI' }, version: 4 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const initial = { selected_tools: ['a'], selected_model: 'm1', compliance_level_filter: 'CUI' }
    const { result } = renderHook(() => useHarness({ toast, initial }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['a', 'b'] })))
    await waitFor(() => expect(patches).toBe(2), { timeout: 5000 })
    await new Promise(r => setTimeout(r, 900))
    expect(result.current.ctx.selected_model).toBe('m1')
    expect(result.current.ctx.compliance_level_filter).toBe('CUI')
    // And the tab's own values for them are not written over the account.
    expect(patchBodies(fetchMock)[1]).toEqual({ changes: { selected_tools: ['a', 'b'] }, expected_version: 5 })
    expect(patches).toBe(2)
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
    await waitFor(() => expect(releaseFirst).toBeTypeOf('function'), { timeout: 5000 })
    // The user toggles RAG while the first save is still out.
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await act(async () => releaseFirst())
    await waitFor(() => expect(patches).toBe(2), { timeout: 5000 })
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
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['other_browser']), { timeout: 5000 })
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
    await waitFor(() => expect(patchCount()).toBe(1), { timeout: 5000 })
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
    await waitFor(() => expect(toast.error).toHaveBeenCalled(), { timeout: 5000 })
    expect(toast.error.mock.calls[0][0]).toMatch(/could not be saved to your account: Settings storage is unavailable/)
    // The toast fires inside the same update that sets the status; wait for
    // the render rather than reading the previous one.
    await waitFor(() => expect(result.current.sync.status).toBe('error'))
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
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 5000 })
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
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 5000 })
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
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 5000 })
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
    await waitFor(() => expect(releaseFirst).toBeTypeOf('function'), { timeout: 5000 })
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await act(async () => releaseFirst())
    await waitFor(() => expect(patches).toBe(2), { timeout: 5000 })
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

  it('treats a cache with no owner marker as another account\'s', async () => {
    localStorage.removeItem(WORKING_CONTEXT_OWNER_KEY)
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return json(200, { settings: {}, version: 1 })
      return json(200, { settings: {}, version: 0 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({
      toast, user: 'bob@example.com', initial: { selected_tools: ['someone_elses_tool'], rag_enabled: true },
    }))
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual([]))
    expect(result.current.ctx.rag_enabled).toBe(false)
    await waitFor(() => expect(localStorage.getItem(WORKING_CONTEXT_OWNER_KEY)).toBe('bob@example.com'))
    await new Promise(r => setTimeout(r, 900))
    for (const [, init] of fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')) {
      expect(JSON.parse(init.body).changes.selected_tools ?? []).not.toContain('someone_elses_tool')
    }
  })

  it('drops a save that resolves after the account changed', async () => {
    let releaseAlice
    const fetchMock = vi.fn((url, init) => {
      const body = init?.body ? JSON.parse(init.body) : null
      if (init?.method === 'PATCH') {
        if (body.changes.rag_enabled === true && body.expected_version === 4) {
          // Alice's save, refused late with Alice's record.
          return new Promise(r => { releaseAlice = () => r(json(409, { detail: { current: {
            settings: { selected_tools: ['alice_tool'], rag_enabled: false }, version: 9,
          } } })) })
        }
        return Promise.resolve(json(200, { settings: {}, version: 8 }))
      }
      return Promise.resolve(fetchMock.mock.calls.filter(([, i]) => !i?.method).length === 1
        ? json(200, { settings: { selected_tools: ['alice_tool'] }, version: 4 })
        : json(200, { settings: { selected_tools: ['bob_tool'] }, version: 7 }))
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result, rerender } = renderHook(({ user }) => useHarness({ toast, user }),
      { initialProps: { user: 'alice@example.com' } })
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['alice_tool']))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await waitFor(() => expect(releaseAlice).toBeTypeOf('function'), { timeout: 5000 })
    rerender({ user: 'bob@example.com' })
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['bob_tool']))
    await act(async () => releaseAlice())
    // Alice's late conflict did not apply her record to Bob.
    expect(result.current.ctx.selected_tools).toEqual(['bob_tool'])
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['bob_tool', 'bob_2'] })))
    await waitFor(() => expect(fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH').length).toBeGreaterThan(1), { timeout: 5000 })
    const bobPatches = fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH').slice(1).map(c => JSON.parse(c[1].body))
    for (const body of bobPatches) {
      expect(body.expected_version).toBe(7)
      expect(body.changes.selected_tools).not.toContain('alice_tool')
    }
  })

  it('a second conflict after a lost seed compares against the adopted record, not the cache', async () => {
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
        if (patches === 2) {
          return Promise.resolve(json(409, { detail: { current: {
            settings: { selected_tools: ['newer_winner'], rag_enabled: false }, version: 2,
          } } }))
        }
        return Promise.resolve(json(200, { settings: {}, version: 3 }))
      }
      return Promise.resolve(json(200, { settings: {}, version: 0 }))
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(releaseFirst).toBeTypeOf('function'), { timeout: 5000 })
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await act(async () => releaseFirst())
    await waitFor(() => expect(patches).toBe(3), { timeout: 5000 })
    // The lost seed adopted the winner; the later, ordinary conflict does not
    // push the newer value into the open tab (nor re-send the tab's value).
    expect(result.current.ctx.selected_tools).toEqual(['winner'])
    const third = JSON.parse(fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')[2][1].body)
    expect(third).toEqual({ changes: { rag_enabled: true }, expected_version: 2 })
  })

  it('resets another account\'s cache before the config is in, and keeps the new account\'s early edit', async () => {
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return json(200, { settings: {}, version: 4 })
      return json(200, { settings: { selected_tools: ['saved'], rag_enabled: true }, version: 3 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result, rerender } = renderHook(({ ready }) => useHarness({
      toast, user: 'bob@example.com', ready, initial: { selected_tools: ['alice_tool'], rag_enabled: false },
    }), { initialProps: { ready: false } })
    // Reset as soon as the account is known, before any edit is accepted.
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual([]))
    act(() => {
      result.current.sync.noteLocalChange()
      result.current.setCtx(prev => ({ ...prev, selected_tools: [...prev.selected_tools, 'bob_tool'] }))
    })
    rerender({ ready: true })
    await waitFor(() => expect(result.current.ctx.rag_enabled).toBe(true))
    expect(result.current.ctx.selected_tools).toEqual(['bob_tool'])
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 5000 })
    const body = JSON.parse(fetchMock.mock.calls.find(([, i]) => i?.method === 'PATCH')[1].body)
    expect(body).toEqual({ changes: { selected_tools: ['bob_tool'] }, expected_version: 3 })
  })

  it('moves an edit made before the account was known onto the defaults', async () => {
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return json(200, { settings: {}, version: 2 })
      return json(200, { settings: {}, version: 1 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result, rerender } = renderHook(({ user }) => useHarness({
      toast, user, initial: { selected_tools: ['alice_tool'], rag_enabled: false },
    }), { initialProps: { user: 'Unknown' } })
    act(() => {
      result.current.sync.noteLocalChange()
      result.current.setCtx(prev => ({ selected_tools: [...prev.selected_tools, 'bob_tool'], rag_enabled: true }))
    })
    rerender({ user: 'bob@example.com' })
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['bob_tool']))
    expect(result.current.ctx.rag_enabled).toBe(true)
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 5000 })
    const body = JSON.parse(fetchMock.mock.calls.find(([, i]) => i?.method === 'PATCH')[1].body)
    expect(body.changes.selected_tools).toEqual(['bob_tool'])
    expect(body.changes.rag_enabled).toBe(true)
  })

  it('does not save a cached model over an account model this browser cannot use', async () => {
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return json(200, { settings: {}, version: 5 })
      return json(200, { settings: { selected_model: 'model_b', selected_tools: ['a'] }, version: 4 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => {
      const [ctx, setCtx] = useState({ selected_tools: ['a'], selected_model: 'model_a' })
      const sync = useWorkingContextSync({
        enabled: true,
        user: 'alice@example.com',
        ready: true,
        current: ctx,
        // Like ChatContext: a null model returns to the automatic default,
        // which is not part of the synced context.
        apply: next => setCtx(prev => {
          const out = { ...prev, ...next }
          if (out.selected_model === null) delete out.selected_model
          return out
        }),
        revalidate: s => revalidateWorkingContext(s, { models: [{ name: 'model_a' }] }),
        defaults: {},
        toast,
      })
      return { ctx, sync }
    })
    await waitFor(() => expect(result.current.ctx).not.toHaveProperty('selected_model'))
    await new Promise(r => setTimeout(r, 900))
    expect(fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')).toHaveLength(0)
    expect(toast.info.mock.calls[0][0]).toMatch(/the selected model/)
  })

  it('does nothing when the deployment has not enabled it', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    renderHook(() => useHarness({ toast, enabled: false }))
    await new Promise(r => setTimeout(r, 50))
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('a pending retry is dropped when the account signs out, and never sent under the next session', async () => {
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return json(503, { detail: 'down' })
      const gets = fetchMock.mock.calls.filter(([, i]) => !i?.method).length
      return gets === 1
        ? json(200, { settings: { selected_tools: ['alice_tool'] }, version: 3 })
        : json(200, { settings: { selected_tools: ['bob_tool'] }, version: 5 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result, rerender } = renderHook(({ user }) => useHarness({ toast, user }),
      { initialProps: { user: 'alice@example.com' } })
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['alice_tool']))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    const patches = () => fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')
    await waitFor(() => expect(patches()).toHaveLength(1), { timeout: 5000 })
    // Signed out while the backoff retry is pending.
    rerender({ user: 'Unknown' })
    expect(result.current.sync.status).toBe('idle')
    await new Promise(r => setTimeout(r, 3500))
    expect(patches()).toHaveLength(1)
    // The next account loads its own context; nothing of Alice's is sent.
    rerender({ user: 'bob@example.com' })
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['bob_tool']))
    await new Promise(r => setTimeout(r, 900))
    for (const [, init] of patches().slice(1)) {
      const body = JSON.parse(init.body)
      expect(body.expected_version).toBe(5)
      expect(body.changes.selected_tools ?? []).not.toContain('alice_tool')
    }
  }, 10000)

  it('loads the context again when the same account signs back in', async () => {
    const fetchMock = vi.fn(async () => json(200, { settings: { selected_tools: ['saved'] }, version: 2 }))
    vi.stubGlobal('fetch', fetchMock)
    const { result, rerender } = renderHook(({ user }) => useHarness({ toast, user }),
      { initialProps: { user: 'alice@example.com' } })
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    rerender({ user: 'Unknown' })
    rerender({ user: 'alice@example.com' })
    await waitFor(() => expect(fetchMock.mock.calls.filter(([, i]) => !i?.method)).toHaveLength(2))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
  })

  it('marks the cache as the new account\'s at once, so an outage cannot hand it back to the previous one', async () => {
    localStorage.setItem(WORKING_CONTEXT_OWNER_KEY, 'alice@example.com')
    vi.stubGlobal('fetch', vi.fn(async () => json(503, { detail: 'down' })))
    const { result, rerender } = renderHook(({ user }) => useHarness({
      toast, user, initial: { selected_tools: ['alice_tool'], rag_enabled: false },
    }), { initialProps: { user: 'bob@example.com' } })
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(localStorage.getItem(WORKING_CONTEXT_OWNER_KEY)).toBe('bob@example.com')
    // Bob's own choices during the outage stay Bob's.
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['bob_tool'], rag_enabled: true })))
    rerender({ user: 'alice@example.com' })
    expect(result.current.ctx.selected_tools).toEqual([])
    expect(result.current.ctx.rag_enabled).toBe(false)
    expect(localStorage.getItem(WORKING_CONTEXT_OWNER_KEY)).toBe('alice@example.com')
  })

  it('sends an edit still inside the debounce window when the page is hidden', async () => {
    const fetchMock = vi.fn(async (url, init) => (init?.method === 'PATCH'
      ? json(200, { settings: { rag_enabled: true }, version: 2 })
      : json(200, { settings: { selected_tools: ['a'] }, version: 1 })))
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    const patches = () => fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')
    expect(patches()).toHaveLength(0)
    act(() => { window.dispatchEvent(new Event('pagehide')) })
    // Started synchronously inside the event, kept alive past the page.
    expect(patches()).toHaveLength(1)
    const [, init] = patches()[0]
    expect(init.keepalive).toBe(true)
    expect(JSON.parse(init.body)).toEqual({ changes: { rag_enabled: true }, expected_version: 1 })
    // The debounced write it replaced does not fire a second time.
    await new Promise(r => setTimeout(r, 900))
    expect(patches()).toHaveLength(1)
  })

  it('retries a failed load on its own, with backoff, without waiting for a selection change', async () => {
    let gets = 0
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return json(200, { settings: {}, version: 3 })
      gets += 1
      return gets === 1 ? json(503, { detail: 'down' }) : json(200, { settings: { selected_tools: ['server_tool'] }, version: 2 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(gets).toBe(1)
    // Not hammered: no immediate second request.
    await new Promise(r => setTimeout(r, 500))
    expect(gets).toBe(1)
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['server_tool']), { timeout: 6000 })
    expect(result.current.sync.status).toBe('ready')
    expect(gets).toBe(2)
  })

  it('does not write this browser\'s value over a saved setting this deployment cannot use', async () => {
    const fetchMock = vi.fn(async (url, init) => (init?.method === 'PATCH'
      ? json(200, { settings: {}, version: 5 })
      : json(200, { settings: { compliance_level_filter: 'SECRET', selected_tools: ['a'] }, version: 4 })))
    vi.stubGlobal('fetch', fetchMock)
    // This deployment does not define SECRET: revalidation removes it.
    const revalidate = s => {
      const { compliance_level_filter: level, ...rest } = s
      return { settings: level === 'SECRET' ? rest : s, dropped: { tools: 0, prompts: 0, sources: 0, model: false } }
    }
    const { result } = renderHook(() => useHarness({
      toast, revalidate, initial: { selected_tools: ['x'], compliance_level_filter: 'UUR' },
    }))
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['a']))
    expect(result.current.ctx.compliance_level_filter).toBe('UUR')
    await new Promise(r => setTimeout(r, 900))
    // Nothing unsolicited: the account keeps SECRET for devices that define it.
    expect(fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')).toHaveLength(0)
    // A level the user actually picks here is saved.
    act(() => result.current.setCtx(prev => ({ ...prev, compliance_level_filter: 'CUI' })))
    await waitFor(() => expect(fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')).toHaveLength(1), { timeout: 5000 })
    const body = JSON.parse(fetchMock.mock.calls.find(([, i]) => i?.method === 'PATCH')[1].body)
    expect(body.changes).toEqual({ compliance_level_filter: 'CUI' })
  })

  it('keeps an explicit pre-hydration choice even when it equals the value already shown', async () => {
    let resolveGet
    const fetchMock = vi.fn((url, init) => {
      if (init?.method === 'PATCH') return Promise.resolve(json(200, { settings: {}, version: 4 }))
      return new Promise(r => { resolveGet = r })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({
      toast, initial: { selected_model: 'model-a', rag_enabled: false },
    }))
    await waitFor(() => expect(resolveGet).toBeTypeOf('function'))
    // The user re-picks the model already shown: no value changes.
    act(() => result.current.sync.noteLocalChange(['selected_model']))
    await act(async () => resolveGet(json(200, { settings: { selected_model: 'model-b', rag_enabled: true }, version: 3 })))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    // Their model stays; the setting they did not touch is restored.
    expect(result.current.ctx.selected_model).toBe('model-a')
    await waitFor(() => expect(result.current.ctx.rag_enabled).toBe(true))
    await waitFor(() => expect(fetchMock.mock.calls.some(([, i]) => i?.method === 'PATCH')).toBe(true), { timeout: 5000 })
    const body = JSON.parse(fetchMock.mock.calls.find(([, i]) => i?.method === 'PATCH')[1].body)
    expect(body).toEqual({ changes: { selected_model: 'model-a' }, expected_version: 3 })
  })

  // Revalidation that hides tools this device does not offer.
  const hideRemote = s => ({
    settings: Array.isArray(s.selected_tools)
      ? { ...s, selected_tools: s.selected_tools.filter(t => !t.startsWith('remote')) }
      : s,
    dropped: { tools: 0, prompts: 0, sources: 0, model: false },
  })
  const patchBodies = fetchMock => fetchMock.mock.calls
    .filter(([, i]) => i?.method === 'PATCH').map(([, i]) => JSON.parse(i.body))
  const uncertain = () => ({
    ok: false,
    status: 503,
    headers: { get: h => (h === 'X-Atlas-Commit-Uncertain' ? 'true' : null) },
    json: async () => ({ detail: 'Settings storage did not confirm your change; it may have been saved.' }),
  })

  it('keeps saved list entries this device cannot use when it saves the list', async () => {
    const fetchMock = vi.fn(async (url, init) => (init?.method === 'PATCH'
      ? json(200, { settings: {}, version: 5 })
      : json(200, { settings: { selected_tools: ['a', 'remote_x'] }, version: 4 })))
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast, revalidate: hideRemote }))
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['a']))
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['a', 'b'] })))
    await waitFor(() => expect(patchBodies(fetchMock)).toHaveLength(1), { timeout: 5000 })
    const [body] = patchBodies(fetchMock)
    expect(body.expected_version).toBe(4)
    expect(body.changes.selected_tools).toEqual(['a', 'b', 'remote_x'])
  })

  it('keeps unusable entries from a newer record adopted after a conflict', async () => {
    let patches = 0
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method !== 'PATCH') return json(200, { settings: { selected_tools: ['a'] }, version: 1 })
      patches += 1
      return patches === 1
        ? json(409, { detail: { current: { settings: { selected_tools: ['a', 'remote_y'] }, version: 2 } } })
        : json(200, { settings: {}, version: 3 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast, revalidate: hideRemote }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['a', 'b'] })))
    await waitFor(() => expect(patchBodies(fetchMock)).toHaveLength(2), { timeout: 5000 })
    const resent = patchBodies(fetchMock)[1]
    expect(resent.expected_version).toBe(2)
    expect(resent.changes.selected_tools).toEqual(['a', 'b', 'remote_y'])
  })

  it('re-reads after an unconfirmed save and does not report a save that landed', async () => {
    let gets = 0
    let patches = 0
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        return patches === 1 ? uncertain() : json(200, { settings: {}, version: 3 })
      }
      gets += 1
      return gets === 1
        ? json(200, { settings: { selected_tools: ['a'] }, version: 1 })
        : json(200, { settings: { selected_tools: ['a'], rag_enabled: true }, version: 2 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await waitFor(() => expect(gets).toBe(2), { timeout: 5000 })
    await new Promise(r => setTimeout(r, 900))
    expect(patchBodies(fetchMock)).toHaveLength(1)
    expect(toast.error).not.toHaveBeenCalled()
    expect(result.current.sync.status).toBe('ready')
    // Later saves build on the version the re-read found.
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['a', 'b'] })))
    await waitFor(() => expect(patchBodies(fetchMock)).toHaveLength(2), { timeout: 5000 })
    expect(patchBodies(fetchMock)[1].expected_version).toBe(2)
  })

  it('re-sends an unconfirmed save that did not land, without calling it lost', async () => {
    let patches = 0
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        return patches === 1 ? uncertain() : json(200, { settings: {}, version: 2 })
      }
      return json(200, { settings: { selected_tools: ['a'] }, version: 1 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await waitFor(() => expect(patchBodies(fetchMock)).toHaveLength(2), { timeout: 5000 })
    expect(patchBodies(fetchMock)[1]).toEqual({ changes: { rag_enabled: true }, expected_version: 1 })
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('reports an unconfirmed save it cannot re-read as unconfirmed, not as lost', async () => {
    let gets = 0
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return uncertain()
      gets += 1
      return gets === 1 ? json(200, { settings: {}, version: 1 }) : json(503, { detail: 'down' })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await waitFor(() => expect(toast.error).toHaveBeenCalled(), { timeout: 5000 })
    const message = toast.error.mock.calls[0][0]
    expect(message).toMatch(/not confirmed/)
    expect(message).toMatch(/may have been saved/)
    expect(message).not.toMatch(/could not be saved/)
  })

  it('restores a held-back key once this device can judge it, unless the user chose since', async () => {
    const fetchMock = vi.fn(async (url, init) => (init?.method === 'PATCH'
      ? json(200, { settings: {}, version: 8 })
      : json(200, { settings: { active_prompt_key: 'persona:p1', selected_tools: ['a'] }, version: 7 })))
    vi.stubGlobal('fetch', fetchMock)
    // Persona metadata has not loaded: the saved persona is held back.
    let personasLoaded = false
    const revalidate = s => {
      const settings = { ...s }
      if (!personasLoaded) delete settings.active_prompt_key
      return { settings, dropped: { tools: 0, prompts: 0, sources: 0, model: false } }
    }
    const initial = { selected_tools: ['local'], active_prompt_key: null }
    const { result } = renderHook(() => useHarness({ toast, revalidate, initial }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    expect(result.current.ctx.active_prompt_key).toBe(null)
    // Before the list loads, reconsidering changes nothing.
    act(() => result.current.sync.reconsiderHeldBack())
    expect(result.current.ctx.active_prompt_key).toBe(null)
    personasLoaded = true
    act(() => result.current.sync.reconsiderHeldBack())
    expect(result.current.ctx.active_prompt_key).toBe('persona:p1')
    // Restored from the account, so nothing is written back.
    await new Promise(r => setTimeout(r, 900))
    expect(patchBodies(fetchMock)).toHaveLength(0)
  })

  it('does not restore a held-back key over a prompt the user picked meanwhile', async () => {
    const fetchMock = vi.fn(async (url, init) => (init?.method === 'PATCH'
      ? json(200, { settings: { active_prompt_key: 'mcp:mine', selected_tools: ['a'] }, version: 8 })
      : json(200, { settings: { active_prompt_key: 'persona:p1', selected_tools: ['a'] }, version: 7 })))
    vi.stubGlobal('fetch', fetchMock)
    let personasLoaded = false
    const revalidate = s => {
      const settings = { ...s }
      if (!personasLoaded) delete settings.active_prompt_key
      return { settings, dropped: { tools: 0, prompts: 0, sources: 0, model: false } }
    }
    const initial = { selected_tools: ['local'], active_prompt_key: null }
    const { result } = renderHook(() => useHarness({ toast, revalidate, initial }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, active_prompt_key: 'mcp:mine' })))
    personasLoaded = true
    act(() => result.current.sync.reconsiderHeldBack())
    expect(result.current.ctx.active_prompt_key).toBe('mcp:mine')
    await waitFor(() => expect(patchBodies(fetchMock)).toHaveLength(1))
    expect(patchBodies(fetchMock)[0]).toEqual({ changes: { active_prompt_key: 'mcp:mine' }, expected_version: 7 })
  })

  it('keeps an explicit re-pick of the shown prompt over a held-back saved one', async () => {
    const fetchMock = vi.fn(async (url, init) => (init?.method === 'PATCH'
      ? json(200, { settings: { active_prompt_key: null, selected_tools: ['a'] }, version: 8 })
      : json(200, { settings: { active_prompt_key: 'persona:p1', selected_tools: ['a'] }, version: 7 })))
    vi.stubGlobal('fetch', fetchMock)
    let personasLoaded = false
    const revalidate = s => {
      const settings = { ...s }
      if (!personasLoaded) delete settings.active_prompt_key
      return { settings, dropped: { tools: 0, prompts: 0, sources: 0, model: false } }
    }
    const initial = { selected_tools: ['local'], active_prompt_key: null }
    const { result } = renderHook(() => useHarness({ toast, revalidate, initial }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    // The user picks Default Prompt, which is what is already shown.
    act(() => result.current.sync.noteLocalChange(['active_prompt_key']))
    await waitFor(() => expect(patchBodies(fetchMock)).toHaveLength(1))
    expect(patchBodies(fetchMock)[0]).toEqual({ changes: { active_prompt_key: null }, expected_version: 7 })
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    personasLoaded = true
    act(() => result.current.sync.reconsiderHeldBack())
    expect(result.current.ctx.active_prompt_key).toBe(null)
  })

  it('seeds an empty account only with values that differ from the built-in defaults', async () => {
    const fetchMock = vi.fn(async (url, init) => (init?.method === 'PATCH'
      ? json(200, { settings: {}, version: 1 })
      : json(200, { settings: {}, version: 0 })))
    vi.stubGlobal('fetch', fetchMock)
    const initial = { selected_tools: ['mine'], rag_enabled: false, save_mode: 'none', auto_approve_tools: false }
    const defaults = { selected_tools: [], rag_enabled: false, save_mode: 'none', auto_approve_tools: false }
    renderHook(() => useHarness({ toast, initial, defaults }))
    await waitFor(() => expect(patchBodies(fetchMock)).toHaveLength(1), { timeout: 5000 })
    // "Not saved" and auto-approval off were never chosen: not written, so
    // they cannot override another browser's real choice later.
    expect(patchBodies(fetchMock)[0]).toEqual({ changes: { selected_tools: ['mine'] }, expected_version: 0 })
  })

  it('retries a held-back restore asked for while a save was in flight, once it returns', async () => {
    let release
    const fetchMock = vi.fn((url, init) => {
      if (init?.method === 'PATCH') {
        return new Promise(r => { release = () => r(json(200, { settings: { active_prompt_key: 'persona:p1', selected_tools: ['a', 'b'] }, version: 8 })) })
      }
      return Promise.resolve(json(200, { settings: { active_prompt_key: 'persona:p1', selected_tools: ['a'] }, version: 7 }))
    })
    vi.stubGlobal('fetch', fetchMock)
    let personasLoaded = false
    const revalidate = s => {
      const settings = { ...s }
      if (!personasLoaded) delete settings.active_prompt_key
      return { settings, dropped: { tools: 0, prompts: 0, sources: 0, model: false } }
    }
    const initial = { selected_tools: ['a'], active_prompt_key: null }
    const { result } = renderHook(() => useHarness({ toast, revalidate, initial }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['a', 'b'] })))
    await waitFor(() => expect(release).toBeTypeOf('function'), { timeout: 5000 })
    // The persona list arrives while that save is out.
    personasLoaded = true
    act(() => result.current.sync.reconsiderHeldBack())
    expect(result.current.ctx.active_prompt_key).toBe(null)
    await act(async () => release())
    await waitFor(() => expect(result.current.ctx.active_prompt_key).toBe('persona:p1'))
    await new Promise(r => setTimeout(r, 900))
    expect(patchBodies(fetchMock)).toHaveLength(1)
  })

  it('judges saved selections against a level the user chose while loading, and keeps the excluded ones saved', async () => {
    let releaseGet
    const fetchMock = vi.fn((url, init) => {
      if (init?.method === 'PATCH') return Promise.resolve(json(200, { settings: {}, version: 5 }))
      return new Promise(r => { releaseGet = () => r(json(200, { settings: {
        selected_tools: ['soc2_tool', 'open_tool'], compliance_level_filter: null,
      }, version: 4 })) })
    })
    vi.stubGlobal('fetch', fetchMock)
    // SOC2-only tools pass "All levels" but not HIPAA.
    const revalidate = s => ({
      settings: s.compliance_level_filter === 'HIPAA' && Array.isArray(s.selected_tools)
        ? { ...s, selected_tools: s.selected_tools.filter(t => t !== 'soc2_tool') }
        : s,
      dropped: { tools: 0, prompts: 0, sources: 0, model: false },
    })
    const initial = { selected_tools: [], compliance_level_filter: null }
    const { result } = renderHook(() => useHarness({ toast, revalidate, initial }))
    await waitFor(() => expect(releaseGet).toBeTypeOf('function'))
    // The user picks HIPAA before the saved settings arrive.
    act(() => result.current.sync.noteLocalChange(['compliance_level_filter']))
    act(() => result.current.setCtx(prev => ({ ...prev, compliance_level_filter: 'HIPAA' })))
    await act(async () => releaseGet())
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    expect(result.current.ctx.compliance_level_filter).toBe('HIPAA')
    expect(result.current.ctx.selected_tools).toEqual(['open_tool'])
    // Later the user adds a tool: the SOC2 tool hidden by HIPAA is carried
    // along, never deleted from the account.
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['open_tool', 'new_tool'] })))
    await waitFor(() => expect(patchBodies(fetchMock).some(b => 'selected_tools' in b.changes)).toBe(true), { timeout: 5000 })
    const body = patchBodies(fetchMock).find(b => 'selected_tools' in b.changes)
    expect(body.changes.selected_tools).toEqual(expect.arrayContaining(['open_tool', 'new_tool', 'soc2_tool']))
  })

  it('restores a held entry once the level allows it, so deselecting it is then saved', async () => {
    let version = 4
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') {
        version += 1
        const changes = JSON.parse(init.body).changes
        return json(200, { settings: { selected_tools: ['soc2_tool', 'open_tool'], compliance_level_filter: 'HIPAA', ...changes }, version })
      }
      return json(200, { settings: { selected_tools: ['soc2_tool', 'open_tool'], compliance_level_filter: 'HIPAA' }, version })
    })
    vi.stubGlobal('fetch', fetchMock)
    // SOC2-only tools are hidden at HIPAA.
    const revalidate = s => ({
      settings: s.compliance_level_filter === 'HIPAA' && Array.isArray(s.selected_tools)
        ? { ...s, selected_tools: s.selected_tools.filter(t => t !== 'soc2_tool') }
        : s,
      dropped: { tools: 0, prompts: 0, sources: 0, model: false },
    })
    const initial = { selected_tools: [], compliance_level_filter: null }
    const { result } = renderHook(() => useHarness({ toast, revalidate, initial }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    expect(result.current.ctx.selected_tools).toEqual(['open_tool'])
    // Still hidden at this level: nothing changes.
    act(() => result.current.sync.reconsiderHeldBack())
    expect(result.current.ctx.selected_tools).toEqual(['open_tool'])
    // The user switches to SOC2: the saved tool is usable and shown again.
    act(() => result.current.setCtx(prev => ({ ...prev, compliance_level_filter: 'SOC2' })))
    act(() => result.current.sync.reconsiderHeldBack())
    expect(result.current.ctx.selected_tools).toEqual(['open_tool', 'soc2_tool'])
    await waitFor(() => expect(patchBodies(fetchMock).length).toBe(1), { timeout: 5000 })
    // Restored from the record: only the level change is written.
    expect(patchBodies(fetchMock)[0].changes).toEqual({ compliance_level_filter: 'SOC2' })
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    // A deliberate deselect now reaches the account.
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['open_tool'] })))
    await waitFor(() => expect(patchBodies(fetchMock).length).toBe(2), { timeout: 5000 })
    expect(patchBodies(fetchMock)[1].changes).toEqual({ selected_tools: ['open_tool'] })
  })

  it('keeps entries hidden by the tab\'s own level when a save is refused and re-sent', async () => {
    let patches = 0
    let releaseGet
    const record = { selected_tools: ['soc2_tool', 'open_tool'], compliance_level_filter: null }
    const fetchMock = vi.fn((url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        if (patches === 1) {
          return Promise.resolve(json(409, { detail: { current: { settings: { ...record, rag_enabled: true }, version: 5 } } }))
        }
        return Promise.resolve(json(200, { settings: {}, version: 6 }))
      }
      return new Promise(r => { releaseGet = () => r(json(200, { settings: record, version: 4 })) })
    })
    vi.stubGlobal('fetch', fetchMock)
    const revalidate = s => ({
      settings: s.compliance_level_filter === 'HIPAA' && Array.isArray(s.selected_tools)
        ? { ...s, selected_tools: s.selected_tools.filter(t => t !== 'soc2_tool') }
        : s,
      dropped: { tools: 0, prompts: 0, sources: 0, model: false },
    })
    const initial = { selected_tools: [], compliance_level_filter: null }
    const { result } = renderHook(() => useHarness({ toast, revalidate, initial }))
    await waitFor(() => expect(releaseGet).toBeTypeOf('function'))
    // HIPAA chosen while loading: this tab keeps it over the saved "All levels".
    act(() => result.current.sync.noteLocalChange(['compliance_level_filter']))
    act(() => result.current.setCtx(prev => ({ ...prev, compliance_level_filter: 'HIPAA' })))
    await act(async () => releaseGet())
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    await waitFor(() => expect(patches).toBeGreaterThanOrEqual(1), { timeout: 5000 })
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['open_tool', 'new_tool'] })))
    await waitFor(() => expect(patchBodies(fetchMock).filter(b => 'selected_tools' in b.changes).length).toBeGreaterThanOrEqual(1), { timeout: 5000 })
    await new Promise(r => setTimeout(r, 900))
    const toolBodies = patchBodies(fetchMock).filter(b => 'selected_tools' in b.changes)
    expect(toolBodies.length).toBeGreaterThanOrEqual(1)
    // Neither the refused save nor its re-send drops the SOC2 tool hidden by HIPAA.
    for (const body of toolBodies) {
      expect(body.changes.selected_tools).toEqual(expect.arrayContaining(['soc2_tool', 'open_tool', 'new_tool']))
    }
  })

  it('sends a failed save waiting for its retry at once when the page is hidden', async () => {
    let patches = 0
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        return patches === 1
          ? json(503, { detail: 'down' })
          : json(200, { settings: { rag_enabled: true }, version: 2 })
      }
      return json(200, { settings: { selected_tools: ['a'] }, version: 1 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    // The first save fails; its retry is minutes of backoff away at worst.
    await waitFor(() => expect(toast.error).toHaveBeenCalled(), { timeout: 5000 })
    expect(patchBodies(fetchMock)).toHaveLength(1)
    act(() => { window.dispatchEvent(new Event('pagehide')) })
    // Not dropped with the page: sent synchronously, kept alive.
    expect(patchBodies(fetchMock)).toHaveLength(2)
    const retried = fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')[1][1]
    expect(retried.keepalive).toBe(true)
    expect(JSON.parse(retried.body)).toEqual({ changes: { rag_enabled: true }, expected_version: 1 })
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    // The backoff retry it replaced does not send it again.
    await new Promise(r => setTimeout(r, 2600))
    expect(patchBodies(fetchMock)).toHaveLength(2)
  })

  it('sends an edit made while a save is in flight once that save returns, when the page is hidden', async () => {
    const pending = []
    const fetchMock = vi.fn((url, init) => {
      if (init?.method === 'PATCH') {
        if (pending.length === 0) return new Promise(r => { pending.push(r) })
        return Promise.resolve(json(200, { settings: {}, version: 3 }))
      }
      return Promise.resolve(json(200, { settings: { selected_tools: ['a'] }, version: 1 }))
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await waitFor(() => expect(pending).toHaveLength(1), { timeout: 5000 })
    // A second edit, then the tab is hidden while the first save is out.
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['a', 'b'] })))
    act(() => { window.dispatchEvent(new Event('pagehide')) })
    expect(patchBodies(fetchMock)).toHaveLength(1)
    await act(async () => pending[0](json(200, { settings: {}, version: 2 })))
    await waitFor(() => expect(patchBodies(fetchMock)).toHaveLength(2))
    const second = fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')[1][1]
    expect(second.keepalive).toBe(true)
    expect(JSON.parse(second.body)).toEqual({ changes: { selected_tools: ['a', 'b'] }, expected_version: 2 })
    await new Promise(r => setTimeout(r, 900))
    expect(patchBodies(fetchMock)).toHaveLength(2)
  })

  it('does not save a clear over an active prompt whose feature is off on this device', async () => {
    const fetchMock = vi.fn(async (url, init) => (init?.method === 'PATCH'
      ? json(200, { settings: {}, version: 5 })
      : json(200, { settings: { active_prompt_key: 'userprompt:p1', selected_tools: ['a'] }, version: 4 })))
    vi.stubGlobal('fetch', fetchMock)
    const revalidate = s => revalidateWorkingContext(s, { customPromptsEnabled: false, promptLibraryEnabled: false })
    const { result } = renderHook(() => useHarness({
      toast, revalidate, initial: { selected_tools: ['x'], active_prompt_key: null },
    }))
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['a']))
    expect(result.current.ctx.active_prompt_key).toBeNull()
    await new Promise(r => setTimeout(r, 900))
    expect(fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')).toHaveLength(0)
  })

  it('does not let a default stand in for a held-back saved setting on a fresh browser', async () => {
    // A fresh browser (no owner marker) where a level is required.
    localStorage.removeItem(WORKING_CONTEXT_OWNER_KEY)
    const fetchMock = vi.fn(async (url, init) => (init?.method === 'PATCH'
      ? json(200, { settings: {}, version: 5 })
      : json(200, { settings: { compliance_level_filter: null, selected_tools: ['a'] }, version: 4 })))
    vi.stubGlobal('fetch', fetchMock)
    // "All levels" does not exist here, so revalidation holds it back ...
    const revalidate = s => {
      const { compliance_level_filter: level, ...rest } = s
      return { settings: level === null ? rest : s, dropped: { tools: 0, prompts: 0, sources: 0, model: false } }
    }
    // ... and, like ChatContext, a null level is never applied where one is required.
    const apply = (next, setCtx) => setCtx(prev => {
      const out = { ...prev, ...next }
      if (next.compliance_level_filter === null) out.compliance_level_filter = prev.compliance_level_filter
      return out
    })
    const { result } = renderHook(() => useHarness({
      toast, revalidate, apply,
      defaults: { selected_tools: [], rag_enabled: false, compliance_level_filter: null },
      initial: { selected_tools: ['x'], rag_enabled: false, compliance_level_filter: 'UUR' },
    }))
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['a']))
    expect(result.current.ctx.compliance_level_filter).toBe('UUR')
    await new Promise(r => setTimeout(r, 900))
    // The account keeps "All levels" for deployments that offer it.
    expect(fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')).toHaveLength(0)
  })
})

describe('useWorkingContextSync review round on 55c32e26', () => {
  let toast
  beforeEach(() => {
    localStorage.clear()
    localStorage.setItem(WORKING_CONTEXT_OWNER_KEY, 'alice@example.com')
    toast = { error: vi.fn(), info: vi.fn() }
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })
  const bodies = fetchMock => fetchMock.mock.calls
    .filter(([, i]) => i?.method === 'PATCH').map(([, i]) => JSON.parse(i.body))
  // A request that never answers, but gives up when its signal aborts.
  const hanging = init => new Promise((resolve, reject) => {
    init?.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
  })

  it('keeps unsaved defaults out of the account after a refused first save', async () => {
    let patches = 0
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        if (patches === 1) {
          return json(409, { detail: { current: { settings: { selected_tools: ['winner'] }, version: 1 } } })
        }
        return json(200, { settings: {}, version: patches })
      }
      return json(200, { settings: {}, version: 0 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const defaults = { selected_tools: [], rag_enabled: false, save_mode: 'none' }
    const initial = { selected_tools: ['local_tool'], rag_enabled: false, save_mode: 'none' }
    const { result } = renderHook(() => useHarness({ toast, defaults, initial }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await waitFor(() => expect(patches).toBeGreaterThanOrEqual(2), { timeout: 5000 })
    await new Promise(r => setTimeout(r, 1500))
    // "Not saved" was never chosen: no save, before or after the conflict, sends it.
    expect(bodies(fetchMock).every(b => !('save_mode' in b.changes))).toBe(true)
    expect(bodies(fetchMock).at(-1).changes).toEqual({ rag_enabled: true })
  })

  it('does not bring back a held entry that another device removed', async () => {
    let patches = 0
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        if (patches === 1) {
          // Another device removed soc2_tool in the meantime.
          return json(409, { detail: { current: { settings: { selected_tools: ['open_tool'], compliance_level_filter: 'HIPAA' }, version: 5 } } })
        }
        return json(200, { settings: {}, version: 6 })
      }
      return json(200, { settings: { selected_tools: ['soc2_tool', 'open_tool'], compliance_level_filter: 'HIPAA' }, version: 4 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const revalidate = s => ({
      settings: s.compliance_level_filter === 'HIPAA' && Array.isArray(s.selected_tools)
        ? { ...s, selected_tools: s.selected_tools.filter(t => t !== 'soc2_tool') }
        : s,
      dropped: { tools: 0, prompts: 0, sources: 0, model: false },
    })
    const initial = { selected_tools: [], compliance_level_filter: null }
    const { result } = renderHook(() => useHarness({ toast, revalidate, initial }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['open_tool', 'new_tool'] })))
    await waitFor(() => expect(patches).toBe(2), { timeout: 5000 })
    // The first save carried the held entry; the re-send, based on the newer
    // record, does not resurrect it.
    expect(bodies(fetchMock)[0].changes.selected_tools).toContain('soc2_tool')
    expect(bodies(fetchMock)[1].changes.selected_tools).toEqual(['open_tool', 'new_tool'])
  })

  it('gives up on a load that never answers and retries it', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let gets = 0
    const fetchMock = vi.fn((url, init) => {
      gets += 1
      return gets === 1 ? hanging(init) : Promise.resolve(json(200, { settings: { rag_enabled: true }, version: 2 }))
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(gets).toBe(1))
    await act(async () => { vi.advanceTimersByTime(REQUEST_TIMEOUT_MS + 10) })
    await waitFor(() => expect(result.current.sync.status).toBe('error'))
    expect(toast.error.mock.calls[0][0]).toMatch(/did not answer in time/)
    await act(async () => { vi.advanceTimersByTime(10000) })
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    expect(result.current.ctx.rag_enabled).toBe(true)
  })

  it('releases a save that never answers, reports it as unconfirmed, and retries', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let patches = 0
    const fetchMock = vi.fn((url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        return patches === 1 ? hanging(init) : Promise.resolve(json(200, { settings: {}, version: 5 }))
      }
      return Promise.resolve(json(200, { settings: { rag_enabled: false }, version: 4 }))
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await act(async () => { vi.advanceTimersByTime(800) })
    await waitFor(() => expect(patches).toBe(1))
    await act(async () => { vi.advanceTimersByTime(REQUEST_TIMEOUT_MS + 10) })
    await waitFor(() => expect(result.current.sync.status).toBe('error'))
    expect(toast.error.mock.calls[0][0]).toMatch(/not confirmed: the server did not answer in time/)
    await act(async () => { vi.advanceTimersByTime(10000) })
    await waitFor(() => expect(patches).toBe(2))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    expect(bodies(fetchMock)[1].changes).toMatchObject({ rag_enabled: true })
  })

  it('does not retry a change the server refuses as invalid, until the next edit', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let patches = 0
    const fetchMock = vi.fn((url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        return Promise.resolve(patches === 1
          ? json(422, { detail: [{ msg: 'bad' }] })
          : json(200, { settings: {}, version: 5 }))
      }
      return Promise.resolve(json(200, { settings: { rag_enabled: false }, version: 4 }))
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await act(async () => { vi.advanceTimersByTime(800) })
    await waitFor(() => expect(result.current.sync.status).toBe('error'))
    expect(toast.error.mock.calls[0][0]).toMatch(/refused them as invalid/)
    await act(async () => { vi.advanceTimersByTime(300000) })
    expect(patches).toBe(1)
    // The next change is sent normally.
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['x'] })))
    await act(async () => { vi.advanceTimersByTime(800) })
    await waitFor(() => expect(patches).toBe(2))
  })

  it('ends a server detail that already has a period with one sentence end', async () => {
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') return json(503, { detail: 'Settings storage is unavailable; your change was not saved.' })
      return json(200, { settings: { rag_enabled: false }, version: 4 })
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await waitFor(() => expect(toast.error).toHaveBeenCalled(), { timeout: 5000 })
    expect(toast.error.mock.calls[0][0]).toBe('Your selections could not be saved to your account: '
      + 'Settings storage is unavailable; your change was not saved. They are kept in this browser only until saving succeeds.')
  })

  it('does not save restored entries away when a queued flush runs right after the restore', async () => {
    let patches = 0
    let releaseFirst
    const record = { selected_tools: ['soc2_tool', 'open_tool'], compliance_level_filter: 'HIPAA' }
    const fetchMock = vi.fn((url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        const changes = JSON.parse(init.body).changes
        const reply = json(200, { settings: { ...record, ...changes }, version: 4 + patches })
        if (patches === 1) return new Promise(r => { releaseFirst = () => r(reply) })
        return Promise.resolve(reply)
      }
      return Promise.resolve(json(200, { settings: record, version: 4 }))
    })
    vi.stubGlobal('fetch', fetchMock)
    const revalidate = s => ({
      settings: s.compliance_level_filter === 'HIPAA' && Array.isArray(s.selected_tools)
        ? { ...s, selected_tools: s.selected_tools.filter(t => t !== 'soc2_tool') }
        : s,
      dropped: { tools: 0, prompts: 0, sources: 0, model: false },
    })
    const initial = { selected_tools: [], compliance_level_filter: null }
    const { result } = renderHook(() => useHarness({ toast, revalidate, initial }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    // A save goes out ...
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await waitFor(() => expect(releaseFirst).toBeTypeOf('function'), { timeout: 5000 })
    // ... the user switches to SOC2 (the restore queues behind the save) and
    // hides the tab (the flush queues too).
    act(() => result.current.setCtx(prev => ({ ...prev, compliance_level_filter: 'SOC2' })))
    act(() => result.current.sync.reconsiderHeldBack())
    act(() => { window.dispatchEvent(new Event('pagehide')) })
    await act(async () => releaseFirst())
    await waitFor(() => expect(patches).toBe(2), { timeout: 5000 })
    await waitFor(() => expect(result.current.ctx.selected_tools).toEqual(['open_tool', 'soc2_tool']))
    // The flush sent the level only: the restored tool was not saved away.
    const flushed = bodies(fetchMock)[1].changes
    expect(flushed).toEqual({ compliance_level_filter: 'SOC2' })
  })

  it('sends the edit at once, kept alive, when a save fails while the tab is hidden', async () => {
    let patches = 0
    let failFirst
    const fetchMock = vi.fn((url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        if (patches === 1) return new Promise(r => { failFirst = () => r(json(503, { detail: 'down' })) })
        return Promise.resolve(json(200, { settings: {}, version: 6 }))
      }
      return Promise.resolve(json(200, { settings: { rag_enabled: false }, version: 4 }))
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await waitFor(() => expect(failFirst).toBeTypeOf('function'), { timeout: 5000 })
    act(() => result.current.setCtx(prev => ({ ...prev, selected_tools: ['later'] })))
    act(() => { window.dispatchEvent(new Event('pagehide')) })
    await act(async () => failFirst())
    // Not after a backoff: right away, as a keepalive request.
    await waitFor(() => expect(patches).toBe(2), { timeout: 500 })
    const second = fetchMock.mock.calls.filter(([, i]) => i?.method === 'PATCH')[1][1]
    expect(second.keepalive).toBe(true)
    expect(JSON.parse(second.body).changes).toMatchObject({ rag_enabled: true, selected_tools: ['later'] })
  })

  it('does not retry a change refused as too large (413)', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let patches = 0
    const fetchMock = vi.fn((url, init) => {
      if (init?.method === 'PATCH') { patches += 1; return Promise.resolve(json(413, { detail: 'The settings change is too large.' })) }
      return Promise.resolve(json(200, { settings: { rag_enabled: false }, version: 4 }))
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    act(() => result.current.setCtx(prev => ({ ...prev, rag_enabled: true })))
    await act(async () => { vi.advanceTimersByTime(800) })
    await waitFor(() => expect(result.current.sync.status).toBe('error'))
    await act(async () => { vi.advanceTimersByTime(300000) })
    expect(patches).toBe(1)
  })

  it('applies the deadline to a response body that never arrives', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let gets = 0
    const fetchMock = vi.fn((url, init) => {
      gets += 1
      if (gets === 1) {
        // Headers arrive; the body stalls until the request is aborted.
        return Promise.resolve({ ok: true, status: 200, headers: { get: () => null }, json: () => hanging(init) })
      }
      return Promise.resolve(json(200, { settings: { rag_enabled: true }, version: 2 }))
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useHarness({ toast }))
    await waitFor(() => expect(gets).toBe(1))
    await act(async () => { vi.advanceTimersByTime(REQUEST_TIMEOUT_MS + 10) })
    await waitFor(() => expect(result.current.sync.status).toBe('error'))
    await act(async () => { vi.advanceTimersByTime(10000) })
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
  })

  it('offers a saved value first seen in a refused first save to reconsiderHeldBack', async () => {
    let usableNow = false
    let patches = 0
    const fetchMock = vi.fn(async (url, init) => {
      if (init?.method === 'PATCH') {
        patches += 1
        if (patches === 1) {
          return json(409, { detail: { current: { settings: { selected_model: 'later-model' }, version: 1 } } })
        }
        // The merged record, as the server returns it.
        const changes = JSON.parse(init.body).changes
        return json(200, { settings: { selected_model: 'later-model', ...changes }, version: 2 })
      }
      return json(200, { settings: {}, version: 0 })
    })
    vi.stubGlobal('fetch', fetchMock)
    // The saved model cannot be judged yet (e.g. its catalog has not loaded).
    const revalidate = s => {
      const settings = { ...s }
      if (!usableNow) delete settings.selected_model
      return { settings, dropped: { tools: 0, prompts: 0, sources: 0, model: false } }
    }
    const initial = { selected_tools: ['local_tool'], rag_enabled: false, selected_model: 'mine' }
    const { result } = renderHook(() => useHarness({ toast, revalidate, initial }))
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    await waitFor(() => expect(patches).toBeGreaterThanOrEqual(1), { timeout: 5000 })
    await waitFor(() => expect(result.current.sync.status).toBe('ready'))
    await new Promise(r => setTimeout(r, 900))
    expect(result.current.ctx.selected_model).toBe('mine')
    usableNow = true
    act(() => result.current.sync.reconsiderHeldBack())
    expect(result.current.ctx.selected_model).toBe('later-model')
  })
})
