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
  PROBE_TIMEOUT_MS,
  REAUTH_PENDING_MAX_AGE_MS,
  SESSION_PROBE_PATH,
  classifyProbeResponse,
  createAuthRecovery,
  installAuthFailureInterceptor,
  isSameOriginApiRequest,
  isSameOriginNavigationUrl,
  wasRedirectedOutOfApi,
} from '../utils/authRecovery'
import {
  REAUTH_SNAPSHOT_KEY,
  REAUTH_SNAPSHOT_MAX_AGE_MS,
  discardReauthSnapshot,
  hasReauthSnapshot,
  peekReauthSnapshot,
  saveReauthSnapshot,
  takeReauthSnapshot,
  serverRecordCoversSnapshot,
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
    currentOrigin: () => 'https://atlas.example',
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

  it('does not loop however long the sign-in at the identity provider took', async () => {
    fetchImpl.mockResolvedValue(response(401))
    await recovery.check('expiry')
    expect(navigate).toHaveBeenCalledTimes(1)

    // The user spent ten minutes at the identity provider; the tab reloads
    // (in-memory state gone) and is still refused.
    clock += 10 * 60 * 1000
    const reloaded = build()
    expect(reloaded.hasPendingReauth()).toBe(true)
    await reloaded.check('return from sign-in')
    expect(navigate).toHaveBeenCalledTimes(1)
    expect(reloaded.getState()).toBe(AUTH_STATE_REQUIRED)
  })

  it('a successful return from sign-in clears the record, re-arming the next automatic redirect', async () => {
    storage.setItem(REAUTH_ATTEMPT_KEY, JSON.stringify({ at: clock }))
    expect(recovery.hasPendingReauth()).toBe(true)
    await recovery.check('return from sign-in')
    expect(recovery.hasPendingReauth()).toBe(false)

    fetchImpl.mockResolvedValue(response(401))
    await recovery.check('next expiry')
    expect(navigate).toHaveBeenCalledTimes(1)
  })

  it('ignores a record older than the pending window', async () => {
    storage.setItem(REAUTH_ATTEMPT_KEY, JSON.stringify({ at: clock - REAUTH_PENDING_MAX_AGE_MS - 1 }))
    fetchImpl.mockResolvedValue(response(401))
    await recovery.check('later expiry')
    expect(navigate).toHaveBeenCalledTimes(1)
  })

  it('stays asked once asked: no automatic redirect after the cooldown either', async () => {
    storage.setItem(REAUTH_ATTEMPT_KEY, JSON.stringify({ at: clock }))
    fetchImpl.mockResolvedValue(response(401))
    await recovery.check('first')
    expect(recovery.getState()).toBe(AUTH_STATE_REQUIRED)

    clock += 10 * REAUTH_PENDING_MAX_AGE_MS
    await recovery.check('slow re-check')
    expect(navigate).not.toHaveBeenCalled()
    expect(recovery.getState()).toBe(AUTH_STATE_REQUIRED)
  })

  it('a manual sign-in can name its destination', () => {
    recovery.reauthenticate({ manual: true, url: '/auth/oidc/login?next=%2Fchat' })
    expect(navigate).toHaveBeenCalledWith('/auth/oidc/login?next=%2Fchat')
  })

  it('refuses a sign-in destination on another origin and reloads the page instead', () => {
    recovery.reauthenticate({ manual: true, url: 'https://evil.example/phish' })
    recovery.reauthenticate({ manual: true, url: 'javascript:alert(1)' })
    expect(navigate).toHaveBeenNthCalledWith(1, 'https://atlas.example/chat?x=1')
    expect(navigate).toHaveBeenNthCalledWith(2, 'https://atlas.example/chat?x=1')
  })

  it('gives up on a hung probe after the timeout, even without AbortSignal.timeout', async () => {
    vi.useFakeTimers()
    const savedTimeout = AbortSignal.timeout
    try {
      // An older browser: no AbortSignal.timeout, and a fetch that never
      // settles and ignores the abort.
      AbortSignal.timeout = undefined
      fetchImpl.mockImplementation(() => new Promise(() => {}))
      const outcome = recovery.check('hung')
      await vi.advanceTimersByTimeAsync(PROBE_TIMEOUT_MS)
      await expect(outcome).resolves.toEqual({ result: PROBE_UNAVAILABLE, user: undefined })
      // The next probe is a new request, not the stuck one.
      fetchImpl.mockResolvedValue(response(200, { user: 'alice@example.com' }))
      await expect(recovery.probe()).resolves.toEqual({ result: PROBE_OK, user: 'alice@example.com' })
    } finally {
      AbortSignal.timeout = savedTimeout
      vi.useRealTimers()
    }
  })

  it('aborts the probe request when it times out', async () => {
    vi.useFakeTimers()
    try {
      let signal
      fetchImpl.mockImplementation((_, init) => {
        signal = init.signal
        return new Promise(() => {})
      })
      const outcome = recovery.probe()
      await vi.advanceTimersByTimeAsync(PROBE_TIMEOUT_MS)
      await outcome
      expect(signal.aborted).toBe(true)
    } finally {
      vi.useRealTimers()
    }
  })

  it('reports a renewal when a probe ends an auth failure', async () => {
    const renewed = vi.fn()
    recovery.onSessionRenewed(renewed)
    storage.setItem(REAUTH_ATTEMPT_KEY, JSON.stringify({ at: clock }))
    fetchImpl.mockResolvedValue(response(401))
    await recovery.check('expired')
    expect(recovery.getState()).toBe(AUTH_STATE_REQUIRED)
    expect(renewed).not.toHaveBeenCalled()

    fetchImpl.mockResolvedValue(response(200, { user: 'alice@example.com' }))
    await recovery.check('signed in elsewhere')
    expect(renewed).toHaveBeenCalledTimes(1)
    expect(renewed).toHaveBeenCalledWith({ userChanged: false, previousState: AUTH_STATE_REQUIRED })

    // Healthy probes after that are quiet.
    await recovery.check('again')
    expect(renewed).toHaveBeenCalledTimes(1)
  })

  it('reloads the whole page when the server names a different user', async () => {
    const renewed = vi.fn()
    const prepared = vi.fn()
    recovery.onSessionRenewed(renewed)
    recovery.onBeforeReauth(prepared)
    await recovery.check('first')
    expect(recovery.getConfirmedUser()).toBe('alice@example.com')

    fetchImpl.mockResolvedValue(response(200, { user: 'bob@example.com' }))
    await recovery.check('another tab signed in as someone else')
    // The socket, config and transcript all belong to alice: reload as bob.
    expect(navigate).toHaveBeenCalledWith('https://atlas.example/chat?x=1')
    expect(recovery.getState()).toBe(AUTH_STATE_REDIRECTING)
    // Nothing of alice's is kept for the reload, and no sign-in is recorded.
    expect(prepared).not.toHaveBeenCalled()
    expect(storage.getItem(REAUTH_ATTEMPT_KEY)).toBeNull()
    expect(renewed).not.toHaveBeenCalled()
  })

  it('takes the page\'s own user as the baseline, so a change before the first probe is noticed', async () => {
    recovery.setBaselineUser('alice@example.com')
    fetchImpl.mockResolvedValue(response(200, { user: 'bob@example.com' }))
    await recovery.check('first probe after another tab switched accounts')
    expect(navigate).toHaveBeenCalledTimes(1)

    // A baseline never overrides a user a probe already confirmed.
    const fresh = build()
    fetchImpl.mockResolvedValue(response(200, { user: 'carol@example.com' }))
    await fresh.check('first')
    fresh.setBaselineUser('stale@example.com')
    expect(fresh.getConfirmedUser()).toBe('carol@example.com')
  })

  it('treats a 403 probe as a server problem and says why', async () => {
    fetchImpl.mockResolvedValue(response(403))
    const outcome = await recovery.check('proxy answering 403')
    expect(outcome.result).toBe(PROBE_UNAVAILABLE)
    expect(navigate).not.toHaveBeenCalled()
    expect(silentLogger.warn).toHaveBeenCalledWith(expect.stringContaining('refused with 403'))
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

describe('isSameOriginNavigationUrl', () => {
  const origin = 'https://atlas.example'
  it('accepts same-origin http(s) URLs only', () => {
    expect(isSameOriginNavigationUrl('/auth/oidc/login?next=%2F', origin)).toBe(true)
    expect(isSameOriginNavigationUrl('https://atlas.example/chat', origin)).toBe(true)
    expect(isSameOriginNavigationUrl('https://idp.example/login', origin)).toBe(false)
    expect(isSameOriginNavigationUrl('//evil.example/x', origin)).toBe(false)
    expect(isSameOriginNavigationUrl('javascript:alert(1)', origin)).toBe(false)
    expect(isSameOriginNavigationUrl('', origin)).toBe(false)
  })
})

describe('wasRedirectedOutOfApi', () => {
  const origin = 'https://atlas.example'
  it('flags a followed redirect that left the API', () => {
    expect(wasRedirectedOutOfApi({ redirected: true, url: 'https://atlas.example/login?next=%2F' }, origin)).toBe(true)
    expect(wasRedirectedOutOfApi({ redirected: true, url: 'https://idp.example/authorize' }, origin)).toBe(true)
    expect(wasRedirectedOutOfApi({ redirected: true, url: 'https://atlas.example/api/v2/config' }, origin)).toBe(false)
    expect(wasRedirectedOutOfApi({ redirected: false, url: 'https://atlas.example/login' }, origin)).toBe(false)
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

  it('does not report a timed-out or aborted signal as a server failure', async () => {
    const recovery = { reportApiFailure: vi.fn() }
    const timeout = Object.assign(new Error('timed out'), { name: 'TimeoutError' })
    const target = makeTarget(async () => { throw timeout })
    installAuthFailureInterceptor(recovery, target)
    await expect(target.fetch('/api/config')).rejects.toBe(timeout)
    const controller = new AbortController()
    controller.abort()
    target.fetch.atlasAuthIntercepted = true
    const odd = Object.assign(new Error('odd'), { name: 'Error' })
    const target2 = makeTarget(async () => { throw odd })
    installAuthFailureInterceptor(recovery, target2)
    await expect(target2.fetch('/api/config', { signal: controller.signal })).rejects.toBe(odd)
    expect(recovery.reportApiFailure).not.toHaveBeenCalled()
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

  it('reports an API call that a followed redirect turned into a same-origin sign-in page', async () => {
    const recovery = { reportApiFailure: vi.fn() }
    const target = makeTarget(async (url) => (url === '/api/config'
      ? { status: 200, ok: true, type: 'basic', redirected: true, url: 'https://atlas.example/login?next=%2Fapi%2Fconfig' }
      : { status: 200, ok: true, type: 'basic', redirected: true, url: 'https://atlas.example/api/moved' }))
    installAuthFailureInterceptor(recovery, target)
    const res = await target.fetch('/api/config')
    expect(res.status).toBe(200)
    expect(recovery.reportApiFailure).toHaveBeenCalledWith('/api/config')
    // A redirect that stays inside the API is not a sign-in.
    await target.fetch('/api/old')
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

  it('peeks without removing, so a failed restore keeps the only copy', () => {
    const storage = memoryStorage()
    saveReauthSnapshot(snapshot, 'alice@example.com', { storage, now: () => 0 })
    expect(peekReauthSnapshot('alice@example.com', { storage, now: () => 1000 })).toEqual(snapshot)
    expect(peekReauthSnapshot('alice@example.com', { storage, now: () => 1000 })).toEqual(snapshot)
    expect(hasReauthSnapshot({ storage })).toBe(true)
  })

  it('peeking drops a copy that can never be used', () => {
    const storage = memoryStorage()
    saveReauthSnapshot(snapshot, 'alice@example.com', { storage, now: () => 0 })
    expect(peekReauthSnapshot('mallory@example.com', { storage, now: () => 0 })).toBeNull()
    expect(hasReauthSnapshot({ storage })).toBe(false)
    saveReauthSnapshot(snapshot, 'alice@example.com', { storage, now: () => 0 })
    expect(peekReauthSnapshot('alice@example.com', { storage, now: () => REAUTH_SNAPSHOT_MAX_AGE_MS + 1 })).toBeNull()
    expect(hasReauthSnapshot({ storage })).toBe(false)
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

describe('serverRecordCoversSnapshot', () => {
  const prompt = (content) => ({ role: 'user', content, message_type: 'chat' })
  const answer = (content) => ({ role: 'assistant', content, message_type: 'chat' })
  const kept = [prompt('one'), answer('first'), prompt('two'), answer('second')]

  it('accepts a record holding every turn, or more', () => {
    expect(serverRecordCoversSnapshot({ messages: kept }, kept)).toBe(true)
    expect(serverRecordCoversSnapshot({ messages: [...kept, prompt('three'), answer('third')] }, kept)).toBe(true)
  })

  it('refuses a nonempty record missing the latest prompt', () => {
    expect(serverRecordCoversSnapshot({ messages: kept.slice(0, 2) }, kept)).toBe(false)
  })

  it('refuses a record that stops at the prompt the tab has an answer to', () => {
    expect(serverRecordCoversSnapshot({ messages: kept.slice(0, 3) }, kept)).toBe(false)
  })

  it('accepts a record whose run is still writing the answer', () => {
    expect(serverRecordCoversSnapshot({ messages: kept.slice(0, 3), in_flight: true }, kept)).toBe(true)
  })

  it('accepts a record when the tab copy ends with an unanswered prompt', () => {
    const unanswered = kept.slice(0, 3)
    expect(serverRecordCoversSnapshot({ messages: unanswered }, unanswered)).toBe(true)
  })

  it('counts turns, not tool rows, system notes or blank bubbles', () => {
    const tabCopy = [
      ...kept,
      { role: 'system', content: 'note', message_type: 'system' },
      { role: 'assistant', content: '', message_type: 'chat' },
      { role: 'assistant', content: 'tool', message_type: 'tool_call' },
    ]
    expect(serverRecordCoversSnapshot({ messages: kept }, tabCopy)).toBe(true)
  })

  it('refuses a record with every prompt but an answer missing in the middle', () => {
    const record = { messages: [prompt('one'), prompt('two'), answer('second')] }
    expect(serverRecordCoversSnapshot(record, kept)).toBe(false)
    // Still writing excuses only the record's last turn, never an earlier one.
    expect(serverRecordCoversSnapshot({ ...record, in_flight: true }, kept)).toBe(false)
  })

  it('counts multimodal (non-string) turns, and refuses a record missing one', () => {
    const image = { role: 'user', content: [{ type: 'text', text: 'what is this?' }, { type: 'image_url', image_url: { url: 'data:,' } }], message_type: 'chat' }
    const tabCopy = [...kept, image, answer('a cat')]
    expect(serverRecordCoversSnapshot({ messages: kept }, tabCopy)).toBe(false)
    expect(serverRecordCoversSnapshot({ messages: tabCopy }, tabCopy)).toBe(true)
  })

  it('refuses a record with no message list', () => {
    expect(serverRecordCoversSnapshot({}, kept)).toBe(false)
    expect(serverRecordCoversSnapshot(null, kept)).toBe(false)
  })
})
