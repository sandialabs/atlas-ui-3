/**
 * Memory UI/UX behaviours: the Use memory switch and its availability notice,
 * search-as-you-type, empty states, the in-place editor, and the memory
 * switch in the Active Tools strip.
 */
import { render, screen, waitFor, fireEvent, act } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import MemoryTab from '../components/MemoryTab'
import EnabledToolsIndicator from '../components/EnabledToolsIndicator'
import { useChat } from '../contexts/ChatContext'
import { memoryBlockReason, memoryDateLabel } from '../utils/memoryAvailability'

vi.mock('../contexts/ChatContext', () => ({ useChat: vi.fn() }))
vi.mock('../components/ui/toastContext', () => ({ useDialog: () => ({ confirm: vi.fn(), prompt: vi.fn() }) }))

const json = (body) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) })
const row = (id, summary) => ({ id, status: 'active', summary, topics: ['a', 'b'], disabled: false, revision: 1 })

const mockFetch = (rows = []) => vi.spyOn(globalThis, 'fetch').mockImplementation((url) => {
  const u = String(url)
  if (u.includes('/topics')) return json({ topics: [{ name: 'a' }, { name: 'b' }] })
  if (u.includes('/status')) return json({ count: rows.length, max: 10, read_only: false })
  const m = u.match(/\/api\/memory\/([^/?]+)/)
  if (m) return json({ memory: { ...rows.find((r) => r.id === m[1]), body: 'Body.', history: [] } })
  const q = new URL(u, 'http://x').searchParams.get('q') || ''
  return json({ results: rows.filter((r) => r.summary.toLowerCase().includes(q.toLowerCase())), truncated: false })
})

const tabCtx = (over = {}) => ({
  useMemory: false, setUseMemory: vi.fn(), memoryLevel: null, complianceEnabled: false, complianceLevels: [], saveMode: 'server', ...over,
})

describe('memoryAvailability', () => {
  it('blocks memory in chats not saved to the server and without a required level', () => {
    expect(memoryBlockReason({ saveMode: 'server' })).toBeNull()
    expect(memoryBlockReason({ saveMode: undefined })).toBeNull()
    expect(memoryBlockReason({ saveMode: 'none' })).toMatch(/saved to the server/)
    expect(memoryBlockReason({ saveMode: 'local' })).toMatch(/saved to the server/)
    expect(memoryBlockReason({ saveMode: 'server', complianceEnabled: true })).toMatch(/compliance level/)
    expect(memoryBlockReason({ saveMode: 'server', complianceEnabled: true, memoryLevel: 'Internal' })).toBeNull()
  })

  it('shows expiry dates as the stored UTC calendar day', () => {
    expect(memoryDateLabel('2026-12-31T00:00:00+00:00')).toMatch(/31/)
    expect(memoryDateLabel('')).toBe('')
    expect(memoryDateLabel('not a date')).toBe('not a date')
  })
})

describe('MemoryTab UX', () => {
  beforeEach(() => { vi.restoreAllMocks() })

  it('uses a switch for Use memory and flips it on click', async () => {
    mockFetch()
    const ctx = tabCtx()
    useChat.mockReturnValue(ctx)
    render(<MemoryTab />)
    const sw = screen.getByRole('switch', { name: 'Use memory' })
    expect(sw).toHaveAttribute('aria-checked', 'false')
    fireEvent.click(sw)
    expect(ctx.setUseMemory).toHaveBeenCalledWith(true)
    await screen.findByText(/No memories yet/)
  })

  it('warns when memory is on but the chat is not saved to the server', async () => {
    mockFetch()
    useChat.mockReturnValue(tabCtx({ useMemory: true, saveMode: 'none' }))
    render(<MemoryTab />)
    expect(screen.getByTestId('memory-blocked')).toHaveTextContent(/saved to the server/)
    await screen.findByText(/No memories yet/)
  })

  it('shows no warning when memory is on in a saved chat', async () => {
    mockFetch()
    useChat.mockReturnValue(tabCtx({ useMemory: true }))
    render(<MemoryTab />)
    expect(screen.queryByTestId('memory-blocked')).toBeNull()
    await screen.findByText(/No memories yet/)
  })

  it('searches as you type, says when nothing matches, and clears back to the full list', async () => {
    const spy = mockFetch([row('1', 'Alpha one.'), row('2', 'Beta two.')])
    useChat.mockReturnValue(tabCtx())
    render(<MemoryTab />)
    await screen.findByText('Beta two.')
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search memories' }), { target: { value: 'zzz' } })
    await screen.findByText(/No memories match/, {}, { timeout: 2000 })
    expect(spy.mock.calls.some(([u]) => String(u).includes('q=zzz'))).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: /Clear search and topic/ }))
    await screen.findByText('Alpha one.')
    expect(screen.getByRole('searchbox', { name: 'Search memories' })).toHaveValue('')
  })

  it('opens the editor in place of its row, focuses it, and returns focus on close', async () => {
    mockFetch([row('1', 'Alpha one.'), row('2', 'Beta two.')])
    useChat.mockReturnValue(tabCtx())
    render(<MemoryTab />)
    fireEvent.click(await screen.findByText('Beta two.'))
    const region = await screen.findByRole('region', { name: 'Memory details' })
    expect(region.closest('li')).not.toBeNull()
    expect(screen.queryByRole('button', { name: /Beta two/ })).toBeNull()
    expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Memory' }))
    await screen.findByDisplayValue('Body.')
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: /Close/ })) })
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('button', { name: /Beta two/ })))
  })
})

describe('Active Tools strip memory switch', () => {
  const stripCtx = (over = {}) => ({
    selectedTools: new Set(), toggleTool: vi.fn(), tools: [], settings: { autoApproveTools: false }, updateSettings: vi.fn(),
    features: { memory: true }, useMemory: false, setUseMemory: vi.fn(), memoryLevel: null, complianceEnabled: false, saveMode: 'server', ...over,
  })
  afterEach(() => { vi.clearAllMocks() })

  it('renders nothing with memory off and no tools', () => {
    useChat.mockReturnValue(stripCtx())
    const { container } = render(<EnabledToolsIndicator />)
    expect(container).toBeEmptyDOMElement()
  })

  it('never shows when the deployment has no memory feature', () => {
    useChat.mockReturnValue(stripCtx({ features: {}, useMemory: true, selectedTools: new Set(['x_y']) }))
    render(<EnabledToolsIndicator />)
    expect(screen.queryByRole('switch', { name: 'Use memory' })).toBeNull()
  })

  it('shows On while memory is on, even with no tools selected, and turns it off', () => {
    const ctx = stripCtx({ useMemory: true })
    useChat.mockReturnValue(ctx)
    render(<EnabledToolsIndicator />)
    const sw = screen.getByRole('switch', { name: 'Use memory' })
    expect(sw).toHaveAttribute('aria-checked', 'true')
    expect(sw).toHaveAttribute('data-memory-state', 'on')
    fireEvent.click(sw)
    expect(ctx.setUseMemory).toHaveBeenCalledWith(false)
  })

  it('shows Off next to auto-approve when tools are selected', () => {
    useChat.mockReturnValue(stripCtx({ selectedTools: new Set(['x_y']) }))
    render(<EnabledToolsIndicator />)
    expect(screen.getByRole('switch', { name: 'Use memory' })).toHaveAttribute('data-memory-state', 'off')
    expect(screen.getByRole('switch', { name: 'Auto-approve tool calls' })).toBeInTheDocument()
  })

  it('shows Paused with the reason when the chat cannot use memory', () => {
    useChat.mockReturnValue(stripCtx({ useMemory: true, saveMode: 'none' }))
    render(<EnabledToolsIndicator />)
    const sw = screen.getByRole('switch', { name: 'Use memory' })
    expect(sw).toHaveAttribute('data-memory-state', 'paused')
    expect(sw).toHaveAccessibleDescription(/saved to the server/)
  })

  it('shows Paused when levels are enforced and none is selected', () => {
    useChat.mockReturnValue(stripCtx({ useMemory: true, complianceEnabled: true, memoryLevel: null }))
    render(<EnabledToolsIndicator />)
    expect(screen.getByRole('switch', { name: 'Use memory' })).toHaveAttribute('data-memory-state', 'paused')
  })
})
