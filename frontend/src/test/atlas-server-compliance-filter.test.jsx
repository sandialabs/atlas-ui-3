/**
 * The built-in `atlas` server through the real MarketplaceProvider filter
 * (issue #1261).
 *
 * tools-panel.test.jsx stubs the marketplace, so this pins the production
 * strict-level rule: at any selected level the built-in server stays listed
 * and reads "All classifications", while a server not approved for the level
 * is filtered out.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { BrowserRouter } from 'react-router-dom'
import ToolsPanel from '../components/ToolsPanel'
import { MarketplaceProvider } from '../contexts/MarketplaceContext'
import { useChat } from '../contexts/ChatContext'

vi.mock('../contexts/ChatContext')
vi.mock('../hooks/useServerAuthStatus', () => ({
  useServerAuthStatus: () => ({
    authStatus: {},
    loading: false,
    error: null,
    fetchAuthStatus: vi.fn(),
    uploadToken: vi.fn(),
    removeToken: vi.fn(),
    startOAuth: vi.fn(),
    getServerAuth: vi.fn(() => null)
  })
}))

const LEVELS = [
  { name: 'Public', aliases: [] },
  { name: 'Internal', aliases: [] },
  { name: 'HIPAA', aliases: [] },
]

// The /api/config shape of the built-in server with compliance levels on.
const atlasServer = {
  server: 'atlas',
  description: 'Built-in ATLAS tools',
  tools: ['canvas'],
  tools_detailed: [],
  tool_count: 1,
  all_data_classifications: true,
  compliance_level: null,
  allowed_data_classifications: ['Public', 'Internal', 'HIPAA'],
}
const publicOnly = {
  server: 'public_only',
  description: 'A Public-only server',
  tools: ['lookup'],
  tools_detailed: [],
  tool_count: 1,
  allowed_data_classifications: ['Public'],
}

const renderAt = (complianceLevelFilter, atlas = atlasServer) => {
  const tools = [atlas, publicOnly]
  useChat.mockReturnValue({
    selectedTools: new Set(),
    selectedPrompts: new Set(),
    toggleTool: vi.fn(),
    togglePrompt: vi.fn(),
    addTools: vi.fn(),
    addPrompts: vi.fn(),
    removeTools: vi.fn(),
    removePrompts: vi.fn(),
    clearToolsAndPrompts: vi.fn(),
    complianceLevelFilter,
    complianceLevels: LEVELS,
    tools,
    prompts: [],
    features: { compliance_levels: true }
  })
  return render(
    <BrowserRouter>
      <MarketplaceProvider>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </MarketplaceProvider>
    </BrowserRouter>
  )
}

const badgeTexts = () =>
  screen.queryAllByTestId('server-classification-badge').map(b => b.textContent)

describe('built-in atlas server under the real compliance filter (#1261)', () => {
  beforeEach(() => {
    localStorage.clear()
  })

  it('keeps atlas enabled at a strict level and disables a server the level excludes', () => {
    renderAt('HIPAA')

    // Issue #1333: the excluded server stays listed, disabled, with the
    // reason; the built-in server is exempt and stays usable.
    expect(screen.getByText('atlas')).toBeTruthy()
    expect(screen.getByText('public_only')).toBeTruthy()
    expect(badgeTexts()).toEqual(['All classifications', 'Public'])
    const notices = screen.getAllByTestId('security-level-unavailable')
    expect(notices).toHaveLength(1)
    expect(notices[0].textContent).toBe('Unavailable at the selected security level.')
    expect(screen.getByRole('button', { name: 'lookup' })).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByRole('button', { name: 'canvas' })).not.toHaveAttribute('aria-disabled')
  })

  it('keeps atlas listed even when the level list is unavailable', () => {
    // Levels failed to load server-side: the flag still says "all" and the
    // client exemption does not depend on the list.
    renderAt('HIPAA', { ...atlasServer, allowed_data_classifications: null })

    expect(screen.getByText('atlas')).toBeTruthy()
    expect(badgeTexts()).toContain('All classifications')
    expect(screen.getByRole('button', { name: 'canvas' })).not.toHaveAttribute('aria-disabled')
  })

  it('shows both servers with no level selected', () => {
    renderAt(null)

    expect(screen.getByText('atlas')).toBeTruthy()
    expect(screen.getByText('public_only')).toBeTruthy()
    expect(badgeTexts()).toContain('All classifications')
    expect(badgeTexts()).toContain('Public')
    expect(screen.queryByTestId('security-level-unavailable')).toBeNull()
  })

  it('lists the same servers at every level (issue #1333)', () => {
    const names = () => screen.getAllByRole('heading', { level: 3 }).map(hd => hd.textContent)
    const { unmount } = renderAt(null)
    const unfiltered = names()
    unmount()
    renderAt('HIPAA')
    expect(names()).toEqual(unfiltered)
  })

  it('does not let a restricted tool or its server be turned on', () => {
    renderAt('HIPAA')

    const chip = screen.getByRole('button', { name: 'lookup' })
    expect(chip).toHaveAttribute('title', 'Unavailable at the selected security level.')
    fireEvent.click(chip)
    expect(chip).toHaveAttribute('aria-pressed', 'false')

    const serverButton = screen.getByRole('button', { name: 'Unavailable' })
    expect(serverButton).toHaveAttribute('aria-disabled', 'true')
    fireEvent.click(serverButton)
    expect(chip).toHaveAttribute('aria-pressed', 'false')

    // The exempt built-in server still toggles.
    const canvas = screen.getByRole('button', { name: 'canvas' })
    fireEvent.click(canvas)
    expect(canvas).toHaveAttribute('aria-pressed', 'true')
  })
})
