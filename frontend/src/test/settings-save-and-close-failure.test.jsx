/**
 * A Save and Close whose save fails must not close anything (issue #1309).
 *
 * Tools and General save locally (chat context state and local storage), so
 * they have no request that can fail. The prompt editor and the admin config
 * editor save over the API: when that request fails, the editor stays open
 * on the user's content and the error is shown.
 */
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import PromptManager from '../components/PromptManager'
import AdminModal from '../components/AdminModal'
import { useChat } from '../contexts/ChatContext'

vi.mock('../contexts/ChatContext', () => ({ useChat: vi.fn() }))
vi.mock('../components/admin/MCPDetailsView', () => ({ default: () => null }))

const prompts = [
  { id: 'p1', title: 'Code reviewer', content: 'Review the code.' },
]

const mockChat = (overrides = {}) => {
  useChat.mockReturnValue({
    userPrompts: prompts,
    userPromptsLoading: false,
    userPromptsError: null,
    createUserPrompt: vi.fn(),
    updateUserPrompt: vi.fn(),
    deleteUserPrompt: vi.fn(),
    activePromptKey: null,
    makePromptActive: vi.fn(),
    clearActivePrompt: vi.fn(),
    ...overrides,
  })
}

describe('PromptManager Save and Close', () => {
  beforeEach(() => vi.clearAllMocks())

  const openNewEditor = () => {
    fireEvent.click(screen.getByRole('button', { name: /New Prompt/ }))
    fireEvent.change(screen.getByPlaceholderText(/Prompt title/), { target: { value: 'Planner' } })
    fireEvent.change(screen.getByPlaceholderText(/System prompt text/), { target: { value: 'Plan first.' } })
  }

  it('offers Save and Close next to Save only when the host can close', () => {
    mockChat()
    const { unmount } = render(<PromptManager />)
    fireEvent.click(screen.getByRole('button', { name: /New Prompt/ }))
    expect(screen.queryByRole('button', { name: /Save and Close/ })).not.toBeInTheDocument()
    unmount()

    render(<PromptManager onSaveAndClose={vi.fn()} />)
    fireEvent.click(screen.getByRole('button', { name: /New Prompt/ }))
    expect(screen.getByRole('button', { name: /^Save$/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Save and Close/ })).toBeInTheDocument()
  })

  it('closes the host once the prompt is saved', async () => {
    const createUserPrompt = vi.fn().mockResolvedValue({ id: 'p2' })
    mockChat({ createUserPrompt })
    const onSaveAndClose = vi.fn()
    render(<PromptManager onSaveAndClose={onSaveAndClose} />)

    openNewEditor()
    fireEvent.click(screen.getByRole('button', { name: /Save and Close/ }))

    await waitFor(() => expect(onSaveAndClose).toHaveBeenCalledTimes(1))
    expect(createUserPrompt).toHaveBeenCalledWith('Planner', 'Plan first.')
  })

  it('stays open with the error showing when the create request fails', async () => {
    const createUserPrompt = vi.fn().mockResolvedValue(null)
    mockChat({ createUserPrompt, userPromptsError: 'Prompt limit reached' })
    const onSaveAndClose = vi.fn()
    render(<PromptManager onSaveAndClose={onSaveAndClose} />)

    openNewEditor()
    fireEvent.click(screen.getByRole('button', { name: /Save and Close/ }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Prompt limit reached')
    expect(onSaveAndClose).not.toHaveBeenCalled()
    // The draft is still in the editor.
    expect(screen.getByDisplayValue('Planner')).toBeInTheDocument()
    expect(screen.getByDisplayValue('Plan first.')).toBeInTheDocument()
  })

  it('stays open when an edit fails, with a fallback message', async () => {
    const updateUserPrompt = vi.fn().mockResolvedValue(null)
    mockChat({ updateUserPrompt })
    const onSaveAndClose = vi.fn()
    render(<PromptManager onSaveAndClose={onSaveAndClose} />)

    fireEvent.click(screen.getByTitle('Edit'))
    fireEvent.change(screen.getByDisplayValue('Code reviewer'), { target: { value: 'Strict reviewer' } })
    fireEvent.click(screen.getByRole('button', { name: /Save and Close/ }))

    expect(await screen.findByRole('alert')).toHaveTextContent('The prompt could not be saved.')
    expect(onSaveAndClose).not.toHaveBeenCalled()
    expect(screen.getByDisplayValue('Strict reviewer')).toBeInTheDocument()
  })

  it('calls the host close callback current when the save resolves', async () => {
    let resolveCreate
    const createUserPrompt = vi.fn(() => new Promise(resolve => { resolveCreate = resolve }))
    mockChat({ createUserPrompt })
    const staleClose = vi.fn()
    const currentClose = vi.fn()
    const { rerender } = render(<PromptManager onSaveAndClose={staleClose} />)

    openNewEditor()
    fireEvent.click(screen.getByRole('button', { name: /Save and Close/ }))

    // While the request is in flight another tab goes dirty, so the host
    // hands down a callback that knows to ask about it.
    rerender(<PromptManager onSaveAndClose={currentClose} />)
    resolveCreate({ id: 'p2' })

    await waitFor(() => expect(currentClose).toHaveBeenCalledTimes(1))
    expect(staleClose).not.toHaveBeenCalled()
  })

  it('plain Save keeps the host open even when it succeeds', async () => {
    const createUserPrompt = vi.fn().mockResolvedValue({ id: 'p2' })
    mockChat({ createUserPrompt })
    const onSaveAndClose = vi.fn()
    render(<PromptManager onSaveAndClose={onSaveAndClose} />)

    openNewEditor()
    fireEvent.click(screen.getByRole('button', { name: /^Save$/ }))

    await waitFor(() => expect(createUserPrompt).toHaveBeenCalled())
    await waitFor(() => expect(screen.queryByPlaceholderText(/Prompt title/)).not.toBeInTheDocument())
    expect(onSaveAndClose).not.toHaveBeenCalled()
  })
})

describe('AdminModal Done (save and close)', () => {
  const data = { title: 'Banner messages', content: { type: 'textarea', value: 'hello' } }

  it('closes after a successful save', async () => {
    const onSave = vi.fn().mockResolvedValue(true)
    const onClose = vi.fn()
    render(<AdminModal data={data} onClose={onClose} onSave={onSave} />)

    fireEvent.click(screen.getByRole('button', { name: /Done/ }))

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1))
    expect(onSave).toHaveBeenCalledWith('hello')
  })

  it('stays open when the save reports failure', async () => {
    const onSave = vi.fn().mockResolvedValue(false)
    const onClose = vi.fn()
    render(<AdminModal data={data} onClose={onClose} onSave={onSave} />)

    fireEvent.click(screen.getByRole('button', { name: /Done/ }))

    await waitFor(() => expect(onSave).toHaveBeenCalled())
    // Saving has settled (the button re-enables) without closing.
    await waitFor(() => expect(screen.getByRole('button', { name: /Done/ })).toBeEnabled())
    expect(onClose).not.toHaveBeenCalled()
  })
})
