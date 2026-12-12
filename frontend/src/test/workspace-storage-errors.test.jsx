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
    fireEvent.click(screen.getByRole('button', { name: /workspaces/i }))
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
