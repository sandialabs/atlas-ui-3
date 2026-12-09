/**
 * Keep the screen on while dictating, and survive an interrupted recording
 * (issue #1276).
 *
 * jsdom has no Screen Wake Lock API, microphone or MediaRecorder, so each is
 * replaced with a small fake. What is asserted:
 *
 * - the lock is requested only while the microphone is recording, and
 *   released when recording stops, is cancelled, fails or the button unmounts
 * - a request still in flight when recording ends is released on arrival
 * - a lock the browser dropped (page hidden) is requested again when the page
 *   is visible and recording continues; a refusal is not retried
 * - no API, a refusal or a throwing API never blocks dictation
 * - when the browser or device stops the recording, the audio captured so far
 *   is still transcribed and the user is told; with none, the user is told to
 *   try again
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, renderHook, screen, fireEvent, act, cleanup, waitFor } from '@testing-library/react'

import { useScreenWakeLock } from '../hooks/useScreenWakeLock'
import { INTERRUPTED_KEPT_MESSAGE, INTERRUPTED_EMPTY_MESSAGE } from '../hooks/useDictation'
import DictationButton from '../components/DictationButton'
import { ToastContext } from '../components/ui/toastContext'

// --- fakes -----------------------------------------------------------------

class FakeSentinel extends EventTarget {
  type = 'screen'
  released = false
  release = vi.fn(async () => {
    if (this.released) return
    this.released = true
    this.dispatchEvent(new Event('release'))
  })
}

/** `request` defaults to granting a new sentinel each time. */
const installWakeLock = (request) => {
  const sentinels = []
  const fn = vi.fn(request || (async () => {
    const sentinel = new FakeSentinel()
    sentinels.push(sentinel)
    return sentinel
  }))
  Object.defineProperty(navigator, 'wakeLock', { configurable: true, value: { request: fn } })
  return { request: fn, sentinels }
}

const removeWakeLock = () => {
  delete navigator.wakeLock
}

let visibility = 'visible'
const setVisibility = (state) => {
  visibility = state
  document.dispatchEvent(new Event('visibilitychange'))
}

const deferred = () => {
  let resolve
  let reject
  const promise = new Promise((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

const notAllowed = () => Object.assign(new Error('Wake lock refused'), { name: 'NotAllowedError' })

// A flush of pending promise callbacks.
const settle = () => act(async () => { await Promise.resolve() })

class FakeRecorder {
  static instances = []
  static isTypeSupported = () => true

  constructor(stream, options) {
    this.stream = stream
    this.mimeType = options.mimeType
    this.state = 'inactive'
    this.hasData = true
    this.firesStop = true
    FakeRecorder.instances.push(this)
  }

  start() { this.state = 'recording' }

  stop() {
    if (this.state === 'inactive') return
    this.state = 'inactive'
    if (this.hasData) this.ondataavailable?.({ data: new Blob(['audio-bytes'], { type: this.mimeType }) })
    if (this.firesStop) this.onstop?.()
  }

  /** The browser ends the recording by itself. */
  stopBySystem() { this.stop() }

  fail() { this.onerror?.(new Event('error')) }
}

class FakeTrack extends EventTarget {
  stop = vi.fn()
}

const installMicrophone = ({ getUserMedia } = {}) => {
  const track = new FakeTrack()
  FakeRecorder.instances = []
  window.MediaRecorder = FakeRecorder
  Object.defineProperty(navigator, 'mediaDevices', {
    configurable: true,
    value: { getUserMedia: getUserMedia || vi.fn().mockResolvedValue({ getTracks: () => [track] }) },
  })
  return { track }
}

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), dismiss: vi.fn() }

const jsonResponse = (status, body) => ({ ok: status >= 200 && status < 300, status, json: async () => body })

const renderButton = (onTranscript = vi.fn()) => {
  const view = render(
    <ToastContext.Provider value={toast}>
      <DictationButton onTranscript={onTranscript} maxDurationSeconds={60} maxAudioBytes={100000} />
    </ToastContext.Provider>,
  )
  return { onTranscript, ...view }
}

const startRecording = async () => {
  fireEvent.click(screen.getByTestId('dictation-start'))
  await screen.findByTestId('dictation-stop')
}

beforeEach(() => {
  vi.clearAllMocks()
  visibility = 'visible'
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility })
})

afterEach(() => {
  cleanup()
  removeWakeLock()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

// --- the hook --------------------------------------------------------------

describe('useScreenWakeLock', () => {
  it('requests a screen lock when active and releases it when inactive', async () => {
    const { request, sentinels } = installWakeLock()
    const { rerender } = renderHook(({ active }) => useScreenWakeLock(active), { initialProps: { active: false } })
    expect(request).not.toHaveBeenCalled()

    rerender({ active: true })
    await settle()
    expect(request).toHaveBeenCalledTimes(1)
    expect(request).toHaveBeenCalledWith('screen')
    expect(sentinels[0].released).toBe(false)

    rerender({ active: false })
    expect(sentinels[0].release).toHaveBeenCalledTimes(1)
    expect(sentinels[0].released).toBe(true)
  })

  it('releases the lock on unmount', async () => {
    const { sentinels } = installWakeLock()
    const { unmount } = renderHook(() => useScreenWakeLock(true))
    await settle()
    unmount()
    expect(sentinels[0].released).toBe(true)
  })

  it('releases a lock that arrives after it is no longer wanted', async () => {
    const pending = deferred()
    const { request } = installWakeLock(() => pending.promise)
    const { rerender } = renderHook(({ active }) => useScreenWakeLock(active), { initialProps: { active: true } })
    expect(request).toHaveBeenCalledTimes(1)

    // Recording stops before the browser answers.
    rerender({ active: false })
    const late = new FakeSentinel()
    await act(async () => { pending.resolve(late) })
    expect(late.release).toHaveBeenCalledTimes(1)
    expect(late.released).toBe(true)
  })

  it('a quick stop and restart ends with exactly one held lock', async () => {
    const first = deferred()
    const second = deferred()
    const answers = [first, second]
    const { request } = installWakeLock(() => answers.shift().promise)
    const { rerender } = renderHook(({ active }) => useScreenWakeLock(active), { initialProps: { active: true } })
    rerender({ active: false })
    rerender({ active: true })
    expect(request).toHaveBeenCalledTimes(2)

    const stale = new FakeSentinel()
    const current = new FakeSentinel()
    // Answers arrive out of order.
    await act(async () => { second.resolve(current) })
    await act(async () => { first.resolve(stale) })
    expect(stale.released).toBe(true)
    expect(current.released).toBe(false)
  })

  it('requests the lock again when the page becomes visible after the browser dropped it', async () => {
    const { request, sentinels } = installWakeLock()
    renderHook(() => useScreenWakeLock(true))
    await settle()

    // Hiding the page makes the browser release the lock by itself.
    act(() => { setVisibility('hidden') })
    await act(async () => { await sentinels[0].release() })
    expect(request).toHaveBeenCalledTimes(1)

    act(() => { setVisibility('visible') })
    await settle()
    expect(request).toHaveBeenCalledTimes(2)
    expect(sentinels[1].released).toBe(false)
  })

  it('does not request again while the lock is still held', async () => {
    const { request } = installWakeLock()
    renderHook(() => useScreenWakeLock(true))
    await settle()
    act(() => { setVisibility('visible') })
    await settle()
    expect(request).toHaveBeenCalledTimes(1)
  })

  it('does not request on visibility changes once inactive', async () => {
    const { request, sentinels } = installWakeLock()
    const { rerender } = renderHook(({ active }) => useScreenWakeLock(active), { initialProps: { active: true } })
    await settle()
    rerender({ active: false })
    expect(sentinels[0].released).toBe(true)
    act(() => { setVisibility('hidden') })
    act(() => { setVisibility('visible') })
    await settle()
    expect(request).toHaveBeenCalledTimes(1)
  })

  it('sends one request however many visibility events arrive while it is pending', async () => {
    const pending = deferred()
    const { request } = installWakeLock(() => pending.promise)
    renderHook(() => useScreenWakeLock(true))
    act(() => { setVisibility('visible') })
    act(() => { setVisibility('visible') })
    expect(request).toHaveBeenCalledTimes(1)
    await act(async () => { pending.resolve(new FakeSentinel()) })
  })

  it('waits for the page to be visible before requesting', async () => {
    visibility = 'hidden'
    const { request } = installWakeLock()
    renderHook(() => useScreenWakeLock(true))
    await settle()
    expect(request).not.toHaveBeenCalled()
    act(() => { setVisibility('visible') })
    await settle()
    expect(request).toHaveBeenCalledTimes(1)
  })

  it('does not retry a refusal, and tries again on the next activation', async () => {
    const { request } = installWakeLock(async () => { throw notAllowed() })
    const { rerender } = renderHook(({ active }) => useScreenWakeLock(active), { initialProps: { active: true } })
    await settle()
    expect(request).toHaveBeenCalledTimes(1)

    for (let i = 0; i < 3; i += 1) {
      act(() => { setVisibility('hidden') })
      act(() => { setVisibility('visible') })
    }
    await settle()
    expect(request).toHaveBeenCalledTimes(1)

    // The next recording asks once more.
    rerender({ active: false })
    rerender({ active: true })
    await settle()
    expect(request).toHaveBeenCalledTimes(2)
  })

  it('retries once on return when the refusal came because the page had been hidden', async () => {
    const pending = deferred()
    const { request, sentinels } = installWakeLock()
    request.mockImplementationOnce(() => pending.promise)
    renderHook(() => useScreenWakeLock(true))
    // The page is hidden before the browser answers, and it refuses.
    act(() => { setVisibility('hidden') })
    await act(async () => { pending.reject(notAllowed()) })
    act(() => { setVisibility('visible') })
    await settle()
    expect(request).toHaveBeenCalledTimes(2)
    expect(sentinels).toHaveLength(1)
    expect(sentinels[0].released).toBe(false)
  })

  it('retries once when the page hid and returned before a pending request was refused', async () => {
    const pending = deferred()
    const { request, sentinels } = installWakeLock()
    request.mockImplementationOnce(() => pending.promise)
    renderHook(() => useScreenWakeLock(true))
    // Hidden and back while the request is in flight: nothing new is sent yet.
    act(() => { setVisibility('hidden') })
    act(() => { setVisibility('visible') })
    expect(request).toHaveBeenCalledTimes(1)

    // The refusal arrives only now, with the page visible again.
    await act(async () => { pending.reject(notAllowed()) })
    await settle()
    expect(request).toHaveBeenCalledTimes(2)
    expect(sentinels).toHaveLength(1)
    expect(sentinels[0].released).toBe(false)
  })

  it('treats a refusal of that retry, with the page visible throughout, as final', async () => {
    const first = deferred()
    const { request } = installWakeLock(async () => { throw notAllowed() })
    request.mockImplementationOnce(() => first.promise)
    renderHook(() => useScreenWakeLock(true))
    act(() => { setVisibility('hidden') })
    act(() => { setVisibility('visible') })
    await act(async () => { first.reject(notAllowed()) })
    await settle()
    expect(request).toHaveBeenCalledTimes(2)

    // The retry was refused while visible: no more attempts this recording.
    for (let i = 0; i < 3; i += 1) {
      act(() => { setVisibility('hidden') })
      act(() => { setVisibility('visible') })
    }
    await settle()
    expect(request).toHaveBeenCalledTimes(2)
  })

  it('does not keep a lock the browser dropped before the grant arrived, and takes a new one', async () => {
    const pending = deferred()
    const { request, sentinels } = installWakeLock()
    request.mockImplementationOnce(() => pending.promise)
    renderHook(() => useScreenWakeLock(true))
    act(() => { setVisibility('hidden') })
    act(() => { setVisibility('visible') })

    // Granted, but already released by the browser when the page hid.
    const dropped = new FakeSentinel()
    dropped.released = true
    await act(async () => { pending.resolve(dropped) })
    await settle()
    expect(request).toHaveBeenCalledTimes(2)
    expect(sentinels).toHaveLength(1)
    expect(sentinels[0].released).toBe(false)
  })

  it('does nothing without the API', async () => {
    removeWakeLock()
    expect('wakeLock' in navigator).toBe(false)
    const { rerender, unmount } = renderHook(({ active }) => useScreenWakeLock(active), { initialProps: { active: true } })
    act(() => { setVisibility('visible') })
    rerender({ active: false })
    unmount()
  })

  it('survives an API that throws synchronously or whose release fails', async () => {
    const { request } = installWakeLock(() => { throw new TypeError('broken') })
    const { unmount } = renderHook(() => useScreenWakeLock(true))
    await settle()
    expect(request).toHaveBeenCalledTimes(1)
    unmount()

    const sentinel = new FakeSentinel()
    sentinel.release = vi.fn(async () => { throw new Error('already gone') })
    installWakeLock(async () => sentinel)
    const second = renderHook(() => useScreenWakeLock(true))
    await settle()
    second.unmount()
    await settle()
    expect(sentinel.release).toHaveBeenCalledTimes(1)
  })
})

// --- dictation keeps the screen on -----------------------------------------

describe('dictation and the wake lock', () => {
  it('holds the lock only while recording, and releases it on stop', async () => {
    const permission = deferred()
    const { track } = installMicrophone({ getUserMedia: vi.fn(() => permission.promise) })
    const { request, sentinels } = installWakeLock()
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(200, { text: 'hello' })))
    const { onTranscript } = renderButton()

    fireEvent.click(screen.getByTestId('dictation-start'))
    await settle()
    // Not while the permission prompt is open.
    expect(request).not.toHaveBeenCalled()

    await act(async () => { permission.resolve({ getTracks: () => [track] }) })
    await screen.findByTestId('dictation-stop')
    await waitFor(() => expect(request).toHaveBeenCalledWith('screen'))
    expect(sentinels[0].released).toBe(false)

    fireEvent.click(screen.getByTestId('dictation-stop'))
    // Released as soon as recording ends, before the transcript is back.
    expect(sentinels[0].released).toBe(true)
    await waitFor(() => expect(onTranscript).toHaveBeenCalledWith('hello'))
    expect(request).toHaveBeenCalledTimes(1)
  })

  it('releases the lock when the recording is cancelled', async () => {
    installMicrophone()
    const { sentinels } = installWakeLock()
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    renderButton()
    await startRecording()
    await waitFor(() => expect(sentinels).toHaveLength(1))
    fireEvent.click(screen.getByTestId('dictation-cancel'))
    expect(sentinels[0].released).toBe(true)
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('releases the lock when the button unmounts mid-recording', async () => {
    installMicrophone()
    const { sentinels } = installWakeLock()
    const { unmount } = renderButton()
    await startRecording()
    await waitFor(() => expect(sentinels).toHaveLength(1))
    unmount()
    expect(sentinels[0].released).toBe(true)
  })

  it('releases a lock granted after the recording was already stopped', async () => {
    installMicrophone()
    const pending = deferred()
    const { request } = installWakeLock(() => pending.promise)
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(200, { text: 'quick' })))
    const { onTranscript } = renderButton()
    await startRecording()
    await waitFor(() => expect(request).toHaveBeenCalled())
    fireEvent.click(screen.getByTestId('dictation-stop'))
    await waitFor(() => expect(onTranscript).toHaveBeenCalledWith('quick'))

    const late = new FakeSentinel()
    await act(async () => { pending.resolve(late) })
    expect(late.released).toBe(true)
  })

  it('records normally when the lock is refused, without telling the user', async () => {
    installMicrophone()
    const { request } = installWakeLock(async () => { throw notAllowed() })
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(200, { text: 'denied but fine' })))
    const { onTranscript } = renderButton()
    await startRecording()
    await waitFor(() => expect(request).toHaveBeenCalled())
    fireEvent.click(screen.getByTestId('dictation-stop'))
    await waitFor(() => expect(onTranscript).toHaveBeenCalledWith('denied but fine'))
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('records normally in a browser without the API', async () => {
    installMicrophone()
    removeWakeLock()
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(200, { text: 'no api' })))
    const { onTranscript } = renderButton()
    await startRecording()
    fireEvent.click(screen.getByTestId('dictation-stop'))
    await waitFor(() => expect(onTranscript).toHaveBeenCalledWith('no api'))
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('takes the lock again when the user returns to the page mid-recording', async () => {
    installMicrophone()
    const { request, sentinels } = installWakeLock()
    renderButton()
    await startRecording()
    await waitFor(() => expect(sentinels).toHaveLength(1))

    act(() => { setVisibility('hidden') })
    await act(async () => { await sentinels[0].release() })
    act(() => { setVisibility('visible') })
    await waitFor(() => expect(request).toHaveBeenCalledTimes(2))
    expect(sentinels[1].released).toBe(false)

    fireEvent.click(screen.getByTestId('dictation-cancel'))
    expect(sentinels[1].released).toBe(true)
  })
})

// --- interrupted recordings ------------------------------------------------

describe('an interrupted recording', () => {
  it('transcribes the audio captured before the microphone track ended, and says so', async () => {
    const { track } = installMicrophone()
    const { sentinels } = installWakeLock()
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(200, { text: 'first half' }))
    vi.stubGlobal('fetch', fetchMock)
    const { onTranscript } = renderButton()
    await startRecording()
    await waitFor(() => expect(sentinels).toHaveLength(1))

    // The OS takes the microphone back (screen off, another app).
    act(() => { track.dispatchEvent(new Event('ended')) })

    await waitFor(() => expect(onTranscript).toHaveBeenCalledWith('first half', { interrupted: true }))
    expect(toast.error).toHaveBeenCalledWith(INTERRUPTED_KEPT_MESSAGE)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(sentinels[0].released).toBe(true)
    await screen.findByTestId('dictation-start')
  })

  it('treats a recorder that stops by itself as interrupted', async () => {
    installMicrophone()
    installWakeLock()
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(200, { text: 'kept' })))
    const { onTranscript } = renderButton()
    await startRecording()
    act(() => { FakeRecorder.instances[0].stopBySystem() })
    await waitFor(() => expect(onTranscript).toHaveBeenCalledWith('kept', { interrupted: true }))
    expect(toast.error).toHaveBeenCalledWith(INTERRUPTED_KEPT_MESSAGE)
  })

  it('keeps the audio after a recorder error', async () => {
    installMicrophone()
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(200, { text: 'before the error' })))
    const { onTranscript } = renderButton()
    await startRecording()
    act(() => { FakeRecorder.instances[0].fail() })
    await waitFor(() => expect(onTranscript).toHaveBeenCalledWith('before the error', { interrupted: true }))
    expect(toast.error).toHaveBeenCalledWith(INTERRUPTED_KEPT_MESSAGE)
    expect(toast.error).toHaveBeenCalledTimes(1)
  })

  it('does not stay stuck on Recording when the recorder errors without a stop event', async () => {
    const { track } = installMicrophone()
    const { sentinels } = installWakeLock()
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(200, { text: 'rescued' })))
    const { onTranscript } = renderButton()
    await startRecording()
    await waitFor(() => expect(sentinels).toHaveLength(1))
    const recorder = FakeRecorder.instances[0]
    recorder.firesStop = false
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] })
    act(() => { recorder.fail() })
    expect(screen.getByTestId('dictation-stop')).toBeTruthy()
    await act(async () => { vi.advanceTimersByTime(1000) })
    vi.useRealTimers()
    await waitFor(() => expect(onTranscript).toHaveBeenCalledWith('rescued', { interrupted: true }))
    expect(track.stop).toHaveBeenCalled()
    expect(sentinels[0].released).toBe(true)
  })

  it('tells the user to try again when nothing was captured', async () => {
    const { track } = installMicrophone()
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    const { onTranscript } = renderButton()
    await startRecording()
    FakeRecorder.instances[0].hasData = false
    act(() => { track.dispatchEvent(new Event('ended')) })
    await screen.findByTestId('dictation-start')
    expect(toast.error).toHaveBeenCalledWith(INTERRUPTED_EMPTY_MESSAGE)
    expect(fetchMock).not.toHaveBeenCalled()
    expect(onTranscript).not.toHaveBeenCalled()
  })

  it('is not reported for a stop or a cancel', async () => {
    const { track } = installMicrophone()
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(200, { text: 'normal' })))
    const { onTranscript } = renderButton()
    await startRecording()
    fireEvent.click(screen.getByTestId('dictation-stop'))
    await waitFor(() => expect(onTranscript).toHaveBeenCalledWith('normal'))
    // Stopping the track ourselves does not fire `ended`, and a late one is ignored.
    act(() => { track.dispatchEvent(new Event('ended')) })
    await screen.findByTestId('dictation-start')

    await startRecording()
    fireEvent.click(screen.getByTestId('dictation-cancel'))
    act(() => { track.dispatchEvent(new Event('ended')) })
    expect(toast.error).not.toHaveBeenCalled()
    expect(onTranscript).toHaveBeenCalledTimes(1)
  })
})
