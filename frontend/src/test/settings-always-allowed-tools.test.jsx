/**
 * The Always allowed tools list in General settings (#1310): where the
 * user sees and undoes the per-tool choices made from approval prompts.
 */

import { render, screen, fireEvent, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import SettingsPanel from '../components/SettingsPanel'
import { ThemeProvider } from '../contexts/ThemeContext'
import { useChat } from '../contexts/ChatContext'

vi.mock('../contexts/ChatContext', () => ({
  useChat: vi.fn()
}))

vi.mock('../hooks/useGlobusAuth', () => ({
  useGlobusAuth: () => ({
    authStatus: null,
    loading: false,
    error: null,
    fetchAuthStatus: vi.fn(),
    login: vi.fn(),
    logout: vi.fn(),
    isAuthenticated: false,
  })
}))

vi.mock('../components/PromptManager', () => ({
  default: () => <div>Prompt manager</div>
}))

// Mirrors useSettings: merge onto the stored snapshot and persist.
const persistSettings = (next) => {
  const current = JSON.parse(localStorage.getItem('chatui-settings') || '{}')
  const updated = { ...current, ...next }
  localStorage.setItem('chatui-settings', JSON.stringify(updated))
  return updated
}

const readStored = () => JSON.parse(localStorage.getItem('chatui-settings') || '{}')

const openGeneral = async (settings) => {
  localStorage.setItem('chatui-settings', JSON.stringify(settings))
  const updateSettings = vi.fn(persistSettings)
  useChat.mockReturnValue({
    settings,
    updateSettings,
    readLatestSettings: readStored,
    features: { custom_prompts: false, globus_auth: false },
    agentModeAvailable: true,
  })
  render(
    <ThemeProvider>
      <SettingsPanel isOpen={true} onClose={vi.fn()} />
    </ThemeProvider>
  )
  fireEvent.click(await screen.findByRole('tab', { name: /General/ }))
  return { updateSettings }
}

describe('Always allowed tools in General settings', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
  })

  it('is hidden until a tool has been allowed', async () => {
    await openGeneral({ autoApproveTools: false, autoApproveToolNames: [] })
    expect(await screen.findByText('LLM Temperature')).toBeInTheDocument()
    expect(screen.queryByTestId('always-allowed-tools')).not.toBeInTheDocument()
    expect(screen.queryByText('Always allowed tools')).not.toBeInTheDocument()
  })

  it('lists each allowed tool once, sorted, with its own Remove', async () => {
    await openGeneral({ autoApproveTools: false, autoApproveToolNames: ['web_fetch', 'docs_search', 'web_fetch'] })
    const list = within(await screen.findByRole('list', { name: 'Always allowed tools' }))
    const rows = list.getAllByRole('listitem')
    expect(rows).toHaveLength(2)
    expect(rows[0]).toHaveTextContent('docs_search')
    expect(rows[1]).toHaveTextContent('web_fetch')
    expect(screen.getByRole('button', { name: 'Stop always allowing docs_search' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Stop always allowing web_fetch' })).toBeInTheDocument()
  })

  it('stays listed while the auto-approve switch is on', async () => {
    await openGeneral({ autoApproveTools: true, autoApproveToolNames: ['docs_search'] })
    expect(await screen.findByTestId('always-allowed-tools')).toBeInTheDocument()
  })

  it('Remove stops allowing that tool only', async () => {
    const { updateSettings } = await openGeneral({ autoApproveTools: false, autoApproveToolNames: ['docs_search', 'web_fetch'] })
    fireEvent.click(await screen.findByRole('button', { name: 'Stop always allowing docs_search' }))
    expect(updateSettings).toHaveBeenCalledWith({ autoApproveToolNames: ['web_fetch'] })
    expect(readStored().autoApproveToolNames).toEqual(['web_fetch'])
  })

  it('Remove does not put back a tool another tab removed', async () => {
    const { updateSettings } = await openGeneral({ autoApproveTools: false, autoApproveToolNames: ['docs_search', 'web_fetch'] })
    // Another tab removed web_fetch after this panel rendered.
    localStorage.setItem('chatui-settings', JSON.stringify({ autoApproveTools: false, autoApproveToolNames: ['docs_search'] }))
    fireEvent.click(await screen.findByRole('button', { name: 'Stop always allowing docs_search' }))
    expect(updateSettings).toHaveBeenCalledWith({ autoApproveToolNames: [] })
  })

  it('Remove all clears the list', async () => {
    const { updateSettings } = await openGeneral({ autoApproveTools: false, autoApproveToolNames: ['docs_search', 'web_fetch'] })
    fireEvent.click(await screen.findByRole('button', { name: 'Remove all' }))
    expect(updateSettings).toHaveBeenCalledWith({ autoApproveToolNames: [] })
    expect(readStored().autoApproveToolNames).toEqual([])
  })

  it('Reset to Defaults clears the list', async () => {
    await openGeneral({ autoApproveTools: true, autoApproveToolNames: ['docs_search'] })
    await screen.findByTestId('always-allowed-tools')
    fireEvent.click(screen.getByRole('button', { name: /Reset to Defaults/i }))
    expect(readStored().autoApproveToolNames).toEqual([])
    expect(readStored().autoApproveTools).toBe(false)
  })
})
