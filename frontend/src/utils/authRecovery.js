/**
 * Telling an expired login apart from a lost connection, and recovering from
 * each (issue #1266).
 *
 * Both failures look alike from inside the page. A WebSocket upgrade the
 * server refuses before accepting it reaches the browser as a bare 1006
 * close, the same code a dropped network gives. A fetch that an
 * authenticating proxy redirects to the identity provider fails as a network
 * error. Left alone, the reconnect loop backs off as if the backend were
 * down and polls a 401 forever.
 *
 * So every suspected failure is settled by one cheap probe of
 * `GET /api/auth/session`, fetched with `redirect: 'manual'`:
 *
 *   - 200                    -> 'ok'          (authenticated; reconnect)
 *   - 401, or any redirect   -> 'auth'        (sign in again)
 *   - anything else / throws -> 'unavailable' (connectivity; back off)
 *
 * A confirmed authentication failure sends the tab through sign-in with a
 * top-level navigation to the page it is on: the server (or the reverse
 * proxy in front of it) answers an unauthenticated page load with its own
 * login redirect, so the page does not need to know which mode is deployed,
 * and it returns to the same URL. The automatic navigation is recorded in
 * sessionStorage, which survives the round trip, and stays recorded until a
 * probe succeeds: a tab that comes back from the identity provider and still
 * fails the probe stops and asks the user instead of looping through the
 * identity provider, however long the sign-in took. The record is ignored only
 * once it is older than REAUTH_PENDING_MAX_AGE_MS, and the page probes on load
 * whenever one is present, so a successful sign-in clears it at once.
 *
 * Nothing here weakens a security control: the probe is an ordinary
 * authenticated request, and sign-in is still entirely the server's (or the
 * proxy's) decision.
 */

export const SESSION_PROBE_PATH = '/api/auth/session'
export const PROBE_TIMEOUT_MS = 5000
// An automatic sign-in redirect that has not been followed by a successful
// probe blocks the next automatic one for this long: the first one did not
// fix the problem, so the user is asked instead. Long enough to cover a slow
// sign-in at the identity provider (typing a password, a second factor).
export const REAUTH_PENDING_MAX_AGE_MS = 30 * 60 * 1000
export const REAUTH_ATTEMPT_KEY = 'atlas-reauth-attempt'
// API failures reported by the fetch interceptor probe at most this often.
export const API_FAILURE_PROBE_INTERVAL_MS = 10000

export const PROBE_OK = 'ok'
export const PROBE_AUTH = 'auth'
export const PROBE_UNAVAILABLE = 'unavailable'

// Recovery states.
export const AUTH_STATE_OK = 'ok'
// Auth failed and the automatic sign-in navigation has started.
export const AUTH_STATE_REDIRECTING = 'redirecting'
// Auth failed and the user has to choose to sign in (loop guard tripped).
export const AUTH_STATE_REQUIRED = 'required'

/** Classifies the probe's response; see the module comment. */
export function classifyProbeResponse(response) {
  if (!response) return PROBE_UNAVAILABLE
  // redirect: 'manual' turns any redirect into an opaque response.
  if (response.type === 'opaqueredirect') return PROBE_AUTH
  if (response.status === 401) return PROBE_AUTH
  if (response.ok) return PROBE_OK
  return PROBE_UNAVAILABLE
}

/**
 * Whether `url` is safe to send the whole tab to for sign-in: a same-origin
 * http(s) URL. Anything else (another origin, `javascript:`, a malformed
 * value) is refused, so this code can never be used as an open redirect.
 */
export function isSameOriginNavigationUrl(url, origin) {
  if (!url || !origin) return false
  try {
    const parsed = new URL(url, origin)
    return (parsed.protocol === 'http:' || parsed.protocol === 'https:') && parsed.origin === origin
  } catch {
    return false
  }
}

/** Whether `input` (a string, URL or Request) is a same-origin /api/ call. */
export function isSameOriginApiRequest(input, origin) {
  try {
    const raw = typeof input === 'string' || input instanceof URL ? input : input?.url
    if (!raw) return false
    const url = new URL(raw, origin)
    return url.origin === origin && url.pathname.startsWith('/api/')
  } catch {
    return false
  }
}

const browserSessionStorage = () => {
  try {
    return typeof window !== 'undefined' ? window.sessionStorage : null
  } catch {
    return null
  }
}

export function createAuthRecovery({
  fetchImpl = (...args) => globalThis.fetch(...args),
  storage = browserSessionStorage(),
  navigate = (url) => window.location.assign(url),
  currentUrl = () => window.location.href,
  currentOrigin = () => window.location.origin,
  now = () => Date.now(),
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
  logger = console,
} = {}) {
  let state = AUTH_STATE_OK
  let inFlight = null
  let lastProbeAt = 0
  // The user the server last confirmed for this tab's login.
  let confirmedUser = null
  const listeners = new Set()
  const beforeReauth = new Set()
  const renewalListeners = new Set()

  const setState = (next) => {
    if (state === next) return
    state = next
    listeners.forEach((listener) => {
      try {
        listener(state)
      } catch (error) {
        logger.error('[auth] state listener failed:', error)
      }
    })
  }

  const readAttempt = () => {
    try {
      const raw = storage?.getItem(REAUTH_ATTEMPT_KEY)
      if (!raw) return null
      const parsed = JSON.parse(raw)
      return typeof parsed?.at === 'number' ? parsed : null
    } catch {
      return null
    }
  }

  const clearAttempt = () => {
    try {
      storage?.removeItem(REAUTH_ATTEMPT_KEY)
    } catch {
      // Storage unavailable; nothing was recorded.
    }
  }

  // Without storage the loop guard cannot see a previous redirect, so the
  // redirect is never automatic. A recorded redirect that no successful probe
  // has cleared means the last sign-in did not work.
  const canRedirectAutomatically = () => {
    if (!storage) return false
    const attempt = readAttempt()
    return !attempt || now() - attempt.at >= REAUTH_PENDING_MAX_AGE_MS
  }

  const notifyRenewed = (event) => {
    renewalListeners.forEach((listener) => {
      try {
        listener(event)
      } catch (error) {
        logger.error('[auth] renewal listener failed:', error)
      }
    })
  }

  // A successful probe. When it ends an authentication failure, the login
  // behind anything opened earlier (the WebSocket in particular,
  // authenticated once at its upgrade) is no longer the tab's login:
  // listeners re-establish it. When it names a different user than the last
  // one, the whole page is reloaded instead.
  const markAuthenticated = (user) => {
    const previousState = state
    const previousUser = confirmedUser
    clearAttempt()
    if (typeof user === 'string' && user) confirmedUser = user
    setState(AUTH_STATE_OK)
    const userChanged = !!previousUser && !!confirmedUser && previousUser !== confirmedUser
    if (userChanged) {
      // Someone else signed in (another tab). Everything on this page -- the
      // socket, the config, the conversation on screen -- belongs to the
      // previous user, so reconnecting the socket alone is not enough: load
      // the page again as the new user. Nothing is kept for the previous
      // user (a stored conversation is only ever handed to its own user).
      logger.warn('[auth] The signed-in user changed; reloading the page for the new user.')
      setState(AUTH_STATE_REDIRECTING)
      navigate(currentUrl())
      return
    }
    if (previousState !== AUTH_STATE_OK) {
      notifyRenewed({ userChanged: false, previousState })
    }
  }

  // Whether an automatic sign-in redirect is still waiting for a successful
  // probe (the tab may just be back from the identity provider).
  const hasPendingReauth = () => !!readAttempt()

  // Sends the tab through sign-in. `manual` is the user's own click, which is
  // always honoured; the loop guard only limits automatic redirects. `url`
  // overrides the destination (by default the page itself, which the server
  // or proxy answers with its sign-in redirect); only a same-origin URL is
  // accepted, anything else falls back to the page itself.
  const reauthenticate = ({ manual = false, source = 'user', url } = {}) => {
    let destination = currentUrl()
    if (url) {
      if (isSameOriginNavigationUrl(url, currentOrigin())) {
        destination = url
      } else {
        logger.warn('[auth] Ignoring a sign-in destination on another origin; reloading this page instead.')
      }
    }
    try {
      storage?.setItem(REAUTH_ATTEMPT_KEY, JSON.stringify({ at: now(), source }))
    } catch {
      // A redirect that cannot be recorded is only made on the user's click.
      if (!manual) {
        setState(AUTH_STATE_REQUIRED)
        return false
      }
    }
    // Let the page save what a reload would lose (the open conversation).
    beforeReauth.forEach((prepare) => {
      try {
        prepare()
      } catch (error) {
        logger.error('[auth] could not prepare for sign-in:', error)
      }
    })
    setState(AUTH_STATE_REDIRECTING)
    logger.warn(`[auth] Signing in again (${manual ? 'requested by the user' : `automatic, after ${source}`}).`)
    navigate(destination)
    return true
  }

  // A confirmed authentication failure: redirect once, then ask.
  const handleAuthFailure = (source) => {
    if (state === AUTH_STATE_REDIRECTING) return
    // Once the user has been asked, stay asked: only a successful probe or
    // their own click ends it. An automatic redirect after the cooldown would
    // be the loop the guard exists to stop.
    if (state === AUTH_STATE_REQUIRED) return
    logger.warn(`[auth] Authentication failure confirmed (${source}): the login session is no longer valid.`)
    if (canRedirectAutomatically()) {
      reauthenticate({ source })
    } else {
      logger.warn('[auth] Not redirecting again: the last sign-in redirect was too recent. Waiting for the user.')
      setState(AUTH_STATE_REQUIRED)
    }
  }

  // One probe at a time; concurrent callers share it. Resolves to
  // { result, user } and never rejects.
  const probe = () => {
    if (inFlight) return inFlight
    inFlight = (async () => {
      let result
      let user
      let status
      try {
        const init = {
          method: 'GET',
          credentials: 'same-origin',
          redirect: 'manual',
          cache: 'no-store',
          headers: { Accept: 'application/json' },
        }
        // Bounded on every browser: abort the request where AbortController
        // exists, and give up on the answer after PROBE_TIMEOUT_MS whether or
        // not the abort is honoured, so a hung request can never stall the
        // reconnect watchdog that waits on this probe.
        const controller = typeof AbortController !== 'undefined' ? new AbortController() : null
        if (controller) init.signal = controller.signal
        let timer = null
        const timedOut = new Promise((_, reject) => {
          timer = setTimer(() => {
            try {
              controller?.abort()
            } catch {
              // Nothing to abort.
            }
            reject(new Error('session probe timed out'))
          }, PROBE_TIMEOUT_MS)
        })
        try {
          await Promise.race([
            (async () => {
              const response = await fetchImpl(SESSION_PROBE_PATH, init)
              status = response?.status
              result = classifyProbeResponse(response)
              if (result === PROBE_OK) {
                try {
                  const body = await response.json()
                  if (typeof body?.user === 'string') user = body.user
                } catch {
                  // The status is what matters; the body only names the user.
                }
              }
            })(),
            timedOut,
          ])
        } finally {
          clearTimer(timer)
        }
      } catch {
        result = PROBE_UNAVAILABLE
        user = undefined
      }
      lastProbeAt = now()
      if (result === PROBE_UNAVAILABLE && status === 403) {
        // Not treated as an expired login: Atlas answers an unauthenticated
        // probe with 401, and a 403 means signed in but refused, which
        // signing in again would not fix. A proxy that answers unauthenticated
        // requests with 403 is unsupported; say so plainly in the console.
        logger.warn('[auth] The session probe was refused with 403. Atlas expects 401 for an expired login; a proxy that answers 403 instead is not supported, so this is handled as a server problem.')
      }
      return { result, user }
    })().finally(() => {
      inFlight = null
    })
    return inFlight
  }

  // Probes and acts on the answer. `source` labels the log line.
  const check = async (source) => {
    const outcome = await probe()
    if (outcome.result === PROBE_OK) {
      markAuthenticated(outcome.user)
    } else if (outcome.result === PROBE_AUTH) {
      handleAuthFailure(source)
    } else {
      logger.warn(`[conn] Server unreachable (${source}); this is a connectivity failure, not an authentication one.`)
    }
    return outcome
  }

  // Called by the fetch interceptor for a same-origin /api/ call that got a
  // 401 or failed outright. Throttled: a page full of failing requests
  // produces one probe, not one per request.
  const reportApiFailure = (path) => {
    if (state !== AUTH_STATE_OK) return
    if (inFlight) return
    if (now() - lastProbeAt < API_FAILURE_PROBE_INTERVAL_MS) return
    check(`API request ${path}`)
  }

  return {
    probe,
    check,
    handleAuthFailure,
    reauthenticate,
    reportApiFailure,
    markAuthenticated,
    hasPendingReauth,
    getConfirmedUser: () => confirmedUser,
    // The user the page was loaded for (from its config). Sets the identity
    // baseline when no probe has named one yet, so a different user signing
    // in from another tab before the first probe is still noticed.
    setBaselineUser(user) {
      if (!confirmedUser && typeof user === 'string' && user) confirmedUser = user
    },
    getState: () => state,
    // True once an auth failure is confirmed and until a probe succeeds.
    // Background pollers skip their requests meanwhile.
    isAuthRequired: () => state !== AUTH_STATE_OK,
    subscribe(listener) {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
    onBeforeReauth(prepare) {
      beforeReauth.add(prepare)
      return () => beforeReauth.delete(prepare)
    },
    // Called after a successful probe that ends an authentication failure:
    // { userChanged: false, previousState }.
    onSessionRenewed(listener) {
      renewalListeners.add(listener)
      return () => renewalListeners.delete(listener)
    },
  }
}

/**
 * Whether a followed redirect took an /api/ call somewhere that is not the
 * API: a same-origin sign-in page answers the call with 200 HTML, so the
 * status alone looks fine.
 */
export function wasRedirectedOutOfApi(response, origin) {
  if (!response?.redirected) return false
  if (!response.url) return true
  return !isSameOriginApiRequest(response.url, origin)
}

/**
 * Wraps `target.fetch` so a same-origin /api/ request that gets a 401, is
 * redirected away from the API (a same-origin sign-in page), or fails
 * outright (an authenticating proxy's redirect to the identity provider
 * surfaces as a network error), is reported to `recovery`. Responses and
 * errors pass through unchanged; the probe itself is not reported. Returns a
 * function that restores the original fetch.
 */
export function installAuthFailureInterceptor(recovery, target = typeof window !== 'undefined' ? window : null) {
  if (!target || typeof target.fetch !== 'function' || target.fetch.atlasAuthIntercepted) {
    return () => {}
  }
  const original = target.fetch
  const origin = target.location?.origin
  const pathOf = (input) => {
    try {
      const raw = typeof input === 'string' || input instanceof URL ? input : input?.url
      return new URL(raw, origin).pathname
    } catch {
      return ''
    }
  }
  const watched = (input) => isSameOriginApiRequest(input, origin) && pathOf(input) !== SESSION_PROBE_PATH

  const wrapped = async function (input, init) {
    let response
    try {
      response = await original.call(this, input, init)
    } catch (error) {
      // An abort -- the caller's own, or its AbortSignal.timeout() firing
      // (TimeoutError) -- is the caller's doing, not a failure of the server.
      const aborted = error?.name === 'AbortError' || error?.name === 'TimeoutError' ||
        !!init?.signal?.aborted || !!(input && typeof input === 'object' && input.signal?.aborted)
      if (!aborted && watched(input)) recovery.reportApiFailure(pathOf(input))
      throw error
    }
    const suspicious = response.status === 401 || response.type === 'opaqueredirect' ||
      wasRedirectedOutOfApi(response, origin)
    if (suspicious && watched(input)) {
      recovery.reportApiFailure(pathOf(input))
    }
    return response
  }
  wrapped.atlasAuthIntercepted = true
  target.fetch = wrapped
  return () => {
    if (target.fetch === wrapped) target.fetch = original
  }
}

// The page's one recovery controller. The probe calls the fetch the
// interceptor wraps; the interceptor skips the probe's own path.
export const authRecovery = createAuthRecovery()
