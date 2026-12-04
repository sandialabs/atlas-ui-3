/**
 * Issue #1266: the recovery controller that tells an expired login from an
 * outage, sends the tab through sign-in once, and never loops.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest'
import {
  API_FAILURE_PROBE_INTERVAL_MS,
  AUTH_STATE_OK,
  AUTH_STATE_REDIRECTING,
  AUTH_STATE_REQUIRED,
  PROBE_AUTH,
  PROBE_OK,
  PROBE_UNAVAILABLE,
  REAUTH_ATTEMPT_KEY,
  REAUTH_COOLDOWN_MS,
  SESSION_PROBE_PATH,
  classifyProbeResponse,
  createAuthRecovery,
  installAuthFailureInterceptor,
  isSameOriginApiRequest,
} from '../utils/authRecovery'
import {
  REAUTH_SNAPSHOT_KEY,
  REAUTH_SNAPSHOT_MAX_AGE_MS,
  discardReauthSnapshot,
  hasReauthSnapshot,
  saveReauthSnapshot,
  takeReauthSnapshot,
} from '../utils/reauthConversationSnapshot'

const memoryStorage = () => {
  const map = new Map()
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, String(v)),
    removeItem: (k) => map.delete(k),
    map,
  }
}

const response = (status, body = {}, type = 'basic') => ({
  status,
  ok: status >= 200 && status < 300,
  type,
  json: async () => body,
})

const silentLogger = { warn: vi.fn(), error: vi.fn(), info: vi.fn() }

describe('classifyProbeResponse', () => {
  it('maps 200 to ok, 401 and redirects to auth, everything else to unavailable', () => {
    expect(classifyProbeResponse(response(200))).toBe(PROBE_OK)
    expect(classifyProbeResponse(response(401))).toBe(PROBE_AUTH)
    expect(classifyProbeResponse({ status: 0, ok: false, type: 'opaqueredirect' })).toBe(PROBE_AUTH)
    expect(classifyProbeResponse(response(502))).toBe(PROBE_UNAVAILABLE)
    expect(classifyProbeResponse(response(503))).toBe(PROBE_UNAVAILABLE)
    // 403 is "signed in but not allowed": signing in again would not help.
    expect(classifyProbeResponse(response(403))).toBe(PROBE_UNAVAILABLE)
    expect(classifyProbeResponse(null)).toBe(PROBE_UNAVAILABLE)
  })
})

describe('isSameOriginApiRequest', () => {
  const origin = 'https://atlas.example'
  it('matches same-origin /api/ calls only', () => {
    expect(isSameOriginApiRequest('/api/config', origin)).toBe(true)
    expect(isSameOriginApiRequest('https://atlas.example/api/x', origin)).toBe(true)
    expect(isSameOriginApiRequest({ url: '/api/x' }, origin)).toBe(true)
    expect(isSameOriginApiRequest('/assets/app.js', origin)).toBe(false)
    expect(isSameOriginApiRequest('https://idp.example/api/x', origin)).toBe(false)
  })
})

describe('createAuthRecovery', () => {
  let storage
  let fetchImpl
  let navigate
  let clock
  let recovery

  const build = () => createAuthRecovery({
    fetchImpl,
    storage,
    navigate,
    currentUrl: () => 'https://atlas.example/chat?x=1',
    now: () => clock,
    logger: silentLogger,
  })

  beforeEach(() => {
    storage = memoryStorage()
    fetchImpl = vi.fn(async () => response(200, { user: 'alice@example.com' }))
    navigate = vi.fn()
    clock = 1_000_000
    recovery = build()
  })

  it('probes the session endpoint without following redirects or caching', async () => {
    const outcome = await recovery.probe()
    expect(outcome).toEqual({ result: PROBE_OK, user: 'alice@example.com' })
    const [url, init] = fetchImpl.mock.calls[0]
    expect(url).toBe(SESSION_PROBE_PATH)
    expect(init.redirect).toBe('manual')
    expect(init.cache).toBe('no-store')
    expect(init.credentials).toBe('same-origin')
  })

  it('shares one in-flight probe between concurrent callers', async () => {
    await Promise.all([recovery.probe(), recovery.probe(), recovery.check('a')])
    expect(fetchImpl).toHaveBeenCalledTimes(1)
  })

  it('treats a thrown fetch as unavailable, never as an auth failure', async () => {
    fetchImpl.mockRejectedValue(new TypeError('Failed to fetch'))
    const outcome = await recovery.check('websocket reconnect')
    expect(outcome.result).toBe(PROBE_UNAVAILABLE)
    expect(navigate).not.toHaveBeenCalled()
    expect(recovery.getState()).toBe(AUTH_STATE_OK)
  })

  it('sends an expired session through sign-in, back to the same page', async () => {
    fetchImpl.mockResolvedValue(response(401))
    await recovery.check('websocket reconnect')
    expect(navigate).toHaveBeenCalledWith('https://atlas.example/chat?x=1')
    expect(recovery.getState()).toBe(AUTH_STATE_REDIRECTING)
    expect(JSON.parse(storage.getItem(REAUTH_ATTEMPT_KEY)).at).toBe(clock)
  })

  it('treats a redirect (an authenticating proxy) as an auth failure', async () => {
    fetchImpl.mockResolvedValue({ status: 0, ok: false, type: 'opaqueredirect' })
    await recovery.check('dormant tab')
    expect(navigate).toHaveBeenCalledTimes(1)
  })

  it('does not loop: a second failure soon after a redirect asks the user instead', async () => {
    fetchImpl.mockResolvedValue(response(401))
    await recovery.check('first')
    expect(navigate).toHaveBeenCalledTimes(1)

    // The tab came back from the identity provider and is still refused.
    clock += 5_000
    const reloaded = build()
    await reloaded.check('after sign-in')
    expect(navigate).toHaveBeenCalledTimes(1)
    expect(reloaded.getState()).toBe(AUTH_STATE_REQUIRED)
    expect(reloaded.isAuthRequired()).toBe(true)

    // The user's own click is always honoured.
    reloaded.reauthenticate({ manual: true })
    expect(navigate).toHaveBeenCalledTimes(2)
  })

  it('redirects automatically again once the cooldown has passed', async () => {
    storage.setItem(REAUTH_ATTEMPT_KEY, JSON.stringify({ at: clock - REAUTH_COOLDOWN_MS - 1 }))
    fetchImpl.mockResolvedValue(response(401))
    await recovery.check('later expiry')
    expect(navigate).toHaveBeenCalledTimes(1)
  })

  it('stays asked once asked: no automatic redirect after the cooldown either', async () => {
    storage.setItem(REAUTH_ATTEMPT_KEY, JSON.stringify({ at: clock }))
    fetchImpl.mockResolvedValue(response(401))
    await recovery.check('first')
    expect(recovery.getState()).toBe(AUTH_STATE_REQUIRED)

    clock += 10 * REAUTH_COOLDOWN_MS
    await recovery.check('slow re-check')
    expect(navigate).not.toHaveBeenCalled()
    expect(recovery.getState()).toBe(AUTH_STATE_REQUIRED)
  })

  it('a manual sign-in can name its destination', () => {
    recovery.reauthenticate({ manual: true, url: '/auth/oidc/login?next=%2Fchat' })
    expect(navigate).toHaveBeenCalledWith('/auth/oidc/login?next=%2Fchat')
  })

  it('never redirects automatically without storage for the loop guard', async () => {
    storage = null
    recovery = build()
    fetchImpl.mockResolvedValue(response(401))
    await recovery.check('x')
    expect(navigate).not.toHaveBeenCalled()
    expect(recovery.getState()).toBe(AUTH_STATE_REQUIRED)
  })

  it('a successful probe clears the record and the required state', async () => {
    storage.setItem(REAUTH_ATTEMPT_KEY, JSON.stringify({ at: clock }))
    fetchImpl.mockResolvedValue(response(401))
    await recovery.check('x')
    expect(recovery.getState()).toBe(AUTH_STATE_REQUIRED)
    const states = []
    recovery.subscribe((s) => states.push(s))

    fetchImpl.mockResolvedValue(response(200, { user: 'alice@example.com' }))
    await recovery.check('signed in elsewhere')
    expect(recovery.getState()).toBe(AUTH_STATE_OK)
    expect(storage.getItem(REAUTH_ATTEMPT_KEY)).toBeNull()
    expect(states).toEqual([AUTH_STATE_OK])
  })

  it('lets the page save its state just before the sign-in navigation', async () => {
    const order = []
    recovery.onBeforeReauth(() => order.push('saved'))
    navigate.mockImplementation(() => order.push('navigated'))
    fetchImpl.mockResolvedValue(response(401))
    await recovery.check('x')
    expect(order).toEqual(['saved', 'navigated'])
  })

  it('throttles probes triggered by failing API calls', async () => {
    recovery.reportApiFailure('/api/a')
    recovery.reportApiFailure('/api/b')
    await Promise.resolve()
    await new Promise((r) => setTimeout(r, 0))
    expect(fetchImpl).toHaveBeenCalledTimes(1)

    clock += API_FAILURE_PROBE_INTERVAL_MS - 1
    recovery.reportApiFailure('/api/c')
    expect(fetchImpl).toHaveBeenCalledTimes(1)

    clock += 2
    recovery.reportApiFailure('/api/d')
    expect(fetchImpl).toHaveBeenCalledTimes(2)
  })

  it('stops probing for API failures once sign-in is required', async () => {
    storage.setItem(REAUTH_ATTEMPT_KEY, JSON.stringify({ at: clock }))
    fetchImpl.mockResolvedValue(response(401))
    await recovery.check('x')
    clock += 10 * API_FAILURE_PROBE_INTERVAL_MS
    recovery.reportApiFailure('/api/config')
    expect(fetchImpl).toHaveBeenCalledTimes(1)
  })
})

describe('installAuthFailureInterceptor', () => {
  const makeTarget = (impl) => ({ fetch: vi.fn(impl), location: { origin: 'https://atlas.example' } })

  it('reports same-origin API 401s and network failures, and passes results through', async () => {
    const recovery = { reportApiFailure: vi.fn() }
    const target = makeTarget(async (url) => (url === '/api/fail' ? response(401) : response(200)))
    installAuthFailureInterceptor(recovery, target)

    const res = await target.fetch('/api/fail')
    expect(res.status).toBe(401)
    expect(recovery.reportApiFailure).toHaveBeenCalledWith('/api/fail')

    await target.fetch('/api/ok')
    await target.fetch('/assets/x.css')
    expect(recovery.reportApiFailure).toHaveBeenCalledTimes(1)
  })

  it('reports a thrown API fetch but not an abort, and rethrows', async () => {
    const recovery = { reportApiFailure: vi.fn() }
    const abort = Object.assign(new Error('aborted'), { name: 'AbortError' })
    const target = makeTarget(async (url) => {
      throw url === '/api/abort' ? abort : new TypeError('Failed to fetch')
    })
    installAuthFailureInterceptor(recovery, target)
    await expect(target.fetch('/api/config')).rejects.toThrow('Failed to fetch')
    await expect(target.fetch('/api/abort')).rejects.toBe(abort)
    expect(recovery.reportApiFailure).toHaveBeenCalledTimes(1)
  })

  it('never reports the probe itself, and installs only once', async () => {
    const recovery = { reportApiFailure: vi.fn() }
    const target = makeTarget(async () => response(401))
    const restore = installAuthFailureInterceptor(recovery, target)
    const wrapped = target.fetch
    installAuthFailureInterceptor(recovery, target)
    expect(target.fetch).toBe(wrapped)
    await target.fetch(SESSION_PROBE_PATH)
    expect(recovery.reportApiFailure).not.toHaveBeenCalled()
    restore()
    expect(target.fetch).not.toBe(wrapped)
  })
})

describe('reauth conversation snapshot', () => {
  const snapshot = { id: null, messages: [{ role: 'user', content: 'hi' }], canvasContent: '', metadata: {} }

  it('round-trips for the same user, once', () => {
    const storage = memoryStorage()
    expect(saveReauthSnapshot(snapshot, 'alice@example.com', { storage, now: () => 0 })).toBe(true)
    expect(hasReauthSnapshot({ storage })).toBe(true)
    expect(takeReauthSnapshot('alice@example.com', { storage, now: () => 1000 })).toEqual(snapshot)
    expect(storage.getItem(REAUTH_SNAPSHOT_KEY)).toBeNull()
    expect(takeReauthSnapshot('alice@example.com', { storage, now: () => 1000 })).toBeNull()
  })

  it('is never handed to a different user, and is discarded', () => {
    const storage = memoryStorage()
    saveReauthSnapshot(snapshot, 'alice@example.com', { storage, now: () => 0 })
    expect(takeReauthSnapshot('mallory@example.com', { storage, now: () => 0 })).toBeNull()
    expect(storage.getItem(REAUTH_SNAPSHOT_KEY)).toBeNull()
  })

  it('can be dropped unread', () => {
    const storage = memoryStorage()
    saveReauthSnapshot(snapshot, 'alice@example.com', { storage, now: () => 0 })
    discardReauthSnapshot({ storage })
    expect(hasReauthSnapshot({ storage })).toBe(false)
  })

  it('expires', () => {
    const storage = memoryStorage()
    saveReauthSnapshot(snapshot, 'alice@example.com', { storage, now: () => 0 })
    expect(takeReauthSnapshot('alice@example.com', { storage, now: () => REAUTH_SNAPSHOT_MAX_AGE_MS + 1 })).toBeNull()
  })

  it('keeps nothing for an empty conversation or an unknown user', () => {
    const storage = memoryStorage()
    expect(saveReauthSnapshot({ ...snapshot, messages: [] }, 'alice@example.com', { storage })).toBe(false)
    expect(saveReauthSnapshot(snapshot, '', { storage })).toBe(false)
    expect(storage.map.size).toBe(0)
  })
})
