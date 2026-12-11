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
})
