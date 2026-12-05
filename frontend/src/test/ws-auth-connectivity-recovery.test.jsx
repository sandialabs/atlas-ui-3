/**
 * Issue #1266: the WebSocket lifecycle tells an expired login from a lost
 * connection and recovers from each -- backend restarts, network drops,
 * session expiry, dormant tabs and sleeping machines -- without polling a 401
 * forever or looping through the identity provider.
 */

import React from 'react'
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, act } from '@testing-library/react'
import { WSProvider, useWS, DORMANT_THRESHOLD_MS, PONG_TIMEOUT_MS } from '../contexts/WSContext'
import {
  AUTH_STATE_REDIRECTING,
  AUTH_STATE_REQUIRED,
  REAUTH_ATTEMPT_KEY,
  SESSION_PROBE_PATH,
  createAuthRecovery,
} from '../utils/authRecovery'

class FakeWebSocket {
  static instances = []
  static OPEN = 1
  static CONNECTING = 0
  static CLOSING = 2
  static CLOSED = 3
  constructor(url) {
    FakeWebSocket.instances.push(this)
    this.url = url
    this.readyState = FakeWebSocket.CONNECTING
    this.sent = []
    this.onopen = null
    this.onmessage = null
    this.onclose = null
    this.onerror = null
  }
  send(frame) {
    this.sent.push(JSON.parse(frame))
  }
  close() {
    this.readyState = FakeWebSocket.CLOSED
  }
  // Test helpers
  open() {
    this.readyState = FakeWebSocket.OPEN
    this.onopen?.()
  }
  receive(frame) {
    this.onmessage?.({ data: JSON.stringify(frame) })
  }
  drop(code = 1006, reason = '') {
    this.readyState = FakeWebSocket.CLOSED
    this.onclose?.({ code, reason })
  }
}

const memoryStorage = () => {
  const map = new Map()
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, String(v)),
    removeItem: (k) => map.delete(k),
  }
}

const ok = () => ({ status: 200, ok: true, type: 'basic', json: async () => ({ user: 'alice@example.com' }) })
const unauthorized = () => ({ status: 401, ok: false, type: 'basic', json: async () => ({}) })
const down = () => Promise.reject(new TypeError('Failed to fetch'))

let visibility = 'visible'
const setVisibility = (state) => {
  visibility = state
  document.dispatchEvent(new Event('visibilitychange'))
}

describe('WebSocket auth and connectivity recovery (issue #1266)', () => {
  let ws
  let fetchImpl
  let navigate
  let storage
  let recovery
  let received

  const Probe = () => {
    ws = useWS()
    return null
  }

  const advance = async (ms) => {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms)
    })
  }

  const probes = () => fetchImpl.mock.calls.filter(([url]) => url === SESSION_PROBE_PATH).length
  const sockets = () => FakeWebSocket.instances
  const latest = () => sockets()[sockets().length - 1]

  const mount = () => {
    render(
      <WSProvider recovery={recovery}>
        <Probe />
      </WSProvider>
    )
    act(() => {
      ws.addMessageHandler((data) => received.push(data))
    })
  }

  const openStable = async () => {
    act(() => latest().open())
    // Past STABLE_CONNECTION_MS: the connection counts as established.
    await advance(10_500)
  }

  beforeEach(() => {
    vi.useFakeTimers()
    vi.stubGlobal('WebSocket', FakeWebSocket)
    FakeWebSocket.instances = []
    visibility = 'visible'
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility })
    fetchImpl = vi.fn(async () => ok())
    navigate = vi.fn()
    storage = memoryStorage()
    received = []
    recovery = createAuthRecovery({
      fetchImpl,
      storage,
      navigate,
      currentUrl: () => 'http://localhost/chat',
      logger: { warn: vi.fn(), error: vi.fn(), info: vi.fn() },
    })
    vi.spyOn(console, 'info').mockImplementation(() => {})
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    vi.spyOn(console, 'error').mockImplementation(() => {})
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
    delete document.visibilityState
  })

  describe('backend restart and network interruption', () => {
    it('reconnects once the restarted backend answers, without asking anyone to sign in', async () => {
      mount()
      await openStable()
      const first = latest()
      act(() => first.onmessage({ data: JSON.stringify({ type: 'connection_session', session_id: 'sess-1' }) }))

      // The backend goes away and stays down for a while.
      fetchImpl.mockImplementation(down)
      act(() => first.drop(1006))
      expect(ws.isConnected).toBe(false)
      await advance(20_000)
      expect(probes()).toBeGreaterThanOrEqual(2)
      expect(navigate).not.toHaveBeenCalled()
      expect(ws.authRequired).toBe(false)

      // It is back: the next check reconnects and resumes the session.
      fetchImpl.mockImplementation(async () => ok())
      await advance(31_000)
      expect(sockets().length).toBeGreaterThan(1)
      const next = latest()
      expect(new URL(next.url).searchParams.get('resume_session')).toBe('sess-1')
      act(() => next.open())
      expect(ws.isConnected).toBe(true)
      expect(navigate).not.toHaveBeenCalled()
    })

    it('retries a refused handshake (a bare 1006) after checking the session', async () => {
      mount()
      // The upgrade never opened: the browser reports 1006 with no reason.
      act(() => latest().drop(1006))
      await advance(6_500)
      expect(probes()).toBe(1)
      expect(sockets().length).toBe(2)
      expect(navigate).not.toHaveBeenCalled()
    })

    it('checks the socket at once when the network comes back', async () => {
      mount()
      await openStable()
      act(() => window.dispatchEvent(new Event('online')))
      expect(latest().sent).toContainEqual({ type: 'connection_ping' })
    })
  })

  describe('session expiration', () => {
    it('sends an expired session through sign-in instead of polling a 401', async () => {
      mount()
      await openStable()
      fetchImpl.mockImplementation(async () => unauthorized())
      act(() => latest().drop(1006))
      await advance(1_000)

      expect(navigate).toHaveBeenCalledTimes(1)
      expect(navigate).toHaveBeenCalledWith('http://localhost/chat')
      expect(recovery.getState()).toBe(AUTH_STATE_REDIRECTING)
      expect(ws.authRequired).toBe(true)
      expect(ws.connectionStatus).toMatch(/^Unauthenticated/)

      // No reconnect attempts into a refused upgrade, and only a slow
      // re-check: a handful of probes in ten minutes, not one every few
      // seconds.
      const socketsBefore = sockets().length
      await advance(10 * 60_000)
      expect(probes()).toBeLessThanOrEqual(6)
      expect(sockets().length).toBe(socketsBefore)
      expect(navigate).toHaveBeenCalledTimes(1)
    })

    it('does not loop: right after a sign-in redirect, a second failure waits for the user', async () => {
      storage.setItem(REAUTH_ATTEMPT_KEY, JSON.stringify({ at: Date.now() }))
      fetchImpl.mockImplementation(async () => unauthorized())
      mount()
      act(() => latest().drop(1006))
      await advance(6_000)

      expect(navigate).not.toHaveBeenCalled()
      expect(recovery.getState()).toBe(AUTH_STATE_REQUIRED)
      expect(ws.authRequired).toBe(true)

      // The user signs in from another tab and comes back to this one.
      fetchImpl.mockImplementation(async () => ok())
      await act(async () => {
        window.dispatchEvent(new Event('focus'))
        await vi.advanceTimersByTimeAsync(0)
      })
      expect(ws.authRequired).toBe(false)
      expect(sockets().length).toBe(2)
      expect(storage.getItem(REAUTH_ATTEMPT_KEY)).toBeNull()
    })

    it('keeps re-checking while an authenticating proxy leaves the socket open', async () => {
      // The loop guard already ran, so the failure is not redirected.
      storage.setItem(REAUTH_ATTEMPT_KEY, JSON.stringify({ at: Date.now() }))
      mount()
      await openStable()
      const socket = latest()
      fetchImpl.mockImplementation(async () => unauthorized())
      await act(async () => {
        await recovery.check('API request /api/config')
      })
      expect(ws.authRequired).toBe(true)
      expect(ws.isConnected).toBe(true)

      // While sign-in is required the open socket is left alone.
      await advance(20_000)
      expect(sockets().length).toBe(1)
      expect(latest()).toBe(socket)

      // The user signs in in another tab; no browser event reaches this one.
      fetchImpl.mockImplementation(async () => ok())
      await advance(60_000)
      expect(ws.authRequired).toBe(false)
      expect(navigate).not.toHaveBeenCalled()
      // The socket was authenticated under the expired login: it is replaced
      // by one opened under the renewed login. The fake never opens it, so the
      // connect timeout may have retried it since.
      expect(sockets().length).toBeGreaterThan(1)
      expect(socket.readyState).toBe(FakeWebSocket.CLOSED)
    })

    it('reloads the page when the server names a different user', async () => {
      mount()
      await openStable()
      await act(async () => {
        await recovery.check('first look')
      })
      expect(sockets().length).toBe(1)

      // Someone else signed in from another tab: the socket, config and
      // transcript on this page all belong to alice.
      fetchImpl.mockImplementation(async () => ({
        status: 200, ok: true, type: 'basic', json: async () => ({ user: 'bob@example.com' }),
      }))
      await act(async () => {
        await recovery.check('API request /api/config')
      })
      expect(navigate).toHaveBeenCalledTimes(1)
      expect(navigate).toHaveBeenCalledWith('http://localhost/chat')
    })

    it('shows the banner for a failure confirmed before the provider subscribed', async () => {
      storage.setItem(REAUTH_ATTEMPT_KEY, JSON.stringify({ at: Date.now() }))
      // A child's effect runs before the provider's own effect subscribes:
      // the failure lands after the provider read the initial state and
      // before it listens for changes.
      const Early = () => {
        React.useEffect(() => {
          recovery.handleAuthFailure('early')
        }, [])
        return null
      }
      render(
        <WSProvider recovery={recovery}>
          <Early />
          <Probe />
        </WSProvider>
      )
      await advance(0)
      expect(recovery.getState()).toBe(AUTH_STATE_REQUIRED)
      expect(ws.authRequired).toBe(true)
    })

    it('the sign-in button is always honoured', async () => {
      storage.setItem(REAUTH_ATTEMPT_KEY, JSON.stringify({ at: Date.now() }))
      fetchImpl.mockImplementation(async () => unauthorized())
      mount()
      act(() => latest().drop(1006))
      await advance(6_000)
      expect(navigate).not.toHaveBeenCalled()
      act(() => ws.reauthenticate())
      expect(navigate).toHaveBeenCalledTimes(1)
    })

    it('settles a 4401 close at once: sign in again', async () => {
      mount()
      await openStable()
      fetchImpl.mockImplementation(async () => unauthorized())
      act(() => latest().drop(4401, 'OIDC session ended. Please sign in again.'))
      await advance(0)
      expect(ws.sessionEnded).toBe(true)
      expect(navigate).toHaveBeenCalledTimes(1)
    })

    it('reconnects after a 4401 when the user already signed in again', async () => {
      mount()
      await openStable()
      act(() => latest().drop(4401, 'OIDC session ended.'))
      await advance(0)
      expect(navigate).not.toHaveBeenCalled()
      expect(ws.sessionEnded).toBe(false)
      expect(sockets().length).toBe(2)
    })
  })

  describe('dormant browser tab', () => {
    const goDormant = async (ms = DORMANT_THRESHOLD_MS + 60_000) => {
      act(() => setVisibility('hidden'))
      await advance(ms)
      fetchImpl.mockClear()
    }

    it('replaces a socket that went dead while the tab was hidden', async () => {
      mount()
      await openStable()
      const stale = latest()
      act(() => stale.receive({ type: 'connection_session', session_id: 'sess-9' }))
      await goDormant()

      await act(async () => {
        setVisibility('visible')
        await vi.advanceTimersByTimeAsync(0)
      })
      expect(probes()).toBe(1)
      expect(stale.sent).toContainEqual({ type: 'connection_ping' })

      // The socket still says OPEN but nothing answers.
      await advance(PONG_TIMEOUT_MS + 100)
      expect(sockets().length).toBe(2)
      expect(new URL(latest().url).searchParams.get('resume_session')).toBe('sess-9')
      expect(navigate).not.toHaveBeenCalled()
    })

    it('a socket that closes with a ping outstanding is not reconnected twice', async () => {
      mount()
      await openStable()
      const stale = latest()
      await goDormant()
      await act(async () => {
        setVisibility('visible')
        await vi.advanceTimersByTimeAsync(0)
      })
      expect(stale.sent).toContainEqual({ type: 'connection_ping' })

      // The socket closes before any pong, and the backend is down: only the
      // close path's backoff may reconnect, never the ping's timeout.
      fetchImpl.mockImplementation(down)
      act(() => stale.drop(1006))
      await advance(PONG_TIMEOUT_MS + 100)
      expect(sockets().length).toBe(1)
    })

    it('keeps a socket that answers, and does not pass the pong to handlers', async () => {
      mount()
      await openStable()
      const live = latest()
      await goDormant()
      act(() => setVisibility('visible'))
      act(() => live.receive({ type: 'connection_pong' }))
      await advance(PONG_TIMEOUT_MS + 100)
      expect(sockets().length).toBe(1)
      expect(received.map((f) => f.type)).not.toContain('connection_pong')
    })

    it('sends a tab whose login expired overnight through sign-in, even with the socket up', async () => {
      mount()
      await openStable()
      await goDormant(8 * 60 * 60_000)
      fetchImpl.mockImplementation(async () => unauthorized())
      await act(async () => {
        setVisibility('visible')
        await vi.advanceTimersByTimeAsync(0)
      })
      expect(navigate).toHaveBeenCalledTimes(1)
    })

    it('does nothing special for a tab hidden only briefly', async () => {
      mount()
      await openStable()
      await goDormant(5_000)
      act(() => setVisibility('visible'))
      await advance(0)
      expect(probes()).toBe(0)
      expect(latest().sent).not.toContainEqual({ type: 'connection_ping' })
    })

    it('notices a machine that slept from a timer that fired late', async () => {
      mount()
      await openStable()
      fetchImpl.mockClear()
      // The clock jumps (suspend) without timers running, then they catch up.
      vi.setSystemTime(Date.now() + 30 * 60_000)
      await advance(5_100)
      expect(probes()).toBe(1)
      expect(latest().sent).toContainEqual({ type: 'connection_ping' })
    })

    it('checks a page restored from the back-forward cache', async () => {
      mount()
      await openStable()
      fetchImpl.mockClear()
      const event = new Event('pageshow')
      event.persisted = true
      await act(async () => {
        window.dispatchEvent(event)
        await vi.advanceTimersByTimeAsync(0)
      })
      expect(probes()).toBe(1)
      expect(latest().sent).toContainEqual({ type: 'connection_ping' })
    })
  })
})
