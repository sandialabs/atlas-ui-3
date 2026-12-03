/**
 * Issue #1262: an MCP server that offers only prompts must show its data
 * classification badge in the Tools and Prompts panel, the same as a server
 * that offers tools. The unified server list used to drop the classification
 * fields when it built a prompt-only row.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import { BrowserRouter } from 'react-router-dom'
import ToolsPanel from '../components/ToolsPanel'
import { useChat } from '../contexts/ChatContext'
import { useMarketplace } from '../contexts/MarketplaceContext'

vi.mock('../contexts/ChatContext')
vi.mock('../contexts/MarketplaceContext')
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

const promptServer = (overrides = {}) => ({
  server: 'prompt_only',
  description: 'prompt_only custom prompts',
  short_description: 'prompt_only custom prompts',
  author: 'Unknown',
  help_email: '',
  prompts: [{ name: 'expert', description: 'Act as an expert' }],
  prompt_count: 1,
  ...overrides
})

const toolServer = (overrides = {}) => ({
  server: 'tool_server',
  description: 'Tool server',
  tools: ['search'],
  tools_detailed: [],
  tool_count: 1,
  ...overrides
})

function renderPanel({ tools = [], prompts = [], complianceEnabled = true } = {}) {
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
    complianceLevelFilter: null,
    tools,
    prompts,
    features: { compliance_levels: complianceEnabled }
  })
  useMarketplace.mockReturnValue({
    getComplianceFilteredTools: vi.fn(() => tools),
    getComplianceFilteredPrompts: vi.fn(() => prompts),
    getFilteredTools: vi.fn(() => tools),
    getFilteredPrompts: vi.fn(() => prompts),
    isComplianceAccessible: vi.fn(() => true),
    complianceLevels: []
  })
  return render(
    <BrowserRouter>
      <ToolsPanel isOpen={true} onClose={vi.fn()} />
    </BrowserRouter>
  )
}

describe('ToolsPanel classification badges for prompt-only servers (issue #1262)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
  })

  it('shows allowed_data_classifications on a prompt-only server', () => {
    renderPanel({
      prompts: [promptServer({ allowed_data_classifications: ['CUI', 'FOUO'] })]
    })

    const header = screen.getByText('prompt_only').parentElement
    expect(within(header).getByText('CUI, FOUO')).toBeTruthy()
  })

  it('shows a legacy compliance_level on a prompt-only server', () => {
    renderPanel({
      prompts: [promptServer({ compliance_level: 'SOC2' })]
    })

    expect(screen.getByText('SOC2')).toBeTruthy()
  })

  it('badges tool-only and prompt-only servers the same way', () => {
    renderPanel({
      tools: [toolServer({ allowed_data_classifications: ['Public'] })],
      prompts: [promptServer({ allowed_data_classifications: ['CUI'] })]
    })

    expect(screen.getByText('Public')).toBeTruthy()
    expect(screen.getByText('CUI')).toBeTruthy()
  })

  it('shows one badge for a server offering both tools and prompts', () => {
    renderPanel({
      tools: [toolServer({ server: 'both', allowed_data_classifications: ['CUI'] })],
      prompts: [promptServer({ server: 'both', allowed_data_classifications: ['CUI'] })]
    })

    expect(screen.getAllByText('both')).toHaveLength(1)
    expect(screen.getAllByText('CUI')).toHaveLength(1)
  })

  it('takes the classification from the prompt payload when the tool entry has none', () => {
    renderPanel({
      tools: [toolServer({ server: 'both' })],
      prompts: [promptServer({ server: 'both', compliance_level: 'SOC2' })]
    })

    expect(screen.getByText('SOC2')).toBeTruthy()
  })

  it('shows no badge for an undeclared prompt-only server', () => {
    renderPanel({ prompts: [promptServer()] })

    const header = screen.getByText('prompt_only').parentElement
    expect(header.querySelector('.bg-blue-600')).toBeNull()
  })

  it('shows no badge when compliance levels are disabled', () => {
    renderPanel({
      prompts: [promptServer({ allowed_data_classifications: ['CUI'] })],
      complianceEnabled: false
    })

    expect(screen.queryByText('CUI')).toBeNull()
  })
})
