import { render, screen, waitFor, act } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import MemoryTab from '../components/MemoryTab'
import { useChat } from '../contexts/ChatContext'

vi.mock('../contexts/ChatContext', () => ({ useChat: vi.fn() }))

const json = (body, ok = true, status = 200) => Promise.resolve({ ok, status, json: () => Promise.resolve(body) })

const ctx = (over = {}) => ({
  useMemory: false,
  setUseMemory: vi.fn(),
  memoryLevel: null,
  complianceEnabled: false,
  complianceLevels: [],
  ...over,
})

const row = (id, summary) => ({ id, status: 'active', summary, topics: ['a', 'b'], disabled: false, revision: 1 })

describe('MemoryTab requests', () => {
  beforeEach(() => { vi.restoreAllMocks() })

  it('makes no requests and shows the notice when a level is required but unset', () => {
    const spy = vi.spyOn(globalThis, 'fetch').mockImplementation(() => json({}))
    useChat.mockReturnValue(ctx({ complianceEnabled: true, memoryLevel: null }))
    render(<MemoryTab />)
    expect(screen.getByText(/Memory needs a compliance level/)).toBeInTheDocument()
    expect(spy).not.toHaveBeenCalled()
  })

  it('sends the classification param on every request', async () => {
    const spy = vi.spyOn(globalThis, 'fetch').mockImplementation((url) => {
      if (String(url).includes('/topics')) return json({ topics: [] })
      if (String(url).includes('/status')) return json({ classification: 'HIPAA', count: 1, max: 10, read_only: false })
      return json({ results: [row('1', 'Alpha one.')], truncated: false })
    })
    useChat.mockReturnValue(ctx({ complianceEnabled: true, memoryLevel: 'HIPAA Level' }))
    render(<MemoryTab />)
    expect(await screen.findByText('Alpha one.')).toBeInTheDocument()
    expect(spy.mock.calls.length).toBeGreaterThanOrEqual(3)
    spy.mock.calls.forEach(([url]) => expect(String(url)).toContain('classification=HIPAA+Level'))
    expect(screen.getByTestId('memory-level-badge')).toBeInTheDocument()
  })

  it('omits classification when compliance is off', async () => {
    const spy = vi.spyOn(globalThis, 'fetch').mockImplementation(() => json({ results: [], topics: [] }))
    useChat.mockReturnValue(ctx())
    render(<MemoryTab />)
    await waitFor(() => expect(spy).toHaveBeenCalled())
    spy.mock.calls.forEach(([url]) => expect(String(url)).not.toContain('classification'))
  })

  it('clears the list on a level change and discards a late response for the old level', async () => {
    let releaseOld
    const spy = vi.spyOn(globalThis, 'fetch').mockImplementation((url, opts) => {
      const u = String(url)
      if (u.includes('/topics') || u.includes('/status')) return json({ topics: [], count: 0, max: 5, read_only: false })
      if (u.includes('classification=Old')) {
        return new Promise((resolve, reject) => {
          releaseOld = () => resolve({ ok: true, status: 200, json: () => Promise.resolve({ results: [row('o', 'Old level row.')] }) })
          opts?.signal?.addEventListener('abort', () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' })))
        })
      }
      return json({ results: [row('n', 'New level row.')] })
    })
    useChat.mockReturnValue(ctx({ complianceEnabled: true, memoryLevel: 'Old' }))
    const { rerender } = render(<MemoryTab />)
    await waitFor(() => expect(spy).toHaveBeenCalled())

    useChat.mockReturnValue(ctx({ complianceEnabled: true, memoryLevel: 'New' }))
    rerender(<MemoryTab />)
    expect(await screen.findByText('New level row.')).toBeInTheDocument()
    await act(async () => { releaseOld?.() })
    expect(screen.queryByText('Old level row.')).toBeNull()
    expect(screen.getByText('New level row.')).toBeInTheDocument()
  })
})

describe('useMemory level binding', () => {
  beforeEach(() => { vi.restoreAllMocks() })

  it('never renders the previous level rows, topics or status after a level change', async () => {
    const { renderHook } = await import('@testing-library/react')
    const { useMemory } = await import('../hooks/useMemory')
    vi.spyOn(globalThis, 'fetch').mockImplementation((url) => {
      const u = String(url)
      if (u.includes('classification=New')) return new Promise(() => {})
      if (u.includes('/topics')) return json({ topics: [{ name: 'old-topic' }] })
      if (u.includes('/status')) return json({ count: 1, max: 5, read_only: false })
      return json({ results: [row('o', 'Old level row.')] })
    })
    const seen = []
    const { rerender } = renderHook(({ level }) => {
      const api = useMemory(true, level)
      seen.push({ level, ids: api.memories.map((m) => m.id), topics: api.topics.length, status: api.status })
      return api
    }, { initialProps: { level: 'Old' } })
    await waitFor(() => expect(seen.at(-1).ids).toEqual(['o']))
    expect(seen.at(-1).topics).toBe(1)

    seen.length = 0
    rerender({ level: 'New' })
    expect(seen.length).toBeGreaterThan(0)
    seen.forEach((s) => {
      expect(s.level).toBe('New')
      expect(s.ids).toEqual([])
      expect(s.topics).toBe(0)
      expect(s.status).toBeNull()
    })
  })

  it('starts a new level from default filters, not the previous level topic or query', async () => {
    const { renderHook } = await import('@testing-library/react')
    const { useMemory } = await import('../hooks/useMemory')
    const spy = vi.spyOn(globalThis, 'fetch').mockImplementation((url) => {
      const u = String(url)
      if (u.includes('/topics')) return json({ topics: [{ name: 'old-topic' }] })
      if (u.includes('/status')) return json({ count: 1, max: 5, read_only: false })
      return json({ results: [] })
    })
    const seen = []
    const { result, rerender } = renderHook(({ level }) => {
      const api = useMemory(true, level)
      seen.push({ level, filters: api.filters })
      return api
    }, { initialProps: { level: 'Old' } })
    await act(async () => { await result.current.search({ q: 'port', topic: 'old-topic', includeInactive: true }) })
    expect(result.current.filters).toEqual({ q: 'port', topic: 'old-topic', includeInactive: true })

    seen.length = 0
    spy.mockClear()
    rerender({ level: 'New' })
    await waitFor(() => expect(spy).toHaveBeenCalled())
    seen.forEach((s) => expect(s.filters).toEqual({ q: '', topic: '', includeInactive: false }))
    const listCalls = spy.mock.calls.map(([u]) => String(u)).filter((u) => !u.includes('/topics') && !u.includes('/status'))
    expect(listCalls.length).toBeGreaterThan(0)
    listCalls.forEach((u) => {
      expect(u).toContain('classification=New')
      expect(u).not.toContain('topic=old-topic')
      expect(u).not.toContain('q=port')
    })
  })

  it('closes an open editor when the level changes', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation((url) => {
      const u = String(url)
      if (u.includes('/topics') || u.includes('/status')) return json({ topics: [], count: 1, max: 5, read_only: false })
      if (u.includes('/api/memory/o')) return json({ memory: { ...row('o', 'Old level row.'), body: 'b', confidence: 'medium' } })
      if (u.includes('classification=New')) return json({ results: [] })
      return json({ results: [{ ...row('o', 'Old level row.'), body: 'b' }] })
    })
    useChat.mockReturnValue(ctx({ complianceEnabled: true, memoryLevel: 'Old' }))
    const { rerender } = render(<MemoryTab />)
    const { fireEvent } = await import('@testing-library/react')
    fireEvent.click(await screen.findByText('Old level row.'))
    expect(await screen.findByRole('region', { name: 'Memory details' })).toBeInTheDocument()

    useChat.mockReturnValue(ctx({ complianceEnabled: true, memoryLevel: 'New' }))
    rerender(<MemoryTab />)
    expect(screen.queryByRole('region', { name: 'Memory details' })).toBeNull()
  })
})

describe('MemoryEditor before the record loads', () => {
  it('keeps Save disabled until the full record (and its revision) arrives', async () => {
    const { default: MemoryEditor } = await import('../components/MemoryEditor')
    let resolveRead
    const api = {
      read: vi.fn(() => new Promise((resolve) => { resolveRead = resolve })),
      update: vi.fn(),
    }
    const memory = { ...row('m1', 'A durable fact here.'), body: 'b', confidence: 'medium' }
    render(<MemoryEditor memory={memory} topics={[]} api={api} onClose={() => {}} />)
    const save = screen.getByRole('button', { name: /Save/ })
    expect(save).toBeDisabled()
    await act(async () => { resolveRead({ ...memory, revision: 4 }) })
    expect(screen.getByRole('button', { name: /Save/ })).not.toBeDisabled()
    expect(api.update).not.toHaveBeenCalled()
  })

  it('keeps every field read-only until the record arrives, so typing is never overwritten', async () => {
    const { default: MemoryEditor } = await import('../components/MemoryEditor')
    let resolveRead
    const api = { read: vi.fn(() => new Promise((resolve) => { resolveRead = resolve })), update: vi.fn() }
    const memory = { ...row('m1', 'A durable fact here.'), body: 'b', confidence: 'stated' }
    const { container } = render(<MemoryEditor memory={memory} topics={[]} api={api} onClose={() => {}} />)
    const fields = () => [...container.querySelectorAll('input, textarea, select')]
    expect(fields().length).toBeGreaterThan(0)
    fields().forEach((f) => expect(f).toBeDisabled())
    expect(screen.getByRole('status')).toHaveTextContent(/Loading memory/)
    await act(async () => { resolveRead({ ...memory, body: 'Full body from the server.', revision: 2 }) })
    fields().forEach((f) => expect(f).not.toBeDisabled())
    expect(screen.getByDisplayValue('Full body from the server.')).toBeInTheDocument()
  })

  it('leaves a new memory editable at once', async () => {
    const { default: MemoryEditor } = await import('../components/MemoryEditor')
    const api = { read: vi.fn(), create: vi.fn() }
    const { container } = render(<MemoryEditor topics={[]} api={api} onClose={() => {}} />)
    container.querySelectorAll('input, textarea, select').forEach((f) => expect(f).not.toBeDisabled())
    expect(api.read).not.toHaveBeenCalled()
  })
})

describe('MemoryEditor actions', () => {
  const setup = async ({ memory, dialog }) => {
    const { default: MemoryEditor } = await import('../components/MemoryEditor')
    const { DialogContext } = await import('../components/ui/toastContext')
    let record = { ...memory }
    const api = {
      read: vi.fn(async () => ({ ...record })),
      disable: vi.fn(async () => { record = { ...record, disabled: true } }),
      enable: vi.fn(async () => { record = { ...record, disabled: false } }),
      invalidate: vi.fn(async (_id, reason) => {
        record = { ...record, status: 'invalidated', invalidation_reason: reason }
      }),
      remove: vi.fn(async () => {}),
      update: vi.fn(),
    }
    const onClose = vi.fn()
    render(
      <DialogContext.Provider value={dialog}>
        <MemoryEditor memory={memory} topics={[]} api={api} onClose={onClose} />
      </DialogContext.Provider>,
    )
    await waitFor(() => expect(api.read).toHaveBeenCalled())
    await waitFor(() => expect(screen.queryByRole('status')).toBeNull())
    return { api, onClose }
  }
  const memory = { ...row('m1', 'A durable fact here.'), body: 'b', confidence: 'stated' }
  const click = async (name) => {
    await act(async () => { screen.getByRole('button', { name }).click() })
  }

  it('disables and re-enables, reloading the record each time', async () => {
    const { api } = await setup({ memory, dialog: { prompt: vi.fn(), confirm: vi.fn() } })
    await click(/Disable/)
    expect(api.disable).toHaveBeenCalledWith('m1')
    await waitFor(() => expect(screen.getByText(/hidden from the assistant/)).toBeInTheDocument())
    await click(/Enable/)
    expect(api.enable).toHaveBeenCalledWith('m1')
    await waitFor(() => expect(screen.queryByText(/hidden from the assistant/)).toBeNull())
    expect(api.read).toHaveBeenCalledTimes(3)
  })

  it('retires only with a reason of at least 10 characters, then locks the memory', async () => {
    const prompt = vi.fn().mockResolvedValueOnce(null).mockResolvedValueOnce('short')
      .mockResolvedValueOnce('Replaced by the new runbook.')
    const { api } = await setup({ memory, dialog: { prompt, confirm: vi.fn() } })
    await click(/Retire/)
    expect(api.invalidate).not.toHaveBeenCalled()
    await click(/Retire/)
    expect(api.invalidate).not.toHaveBeenCalled()
    expect(screen.getByRole('alert')).toHaveTextContent(/at least 10 characters/)
    await click(/Retire/)
    expect(api.invalidate).toHaveBeenCalledWith('m1', 'Replaced by the new runbook.')
    await waitFor(() => expect(screen.getByText(/Kept for history only/)).toBeInTheDocument())
    expect(screen.queryByRole('button', { name: /Save/ })).toBeNull()
    expect(screen.queryByRole('button', { name: /Retire/ })).toBeNull()
  })

  it('deletes only after confirmation, then closes', async () => {
    const confirm = vi.fn().mockResolvedValueOnce(false).mockResolvedValueOnce(true)
    const { api, onClose } = await setup({ memory, dialog: { prompt: vi.fn(), confirm } })
    await click(/Delete/)
    expect(api.remove).not.toHaveBeenCalled()
    expect(onClose).not.toHaveBeenCalled()
    await click(/Delete/)
    expect(confirm.mock.calls[1][0]).toMatchObject({ destructive: true })
    expect(api.remove).toHaveBeenCalledWith('m1')
    expect(onClose).toHaveBeenCalled()
  })

  it('shows a failed action inline and keeps the editor open', async () => {
    const { api, onClose } = await setup({ memory, dialog: { prompt: vi.fn(), confirm: vi.fn() } })
    api.disable.mockRejectedValueOnce(new Error('memory m1 was not found'))
    await click(/Disable/)
    expect(screen.getByRole('alert')).toHaveTextContent('memory m1 was not found')
    expect(onClose).not.toHaveBeenCalled()
  })
})
