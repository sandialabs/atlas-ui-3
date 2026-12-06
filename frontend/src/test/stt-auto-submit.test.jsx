/**
 * "Automatically submit voice queries" (issue #1269).
 *
 * With the setting off (the default) a transcript only fills the draft, as
 * before. With it on, a successful, non-empty transcription is sent through
 * the composer's normal send path, so the usual guards apply: nothing is sent
 * for an empty, failed or cancelled transcription, while a plain response is
 * still generating, or when the connection refuses it, and the same draft is
 * never sent twice.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup, act } from '@testing-library/react'
import { renderHook } from '@testing-library/react'
import { BrowserRouter } from 'react-router-dom'
import ChatArea from '../components/ChatArea'
import AudioSettingsSection from '../components/AudioSettingsSection'
import { ToastContext } from '../components/ui/toastContext'
import { useSettings } from '../hooks/useSettings'
import { useChat } from '../contexts/ChatContext'
import { useWS } from '../contexts/WSContext'

vi.mock('../contexts/ChatContext')
vi.mock('../contexts/MarketplaceContext', () => ({
  useMarketplace: () => ({ isComplianceAccessible: () => true }),
  useOptionalMarketplace: () => null,
}))
vi.mock('../contexts/WSContext')

const AVAILABLE = { enabled: true, show_button_by_default: true }
const UNAVAILABLE = { enabled: false, show_button_by_default: true }
const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), dismiss: vi.fn() }

class Recorder {
  static isTypeSupported = () => true
  constructor(stream, options) { this.mimeType = options.mimeType; this.state = 'inactive' }
  start() { this.state = 'recording' }
  stop() {
    this.state = 'inactive'
    this.ondataavailable({ data: new Blob(['x'], { type: this.mimeType }) })
    this.onstop()
  }
}

// Transcription answers with `respond(url, init)`; other composer fetches 404.
const stubFetch = (transcribe) => {
  const fetchMock = vi.fn((url, init) => (url === '/api/audio/transcriptions'
    ? transcribe(url, init)
    : Promise.resolve({ ok: false, status: 404, json: async () => ({}) })))
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}
const transcript = text => () => Promise.resolve({ ok: true, status: 200, json: async () => ({ text }) })

const sendChatMessage = vi.fn(() => true)
const baseContext = {
  messages: [],
  isWelcomeVisible: false,
  isSynthesizing: false,
  isStreaming: false,
  isThinking: false,
  isAgentRunning: false,
  sendChatMessage,
  stopStreaming: vi.fn(),
  stopAgent: vi.fn(),
  currentModel: 'gpt-4',
  tools: [],
  prompts: [],
  selectedTools: new Set(),
  selectedPrompts: new Set(),
  toggleTool: vi.fn(),
  togglePrompt: vi.fn(),
  sessionFiles: { files: [], total_files: 0, categories: {} },
  agentModeAvailable: true,
  agentPendingQuestion: null,
  setAgentPendingQuestion: vi.fn(),
  answerAgentQuestion: vi.fn(),
  followUpSuggestions: [],
  setFollowUpSuggestions: vi.fn(),
  settings: { autoSubmitDictation: true },
  audio: { stt: AVAILABLE, tts: AVAILABLE },
  updateSettings: vi.fn(),
}

const renderChat = (overrides = {}) => {
  useChat.mockReturnValue({ ...baseContext, ...overrides })
  render(
    <ToastContext.Provider value={toast}>
      <BrowserRouter><ChatArea /></BrowserRouter>
    </ToastContext.Provider>,
  )
  return screen.getByPlaceholderText(/Type a message/i)
}

const dictate = async () => {
  fireEvent.click(screen.getByTestId('dictation-start'))
  fireEvent.click(await screen.findByTestId('dictation-stop'))
}

// Back to idle means the attempt has finished, whatever its outcome.
const dictationFinished = () => screen.findByTestId('dictation-start')

beforeEach(() => {
  vi.clearAllMocks()
  sendChatMessage.mockImplementation(() => true)
  useWS.mockReturnValue({ isConnected: true, connectionStatus: 'Connected', sendMessage: vi.fn() })
  window.MediaRecorder = Recorder
  Object.defineProperty(navigator, 'mediaDevices', {
    configurable: true,
    value: { getUserMedia: vi.fn().mockResolvedValue({ getTracks: () => [{ stop: vi.fn() }] }) },
  })
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('the setting', () => {
  it('is off by default and persists through the user settings store', () => {
    const store = {}
    vi.stubGlobal('localStorage', {
      getItem: key => (key in store ? store[key] : null),
      setItem: (key, value) => { store[key] = String(value) },
      removeItem: key => { delete store[key] },
    })
    const first = renderHook(() => useSettings())
    expect(first.result.current.settings.autoSubmitDictation).toBe(false)
    act(() => { first.result.current.updateSettings({ autoSubmitDictation: true }) })
    first.unmount()

    // A later session reads it back.
    const second = renderHook(() => useSettings())
    expect(second.result.current.settings.autoSubmitDictation).toBe(true)
  })

  it('has a switch in the Voice settings, off until turned on, saved immediately', () => {
    const updateSettings = vi.fn()
    useChat.mockReturnValue({ audio: { stt: AVAILABLE, tts: AVAILABLE }, settings: {}, updateSettings })
    render(<AudioSettingsSection />)
    const toggle = screen.getByRole('switch', { name: 'Automatically submit voice queries' })
    expect(toggle.getAttribute('aria-checked')).toBe('false')
    expect(screen.getByText(/nothing is sent until you press Send/)).toBeTruthy()
    fireEvent.click(toggle)
    expect(updateSettings).toHaveBeenCalledWith({ autoSubmitDictation: true })
  })

  it('shows a saved choice, and the microphone help no longer says nothing is sent', () => {
    const updateSettings = vi.fn()
    useChat.mockReturnValue({ audio: { stt: AVAILABLE, tts: AVAILABLE }, settings: { autoSubmitDictation: true }, updateSettings })
    render(<AudioSettingsSection />)
    const toggle = screen.getByRole('switch', { name: 'Automatically submit voice queries' })
    expect(toggle.getAttribute('aria-checked')).toBe('true')
    expect(screen.queryByText(/nothing is sent until you press Send/)).toBeNull()
    fireEvent.click(toggle)
    expect(updateSettings).toHaveBeenCalledWith({ autoSubmitDictation: false })
  })

  it('is only offered while the microphone button is shown', () => {
    useChat.mockReturnValue({ audio: { stt: AVAILABLE, tts: AVAILABLE }, settings: { showSttButton: false }, updateSettings: vi.fn() })
    render(<AudioSettingsSection />)
    expect(screen.getByRole('switch', { name: 'Show microphone button' }).getAttribute('aria-checked')).toBe('false')
    expect(screen.queryByRole('switch', { name: 'Automatically submit voice queries' })).toBeNull()
  })

  it('is not offered when dictation is not available', () => {
    useChat.mockReturnValue({ audio: { stt: UNAVAILABLE, tts: AVAILABLE }, settings: {}, updateSettings: vi.fn() })
    render(<AudioSettingsSection />)
    expect(screen.queryByRole('switch', { name: 'Automatically submit voice queries' })).toBeNull()
    expect(screen.getByRole('switch', { name: 'Show read-aloud button' })).toBeTruthy()
  })
})

describe('dictation with automatic submission off', () => {
  it('only fills the draft, by default and when explicitly off', async () => {
    stubFetch(transcript('just the draft'))
    for (const settings of [{}, { autoSubmitDictation: false }]) {
      const textarea = renderChat({ settings })
      await dictate()
      await waitFor(() => expect(textarea.value).toBe('just the draft'))
      expect(sendChatMessage).not.toHaveBeenCalled()
      cleanup()
    }
  })
})

describe('dictation with automatic submission on', () => {
  it('sends the transcribed draft once and clears the box', async () => {
    stubFetch(transcript('what is the weather'))
    const textarea = renderChat()
    await dictate()
    await waitFor(() => expect(sendChatMessage).toHaveBeenCalledTimes(1))
    expect(sendChatMessage).toHaveBeenCalledWith('what is the weather', {})
    await waitFor(() => expect(textarea.value).toBe(''))
  })

  it('sends the whole draft, with what was typed before the dictation', async () => {
    stubFetch(transcript('dictated words'))
    const textarea = renderChat()
    fireEvent.change(textarea, { target: { value: 'Typed first' } })
    textarea.setSelectionRange(11, 11)
    await dictate()
    await waitFor(() => expect(sendChatMessage).toHaveBeenCalledWith('Typed first dictated words', {}))
  })

  it('only fills the draft when the recording was interrupted (issue #1276)', async () => {
    stubFetch(transcript('cut off mid'))
    const track = new EventTarget()
    track.stop = vi.fn()
    navigator.mediaDevices.getUserMedia.mockResolvedValue({ getTracks: () => [track] })
    const textarea = renderChat()
    fireEvent.click(screen.getByTestId('dictation-start'))
    await screen.findByTestId('dictation-stop')
    // The device takes the microphone back mid-recording.
    act(() => { track.dispatchEvent(new Event('ended')) })
    await waitFor(() => expect(textarea.value).toBe('cut off mid'))
    expect(toast.error).toHaveBeenCalledWith(expect.stringMatching(/Recording was interrupted/))
    expect(sendChatMessage).not.toHaveBeenCalled()
  })

  it('sends nothing when no speech was detected', async () => {
    stubFetch(transcript('   '))
    const textarea = renderChat()
    await dictate()
    await dictationFinished()
    expect(toast.info).toHaveBeenCalledWith('No speech was detected in the recording.')
    expect(sendChatMessage).not.toHaveBeenCalled()
    expect(textarea.value).toBe('')
  })

  it('sends nothing when transcription fails', async () => {
    stubFetch(() => Promise.resolve({ ok: false, status: 502, json: async () => ({ detail: 'Transcription service unavailable' }) }))
    const textarea = renderChat()
    fireEvent.change(textarea, { target: { value: 'kept draft' } })
    await dictate()
    await dictationFinished()
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(sendChatMessage).not.toHaveBeenCalled()
    expect(textarea.value).toBe('kept draft')
  })

  it('sends nothing when the transcription is cancelled', async () => {
    let respond
    stubFetch(() => new Promise((resolve) => { respond = resolve }))
    const textarea = renderChat()
    await dictate()
    fireEvent.click(await screen.findByLabelText('Cancel transcription'))
    await act(async () => { respond({ ok: true, status: 200, json: async () => ({ text: 'too late' }) }) })
    expect(sendChatMessage).not.toHaveBeenCalled()
    expect(textarea.value).toBe('')
  })

  it('sends nothing when the recording is cancelled', async () => {
    const fetchMock = stubFetch(transcript('never'))
    renderChat()
    fireEvent.click(screen.getByTestId('dictation-start'))
    await screen.findByTestId('dictation-stop')
    fireEvent.click(screen.getByLabelText('Cancel recording'))
    await dictationFinished()
    expect(fetchMock.mock.calls.filter(([url]) => url === '/api/audio/transcriptions')).toHaveLength(0)
    expect(sendChatMessage).not.toHaveBeenCalled()
  })

  it('respects the busy guard: keeps the draft while a response is generating', async () => {
    stubFetch(transcript('while busy'))
    const textarea = renderChat({ isStreaming: true })
    await dictate()
    await waitFor(() => expect(textarea.value).toBe('while busy'))
    expect(toast.error).toHaveBeenCalledWith('Wait for the current response to finish before sending.')
    expect(sendChatMessage).not.toHaveBeenCalled()
  })

  it('keeps the draft when the connection refuses the send', async () => {
    sendChatMessage.mockImplementation(() => false)
    stubFetch(transcript('not delivered'))
    const textarea = renderChat()
    await dictate()
    await waitFor(() => expect(sendChatMessage).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(textarea.value).toBe('not delivered'))
  })

  it('keeps the draft, sending once, when the connection throws', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    sendChatMessage.mockImplementation(() => { throw new Error('socket gone') })
    stubFetch(transcript('thrown away?'))
    const textarea = renderChat()
    await dictate()
    await waitFor(() => expect(sendChatMessage).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(textarea.value).toBe('thrown away?'))
    expect(consoleError).toHaveBeenCalled()
    consoleError.mockRestore()
  })

  it('never leaves a rejected promise when something after the send throws', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    const unhandled = vi.fn()
    process.on('unhandledRejection', unhandled)
    const textarea = renderChat({
      contextCompaction: { enabled: true, isCompacting: false, compactNow: () => { throw new Error('compaction broke') } },
    })
    fireEvent.change(textarea, { target: { value: '/compact' } })
    fireEvent.keyDown(textarea, { key: 'Enter' })
    await waitFor(() => expect(consoleError).toHaveBeenCalledWith('Error in handleSubmit:', expect.any(Error)))
    await new Promise(resolve => setTimeout(resolve, 0))
    process.off('unhandledRejection', unhandled)
    expect(unhandled).not.toHaveBeenCalled()
    expect(textarea.value).toBe('/compact')
    consoleError.mockRestore()
  })

  it('does not send while signed out', async () => {
    useWS.mockReturnValue({ isConnected: true, connectionStatus: 'Connected', sendMessage: vi.fn(), authRequired: true })
    stubFetch(transcript('needs a login'))
    const textarea = renderChat()
    await dictate()
    await waitFor(() => expect(textarea.value).toBe('needs a login'))
    expect(sendChatMessage).not.toHaveBeenCalled()
  })

  it('sends a dictated draft only once, even if Enter is pressed while it is going out', async () => {
    // An @file reference makes the send wait on a file fetch, which is the
    // window a second send could slip into.
    let releaseFile
    const fetchMock = vi.fn((url) => {
      if (url === '/api/audio/transcriptions') {
        return Promise.resolve({ ok: true, status: 200, json: async () => ({ text: 'summarize @file notes.txt' }) })
      }
      if (String(url).startsWith('/api/files/')) {
        return new Promise((resolve) => { releaseFile = () => resolve({ ok: true, json: async () => ({ content_base64: 'Zm9v' }) }) })
      }
      return Promise.resolve({ ok: false, status: 404, json: async () => ({}) })
    })
    vi.stubGlobal('fetch', fetchMock)
    const textarea = renderChat({ sessionFiles: { files: [{ filename: 'notes.txt', s3_key: 'k/notes.txt' }], total_files: 1, categories: {} } })
    await dictate()
    await waitFor(() => expect(releaseFile).toBeTypeOf('function'))
    await waitFor(() => expect(textarea.value).toBe('summarize @file notes.txt'))

    // A second send attempt during the file fetch.
    fireEvent.keyDown(textarea, { key: 'Enter' })
    await act(async () => { releaseFile() })

    await waitFor(() => expect(sendChatMessage).toHaveBeenCalledTimes(1))
    expect(sendChatMessage).toHaveBeenCalledWith('summarize @file notes.txt', { 'notes.txt': 'Zm9v' })
    expect(fetchMock.mock.calls.filter(([url]) => String(url).startsWith('/api/files/'))).toHaveLength(1)
  })

  it('keeps a draft edited while the dictated send was going out, instead of clearing it', async () => {
    let releaseFile
    vi.stubGlobal('fetch', vi.fn((url) => {
      if (url === '/api/audio/transcriptions') {
        return Promise.resolve({ ok: true, status: 200, json: async () => ({ text: 'summarize @file notes.txt' }) })
      }
      if (String(url).startsWith('/api/files/')) {
        return new Promise((resolve) => { releaseFile = () => resolve({ ok: true, json: async () => ({ content_base64: 'Zm9v' }) }) })
      }
      return Promise.resolve({ ok: false, status: 404, json: async () => ({}) })
    }))
    const textarea = renderChat({ sessionFiles: { files: [{ filename: 'notes.txt', s3_key: 'k/notes.txt' }], total_files: 1, categories: {} } })
    await dictate()
    await waitFor(() => expect(releaseFile).toBeTypeOf('function'))

    // The user writes a different message and tries to send it meanwhile:
    // refused by the in-flight guard, so it must survive the first send.
    fireEvent.change(textarea, { target: { value: 'a second question' } })
    fireEvent.keyDown(textarea, { key: 'Enter' })
    await act(async () => { releaseFile() })

    await waitFor(() => expect(sendChatMessage).toHaveBeenCalledTimes(1))
    expect(sendChatMessage).toHaveBeenCalledWith('summarize @file notes.txt', { 'notes.txt': 'Zm9v' })
    expect(textarea.value).toBe('a second question')

    // And it can be sent once the first send has finished.
    fireEvent.keyDown(textarea, { key: 'Enter' })
    await waitFor(() => expect(sendChatMessage).toHaveBeenCalledTimes(2))
    expect(sendChatMessage).toHaveBeenLastCalledWith('a second question', {})
    await waitFor(() => expect(textarea.value).toBe(''))
  })

  it('keeps a second dictation that finishes while the first dictated send is going out', async () => {
    let releaseFile
    const texts = ['summarize @file notes.txt', 'and list the owners']
    vi.stubGlobal('fetch', vi.fn((url) => {
      if (url === '/api/audio/transcriptions') {
        const text = texts.shift()
        return Promise.resolve({ ok: true, status: 200, json: async () => ({ text }) })
      }
      if (String(url).startsWith('/api/files/')) {
        return new Promise((resolve) => { releaseFile = () => resolve({ ok: true, json: async () => ({ content_base64: 'Zm9v' }) }) })
      }
      return Promise.resolve({ ok: false, status: 404, json: async () => ({}) })
    }))
    const textarea = renderChat({ sessionFiles: { files: [{ filename: 'notes.txt', s3_key: 'k/notes.txt' }], total_files: 1, categories: {} } })
    await dictate()
    await waitFor(() => expect(releaseFile).toBeTypeOf('function'))

    // A second dictation lands while the first is still waiting on the file.
    // It joins the draft, and its own automatic send is refused by the
    // in-flight guard.
    await dictationFinished()
    await dictate()
    await waitFor(() => expect(textarea.value).toBe('summarize @file notes.txt and list the owners'))
    await act(async () => { releaseFile() })

    await waitFor(() => expect(sendChatMessage).toHaveBeenCalledTimes(1))
    expect(sendChatMessage).toHaveBeenCalledWith('summarize @file notes.txt', { 'notes.txt': 'Zm9v' })
    // The newer words are not cleared by the first send's completion, and
    // the part already sent is not left in the box to be sent again.
    await waitFor(() => expect(textarea.value).toBe('and list the owners'))
  })
})
