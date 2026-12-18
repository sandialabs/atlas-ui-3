/**
 * Workspace storage failures must be visible (issue #1306): a list that failed
 * to load is not "no workspaces yet", and a failed save reports the server's
 * reason instead of looking like it succeeded.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, waitFor, renderHook } from '@testing-library/react'
import WorkspaceSelector from '../components/WorkspaceSelector'
import { useChat } from '../contexts/ChatContext'
import { useDialog, useToast } from '../components/ui/toastContext'
import { useWorkspaces } from '../hooks/useWorkspaces'

vi.mock('../contexts/ChatContext', () => ({ useChat: vi.fn() }))
vi.mock('../components/ui/toastContext', () => ({ useDialog: vi.fn(), useToast: vi.fn() }))

const UNAVAILABLE = 'Workspace storage is unavailable; your change was not saved. Try again, or contact your administrator if this persists.'

describe('useWorkspaces error reporting', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('keeps the list unloaded and reports the server reason when loading fails', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: false, status: 503, json: async () => ({ detail: 'Workspace and settings storage failed to initialize' }),
    })))
    const { result } = renderHook(() => useWorkspaces(true))
    await waitFor(() => expect(result.current.error).toBeTruthy())
    expect(result.current.loaded).toBe(false)
    expect(result.current.error).toMatch(/failed to initialize/)
  })

  it('returns no workspace and the reason when a save fails', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url, init) => (init?.method === 'POST'
      ? { ok: false, status: 503, json: async () => ({ detail: UNAVAILABLE }) }
      : { ok: true, status: 200, json: async () => ({ workspaces: [] }) })))
    const { result } = renderHook(() => useWorkspaces(true))
    await waitFor(() => expect(result.current.loaded).toBe(true))
    let created
    await waitFor(async () => { created = await result.current.createWorkspace('W', {}) })
    expect(created).toBeNull()
    expect(result.current.getLastError()).toContain('your change was not saved')
    expect(result.current.workspaces).toEqual([])
  })
})

describe('useWorkspaces account scoping', () => {
  afterEach(() => vi.unstubAllGlobals())
  const list = workspaces => ({ ok: true, status: 200, json: async () => ({ workspaces }) })

  it('drops the previous account\'s workspaces at once and loads the new account\'s', async () => {
    let releaseAlice
    const fetchMock = vi.fn(() => {
      const n = fetchMock.mock.calls.length
      if (n === 1) return Promise.resolve(list([{ id: 'a1', name: 'Alice WS', config: {} }]))
      if (n === 2) return new Promise(r => { releaseAlice = () => r(list([{ id: 'a2', name: 'Late Alice', config: {} }])) })
      return Promise.resolve(list([{ id: 'b1', name: 'Bob WS', config: {} }]))
    })
    vi.stubGlobal('fetch', fetchMock)
    const { result, rerender } = renderHook(({ user }) => useWorkspaces(true, user), { initialProps: { user: 'alice@example.com' } })
    await waitFor(() => expect(result.current.workspaces.map(w => w.id)).toEqual(['a1']))
    // A refresh for Alice is still out when Bob signs in.
    result.current.fetchWorkspaces()
    await waitFor(() => expect(releaseAlice).toBeTypeOf('function'))
    rerender({ user: 'bob@example.com' })
    expect(result.current.workspaces).toEqual([])
    expect(result.current.loaded).toBe(false)
    await waitFor(() => expect(result.current.workspaces.map(w => w.id)).toEqual(['b1']))
    releaseAlice()
    await new Promise(r => setTimeout(r, 20))
    expect(result.current.workspaces.map(w => w.id)).toEqual(['b1'])
  })

  it('re-reads the list when the server could not confirm a create, instead of inviting a duplicate', async () => {
    const UNCERTAIN = 'Workspace storage did not confirm your change; it may have been saved. Reload your workspaces before trying again.'
    let gets = 0
    vi.stubGlobal('fetch', vi.fn(async (url, init) => {
      if (init?.method === 'POST') {
        return { ok: false, status: 503, headers: new Headers({ 'X-Atlas-Commit-Uncertain': 'true' }), json: async () => ({ detail: UNCERTAIN }) }
      }
      gets += 1
      return list(gets === 1 ? [] : [{ id: 'w1', name: 'W', config: {} }])
    }))
    const { result } = renderHook(() => useWorkspaces(true, 'alice@example.com'))
    await waitFor(() => expect(result.current.loaded).toBe(true))
    let created
    await waitFor(async () => { created = await result.current.createWorkspace('W', {}) })
    expect(created).toBeNull()
    expect(result.current.getLastError()).toContain('it may have been saved')
    // The quiet refresh shows the row that was in fact stored, and keeps the message.
    await waitFor(() => expect(result.current.workspaces.map(w => w.id)).toEqual(['w1']))
    expect(result.current.error).toContain('it may have been saved')
  })
})

describe('WorkspaceSelector storage errors', () => {
  const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn() }
  const base = {
    workspaces: [],
    workspacesLoading: false,
    activeWorkspaceId: null,
    switchWorkspace: vi.fn(),
    saveCurrentAsWorkspace: vi.fn(),
    updateActiveWorkspace: vi.fn(),
    renameWorkspace: vi.fn(),
    deleteWorkspace: vi.fn(),
    clearActiveWorkspace: vi.fn(),
  }

  beforeEach(() => {
    vi.clearAllMocks()
    useToast.mockReturnValue(toast)
    useDialog.mockReturnValue({ prompt: vi.fn(async () => ({ value: 'Mine', secondary: '' })), confirm: vi.fn() })
  })

  it('shows the load error instead of an empty library, with a retry', () => {
    const refreshWorkspaces = vi.fn()
    useChat.mockReturnValue({
      ...base,
      workspacesLoaded: false,
      workspacesError: 'Failed to load workspaces: Workspace and settings storage failed to initialize',
      refreshWorkspaces,
    })
    render(<WorkspaceSelector />)
    // Flagged on the closed control too, not only inside the menu.
    const trigger = screen.getByRole('button', { name: /workspaces could not be loaded: .*failed to initialize/i })
    expect(trigger).toHaveAttribute('title', expect.stringMatching(/could not be loaded/))
    fireEvent.click(trigger)
    expect(screen.getByRole('alert')).toHaveTextContent('failed to initialize')
    expect(screen.queryByText(/No workspaces yet/)).toBeNull()
    fireEvent.click(screen.getByText('Try again'))
    expect(refreshWorkspaces).toHaveBeenCalled()
  })

  it('tells the user a save failed and why', async () => {
    useChat.mockReturnValue({
      ...base,
      workspacesLoaded: true,
      saveCurrentAsWorkspace: vi.fn(async () => null),
      getWorkspacesError: () => `Failed to create workspace: ${UNAVAILABLE}`,
    })
    render(<WorkspaceSelector />)
    fireEvent.click(screen.getByRole('button', { name: /workspaces/i }))
    fireEvent.click(screen.getByText(/Save current/i))
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(toast.error.mock.calls[0][0]).toContain('your change was not saved')
    expect(toast.success).not.toHaveBeenCalled()
  })
})
