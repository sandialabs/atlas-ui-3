/**
 * Canvas history end to end (issue #1297): real websocket handler frames feed
 * the real useFiles state, and CanvasPanel pages through the result.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, act, cleanup, waitFor } from '@testing-library/react'

import CanvasPanel from '../components/CanvasPanel'
import { useFiles } from '../hooks/chat/useFiles'
import { createWebSocketHandler } from '../handlers/chat/websocketHandlers'
import { canvasDocumentEntries } from '../utils/canvasHistory'

let chatValue = null
vi.mock('../contexts/ChatContext', () => ({
  useChat: () => chatValue,
}))

const downloadFile = vi.fn()
const sendMessage = vi.fn()
let files = null
let handler = null
let messages = []

function Harness({ isOpen = true }) {
  const hookFiles = useFiles()
  files = hookFiles
  chatValue = { ...hookFiles, downloadFile, sendMessage }
  return <CanvasPanel isOpen={isOpen} onClose={() => {}} />
}

function mount(props) {
  const result = render(<Harness {...props} />)
  messages = []
  handler = createWebSocketHandler({
    addMessage: m => { messages = messages.concat(m) },
    mapMessages: fn => { messages = fn(messages.slice()) },
    setIsThinking: vi.fn(),
    setCurrentAgentStep: vi.fn(),
    setCanvasContent: (...a) => files.setCanvasContent(...a),
    setCanvasFiles: (...a) => files.setCanvasFiles(...a),
    setCurrentCanvasFileIndex: (...a) => files.setCurrentCanvasFileIndex(...a),
    setCustomUIContent: (...a) => files.setCustomUIContent(...a),
    settleCanvasDocument: (...a) => files.settleCanvasDocument(...a),
    setSessionFiles: vi.fn(updater => (typeof updater === 'function' ? updater({}) : updater)),
    getFileType: () => 'image',
  })
  return result
}

const send = async (frame) => { await act(async () => { handler(frame) }) }

const canvasWrite = async (id, content, invocation = null) => {
  const ids = { tool_call_id: id, tool_name: 'atlas_canvas', ...(invocation ? { invocation_id: invocation } : {}) }
  await send({ type: 'tool_start', ...ids, arguments: { content } })
  await send({ type: 'canvas_content', ...ids, content })
  await send({ type: 'tool_complete', ...ids, success: true, result: 'ok' })
}

const imageFiles = {
  type: 'intermediate_update',
  update_type: 'canvas_files',
  data: { files: [{ filename: 'plot.png', type: 'image', s3_key: 'k/plot.png', download_url: '/api/files/download/k/plot.png' }] },
}
const htmlFiles = {
  type: 'intermediate_update',
  update_type: 'canvas_files',
  data: { files: [{ filename: 'page.html', type: 'html', s3_key: 'k/page.html', download_url: '/api/files/download/k/page.html' }] },
}
const customUI = {
  type: 'intermediate_update',
  update_type: 'custom_ui',
  data: { type: 'html_injection', content: '<p>Injected widget</p>', tool_name: 'viz', server_name: 'demo', tool_call_id: 'ui1' },
}

const counter = () => screen.getByTestId('canvas-history-counter').textContent.replace(/\s+/g, ' ').trim()
const content = () => screen.getByTestId('canvas-panel').textContent

beforeEach(() => {
  vi.clearAllMocks()
  global.fetch = vi.fn(async (url) => ({
    ok: true,
    statusText: 'OK',
    blob: async () => new Blob(['x']),
    text: async () => `<h1>Body of ${url}</h1>`,
  }))
  global.URL.createObjectURL = vi.fn(() => 'blob:fake')
  global.URL.revokeObjectURL = vi.fn()
  Object.assign(navigator, { clipboard: { writeText: vi.fn().mockResolvedValue(undefined) } })
})

afterEach(() => {
  cleanup()
  chatValue = null
})

describe('canvas history panel', () => {
  it('pages through mixed content types in the order they arrived', async () => {
    mount()
    await send(imageFiles)
    await canvasWrite('c1', '# Analysis\nFirst write')
    await send(htmlFiles)
    await send(customUI)
    await canvasWrite('c2', '# Final report\nSecond write')

    expect(counter()).toBe('5 / 5')
    expect(content()).toContain('Final report')

    fireEvent.click(screen.getByTestId('canvas-history-prev'))
    expect(counter()).toBe('4 / 5')
    expect(content()).toContain('Injected widget')

    fireEvent.click(screen.getByTestId('canvas-history-prev'))
    expect(counter()).toBe('3 / 5')
    await waitFor(() => expect(content()).toContain('Body of /api/files/download/k/page.html'))

    fireEvent.click(screen.getByTestId('canvas-history-prev'))
    expect(counter()).toBe('2 / 5')
    expect(content()).toContain('First write')

    fireEvent.click(screen.getByTestId('canvas-history-prev'))
    expect(counter()).toBe('1 / 5')
    await waitFor(() => expect(screen.getByAltText('plot.png')).toBeTruthy())
    expect(screen.getByTestId('canvas-history-prev').disabled).toBe(true)

    // The selector jumps straight to an entry.
    fireEvent.change(screen.getByTestId('canvas-history-select'), { target: { value: files.canvasHistory.entries[3].id } })
    expect(counter()).toBe('4 / 5')
    expect(content()).toContain('Injected widget')

    // Navigation is display only: nothing was sent and nothing downloaded.
    expect(sendMessage).not.toHaveBeenCalled()
    expect(downloadFile).not.toHaveBeenCalled()
  })

  it('auto-shows new output unless the user is reading an older entry', async () => {
    mount()
    await canvasWrite('a', 'Doc A')
    await canvasWrite('b', 'Doc B')
    expect(content()).toContain('Doc B')

    fireEvent.click(screen.getByTestId('canvas-history-prev'))
    expect(content()).toContain('Doc A')
    await canvasWrite('c', 'Doc C')
    // Still on A; the counter shows the new total.
    expect(counter()).toBe('1 / 3')
    expect(content()).toContain('Doc A')

    // Back to the newest entry: following resumes.
    fireEvent.click(screen.getByTestId('canvas-history-next'))
    fireEvent.click(screen.getByTestId('canvas-history-next'))
    await canvasWrite('d', 'Doc D')
    expect(counter()).toBe('4 / 4')
    expect(content()).toContain('Doc D')
  })

  it('keeps every repeated direct write and does not duplicate streaming updates', async () => {
    mount()
    const ids = { tool_call_id: 'call_0', tool_name: 'atlas_canvas' }
    await send({ type: 'tool_start', ...ids, arguments: {} })
    await send({ type: 'canvas_content', ...ids, content: 'Draft' })
    await send({ type: 'canvas_content', ...ids, content: 'Draft, longer' })
    await send({ type: 'tool_complete', ...ids, success: true, result: 'ok' })
    // An untracked provider reuses call_0 in the next turn.
    await send({ type: 'tool_start', ...ids, arguments: {} })
    await send({ type: 'canvas_content', ...ids, content: 'Second document' })
    await send({ type: 'tool_complete', ...ids, success: true, result: 'ok' })

    expect(files.canvasHistory.entries.map(e => e.text)).toEqual(['Draft, longer', 'Second document'])
    expect(counter()).toBe('2 / 2')
  })

  it('copy and download act on the selected entry', async () => {
    mount()
    await send(imageFiles)
    await canvasWrite('a', 'Copy me exactly')
    await send(htmlFiles)

    // The newest entry is a file: download sends that file's key.
    await waitFor(() => expect(content()).toContain('Body of'))
    fireEvent.click(screen.getByTitle('Download file'))
    expect(downloadFile).toHaveBeenLastCalledWith('page.html', 'k/page.html')

    // Back to the document: copy puts that text on the clipboard.
    fireEvent.click(screen.getByTestId('canvas-history-prev'))
    expect(screen.queryByTitle('Download file')).toBeNull()
    await act(async () => { fireEvent.click(screen.getByTestId('canvas-copy-button')) })
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith('Copy me exactly')

    // Back to the image: download sends the image, copy is disabled.
    fireEvent.click(screen.getByTestId('canvas-history-prev'))
    await waitFor(() => expect(screen.getByAltText('plot.png')).toBeTruthy())
    expect(screen.getByTestId('canvas-copy-button').disabled).toBe(true)
    fireEvent.click(screen.getByTitle('Download file'))
    expect(downloadFile).toHaveBeenLastCalledWith('plot.png', 'k/plot.png')
  })

  it('leaving a file while it is still loading does not leave copy disabled', async () => {
    mount()
    await canvasWrite('a', 'Readable document')
    // This file's fetch never settles.
    global.fetch = vi.fn(() => new Promise(() => {}))
    await send(htmlFiles)
    expect(content()).toContain('Loading file...')

    fireEvent.click(screen.getByTestId('canvas-history-prev'))
    expect(content()).toContain('Readable document')
    expect(screen.getByTestId('canvas-copy-button').disabled).toBe(false)
  })

  it('isolates conversations and restores a conversation after switching back', async () => {
    mount()
    await send(imageFiles)
    await canvasWrite('a1', 'Conversation A document', 'A:0:a1')
    const storedA = [{ type: 'canvas_artifact', artifact_id: 'A:0:a1', invocation_id: 'A:0:a1', tool_call_id: 'a1', canvas_content: 'Conversation A document' }]
    const storedB = [{ role: 'system', message_type: 'canvas_artifact', metadata: { message_type: 'canvas_artifact', artifact_id: 'B:0:b1', canvas_content: 'Conversation B document' } }]

    await act(async () => { files.switchCanvasConversation('A', 'B', canvasDocumentEntries(storedB)) })
    expect(screen.queryByTestId('canvas-history-nav')).toBeNull()
    expect(content()).toContain('Conversation B document')
    expect(content()).not.toContain('Conversation A document')

    await act(async () => { files.switchCanvasConversation('B', 'A', canvasDocumentEntries(storedA)) })
    expect(counter()).toBe('2 / 2')
    expect(content()).toContain('Conversation A document')
    fireEvent.click(screen.getByTestId('canvas-history-prev'))
    await waitFor(() => expect(screen.getByAltText('plot.png')).toBeTruthy())
  })

  it('a rehydrated conversation lists every stored document once', async () => {
    mount()
    const stored = [
      { role: 'user', content: 'write two docs' },
      { role: 'system', message_type: 'canvas_artifact', metadata: { message_type: 'canvas_artifact', artifact_id: 'r:0:c', canvas_content: 'Stored one' } },
      { role: 'system', message_type: 'canvas_artifact', metadata: { message_type: 'canvas_artifact', artifact_id: 'r:1:c', canvas_content: 'Stored two' } },
    ]
    await act(async () => {
      files.switchCanvasConversation(null, 'R', canvasDocumentEntries(stored))
      // The #1157 restore path re-shows the newest document as panel text.
      files.setCanvasContent('Stored two')
    })
    expect(counter()).toBe('2 / 2')
    // A reconnect merges the same rows again.
    await act(async () => { files.mergeCanvasDocuments(canvasDocumentEntries(stored)) })
    expect(counter()).toBe('2 / 2')
    fireEvent.click(screen.getByTestId('canvas-history-prev'))
    expect(content()).toContain('Stored one')
  })

  it('closing the panel resumes following the newest output', async () => {
    const { rerender } = mount()
    await canvasWrite('a', 'Doc A')
    await canvasWrite('b', 'Doc B')
    fireEvent.click(screen.getByTestId('canvas-history-prev'))
    expect(counter()).toBe('1 / 2')
    rerender(<Harness isOpen={false} />)
    rerender(<Harness isOpen />)
    expect(counter()).toBe('2 / 2')
  })

  it('shows the navigation on a phone-width layout', async () => {
    const width = window.innerWidth
    window.innerWidth = 375
    try {
      mount()
      await canvasWrite('a', 'Doc A')
      await canvasWrite('b', 'Doc B')
      expect(screen.getByTestId('canvas-history-prev')).toBeTruthy()
      expect(screen.getByTestId('canvas-history-next')).toBeTruthy()
      expect(counter()).toBe('2 / 2')
    } finally {
      window.innerWidth = width
    }
  })
})
