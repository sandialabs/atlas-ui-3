/**
 * The Always allowed tools list in General settings (#1310): the server's
 * list for whoever is signed in, and the only place to take a choice back.
 */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import SettingsPanel from '../components/SettingsPanel'
import { ThemeProvider } from '../contexts/ThemeContext'
import { useChat } from '../contexts/ChatContext'
import { ALWAYS_ALLOW_CHANGED_EVENT } from '../utils/toolApproval'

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

const API = '/api/tool-approvals'

// The server: one list per user, and who the browser's session belongs to.
const server = { user: 'alice', lists: {}, failing: false, available: true, requests: [] }

const json = (body, ok = true) => ({ ok, status: ok ? 200 : 503, json: async () => body })

const fakeFetch = async (url, { method = 'GET' } = {}) => {
  if (!String(url).startsWith(API)) return json({})
  server.requests.push(`${method} ${url}`)
  if (server.failing) return json({ detail: 'unavailable' }, false)
  const list = server.lists[server.user] || []
  if (method === 'GET') return json({ available: server.available, tools: list.map(tool_name => ({ tool_name })) })
  const name = decodeURIComponent(String(url).slice(API.length + 1))
  server.lists[server.user] = name ? list.filter(tool => tool !== name) : []
  return json({ removed: 1 })
}

const panel = (isOpen = true) => (
  <ThemeProvider>
    <SettingsPanel isOpen={isOpen} onClose={vi.fn()} />
  </ThemeProvider>
)

const openGeneral = async (settings = { autoApproveTools: false }) => {
  const updateSettings = vi.fn()
  useChat.mockReturnValue({
    settings,
    updateSettings,
    features: { custom_prompts: false, globus_auth: false },
    agentModeAvailable: true,
  })
  const view = render(panel())
  fireEvent.click(await screen.findByRole('tab', { name: /General/ }))
  await waitFor(() => expect(server.requests).toContain(`GET ${API}`))
  return { ...view, updateSettings }
}

const shown = () => screen.queryAllByRole('button', { name: /^Stop always allowing/ })
  .map(row => row.getAttribute('aria-label').replace('Stop always allowing ', ''))

describe('Always allowed tools in General settings', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    vi.spyOn(console, 'error').mockImplementation(() => {})
    Object.assign(server, { user: 'alice', lists: {}, failing: false, available: true, requests: [] })
    vi.stubGlobal('fetch', vi.fn(fakeFetch))
  })

  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('is hidden until a tool has been allowed', async () => {
    await openGeneral()
    expect(await screen.findByText('LLM Temperature')).toBeInTheDocument()
    expect(screen.queryByTestId('always-allowed-tools')).not.toBeInTheDocument()
  })

  it('lists the tools, also while the switch is on', async () => {
    server.lists.alice = ['docs_search', 'web_fetch']
    await openGeneral({ autoApproveTools: true })
    const list = within(await screen.findByRole('list', { name: 'Always allowed tools' }))
    expect(list.getAllByRole('listitem')).toHaveLength(2)
    expect(shown()).toEqual(['docs_search', 'web_fetch'])
  })

  it('shows each person on a shared browser their own list', async () => {
    server.lists = { alice: ['docs_search'], bob: ['calendar_read'] }
    const { rerender } = await openGeneral()
    await waitFor(() => expect(shown()).toEqual(['docs_search']))

    rerender(panel(false))
    server.user = 'bob'
    rerender(panel(true))
    fireEvent.click(await screen.findByRole('tab', { name: /General/ }))
    await waitFor(() => expect(shown()).toEqual(['calendar_read']))

    rerender(panel(false))
    server.user = 'alice'
    rerender(panel(true))
    fireEvent.click(await screen.findByRole('tab', { name: /General/ }))
    await waitFor(() => expect(shown()).toEqual(['docs_search']))
  })

  it('Remove asks the server to stop allowing that tool only', async () => {
    server.lists.alice = ['files/read', 'web_fetch']
    await openGeneral()
    fireEvent.click(await screen.findByRole('button', { name: 'Stop always allowing files/read' }))
    await waitFor(() => expect(shown()).toEqual(['web_fetch']))
    expect(server.requests).toContain(`DELETE ${API}/files%2Fread`)
    expect(server.lists.alice).toEqual(['web_fetch'])
  })

  it('Remove all clears the list', async () => {
    server.lists.alice = ['docs_search', 'web_fetch']
    await openGeneral()
    fireEvent.click(await screen.findByRole('button', { name: 'Remove all' }))
    await waitFor(() => expect(screen.queryByTestId('always-allowed-tools')).not.toBeInTheDocument())
    expect(server.requests).toContain(`DELETE ${API}`)
  })

  it('Reset to Defaults clears the list too', async () => {
    server.lists.alice = ['docs_search']
    const { updateSettings } = await openGeneral({ autoApproveTools: true })
    await waitFor(() => expect(shown()).toEqual(['docs_search']))
    fireEvent.click(screen.getByRole('button', { name: /Reset to Defaults/i }))
    expect(updateSettings).toHaveBeenCalledWith(expect.objectContaining({ autoApproveTools: false }))
    await waitFor(() => expect(server.lists.alice).toEqual([]))
  })

  it('Reset to Defaults clears the list even when it could not be loaded', async () => {
    server.lists.alice = ['docs_search']
    server.failing = true
    await openGeneral({ autoApproveTools: true })
    await screen.findByRole('alert')
    server.failing = false
    fireEvent.click(screen.getByRole('button', { name: /Reset to Defaults/i }))
    await waitFor(() => expect(server.lists.alice).toEqual([]))
  })

  it('Reset to Defaults has nothing to remove where approvals are not kept', async () => {
    server.available = false
    await openGeneral({ autoApproveTools: true })
    await act(async () => {})
    fireEvent.click(screen.getByRole('button', { name: /Reset to Defaults/i }))
    expect(server.requests.filter(request => request.startsWith('DELETE'))).toEqual([])
  })

  it('keeps showing a tool whose removal failed, and says so', async () => {
    server.lists.alice = ['docs_search']
    await openGeneral()
    const remove = await screen.findByRole('button', { name: 'Stop always allowing docs_search' })
    server.failing = true
    fireEvent.click(remove)
    expect(await screen.findByRole('alert')).toHaveTextContent(/may still be allowed/)
    expect(shown()).toEqual(['docs_search'])
  })

  it('says when the list could not be loaded, and can try again', async () => {
    server.lists.alice = ['docs_search']
    server.failing = true
    await openGeneral()
    expect(await screen.findByRole('alert')).toHaveTextContent(/could not be loaded/)
    server.failing = false
    fireEvent.click(screen.getByRole('button', { name: 'Reload the list' }))
    await waitFor(() => expect(shown()).toEqual(['docs_search']))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('picks up a tool allowed from a card while it is open', async () => {
    await openGeneral()
    server.lists.alice = ['docs_search']
    act(() => { window.dispatchEvent(new Event(ALWAYS_ALLOW_CHANGED_EVENT)) })
    await waitFor(() => expect(shown()).toEqual(['docs_search']))
  })

  it('a slow load does not put back a tool removed meanwhile', async () => {
    server.lists.alice = ['docs_search', 'web_fetch']
    await openGeneral()
    await waitFor(() => expect(shown()).toHaveLength(2))
    let answerLate
    fetch.mockImplementationOnce(() => new Promise(resolve => { answerLate = resolve }))
    act(() => { window.dispatchEvent(new Event(ALWAYS_ALLOW_CHANGED_EVENT)) })
    fireEvent.click(screen.getByRole('button', { name: 'Stop always allowing docs_search' }))
    await waitFor(() => expect(shown()).toEqual(['web_fetch']))
    await act(async () => {
      answerLate(json({ available: true, tools: [{ tool_name: 'docs_search' }, { tool_name: 'web_fetch' }] }))
    })
    expect(shown()).toEqual(['web_fetch'])
  })
})
