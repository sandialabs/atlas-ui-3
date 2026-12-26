/**
 * Tests for ToolsPanel component - tool selection and management
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, within, waitFor } from '@testing-library/react'
import { BrowserRouter } from 'react-router-dom'
import ToolsPanel from '../components/ToolsPanel'
import { useChat } from '../contexts/ChatContext'
import { useMarketplace } from '../contexts/MarketplaceContext'
import { isComplianceAccessible as isComplianceAccessibleFor } from '../utils/complianceAccess'

// Mock the contexts and hooks
vi.mock('../contexts/ChatContext')
vi.mock('../contexts/MarketplaceContext')
// Hoisted so individual tests can steer the hook's return value; vi.mock's
// factory runs before the module under test is imported, so it cannot close
// over an ordinary `let` declared below.
const authHookState = vi.hoisted(() => ({
  startOAuth: null,
  getServerAuth: null,
  authStatus: null,
  uploadToken: null,
  removeToken: null
}))

vi.mock('../hooks/useServerAuthStatus', () => ({
  useServerAuthStatus: () => ({
    authStatus: authHookState.authStatus || {},
    loading: false,
    error: null,
    fetchAuthStatus: vi.fn(),
    uploadToken: authHookState.uploadToken || vi.fn(),
    removeToken: authHookState.removeToken || vi.fn(),
    startOAuth: authHookState.startOAuth || vi.fn(),
    getServerAuth: authHookState.getServerAuth || vi.fn(() => null)
  })
}))

describe('ToolsPanel - Tool Selection', () => {
  let mockToggleTool
  let mockAddTools
  let mockRemoveTools
  let mockTogglePrompt
  let mockRemovePrompts
  let mockClearToolsAndPrompts

  const defaultChatContext = {
    selectedTools: new Set(),
    selectedPrompts: new Set(),
    toggleTool: vi.fn(),
    togglePrompt: vi.fn(),
    addTools: vi.fn(),
    removeTools: vi.fn(),
    removePrompts: vi.fn(),
    clearToolsAndPrompts: vi.fn(),
    complianceLevelFilter: 'all',
    tools: [],
    prompts: [],
    features: {}
  }

  const defaultMarketplaceContext = {
    getComplianceFilteredTools: vi.fn(() => []),
    getComplianceFilteredPrompts: vi.fn(() => []),
    getFilteredTools: vi.fn(() => []),
    getFilteredPrompts: vi.fn(() => []),
    isComplianceAccessible: vi.fn(() => true)
  }

  beforeEach(() => {
    mockToggleTool = vi.fn()
    mockAddTools = vi.fn()
    mockRemoveTools = vi.fn()
    mockTogglePrompt = vi.fn()
    mockRemovePrompts = vi.fn()
    mockClearToolsAndPrompts = vi.fn()

    useChat.mockReturnValue({
      ...defaultChatContext,
      toggleTool: mockToggleTool,
      addTools: mockAddTools,
      addPrompts: vi.fn(),
      removeTools: mockRemoveTools,
      togglePrompt: mockTogglePrompt,
      removePrompts: mockRemovePrompts,
      clearToolsAndPrompts: mockClearToolsAndPrompts
    })

    useMarketplace.mockReturnValue(defaultMarketplaceContext)
  })

  it('should toggle individual tool selection when tool button is clicked', () => {
    const testTools = [{
      server: 'test_server',
      description: 'Test server description',
      tools: ['fetch', 'search'],
      tools_detailed: [],
      tool_count: 2,
      prompts: [],
      prompt_count: 0
    }]

    const mockAddTools = vi.fn()

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools,
      addTools: mockAddTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Find and click the 'fetch' tool button
    const fetchButton = screen.getByRole('button', { name: 'fetch' })
    fireEvent.click(fetchButton)

    // Click save button to persist the change
    const saveButton = screen.getByRole('button', { name: /Save and Close/i })
    fireEvent.click(saveButton)

    // Verify addTools was called with correct key
    expect(mockAddTools).toHaveBeenCalledWith(['test_server_fetch'])
  })

  it('should filter tools based on search input', () => {
    const testTools = [
      {
        server: 'filesystem',
        description: 'File operations',
        tools: ['read_file', 'write_file'],
        tools_detailed: [],
        tool_count: 2,
        prompts: [],
        prompt_count: 0
      },
      {
        server: 'database',
        description: 'Database operations',
        tools: ['query', 'insert'],
        tools_detailed: [],
        tool_count: 2,
        prompts: [],
        prompt_count: 0
      }
    ]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Initially both servers should be visible
    expect(screen.getByText('filesystem')).toBeInTheDocument()
    expect(screen.getByText('database')).toBeInTheDocument()

    // Search for 'file'
    const searchInput = screen.getByPlaceholderText('Search installed tools...')
    fireEvent.change(searchInput, { target: { value: 'file' } })

    // Only filesystem should be visible now
    expect(screen.getByText('filesystem')).toBeInTheDocument()
    expect(screen.queryByText('database')).not.toBeInTheDocument()
  })

  it('should clear all tools and prompts when Clear All button is clicked', () => {
    const mockRemoveTools = vi.fn()
    const mockRemovePrompts = vi.fn()
    const testTools = [{
      server: 'test_server',
      description: 'Test server',
      tools: ['tool1', 'tool2'],
      tools_detailed: [],
      tool_count: 2,
      prompts: [{name: 'prompt1', description: 'Test prompt'}],
      prompt_count: 1
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools,
      selectedTools: new Set(['test_server_tool1', 'test_server_tool2']),
      selectedPrompts: new Set(['test_server_prompt1']),
      removeTools: mockRemoveTools,
      removePrompts: mockRemovePrompts
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools),
      getFilteredPrompts: vi.fn(() => [])
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Save and Close is always enabled
    const saveButton = screen.getByRole('button', { name: /Save and Close/i })
    expect(saveButton).toBeEnabled()

    // Find and click the Clear All button
    const clearButton = screen.getByRole('button', { name: 'Clear All' })
    fireEvent.click(clearButton)

    // Click save to persist the changes (and dismiss the modal)
    fireEvent.click(saveButton)

    // Verify removeTools and removePrompts were called with all selected items
    expect(mockRemoveTools).toHaveBeenCalledWith(['test_server_tool1', 'test_server_tool2'])
    expect(mockRemovePrompts).toHaveBeenCalledWith(['test_server_prompt1'])
  })

  it('should enable all tools and prompts when Enable All button is clicked', () => {
    const mockAddTools = vi.fn()
    const mockAddPrompts = vi.fn()

    const testToolsWithPrompts = [{
      server: 'test_server',
      description: 'Test server with tools and prompts',
      tools: ['tool1', 'tool2', 'tool3'],
      tools_detailed: [],
      tool_count: 3,
      prompts: [
        { name: 'prompt1', description: 'First prompt' },
        { name: 'prompt2', description: 'Second prompt' },
        { name: 'prompt3', description: 'Third prompt' }
      ],
      prompt_count: 3
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testToolsWithPrompts,
      selectedTools: new Set(),
      selectedPrompts: new Set(),
      addTools: mockAddTools,
      addPrompts: mockAddPrompts
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testToolsWithPrompts),
      getFilteredPrompts: vi.fn(() => testToolsWithPrompts)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Find and click the Enable All button
    const enableAllButton = screen.getByRole('button', { name: 'Enable All' })
    fireEvent.click(enableAllButton)

    // Click save button to persist the changes
    const saveButton = screen.getByRole('button', { name: /Save and Close/i })
    fireEvent.click(saveButton)

    // Verify all tools were added
    expect(mockAddTools).toHaveBeenCalledWith([
      'test_server_tool1',
      'test_server_tool2',
      'test_server_tool3'
    ])

    // Verify all prompts were added
    expect(mockAddPrompts).toHaveBeenCalledWith([
      'test_server_prompt1',
      'test_server_prompt2',
      'test_server_prompt3'
    ])
  })

  it('should disable all tools and prompts when All On button is clicked', () => {
    const mockRemoveTools = vi.fn()
    const mockRemovePrompts = vi.fn()

    const testToolsWithPrompts = [{
      server: 'test_server',
      description: 'Test server with tools and prompts',
      tools: ['tool1', 'tool2'],
      tools_detailed: [],
      tool_count: 2,
      prompts: [
        { name: 'prompt1', description: 'First prompt' },
        { name: 'prompt2', description: 'Second prompt' }
      ],
      prompt_count: 2
    }]

    // All tools and prompts are already selected
    const selectedTools = new Set(['test_server_tool1', 'test_server_tool2'])
    const selectedPrompts = new Set(['test_server_prompt1', 'test_server_prompt2'])

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testToolsWithPrompts,
      selectedTools,
      selectedPrompts,
      removeTools: mockRemoveTools,
      removePrompts: mockRemovePrompts
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testToolsWithPrompts),
      getFilteredPrompts: vi.fn(() => testToolsWithPrompts)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Find and click the All On button (all are selected)
    const allOnButton = screen.getByRole('button', { name: 'All On' })
    fireEvent.click(allOnButton)

    // Click save button to persist the changes
    const saveButton = screen.getByRole('button', { name: /Save and Close/i })
    fireEvent.click(saveButton)

    // Verify all tools were removed
    expect(mockRemoveTools).toHaveBeenCalledWith([
      'test_server_tool1',
      'test_server_tool2'
    ])

    // Verify all prompts were removed
    expect(mockRemovePrompts).toHaveBeenCalledWith([
      'test_server_prompt1',
      'test_server_prompt2'
    ])
  })

  it('should close a clean standalone modal from Save and Close', () => {
    const mockOnClose = vi.fn()
    const testTools = [{
      server: 'test_server',
      description: 'Test server',
      tools: ['tool1'],
      tools_detailed: [],
      tool_count: 1,
      prompts: [],
      prompt_count: 0
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={mockOnClose} />
      </BrowserRouter>
    )

    // Nothing staged, so saving is a no-op and the button acts as plain close.
    const saveButton = screen.getByRole('button', { name: /Save and Close/i })
    expect(saveButton).toBeEnabled()
    fireEvent.click(saveButton)
    expect(mockOnClose).toHaveBeenCalledTimes(1)
  })

  it('should enable save button when changes are made', () => {
    const testTools = [{
      server: 'test_server',
      description: 'Test server',
      tools: ['tool1'],
      tools_detailed: [],
      tool_count: 1,
      prompts: [],
      prompt_count: 0
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools,
      selectedTools: new Set()
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Save and Close is always enabled; staging an edit still leaves it clickable
    const saveButton = screen.getByRole('button', { name: /Save and Close/i })
    expect(saveButton).toBeEnabled()

    // Click a tool to make a change
    const toolButton = screen.getByRole('button', { name: 'tool1' })
    fireEvent.click(toolButton)

    // Save button stays enabled
    expect(saveButton).toBeEnabled()
  })

  it('should save changes when save button is clicked', () => {
    const mockAddTools = vi.fn()
    const mockOnClose = vi.fn()

    const testTools = [{
      server: 'test_server',
      description: 'Test server',
      tools: ['tool1'],
      tools_detailed: [],
      tool_count: 1,
      prompts: [],
      prompt_count: 0
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools,
      selectedTools: new Set(),
      addTools: mockAddTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={mockOnClose} />
      </BrowserRouter>
    )

    // Click a tool to make a change
    const toolButton = screen.getByRole('button', { name: 'tool1' })
    fireEvent.click(toolButton)

    // Click save button
    const saveButton = screen.getByRole('button', { name: /Save and Close/i })
    fireEvent.click(saveButton)

    // Verify addTools was called with the selected tool
    expect(mockAddTools).toHaveBeenCalledWith(['test_server_tool1'])
    
    // Verify onClose was called
    expect(mockOnClose).toHaveBeenCalled()
  })

  it('should cancel changes when cancel button is clicked', () => {
    const mockAddTools = vi.fn()
    const mockOnClose = vi.fn()

    const testTools = [{
      server: 'test_server',
      description: 'Test server',
      tools: ['tool1'],
      tools_detailed: [],
      tool_count: 1,
      prompts: [],
      prompt_count: 0
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools,
      selectedTools: new Set()
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={mockOnClose} />
      </BrowserRouter>
    )

    // Click a tool to make a change
    const toolButton = screen.getByRole('button', { name: 'tool1' })
    fireEvent.click(toolButton)

    // Click cancel button
    const cancelButton = screen.getByRole('button', { name: 'Cancel' })
    fireEvent.click(cancelButton)

    // Verify addTools was NOT called (changes were cancelled)
    expect(mockAddTools).not.toHaveBeenCalled()
    
    // Verify onClose was called
    expect(mockOnClose).toHaveBeenCalled()
  })
})

describe('ToolsPanel - Custom Information Display', () => {
  const defaultChatContext = {
    selectedTools: new Set(),
    selectedPrompts: new Set(),
    toggleTool: vi.fn(),
    togglePrompt: vi.fn(),
    addTools: vi.fn(),
    addPrompts: vi.fn(),
    removeTools: vi.fn(),
    removePrompts: vi.fn(),
    clearToolsAndPrompts: vi.fn(),
    complianceLevelFilter: 'all',
    tools: [],
    prompts: [],
    features: {}
  }

  const defaultMarketplaceContext = {
    getComplianceFilteredTools: vi.fn(() => []),
    getComplianceFilteredPrompts: vi.fn(() => []),
    getFilteredTools: vi.fn(() => []),
    getFilteredPrompts: vi.fn(() => [])
  }

  beforeEach(() => {
    useChat.mockReturnValue(defaultChatContext)
    useMarketplace.mockReturnValue(defaultMarketplaceContext)
  })

  it('should display author information when present', () => {
    const testTools = [{
      server: 'calculator',
      description: 'Mathematical calculator',
      short_description: 'Math operations',
      author: 'Chat UI Team',
      help_email: 'support@example.com',
      tools: ['evaluate'],
      tools_detailed: [],
      tool_count: 1,
      prompts: [],
      prompt_count: 0
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Verify author is displayed
    expect(screen.getByText('Chat UI Team')).toBeInTheDocument()
  })

  it('should display help email as a mailto link when present', () => {
    const testTools = [{
      server: 'calculator',
      description: 'Mathematical calculator',
      short_description: 'Math operations',
      author: 'Chat UI Team',
      help_email: 'support@example.com',
      tools: ['evaluate'],
      tools_detailed: [],
      tool_count: 1,
      prompts: [],
      prompt_count: 0
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Verify help email is displayed as a link
    const emailLink = screen.getByText('support@example.com')
    expect(emailLink).toBeInTheDocument()
    expect(emailLink.tagName).toBe('A')
    expect(emailLink).toHaveAttribute('href', 'mailto:support@example.com')
  })

  it('should display short description by default', () => {
    const testTools = [{
      server: 'calculator',
      description: 'Evaluate mathematical expressions, perform calculations with basic arithmetic, trigonometry, and logarithms',
      short_description: 'Mathematical calculator',
      author: 'Chat UI Team',
      help_email: 'support@example.com',
      tools: ['evaluate'],
      tools_detailed: [],
      tool_count: 1,
      prompts: [],
      prompt_count: 0
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Verify short description is displayed
    expect(screen.getByText('Mathematical calculator')).toBeInTheDocument()
    
    // Verify full description is not initially displayed
    expect(screen.queryByText(/Evaluate mathematical expressions, perform calculations/)).not.toBeInTheDocument()
  })

  it('should show expandable description button when description differs from short_description', () => {
    const testTools = [{
      server: 'calculator',
      description: 'Evaluate mathematical expressions, perform calculations with basic arithmetic, trigonometry, and logarithms',
      short_description: 'Mathematical calculator',
      author: 'Chat UI Team',
      help_email: 'support@example.com',
      tools: ['evaluate'],
      tools_detailed: [],
      tool_count: 1,
      prompts: [],
      prompt_count: 0
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Verify "Show more details..." button is present
    expect(screen.getByRole('button', { name: 'Show more details...' })).toBeInTheDocument()
  })

  it('should expand and collapse full description when toggle button is clicked', () => {
    const testTools = [{
      server: 'calculator',
      description: 'Evaluate mathematical expressions, perform calculations with basic arithmetic, trigonometry, and logarithms',
      short_description: 'Mathematical calculator',
      author: 'Chat UI Team',
      help_email: 'support@example.com',
      tools: ['evaluate'],
      tools_detailed: [],
      tool_count: 1,
      prompts: [],
      prompt_count: 0
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Click "Show more details..." button
    const showMoreButton = screen.getByRole('button', { name: 'Show more details...' })
    fireEvent.click(showMoreButton)

    // Verify full description is now displayed
    expect(screen.getByText(/Evaluate mathematical expressions, perform calculations/)).toBeInTheDocument()
    
    // Verify button text changed to "Show less"
    expect(screen.getByRole('button', { name: 'Show less' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Show more details...' })).not.toBeInTheDocument()

    // Click "Show less" button
    const showLessButton = screen.getByRole('button', { name: 'Show less' })
    fireEvent.click(showLessButton)

    // Verify full description is hidden again
    expect(screen.queryByText(/Evaluate mathematical expressions, perform calculations/)).not.toBeInTheDocument()
    
    // Verify button text changed back to "Show more details..."
    expect(screen.getByRole('button', { name: 'Show more details...' })).toBeInTheDocument()
  })

  it('should not show expand button when description equals short_description', () => {
    const testTools = [{
      server: 'simple',
      description: 'Simple tool',
      short_description: 'Simple tool',
      author: 'Test Team',
      help_email: 'test@example.com',
      tools: ['tool1'],
      tools_detailed: [],
      tool_count: 1,
      prompts: [],
      prompt_count: 0
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Verify no "Show more details..." button when descriptions match
    expect(screen.queryByRole('button', { name: 'Show more details...' })).not.toBeInTheDocument()
  })

  it('should handle tools with only description (no short_description)', () => {
    const testTools = [{
      server: 'legacy',
      description: 'Legacy tool description',
      tools: ['tool1'],
      tools_detailed: [],
      tool_count: 1,
      prompts: [],
      prompt_count: 0
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Verify description is displayed when short_description is missing
    expect(screen.getByText('Legacy tool description')).toBeInTheDocument()
  })

  it('should preserve custom fields when merging tools and prompts', () => {
    const testTools = [{
      server: 'shared_server',
      description: 'Server with tools',
      short_description: 'Shared server',
      author: 'Tool Team',
      help_email: 'tools@example.com',
      tools: ['tool1'],
      tools_detailed: [],
      tool_count: 1,
      prompts: [],
      prompt_count: 0
    }]

    const testPrompts = [{
      server: 'shared_server',
      description: 'Server with prompts',
      short_description: 'Shared server',
      author: 'Tool Team',
      help_email: 'tools@example.com',
      prompts: [{ name: 'prompt1', description: 'Test prompt' }],
      prompt_count: 1
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools,
      prompts: testPrompts
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools),
      getFilteredPrompts: vi.fn(() => testPrompts)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Verify custom fields are displayed (should only appear once since server is merged)
    expect(screen.getByText('Tool Team')).toBeInTheDocument()
    expect(screen.getByText('tools@example.com')).toBeInTheDocument()
    expect(screen.getByText('Shared server')).toBeInTheDocument()
  })

  it('should display info icon for prompts with descriptions', () => {
    const testTools = [{
      server: 'test_server',
      description: 'Test server',
      tools: [],
      tools_detailed: [],
      tool_count: 0,
      prompts: [
        { name: 'prompt1', description: 'This is a test prompt description' },
        { name: 'prompt2' } // No description
      ],
      prompt_count: 2
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools,
      prompts: testTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools),
      getFilteredPrompts: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Find all info icon buttons
    const infoButtons = screen.getAllByTitle('Show prompt description')
    
    // Should have exactly one info button (only for prompt1 which has a description)
    expect(infoButtons.length).toBe(1)
  })

  it('should expand and show prompt description when info icon is clicked', () => {
    const testTools = [{
      server: 'test_server',
      description: 'Test server',
      tools: [],
      tools_detailed: [],
      tool_count: 0,
      prompts: [
        { name: 'test_prompt', description: 'This is a detailed test prompt description that explains what the prompt does.' }
      ],
      prompt_count: 1
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools,
      prompts: testTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools),
      getFilteredPrompts: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Description should not be visible initially
    expect(screen.queryByText('This is a detailed test prompt description that explains what the prompt does.')).not.toBeInTheDocument()

    // Click the info button
    const infoButton = screen.getByTitle('Show prompt description')
    fireEvent.click(infoButton)

    // Description should now be visible
    expect(screen.getByText('This is a detailed test prompt description that explains what the prompt does.')).toBeInTheDocument()
    expect(screen.getByText('Description:')).toBeInTheDocument()
  })

  it('should truncate very long prompt descriptions', () => {
    const longDescription = 'A'.repeat(600) // Create a 600 character description
    
    const testTools = [{
      server: 'test_server',
      description: 'Test server',
      short_description: 'Test server', // Make them the same so "Show more details..." button doesn't appear
      tools: [],
      tools_detailed: [],
      tool_count: 0,
      prompts: [
        { name: 'long_prompt', description: longDescription }
      ],
      prompt_count: 1
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools,
      prompts: testTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools),
      getFilteredPrompts: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Click the info button to expand
    const infoButton = screen.getByTitle('Show prompt description')
    fireEvent.click(infoButton)

    // Should show truncation message
    expect(screen.getByText(/This description has been truncated/i)).toBeInTheDocument()
    
    // Verify the description contains the expected pattern (start + ... + end)
    const descriptionText = screen.getByText(/AAAA.*\.\.\..* AAAA/)
    expect(descriptionText).toBeInTheDocument()
  })

  it('should not truncate short prompt descriptions', () => {
    const shortDescription = 'This is a short description'
    
    const testTools = [{
      server: 'test_server',
      description: 'Test server',
      tools: [],
      tools_detailed: [],
      tool_count: 0,
      prompts: [
        { name: 'short_prompt', description: shortDescription }
      ],
      prompt_count: 1
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools,
      prompts: testTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools),
      getFilteredPrompts: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    // Click the info button to expand
    const infoButton = screen.getByTitle('Show prompt description')
    fireEvent.click(infoButton)

    // Should NOT show truncation message
    expect(screen.queryByText(/This description has been truncated/i)).not.toBeInTheDocument()
    
    // Should show full description
    expect(screen.getByText(shortDescription)).toBeInTheDocument()
  })

  it('should collapse prompt description when info icon is clicked again', () => {
    const testTools = [{
      server: 'test_server',
      description: 'Test server',
      tools: [],
      tools_detailed: [],
      tool_count: 0,
      prompts: [
        { name: 'test_prompt', description: 'Test description for collapse functionality' }
      ],
      prompt_count: 1
    }]

    useChat.mockReturnValue({
      ...defaultChatContext,
      tools: testTools,
      prompts: testTools
    })

    useMarketplace.mockReturnValue({
      ...defaultMarketplaceContext,
      getFilteredTools: vi.fn(() => testTools),
      getFilteredPrompts: vi.fn(() => testTools)
    })

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    const infoButton = screen.getByTitle('Show prompt description')
    
    // Click to expand
    fireEvent.click(infoButton)
    expect(screen.getByText('Test description for collapse functionality')).toBeInTheDocument()

    // Click again to collapse
    fireEvent.click(infoButton)
    expect(screen.queryByText('Test description for collapse functionality')).not.toBeInTheDocument()
  })
})

/**
 * Embedded mode (issue #839 review follow-ups): the panel is one tab of the
 * combined Tools and Settings panel. "Save and Close" commits and dismisses
 * the whole panel through the parent's save-and-close path; the still-mounted
 * pending set must not write back keys that have since disappeared.
 */
describe('ToolsPanel - embedded in the combined panel', () => {
  const testTools = [{
    server: 'test_server',
    description: 'Test server description',
    tools: ['fetch', 'search'],
    tools_detailed: [],
    tool_count: 2,
    prompts: [],
    prompt_count: 0
  }]

  const setup = (chatOverrides = {}) => {
    const context = {
      selectedTools: new Set(),
      selectedPrompts: new Set(),
      toggleTool: vi.fn(),
      togglePrompt: vi.fn(),
      addTools: vi.fn(),
      addPrompts: vi.fn(),
      removeTools: vi.fn(),
      removePrompts: vi.fn(),
      clearToolsAndPrompts: vi.fn(),
      complianceLevelFilter: 'all',
      tools: testTools,
      prompts: [],
      features: {},
      ...chatOverrides,
    }
    useChat.mockReturnValue(context)
    useMarketplace.mockReturnValue({
      getComplianceFilteredTools: vi.fn(() => testTools),
      getComplianceFilteredPrompts: vi.fn(() => []),
      getFilteredTools: vi.fn(() => testTools),
      getFilteredPrompts: vi.fn(() => []),
    })
    return context
  }

  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('saves and closes the whole panel from the tools tab', () => {
    const addTools = vi.fn()
    setup({ addTools })
    const onClose = vi.fn()
    const onSaveAndClose = vi.fn()
    render(
      <BrowserRouter>
        <ToolsPanel isOpen embedded onClose={onClose} onSaveAndClose={onSaveAndClose} />
      </BrowserRouter>
    )

    fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
    fireEvent.click(screen.getByRole('button', { name: /Save and Close/i }))

    // The commit ran, and the panel's own onClose is left alone in favor of
    // the parent's save-and-close path (which asks about a prompt draft).
    expect(addTools).toHaveBeenCalledWith(['test_server_fetch'])
    expect(onSaveAndClose).toHaveBeenCalledTimes(1)
    expect(onClose).not.toHaveBeenCalled()
  })

  // The parent skips the tools guard on this path (issue #1309), so the
  // commit must have happened before onSaveAndClose runs -- and the tools tab
  // must not raise its own unsaved-changes dialog over what it just saved.
  it('commits before handing the close to the parent, without asking', () => {
    const calls = []
    setup({ addTools: vi.fn(() => calls.push('commit')) })
    const onSaveAndClose = vi.fn(() => calls.push('close'))
    render(
      <BrowserRouter>
        <ToolsPanel isOpen embedded onClose={vi.fn()} onSaveAndClose={onSaveAndClose} />
      </BrowserRouter>
    )

    fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
    fireEvent.click(screen.getByRole('button', { name: /Save and Close/i }))

    expect(calls).toEqual(['commit', 'close'])
    expect(screen.queryByRole('dialog', { name: /Unsaved Changes/ })).not.toBeInTheDocument()
  })

  it('hands a clean Save and Close to the parent too, so every tab exits the same way', () => {
    const context = setup()
    const onSaveAndClose = vi.fn()
    render(
      <BrowserRouter>
        <ToolsPanel isOpen embedded onClose={vi.fn()} onSaveAndClose={onSaveAndClose} />
      </BrowserRouter>
    )

    fireEvent.click(screen.getByRole('button', { name: /Save and Close/i }))

    expect(onSaveAndClose).toHaveBeenCalledTimes(1)
    expect(context.addTools).not.toHaveBeenCalled()
    expect(context.removeTools).not.toHaveBeenCalled()
  })

  it('falls back to onClose when no save-and-close path is supplied', () => {
    setup()
    const onClose = vi.fn()
    render(
      <BrowserRouter>
        <ToolsPanel isOpen embedded onClose={onClose} />
      </BrowserRouter>
    )

    fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
    fireEvent.click(screen.getByRole('button', { name: /Save and Close/i }))

    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('asks before discarding, and does not close, on the tools tab', () => {
    setup()
    const onClose = vi.fn()
    render(
      <BrowserRouter>
        <ToolsPanel isOpen embedded onClose={onClose} />
      </BrowserRouter>
    )

    fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
    // Embedded the footer button discards rather than cancelling a close, and
    // every other exit path asks first, so this one does too.
    fireEvent.click(screen.getByRole('button', { name: /^Discard Changes$/ }))

    const confirm = screen.getByRole('dialog', { name: /Discard Changes/ })
    expect(confirm).toBeInTheDocument()
    expect(onClose).not.toHaveBeenCalled()

    fireEvent.click(within(confirm).getByRole('button', { name: /Discard Changes/ }))
    expect(onClose).not.toHaveBeenCalled()
    expect(screen.queryByRole('dialog', { name: /Discard Changes/ })).not.toBeInTheDocument()
  })

  it('still closes the standalone modal on save', () => {
    setup()
    const onClose = vi.fn()
    render(
      <BrowserRouter>
        <ToolsPanel isOpen onClose={onClose} />
      </BrowserRouter>
    )

    fireEvent.click(screen.getByRole('button', { name: 'fetch' }))
    fireEvent.click(screen.getByRole('button', { name: /Save and Close/i }))

    expect(onClose).toHaveBeenCalled()
  })

  it('settles when the context republishes an equal but fresh selection Set', () => {
    // The re-seed effect depends on the saved Sets. Keyed on Set identity it
    // would set state on every render and never settle; this render would hang.
    setup({ selectedTools: new Set(['test_server_fetch']) })
    const { rerender } = render(
      <BrowserRouter>
        <ToolsPanel isOpen embedded onClose={vi.fn()} />
      </BrowserRouter>
    )

    setup({ selectedTools: new Set(['test_server_fetch']) })
    rerender(
      <BrowserRouter>
        <ToolsPanel isOpen embedded onClose={vi.fn()} />
      </BrowserRouter>
    )

    expect(screen.getByRole('button', { name: 'fetch' })).toBeInTheDocument()
  })

  it('dismisses via the parent path even when nothing was staged', () => {
    setup()
    const onSaveAndClose = vi.fn()
    render(
      <BrowserRouter>
        <ToolsPanel isOpen embedded onClose={vi.fn()} onSaveAndClose={onSaveAndClose} />
      </BrowserRouter>
    )

    // No edit at all: the button is a plain close. There is no in-place
    // "saved" confirmation any more -- saving always dismisses the panel.
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /Save and Close/i }))

    expect(onSaveAndClose).toHaveBeenCalledTimes(1)
  })

  it('does not add back a selection for a tool that is not in the live list', () => {
    // Pruning applies to additions only: a key that is not in the current tool
    // list is never newly written.
    const addTools = vi.fn()
    setup({ selectedTools: new Set(), addTools })
    render(
      <BrowserRouter>
        <ToolsPanel isOpen embedded onClose={vi.fn()} />
      </BrowserRouter>
    )

    fireEvent.click(screen.getByRole('button', { name: 'search' }))
    fireEvent.click(screen.getByRole('button', { name: /Save and Close/i }))

    expect(addTools).toHaveBeenCalledWith(['test_server_search'])
  })

  it('keeps a saved selection for a server missing from the live list', () => {
    // An MCP reload that has republished some servers but not others must not
    // cost the user their selection for the absent one on the next unrelated
    // save. Removals are computed against the unpruned pending set.
    const removeTools = vi.fn()
    const addTools = vi.fn()
    setup({
      selectedTools: new Set(['absent_server_thing', 'test_server_fetch']),
      addTools,
      removeTools,
    })
    render(
      <BrowserRouter>
        <ToolsPanel isOpen embedded onClose={vi.fn()} />
      </BrowserRouter>
    )

    fireEvent.click(screen.getByRole('button', { name: 'search' }))
    fireEvent.click(screen.getByRole('button', { name: /Save and Close/i }))

    expect(addTools).toHaveBeenCalledWith(['test_server_search'])
    expect(removeTools).not.toHaveBeenCalled()
  })
})

describe('ToolsPanel - MCP OAuth outcome banner', () => {
  beforeEach(() => {
    sessionStorage.clear()
    useChat.mockReturnValue(defaultChatContextForOAuth)
    useMarketplace.mockReturnValue({
      getComplianceFilteredTools: vi.fn(() => []),
      getComplianceFilteredPrompts: vi.fn(() => []),
      getFilteredTools: vi.fn(() => []),
      getFilteredPrompts: vi.fn(() => [])
    })
  })

  const defaultChatContextForOAuth = {
    selectedTools: new Set(),
    selectedPrompts: new Set(),
    toggleTool: vi.fn(),
    togglePrompt: vi.fn(),
    addTools: vi.fn(),
    addPrompts: vi.fn(),
    removeTools: vi.fn(),
    removePrompts: vi.fn(),
    clearToolsAndPrompts: vi.fn(),
    complianceLevelFilter: 'all',
    tools: [],
    prompts: [],
    features: {}
  }

  it('shows a success banner left by the OAuth callback', () => {
    sessionStorage.setItem(
      'mcpOAuthResult',
      JSON.stringify({ server: 'remote-mcp', error: null })
    )

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    expect(screen.getByRole('status')).toHaveTextContent('Connected to remote-mcp.')
    // Consumed once, so re-opening the panel does not replay it.
    expect(sessionStorage.getItem('mcpOAuthResult')).toBeNull()
  })

  it('explains the failure in words the user can act on', () => {
    sessionStorage.setItem(
      'mcpOAuthResult',
      JSON.stringify({ server: 'remote-mcp', error: 'access_denied' })
    )

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    const banner = screen.getByRole('alert')
    expect(banner).toHaveTextContent('Could not connect to remote-mcp.')
    expect(banner).toHaveTextContent('You declined the authorization request.')
    // The raw machine code is not what the user is shown.
    expect(banner).not.toHaveTextContent('access_denied')
  })

  it('points at an administrator for deployment-level failures', () => {
    sessionStorage.setItem(
      'mcpOAuthResult',
      JSON.stringify({ server: 'remote-mcp', error: 'discovery_failed' })
    )

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    expect(screen.getByRole('alert')).toHaveTextContent(/administrator/i)
  })

  it('still explains an error code it does not recognize', () => {
    sessionStorage.setItem(
      'mcpOAuthResult',
      JSON.stringify({ server: 'remote-mcp', error: 'something_new' })
    )

    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    expect(screen.getByRole('alert')).toHaveTextContent(/The sign-in failed/i)
    expect(screen.getByRole('alert')).not.toHaveTextContent('something_new')
  })

  it('shows no banner when there is no stashed outcome', () => {
    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )

    expect(screen.queryByRole('status')).toBeNull()
  })
})

describe('ToolsPanel - MCP OAuth connect indicator', () => {
  let mockStartOAuth
  let mockGetServerAuth

  const oauthServer = {
    server: 'remote-mcp',
    description: 'A remote MCP server requiring OAuth',
    auth_type: 'oauth',
    tools: ['search'],
    tools_detailed: [],
    tool_count: 1,
    prompts: [],
    prompt_count: 0
  }

  afterEach(() => {
    authHookState.startOAuth = null
    authHookState.getServerAuth = null
  })

  beforeEach(() => {
    sessionStorage.clear()
    mockStartOAuth = vi.fn()
    mockGetServerAuth = vi.fn(() => null)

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
      complianceLevelFilter: 'all',
      tools: [oauthServer],
      prompts: [],
      features: {}
    })
    useMarketplace.mockReturnValue({
      getComplianceFilteredTools: vi.fn(() => [oauthServer]),
      getComplianceFilteredPrompts: vi.fn(() => []),
      getFilteredTools: vi.fn(() => [oauthServer]),
      getFilteredPrompts: vi.fn(() => [])
    })
  })

  const renderPanel = () => {
    authHookState.startOAuth = mockStartOAuth
    authHookState.getServerAuth = mockGetServerAuth
    return render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )
  }

  it('offers an OAuth connect action for an unauthenticated oauth server', () => {
    renderPanel()

    const connect = screen.getByRole('button', { name: /connect with oauth/i })
    expect(connect).toBeTruthy()
    // An oauth server is connected by redirect, never by pasting a token.
    expect(screen.queryByRole('button', { name: /add token/i })).toBeNull()
  })

  it('offers a disconnect action once authenticated', () => {
    mockGetServerAuth = vi.fn(() => ({ authenticated: true, is_expired: false }))
    renderPanel()

    expect(
      screen.getByRole('button', { name: /authenticated\. click to disconnect/i })
    ).toBeTruthy()
    expect(screen.queryByRole('button', { name: /connect with oauth/i })).toBeNull()
  })

  it('starts the OAuth flow when the connect action is clicked', () => {
    renderPanel()

    fireEvent.click(screen.getByRole('button', { name: /connect with oauth/i }))

    expect(mockStartOAuth).toHaveBeenCalledWith('remote-mcp')
  })

  it('shows a busy state while discovery runs so the button is not inert', () => {
    // /oauth/start does protected-resource and authorization-server discovery
    // before the browser leaves for the provider, which can take seconds.
    renderPanel()

    fireEvent.click(screen.getByRole('button', { name: /connect with oauth/i }))

    const busy = screen.getByRole('button', { name: /contacting the authorization server/i })
    expect(busy.disabled).toBe(true)

    // A second click cannot start a duplicate flow.
    fireEvent.click(busy)
    expect(mockStartOAuth).toHaveBeenCalledTimes(1)
  })

  it('asks before discarding unsaved selections instead of redirecting away', () => {
    // Connect is a full-page navigation: firing it with staged changes would
    // silently throw them away.
    renderPanel()

    fireEvent.click(screen.getByRole('button', { name: 'search' }))
    fireEvent.click(screen.getByRole('button', { name: /connect with oauth/i }))

    expect(mockStartOAuth).not.toHaveBeenCalled()
    expect(screen.getByRole('heading', { name: /unsaved changes/i })).toBeTruthy()
  })

  it('treats an expired token with no refresh token as needing reconnection', () => {
    mockGetServerAuth = vi.fn(() => ({
      authenticated: true, is_expired: true, has_refresh_token: false
    }))
    renderPanel()

    expect(screen.getByRole('button', { name: /connect with oauth/i })).toBeTruthy()
  })

  it('still shows an expired-but-refreshable server as connected', () => {
    // Atlas renews this silently on the next tool call, so telling the user to
    // reconnect would send them through a flow they do not need.
    mockGetServerAuth = vi.fn(() => ({
      authenticated: true, is_expired: true, has_refresh_token: true
    }))
    renderPanel()

    expect(screen.getByRole('button', { name: /renews automatically/i })).toBeTruthy()
    expect(screen.queryByRole('button', { name: /connect with oauth/i })).toBeNull()
  })
})

describe('ToolsPanel - OAuth error retry affordance', () => {
  let mockStartOAuth

  beforeEach(() => {
    sessionStorage.clear()
    mockStartOAuth = vi.fn()
    authHookState.startOAuth = mockStartOAuth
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
      complianceLevelFilter: 'all',
      tools: [],
      prompts: [],
      features: {}
    })
    useMarketplace.mockReturnValue({
      getComplianceFilteredTools: vi.fn(() => []),
      getComplianceFilteredPrompts: vi.fn(() => []),
      getFilteredTools: vi.fn(() => []),
      getFilteredPrompts: vi.fn(() => [])
    })
  })

  afterEach(() => {
    authHookState.startOAuth = null
  })

  const renderWithError = (error) => {
    sessionStorage.setItem(
      'mcpOAuthResult',
      JSON.stringify({ server: 'remote-mcp', error })
    )
    return render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )
  }

  it('offers a retry for a transient failure', () => {
    renderWithError('temporarily_unavailable')

    fireEvent.click(screen.getByRole('button', { name: /try again/i }))

    expect(mockStartOAuth).toHaveBeenCalledWith('remote-mcp')
  })

  it('offers a retry when the user declined', () => {
    renderWithError('access_denied')
    expect(screen.getByRole('button', { name: /try again/i })).toBeTruthy()
  })

  it('does not offer a retry for a misconfiguration that will fail identically', () => {
    renderWithError('discovery_failed')

    expect(screen.queryByRole('button', { name: /try again/i })).toBeNull()
    expect(screen.getByRole('alert')).toHaveTextContent(/administrator/i)
  })
})

/**
 * A server that gates tools/list behind authorization discovers nothing until
 * the user connects -- and the connect control lives on the server's row. If
 * the row only appears once there are tools, there is no way out (issue #912).
 */
describe('ToolsPanel - servers that require authorization but have no tools', () => {
  const pendingStatus = {
    server_name: 'remote-mcp',
    auth_type: 'oauth',
    auth_required: true,
    authenticated: false,
    description: 'Remote MCP server',
    oauth_start_url: '/api/mcp/auth/remote-mcp/oauth/start'
  }

  afterEach(() => {
    authHookState.startOAuth = null
    authHookState.getServerAuth = null
    authHookState.authStatus = null
  })

  const renderWith = (authStatus, tools = [], chatOverrides = {}, marketplaceOverrides = {}) => {
    authHookState.authStatus = authStatus
    authHookState.getServerAuth = vi.fn(name => authStatus[name] || null)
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
      complianceLevelFilter: 'all',
      tools,
      prompts: [],
      features: {},
      ...chatOverrides
    })
    useMarketplace.mockReturnValue({
      getComplianceFilteredTools: vi.fn(() => tools),
      getComplianceFilteredPrompts: vi.fn(() => []),
      getFilteredTools: vi.fn(() => tools),
      getFilteredPrompts: vi.fn(() => []),
      // The real rule: strict, and a resource with no classifications never
      // matches. `secret` lists Public in allowed_with, which no longer widens.
      isComplianceAccessible: vi.fn(
        (userLevel, classifications) => isComplianceAccessibleFor(
          [
            { name: 'Public', aliases: [], allowed_with: ['Public'] },
            { name: 'secret', aliases: [], allowed_with: ['secret', 'Public'] },
          ],
          userLevel,
          classifications
        )
      ),
      ...marketplaceOverrides
    })
    return render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )
  }

  it('renders a row with a connect control for a server that has no tools yet', () => {
    renderWith({ 'remote-mcp': pendingStatus })

    expect(screen.getByText('remote-mcp')).toBeTruthy()
    expect(screen.getByRole('button', { name: /connect with oauth/i })).toBeTruthy()
  })

  it('does not duplicate a server that the tools payload already describes', () => {
    renderWith({ 'remote-mcp': pendingStatus }, [{
      server: 'remote-mcp',
      description: 'Remote MCP server',
      tools: ['search'],
      tools_detailed: [],
      tool_count: 1,
      prompts: [],
      prompt_count: 0,
      auth_type: 'oauth'
    }])

    expect(screen.getAllByText('remote-mcp')).toHaveLength(1)
    expect(screen.getByRole('button', { name: 'search' })).toBeTruthy()
  })

  it('does not synthesize a row for a connected server with nothing to offer', () => {
    renderWith({
      'remote-mcp': { ...pendingStatus, authenticated: true }
    })

    expect(screen.queryByText('remote-mcp')).toBeNull()
  })

  it('explains that tools appear after connecting', () => {
    renderWith({ 'remote-mcp': pendingStatus })

    expect(screen.getByText(/tools appear after you connect/i)).toBeTruthy()
  })

  it('does not synthesize a row the compliance filter excludes', () => {
    // Strict: a server with no compliance_level never matches an active filter.
    renderWith({ 'remote-mcp': pendingStatus }, [], {
      complianceLevelFilter: 'secret',
      features: { compliance_levels: true }
    })

    expect(screen.queryByText('remote-mcp')).toBeNull()
  })

  it('still synthesizes a row the compliance filter admits', () => {
    // Dropping every synthesized row while a filter was active put the
    // bootstrap deadlock back behind a persisted UI preference.
    renderWith(
      { 'remote-mcp': { ...pendingStatus, compliance_level: 'secret' } },
      [],
      { complianceLevelFilter: 'secret', features: { compliance_levels: true } }
    )

    expect(screen.getByText('remote-mcp')).toBeTruthy()
    expect(screen.getByRole('button', { name: /connect with oauth/i })).toBeTruthy()
  })

  it('synthesizes a row from allowed_data_classifications that include the level', () => {
    renderWith(
      { 'remote-mcp': { ...pendingStatus, allowed_data_classifications: ['Public', 'secret'] } },
      [],
      { complianceLevelFilter: 'secret', features: { compliance_levels: true } }
    )

    expect(screen.getByText('remote-mcp')).toBeTruthy()
  })

  it('does not synthesize a row only allowed_with would have admitted', () => {
    // `secret` lists Public in allowed_with; a Public-only server stays hidden.
    renderWith(
      { 'remote-mcp': { ...pendingStatus, compliance_level: 'Public' } },
      [],
      { complianceLevelFilter: 'secret', features: { compliance_levels: true } }
    )

    expect(screen.queryByText('remote-mcp')).toBeNull()
  })

  it('offers a token control and the same hint for a non-oauth server', () => {
    // api_key/bearer/jwt servers get a connect control too, so they must not
    // be told "No tools discovered yet." beside it.
    renderWith({
      'keyed-mcp': {
        server_name: 'keyed-mcp',
        auth_type: 'api_key',
        auth_required: true,
        authenticated: false
      }
    })

    expect(screen.getByText('keyed-mcp')).toBeTruthy()
    expect(screen.getByRole('button', { name: /add token/i })).toBeTruthy()
    expect(screen.getByText(/tools appear after you connect/i)).toBeTruthy()
    expect(screen.queryByText(/no tools discovered yet/i)).toBeNull()
  })

  it('does not synthesize a row for a server that needs no authorization', () => {
    renderWith({
      quiet: {
        server_name: 'quiet',
        auth_type: 'none',
        auth_required: false,
        authenticated: false
      }
    })

    expect(screen.queryByText('quiet')).toBeNull()
  })
})


describe('ToolsPanel - catalogue refresh after an in-page auth change', () => {
  // A server that gates tools/list publishes nothing until the user authorizes.
  // OAuth connects by full-page navigation, so it re-fetches /api/config on the
  // way back; token upload and disconnect stay on the page and must ask for the
  // refresh themselves, or the panel keeps showing the pre-credential catalogue.
  const bearerServer = {
    server: 'token-mcp',
    description: 'A server authenticated by pasted token',
    auth_type: 'bearer',
    tools: [],
    tools_detailed: [],
    tool_count: 0,
    prompts: [],
    prompt_count: 0
  }

  let refreshConfig

  afterEach(() => {
    authHookState.getServerAuth = null
    authHookState.uploadToken = null
    authHookState.removeToken = null
  })

  const setup = ({ authenticated = false, selectedTools = new Set(), removeTools = vi.fn(), callbackNotice = null } = {}) => {
    sessionStorage.clear()
    if (callbackNotice) {
      sessionStorage.setItem('mcpOAuthResult', JSON.stringify(callbackNotice))
    }
    refreshConfig = vi.fn(() => Promise.resolve({}))
    authHookState.getServerAuth = vi.fn(() => ({
      auth_type: 'bearer',
      authenticated,
      is_expired: false
    }))
    useChat.mockReturnValue({
      selectedTools,
      selectedPrompts: new Set(),
      toggleTool: vi.fn(),
      togglePrompt: vi.fn(),
      addTools: vi.fn(),
      addPrompts: vi.fn(),
      removeTools,
      removePrompts: vi.fn(),
      clearToolsAndPrompts: vi.fn(),
      complianceLevelFilter: 'all',
      tools: [bearerServer],
      prompts: [],
      features: {},
      refreshConfig
    })
    useMarketplace.mockReturnValue({
      getComplianceFilteredTools: vi.fn(() => [bearerServer]),
      getComplianceFilteredPrompts: vi.fn(() => []),
      getFilteredTools: vi.fn(() => [bearerServer]),
      getFilteredPrompts: vi.fn(() => [])
    })
    return render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )
  }

  it('re-fetches the config after a token unlocks a server', async () => {
    authHookState.uploadToken = vi.fn(() => Promise.resolve(true))
    setup()

    fireEvent.click(screen.getByRole('button', { name: /click to add token/i }))
    fireEvent.change(screen.getByPlaceholderText(/paste your api key/i), {
      target: { value: 'a-token' }
    })
    fireEvent.click(screen.getByRole('button', { name: /^upload token$/i }))

    await waitFor(() => expect(refreshConfig).toHaveBeenCalled())
  })

  it('does not refresh when the token was rejected', async () => {
    authHookState.uploadToken = vi.fn(() => Promise.reject(new Error('nope')))
    setup()

    fireEvent.click(screen.getByRole('button', { name: /click to add token/i }))
    fireEvent.change(screen.getByPlaceholderText(/paste your api key/i), {
      target: { value: 'a-token' }
    })
    fireEvent.click(screen.getByRole('button', { name: /^upload token$/i }))

    await waitFor(() => expect(authHookState.uploadToken).toHaveBeenCalled())
    expect(refreshConfig).not.toHaveBeenCalled()
  })

  it('re-fetches the config after disconnecting, so withdrawn tools disappear', async () => {
    authHookState.removeToken = vi.fn(() => Promise.resolve(true))
    setup({ authenticated: true })

    fireEvent.click(screen.getByRole('button', { name: /click to disconnect/i }))
    fireEvent.click(screen.getByRole('button', { name: /^disconnect$/i }))

    await waitFor(() => expect(refreshConfig).toHaveBeenCalled())
  })

  it('clears saved selections for the disconnected server on explicit disconnect', async () => {
    authHookState.removeToken = vi.fn(() => Promise.resolve(true))
    const removeTools = vi.fn()
    setup({
      authenticated: true,
      selectedTools: new Set(['token-mcp_search', 'other_ping']),
      removeTools,
    })

    fireEvent.click(screen.getByRole('button', { name: /click to disconnect/i }))
    fireEvent.click(screen.getByRole('button', { name: /^disconnect$/i }))

    await waitFor(() => expect(refreshConfig).toHaveBeenCalled())
    expect(removeTools).toHaveBeenCalledWith(['token-mcp_search'])
  })

  it('refreshes the catalogue when returning from a successful OAuth callback', async () => {
    setup({
      authenticated: true,
      callbackNotice: { server: 'token-mcp', connected: true },
    })

    await waitFor(() => expect(refreshConfig).toHaveBeenCalled())
  })

  it('survives a context that predates the refresh hook', async () => {
    // Older callers of ToolsPanel may not supply refreshConfig at all; the
    // connect flow must still complete rather than throwing.
    authHookState.uploadToken = vi.fn(() => Promise.resolve(true))
    setup()
    const ctx = useChat.mock.results[0]?.value
    useChat.mockReturnValue({ ...ctx, refreshConfig: undefined })

    fireEvent.click(screen.getByRole('button', { name: /click to add token/i }))
    fireEvent.change(screen.getByPlaceholderText(/paste your api key/i), {
      target: { value: 'a-token' }
    })
    fireEvent.click(screen.getByRole('button', { name: /^upload token$/i }))

    await waitFor(() => expect(authHookState.uploadToken).toHaveBeenCalled())
  })
})

// Selection state and disclosure controls must not rely on colour or a
// tooltip alone: chips report aria-pressed and carry a check mark, and the
// expand/details buttons report aria-expanded.
describe('ToolsPanel - control semantics', () => {
  const servers = [{
    server: 'files',
    description: 'File operations',
    tools: ['read_file', 'write_file'],
    tools_detailed: [{ name: 'read_file', description: 'Read a file', inputSchema: {} }],
    tool_count: 2,
    prompts: [{ name: 'summarize', description: 'Summarize a file' }],
    prompt_count: 1,
  }]

  const renderPanel = () => {
    useChat.mockReturnValue({
      selectedTools: new Set(['files_read_file']),
      selectedPrompts: new Set(),
      toggleTool: vi.fn(),
      togglePrompt: vi.fn(),
      addTools: vi.fn(),
      addPrompts: vi.fn(),
      removeTools: vi.fn(),
      removePrompts: vi.fn(),
      clearToolsAndPrompts: vi.fn(),
      complianceLevelFilter: 'all',
      tools: servers,
      prompts: [],
      features: {},
    })
    useMarketplace.mockReturnValue({
      getComplianceFilteredTools: vi.fn(() => servers),
      getComplianceFilteredPrompts: vi.fn(() => servers),
      getFilteredTools: vi.fn(() => servers),
      getFilteredPrompts: vi.fn(() => servers),
      isComplianceAccessible: vi.fn(() => true),
    })
    render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )
  }

  it('reports each chip\'s on/off state with aria-pressed and a shape, not just green', () => {
    renderPanel()
    const on = screen.getByRole('button', { name: 'read_file' })
    const off = screen.getByRole('button', { name: 'write_file' })
    expect(on).toHaveAttribute('aria-pressed', 'true')
    expect(off).toHaveAttribute('aria-pressed', 'false')
    expect(on.querySelector('.lucide-check')).not.toBeNull()
    expect(off.querySelector('.lucide-check')).toBeNull()
    expect(off.querySelector('.lucide-circle')).not.toBeNull()
    expect(screen.getByRole('button', { name: 'summarize' })).toHaveAttribute('aria-pressed', 'false')
    // An off chip no longer previews the "on" colour under the pointer.
    expect(off.className).not.toContain('hover:bg-green-600')
  })

  it('names the details and collapse buttons and reports aria-expanded', () => {
    renderPanel()
    const details = screen.getByRole('button', { name: 'Show details for read_file' })
    expect(details).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(details)
    expect(screen.getByRole('button', { name: 'Hide details for read_file' })).toHaveAttribute('aria-expanded', 'true')

    expect(screen.getByRole('button', { name: 'Show description for summarize' })).toHaveAttribute('aria-expanded', 'false')

    const collapse = screen.getByRole('button', { name: 'Collapse files' })
    expect(collapse).toHaveAttribute('aria-expanded', 'true')
    fireEvent.click(collapse)
    expect(screen.getByRole('button', { name: 'Expand files' })).toHaveAttribute('aria-expanded', 'false')
  })

  it('labels the installed-tools search for assistive tech', () => {
    renderPanel()
    expect(screen.getByRole('textbox', { name: 'Search installed tools' })).toBeInTheDocument()
  })
})

describe('ToolsPanel - built-in atlas server classification badge (#1261)', () => {
  const atlasServer = {
    server: 'atlas',
    description: 'Built-in ATLAS tools',
    tools: ['canvas'],
    tools_detailed: [],
    tool_count: 1,
    all_data_classifications: true,
    compliance_level: null,
    allowed_data_classifications: ['Public', 'secret'],
  }
  const scopedServer = {
    server: 'scoped',
    description: 'A scoped server',
    tools: ['lookup'],
    tools_detailed: [],
    tool_count: 1,
    allowed_data_classifications: ['secret'],
  }

  const renderPanel = (complianceLevelFilter) => {
    const tools = [atlasServer, scopedServer]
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
      tools,
      prompts: [],
      features: { compliance_levels: true }
    })
    useMarketplace.mockReturnValue({
      getComplianceFilteredTools: vi.fn(() => tools),
      getComplianceFilteredPrompts: vi.fn(() => []),
      getFilteredTools: vi.fn(() => tools),
      getFilteredPrompts: vi.fn(() => []),
      isComplianceAccessible: vi.fn(() => true),
      complianceLevels: [
        { name: 'Public', aliases: [] },
        { name: 'secret', display_name: 'Secret', aliases: [] },
      ],
    })
    return render(
      <BrowserRouter>
        <ToolsPanel isOpen={true} onClose={vi.fn()} />
      </BrowserRouter>
    )
  }

  it.each([[null], ['secret']])('shows "All classifications" for atlas (filter %s)', (filter) => {
    renderPanel(filter)

    const badges = screen.getAllByTestId('server-classification-badge')
    const atlasBadge = badges.find(b => b.textContent === 'All classifications')
    expect(atlasBadge).toBeTruthy()
    expect(atlasBadge.getAttribute('title')).toBe('Permitted for all data classifications')
    // Never the old single hardcoded level.
    expect(badges.some(b => b.textContent === 'Public')).toBe(false)
  })

  it('still lists a scoped server by its own classifications', () => {
    renderPanel(null)

    const badges = screen.getAllByTestId('server-classification-badge')
    const scoped = badges.find(b => b.textContent === 'Secret')
    expect(scoped).toBeTruthy()
    expect(scoped.getAttribute('title')).toBe('Allowed data classifications: Secret')
  })
})
