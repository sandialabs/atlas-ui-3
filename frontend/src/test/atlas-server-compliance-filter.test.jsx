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
import { render, screen } from '@testing-library/react'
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

  it('keeps atlas listed at a strict level and drops a server the level excludes', () => {
    renderAt('HIPAA')

    expect(screen.getByText('atlas')).toBeTruthy()
    expect(screen.queryByText('public_only')).toBeNull()
    expect(badgeTexts()).toEqual(['All classifications'])
  })

  it('keeps atlas listed even when the level list is unavailable', () => {
    // Levels failed to load server-side: the flag still says "all" and the
    // client exemption does not depend on the list.
    renderAt('HIPAA', { ...atlasServer, allowed_data_classifications: null })

    expect(screen.getByText('atlas')).toBeTruthy()
    expect(badgeTexts()).toEqual(['All classifications'])
  })

  it('shows both servers with no level selected', () => {
    renderAt(null)

    expect(screen.getByText('atlas')).toBeTruthy()
    expect(screen.getByText('public_only')).toBeTruthy()
    expect(badgeTexts()).toContain('All classifications')
    expect(badgeTexts()).toContain('Public')
  })
})
