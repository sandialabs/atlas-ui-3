/**
 * Tests for drag and drop file attachment in ChatArea component
 */

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, act } from '@testing-library/react'
import { BrowserRouter } from 'react-router-dom'
import ChatArea from '../components/ChatArea'
import { useChat } from '../contexts/ChatContext'
import { useWS } from '../contexts/WSContext'

const h = vi.hoisted(() => ({
  toastError: vi.fn()
}))

vi.mock('../contexts/ChatContext')
vi.mock('../contexts/MarketplaceContext', () => ({
  useMarketplace: () => ({ isComplianceAccessible: () => true }),
  useOptionalMarketplace: () => null,
}))
vi.mock('../contexts/WSContext')
vi.mock('../components/ui/toastContext', () => ({
  useToast: () => ({ error: h.toastError, success: vi.fn(), info: vi.fn(), dismiss: vi.fn() })
}))

describe('ChatArea - Drag and Drop File Attachment', () => {
  const defaultChatContext = {
    messages: [],
    isWelcomeVisible: true,
    isThinking: false,
    sendChatMessage: vi.fn(),
    currentModel: 'gpt-4',
    tools: [],
    prompts: [],
    selectedTools: new Set(),
    selectedPrompts: new Set(),
    toggleTool: vi.fn(),
    togglePrompt: vi.fn(),
    sessionFiles: { files: [], total_files: 0, categories: {} },
    agentModeEnabled: false,
    agentPendingQuestion: null,
    setAgentPendingQuestion: vi.fn(),
    stopAgent: vi.fn(),
    answerAgentQuestion: vi.fn(),
    followUpSuggestions: [],
    setFollowUpSuggestions: vi.fn()
  }

  const defaultWSContext = {
    isConnected: true,
    sendMessage: vi.fn()
  }

  beforeEach(() => {
    vi.clearAllMocks()
    useChat.mockReturnValue(defaultChatContext)
    useWS.mockReturnValue(defaultWSContext)
  })

  const createDragEvent = (type, files = []) => {
    const dataTransfer = {
      items: files.map(f => ({ kind: 'file', type: f.type })),
      files: files,
      setData: vi.fn(),
      getData: vi.fn()
    }
    return {
      preventDefault: vi.fn(),
      stopPropagation: vi.fn(),
      dataTransfer
    }
  }

  const createMockFile = (name, content, type = 'text/plain') => {
    const blob = new Blob([content], { type })
    return new File([blob], name, { type })
  }

  it('should show drag overlay when files are dragged over the chat area', () => {
    render(
      <BrowserRouter>
        <ChatArea />
      </BrowserRouter>
    )

    const chatArea = screen.getByRole('main').parentElement

    const dragEnterEvent = createDragEvent('dragenter', [
      createMockFile('test.txt', 'test content')
    ])
    fireEvent.dragEnter(chatArea, dragEnterEvent)

    expect(screen.getByTestId('drag-overlay')).toBeInTheDocument()
    expect(screen.getByText('Drop files to attach')).toBeInTheDocument()
  })

  it('should hide drag overlay when drag leaves the chat area', () => {
    render(
      <BrowserRouter>
        <ChatArea />
      </BrowserRouter>
    )

    const chatArea = screen.getByRole('main').parentElement

    const dragEnterEvent = createDragEvent('dragenter', [
      createMockFile('test.txt', 'test content')
    ])
    fireEvent.dragEnter(chatArea, dragEnterEvent)

    expect(screen.getByTestId('drag-overlay')).toBeInTheDocument()

    const dragLeaveEvent = createDragEvent('dragleave')
    fireEvent.dragLeave(chatArea, dragLeaveEvent)

    expect(screen.queryByTestId('drag-overlay')).not.toBeInTheDocument()
  })

  it('should hide drag overlay when files are dropped', () => {
    render(
      <BrowserRouter>
        <ChatArea />
      </BrowserRouter>
    )

    const chatArea = screen.getByRole('main').parentElement

    const mockFile = createMockFile('test.txt', 'test content')
    const dragEnterEvent = createDragEvent('dragenter', [mockFile])
    fireEvent.dragEnter(chatArea, dragEnterEvent)

    expect(screen.getByTestId('drag-overlay')).toBeInTheDocument()

    const dropEvent = createDragEvent('drop', [mockFile])
    fireEvent.drop(chatArea, dropEvent)

    expect(screen.queryByTestId('drag-overlay')).not.toBeInTheDocument()
  })

  it('should handle dragOver event without errors', () => {
    render(
      <BrowserRouter>
        <ChatArea />
      </BrowserRouter>
    )

    const chatArea = screen.getByRole('main').parentElement

    const dragOverEvent = createDragEvent('dragover', [
      createMockFile('test.txt', 'test content')
    ])
    
    expect(() => {
      fireEvent.dragOver(chatArea, dragOverEvent)
    }).not.toThrow()
  })

  it('should display uploaded files indicator after drop', async () => {
    const mockFileReader = {
      readAsDataURL: vi.fn(),
      result: 'data:text/plain;base64,dGVzdCBjb250ZW50',
      onload: null
    }
    
    vi.spyOn(global, 'FileReader').mockImplementation(function () { return mockFileReader })

    render(
      <BrowserRouter>
        <ChatArea />
      </BrowserRouter>
    )

    const chatArea = screen.getByRole('main').parentElement
    const mockFile = createMockFile('test-file.txt', 'test content')

    const dropEvent = createDragEvent('drop', [mockFile])
    fireEvent.drop(chatArea, dropEvent)

    act(() => {
      mockFileReader.onload({ target: { result: 'data:text/plain;base64,dGVzdCBjb250ZW50' } })
    })

    await vi.waitFor(() => {
      expect(screen.getByText('test-file.txt')).toBeInTheDocument()
    })

    global.FileReader.mockRestore()
  })

  it('should constrain the uploaded files list to a scrollable area', async () => {
    const mockFileReader = {
      readAsDataURL: vi.fn(),
      result: 'data:text/plain;base64,dGVzdA==',
      onload: null
    }

    vi.spyOn(global, 'FileReader').mockImplementation(function () { return mockFileReader })

    render(
      <BrowserRouter>
        <ChatArea />
      </BrowserRouter>
    )

    const chatArea = screen.getByRole('main').parentElement
    const mockFile = createMockFile('scroll-test-file.txt', 'test content')

    fireEvent.drop(chatArea, createDragEvent('drop', [mockFile]))

    act(() => {
      mockFileReader.onload({ target: { result: 'data:text/plain;base64,dGVzdA==' } })
    })

    await vi.waitFor(() => {
      expect(screen.getByText('scroll-test-file.txt')).toBeInTheDocument()
    })

    expect(screen.getByTestId('uploaded-files-list')).toHaveClass('max-h-28', 'overflow-y-auto')

    global.FileReader.mockRestore()
  })

  it('should handle multiple files dropped at once', async () => {
    const mockFileReader = {
      readAsDataURL: vi.fn(),
      result: 'data:text/plain;base64,dGVzdA==',
      onload: null
    }
    
    vi.spyOn(global, 'FileReader').mockImplementation(function () { return mockFileReader })

    render(
      <BrowserRouter>
        <ChatArea />
      </BrowserRouter>
    )

    const chatArea = screen.getByRole('main').parentElement
    const mockFiles = [
      createMockFile('file1.txt', 'content 1'),
      createMockFile('file2.txt', 'content 2')
    ]

    const dropEvent = createDragEvent('drop', mockFiles)
    fireEvent.drop(chatArea, dropEvent)

    expect(mockFileReader.readAsDataURL).toHaveBeenCalledTimes(2)

    global.FileReader.mockRestore()
  })

  it('should reject dropped files larger than the configured max size', () => {
    const mockFileReader = {
      readAsDataURL: vi.fn(),
      onload: null
    }

    vi.spyOn(global, 'FileReader').mockImplementation(function () { return mockFileReader })
    useChat.mockReturnValue({
      ...defaultChatContext,
      fileUpload: { max_file_size_bytes: 5, max_file_size_mb: 1 }
    })

    render(
      <BrowserRouter>
        <ChatArea />
      </BrowserRouter>
    )

    const chatArea = screen.getByRole('main').parentElement
    const mockFile = createMockFile('too-large.txt', 'too large')

    fireEvent.drop(chatArea, createDragEvent('drop', [mockFile]))

    expect(mockFileReader.readAsDataURL).not.toHaveBeenCalled()
    expect(h.toastError).toHaveBeenCalledWith('too-large.txt is too large. Maximum file size is 5 bytes.')

    global.FileReader.mockRestore()
  })

  it('should not show overlay when no files are being dragged', () => {
    render(
      <BrowserRouter>
        <ChatArea />
      </BrowserRouter>
    )

    const chatArea = screen.getByRole('main').parentElement

    const dragEnterEvent = createDragEvent('dragenter', [])
    fireEvent.dragEnter(chatArea, dragEnterEvent)

    expect(screen.queryByTestId('drag-overlay')).not.toBeInTheDocument()
  })

  it('should show helpful text in drag overlay', () => {
    render(
      <BrowserRouter>
        <ChatArea />
      </BrowserRouter>
    )

    const chatArea = screen.getByRole('main').parentElement

    const dragEnterEvent = createDragEvent('dragenter', [
      createMockFile('test.txt', 'test content')
    ])
    fireEvent.dragEnter(chatArea, dragEnterEvent)

    expect(screen.getByText('Drop files to attach')).toBeInTheDocument()
    expect(screen.getByText('Files will be added to your message')).toBeInTheDocument()
  })
})
