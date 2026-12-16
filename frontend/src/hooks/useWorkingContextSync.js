import { useCallback, useEffect, useRef, useState } from 'react'
import { diffWorkingContext, describeDropped, rebaseEdits } from '../utils/workingContext'
import { isKnownUser } from '../utils/userStorage'
import { calculateBackoffDelay } from './usePollingWithBackoff'

// Which account the browser's cached working context belongs to. Selection
// keys in localStorage are shared by everyone on a browser profile, so a new
// account must not inherit the previous one's tools and sources.
export const WORKING_CONTEXT_OWNER_KEY = 'chatui-working-context-owner'

const WRITE_DEBOUNCE_MS = 700
// A failed save is retried on its own schedule, with exponential backoff and
// jitter, so an idle tab does not hammer storage that is down.
const RETRY_BASE_MS = 2000
const RETRY_MAX_MS = 120000
const MAX_CONFLICT_ROUNDS = 3
const ENDPOINT = '/api/user-settings'
const COMMIT_UNCERTAIN_HEADER = 'X-Atlas-Commit-Uncertain'
const LIST_KEYS = ['selected_tools', 'selected_prompts', 'selected_data_sources']

function readOwner() {
  try { return localStorage.getItem(WORKING_CONTEXT_OWNER_KEY) } catch { return null }
}

function writeOwner(user) {
  try { localStorage.setItem(WORKING_CONTEXT_OWNER_KEY, user) } catch { /* ignore */ }
}

/**
 * Saved keys this device could not use at all (revalidation removed them, e.g.
 * a security level this deployment does not define). The device keeps its own
 * value for them, and that value is recorded as already saved, so it is not
 * written over the account's until the user actually picks a replacement.
 */
function heldBackKeys(server, applied, current) {
  return Object.fromEntries(Object.keys(server)
    .filter(k => !(k in applied) && k in current)
    .map(k => [k, current[k]]))
}

/**
 * Saved list entries this device could not use (revalidation filtered them
 * out, e.g. a tool or source not offered here). They are invisible on this
 * device, so the user cannot have removed them: every list this device saves
 * carries them along, or the next save would delete them for the devices
 * that can use them.
 */
function heldListItems(server, usable) {
  const out = {}
  for (const k of LIST_KEYS) {
    if (!Array.isArray(server[k])) continue
    const kept = new Set(Array.isArray(usable[k]) ? usable[k] : [])
    const held = server[k].filter(x => !kept.has(x))
    if (held.length) out[k] = held
  }
  return out
}

function withHeldItems(changes, held) {
  const out = { ...changes }
  for (const [k, items] of Object.entries(held)) {
    if (!Array.isArray(out[k])) continue
    out[k] = [...out[k], ...items.filter(x => !out[k].includes(x))]
  }
  return out
}

function isCommitUncertain(res) {
  return !!res && res.status === 503 && !!res.headers?.get?.(COMMIT_UNCERTAIN_HEADER)
}

async function errorMessage(res) {
  try {
    const body = await res.json()
    const detail = body?.detail
    if (typeof detail === 'string') return detail
    if (detail && typeof detail.message === 'string') return detail.message
  } catch { /* fall through */ }
  return `HTTP ${res.status}`
}

/**
 * Keep the account-level working context in the server's per-user store
 * (issue #1306). The server is authoritative; browser storage is a cache.
 *
 * Precedence, lowest to highest:
 * 1. built-in defaults;
 * 2. this account's saved working context, hydrated once per sign-in after
 *    the full config has loaded (so it can be revalidated against what this
 *    user may use here);
 * 3. anything the user does, or a conversation restore, in this tab. If that
 *    happens before hydration finishes, the server copy is not applied over
 *    it; the local choice is written instead.
 *
 * Writes carry the server version they were based on; a stale client gets a
 * 409, adopts the newer values for keys it did not change, and re-sends only
 * its own changes. Nothing is written before hydration, so a stale cache in
 * an old tab can never overwrite newer settings saved on another device.
 *
 * `current` is the live working context (only the keys this client syncs);
 * `apply(settings)` sets UI state from server values; `revalidate(settings)`
 * returns `{ settings, dropped }`; `defaults` is applied when the cached
 * context belongs to another account.
 */
export function useWorkingContextSync({ enabled, user, ready, current, apply, revalidate, defaults, toast }) {
  const [status, setStatus] = useState('idle')
  const versionRef = useRef(0)
  const baselineRef = useRef(null)
  const hydratedForRef = useRef(null)
  // The account the refs below belong to, and a counter bumped whenever it
  // changes. Every load, save and retry captures the counter and drops its
  // result if it moved, so a late response for the previous account can never
  // touch this one's version, baseline or selections.
  const identityRef = useRef(null)
  const epochRef = useRef(0)
  const localChangeRef = useRef(false)
  // The epoch of the save in flight, or null.
  const inFlightRef = useRef(null)
  const errorShownRef = useRef(false)
  const timerRef = useRef(null)
  const retryTimerRef = useRef(null)
  const failuresRef = useRef(0)
  // A failed load is retried on its own backoff schedule (and at once on the
  // next local change), so an outage that clears up is noticed without the
  // user having to touch a selection.
  const loadRetryTimerRef = useRef(null)
  const loadFailuresRef = useRef(0)
  // The first write to an empty account copies this browser's cache. Those
  // values are a migration, not choices the user just made: if another
  // browser seeded first, the cache must yield to the saved values.
  const seedRef = useRef(null)
  // The context as it was before the first local edit of this sign-in, so
  // hydration can tell which keys the user changed (null: no edit yet).
  const pristineRef = useRef(null)
  // Keys the user explicitly chose before hydration, even if the value they
  // chose is the one already shown: re-picking the displayed model is still
  // a choice, which a value comparison alone cannot see.
  const explicitKeysRef = useRef(new Set())
  // Whether the cache belonged to someone else when this account was bound.
  // The owner marker is moved to this account at once (see below), so
  // hydration reads this instead of the marker.
  const foreignCacheRef = useRef(false)
  // Per list key, saved entries this device cannot use (see heldListItems).
  const heldItemsRef = useRef({})
  // The tab was hidden while a save was out: send what is left the moment
  // that save returns, without waiting for the debounce.
  const flushPendingRef = useRef(false)
  const statusRef = useRef(status)
  statusRef.current = status
  const [writeTick, setWriteTick] = useState(0)

  const active = !!enabled && isKnownUser(user)

  const latest = useRef({ current, apply, revalidate, defaults, toast, active, user })
  latest.current = { current, apply, revalidate, defaults, toast, active, user }

  const reportError = useCallback((message, { loading = false, uncertain = false } = {}) => {
    setStatus('error')
    if (errorShownRef.current) return
    errorShownRef.current = true
    latest.current.toast?.error?.(loading
      ? `Your saved selections could not be loaded from your account: ${message}. This browser's selections are used and are not saved to your account until loading succeeds.`
      : uncertain
        ? `Saving your selections to your account was not confirmed: ${message} They are kept in this browser, and saving is retried.`
        : `Your selections could not be saved to your account: ${message}. They are kept in this browser only until saving succeeds.`
    )
  }, [])

  const hydrate = useCallback(async (forUser, epoch) => {
    const stale = () => epochRef.current !== epoch
    if (loadRetryTimerRef.current) { clearTimeout(loadRetryTimerRef.current); loadRetryTimerRef.current = null }
    const retryLater = () => {
      loadFailuresRef.current += 1
      const delay = calculateBackoffDelay(loadFailuresRef.current, RETRY_BASE_MS, RETRY_MAX_MS)
      loadRetryTimerRef.current = setTimeout(() => {
        loadRetryTimerRef.current = null
        if (epochRef.current === epoch && baselineRef.current === null) hydrateRef.current(forUser, epoch)
      }, delay)
    }
    setStatus('loading')
    // What the tab showed before the request, to tell later edits apart.
    const atStart = { ...latest.current.current }
    let res
    let state
    try {
      res = await fetch(ENDPOINT)
      if (stale()) return
      if (res.status === 404) { setStatus('disabled'); return }
      if (!res.ok) {
        const message = await errorMessage(res)
        if (!stale()) { reportError(message, { loading: true }); retryLater() }
        return
      }
      state = await res.json()
    } catch (e) {
      if (!stale()) { reportError(e?.message || 'network error', { loading: true }); retryLater() }
      return
    }
    if (stale()) return
    const server = (state && typeof state.settings === 'object' && state.settings) || {}
    versionRef.current = Number(state?.version) || 0

    // A cache with no owner marker is not known to be this account's (it may
    // predate the marker, or another account may have used this browser), so
    // it is treated like another account's: it never seeds this one.
    const foreignCache = foreignCacheRef.current || readOwner() !== forUser
    const { settings: usable, dropped } = latest.current.revalidate(server)
    heldItemsRef.current = heldListItems(server, usable)

    const target = foreignCache ? { ...latest.current.defaults, ...usable } : usable
    if (localChangeRef.current) {
      // The user (or a conversation restore) already chose: keep exactly the
      // keys they changed and write them on top of the server copy. Every
      // other key still gets this account's saved value (or the defaults,
      // when the cache belongs to another account), so one early toggle
      // cannot promote a previous account's cache into this one.
      const before = pristineRef.current || atStart
      const live = latest.current.current
      const edited = diffWorkingContext(live, before)
      for (const k of explicitKeysRef.current) if (k in live) edited[k] = live[k]
      const untouched = Object.fromEntries(Object.entries(target).filter(([k]) => !(k in edited)))
      if (Object.keys(untouched).length) latest.current.apply(untouched)
      const held = heldBackKeys(server, target, Object.fromEntries(Object.entries(live).filter(([k]) => !(k in edited))))
      baselineRef.current = { ...server, ...untouched, ...held }
      // Nothing saved yet: the untouched rest of the cache is a migration,
      // which yields if another browser saves first. Another account's cache
      // was replaced by the defaults, which are not a migration.
      seedRef.current = versionRef.current > 0 || foreignCache ? null : { ...before, ...untouched }
    } else {
      const held = heldBackKeys(server, target, latest.current.current)
      latest.current.apply(target)
      // What was applied is what the server holds for those keys, so it is
      // not written back -- a selection this device could not restore stays
      // saved for the devices that can use it. With nothing stored yet the
      // baseline is empty, so the first write seeds the account from this
      // browser (a one-time, non-overwriting migration of the local cache:
      // it is sent with version 0 and loses to a concurrent first save).
      // Another account's cache is not migrated: it was replaced by the
      // defaults, which are recorded as the baseline so they are never saved
      // as this account's choices (a later change of a default still reaches
      // the user); only what the user then changes is written.
      if (versionRef.current > 0) {
        baselineRef.current = { ...server, ...target, ...held }
        seedRef.current = null
      } else if (foreignCache) {
        baselineRef.current = { ...target }
        seedRef.current = null
      } else {
        baselineRef.current = {}
        seedRef.current = { ...latest.current.current, ...target }
      }
      const note = describeDropped(dropped)
      if (note) latest.current.toast?.info?.(note)
    }
    writeOwner(forUser)
    explicitKeysRef.current = new Set()
    loadFailuresRef.current = 0
    foreignCacheRef.current = false
    errorShownRef.current = false
    setStatus('ready')
    setWriteTick(t => t + 1)
  }, [reportError])
  const hydrateRef = useRef(hydrate)
  hydrateRef.current = hydrate

  // Bind all sync state to the signed-in account as soon as it is known --
  // before the full config is in, so the user never edits on top of another
  // account's cache.
  useEffect(() => {
    if (!active || identityRef.current === user) return
    const switched = identityRef.current !== null
    identityRef.current = user
    epochRef.current += 1
    baselineRef.current = null
    versionRef.current = 0
    seedRef.current = null
    failuresRef.current = 0
    inFlightRef.current = null
    errorShownRef.current = false
    heldItemsRef.current = {}
    flushPendingRef.current = false
    if (retryTimerRef.current) { clearTimeout(retryTimerRef.current); retryTimerRef.current = null }
    if (timerRef.current) { clearTimeout(timerRef.current); timerRef.current = null }
    if (loadRetryTimerRef.current) { clearTimeout(loadRetryTimerRef.current); loadRetryTimerRef.current = null }
    loadFailuresRef.current = 0
    if (switched) {
      // A different account in the same tab starts clean: nothing the
      // previous one did counts as this account's edit.
      localChangeRef.current = false
      pristineRef.current = null
      explicitKeysRef.current = new Set()
    }
    // The cache is not known to be this account's: drop its selections now,
    // so they are not shown, edited or used even if loading fails. An edit
    // already made (before the account was known) is moved onto the
    // defaults rather than reverted.
    foreignCacheRef.current = readOwner() !== user
    if (foreignCacheRef.current) {
      const { current, defaults } = latest.current
      if (localChangeRef.current && pristineRef.current) {
        latest.current.apply({ ...defaults, ...rebaseEdits(current, pristineRef.current, defaults) })
        // Edits are now measured against the clean defaults.
        pristineRef.current = { ...pristineRef.current, ...defaults }
      } else {
        latest.current.apply(defaults)
      }
      // The cache now holds this account's context (the defaults plus its own
      // edits), so it is marked as this account's right away. Waiting for a
      // successful load would leave the previous owner's marker on this
      // account's selections during an outage, and the previous account would
      // inherit them at its next sign-in.
      writeOwner(user)
    }
  }, [active, user])

  // Signing out, or the feature turning off, ends this account's sync: every
  // pending debounce, retry and in-flight result is invalidated, and the next
  // account (or the same one signing back in) loads its context afresh.
  useEffect(() => {
    if (active || identityRef.current === null) return
    identityRef.current = null
    hydratedForRef.current = null
    epochRef.current += 1
    baselineRef.current = null
    versionRef.current = 0
    seedRef.current = null
    failuresRef.current = 0
    inFlightRef.current = null
    errorShownRef.current = false
    localChangeRef.current = false
    pristineRef.current = null
    explicitKeysRef.current = new Set()
    foreignCacheRef.current = false
    heldItemsRef.current = {}
    flushPendingRef.current = false
    if (retryTimerRef.current) { clearTimeout(retryTimerRef.current); retryTimerRef.current = null }
    if (timerRef.current) { clearTimeout(timerRef.current); timerRef.current = null }
    if (loadRetryTimerRef.current) { clearTimeout(loadRetryTimerRef.current); loadRetryTimerRef.current = null }
    loadFailuresRef.current = 0
    setStatus('idle')
  }, [active])

  // Hydrate once per signed-in account, after the full config is in.
  useEffect(() => {
    if (!active || !ready || identityRef.current !== user) return
    if (hydratedForRef.current === user) return
    hydratedForRef.current = user
    hydrate(user, epochRef.current)
  }, [active, ready, user, hydrate])

  const write = useCallback(async ({ keepalive = false } = {}) => {
    if (inFlightRef.current !== null || baselineRef.current === null) return
    // A debounced write or retry only ever runs for the account it was
    // scheduled for, and only while that account is still signed in.
    if (!latest.current.active || latest.current.user !== identityRef.current) return
    let changes = diffWorkingContext(latest.current.current, baselineRef.current)
    if (Object.keys(changes).length === 0) return
    const epoch = epochRef.current
    // Late results for an account that is no longer signed in are dropped.
    const stale = () => epochRef.current !== epoch
    inFlightRef.current = epoch
    let failed = false
    const send = (expected) => fetch(ENDPOINT, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ changes: withHeldItems(changes, heldItemsRef.current), expected_version: expected }),
      // Lets a write started as the page is hidden outlive the page.
      ...(keepalive ? { keepalive: true } : {}),
    })
    try {
      let res = await send(versionRef.current)
      if (stale()) return
      // Another device saved first. Each refusal carries the newer record,
      // so a few rounds settle even while other devices keep saving; after
      // that the refusal is reported and retried with backoff like any error.
      // A save whose commit was not confirmed may have been stored: the
      // record is re-read and handled the same way, so a save that did land
      // is recognized instead of being reported as lost.
      for (let round = 0; res && (res.status === 409 || isCommitUncertain(res)) && round < MAX_CONFLICT_ROUNDS; round += 1) {
        // Adopt the saved values for keys this tab did not change, then
        // re-send only this tab's own changes.
        let current = null
        if (res.status === 409) {
          try { current = (await res.json())?.detail?.current } catch { /* ignore */ }
        } else {
          try {
            const reread = await fetch(ENDPOINT)
            if (reread.ok) current = await reread.json()
          } catch { /* reported below as unconfirmed */ }
        }
        if (stale()) return
        if (current && typeof current === 'object') {
          versionRef.current = Number(current.version) || 0
          const server = current.settings || {}
          // Local edits are recomputed now, not taken from the request that
          // was refused: anything changed while it was in flight is this
          // tab's choice too and must not be replaced by the server's value.
          // A refused seed only keeps what the user changed after it was
          // sent; the rest of the cache yields to the saved values.
          const since = seedRef.current
            ? { ...baselineRef.current, ...seedRef.current }
            : baselineRef.current
          heldItemsRef.current = heldListItems(server, latest.current.revalidate(server).settings)
          const edits = diffWorkingContext(latest.current.current, since)
          // An edit the record already holds (this tab's own save that did
          // land, or the same choice made elsewhere) needs no re-send.
          const unsaved = diffWorkingContext(withHeldItems(edits, heldItemsRef.current), server)
          const local = Object.fromEntries(Object.entries(edits).filter(([k]) => k in unsaved))
          const others = Object.fromEntries(Object.entries(server).filter(([k]) => !(k in local)))
          const { settings: usable } = latest.current.revalidate(others)
          const held = heldBackKeys(others, usable, latest.current.current)
          if (Object.keys(usable).length) latest.current.apply(usable)
          baselineRef.current = { ...server, ...usable, ...held }
          // The migration is settled: the cache has yielded to the saved
          // record, and what is left to send is the user's own edits. Any
          // later conflict compares against the adopted record, never the
          // stale cache snapshot, or adopted values would count as edits.
          seedRef.current = null
          changes = local
          res = Object.keys(changes).length ? await send(versionRef.current) : null
          if (stale()) return
        } else {
          break
        }
      }
      if (res === null) {
        seedRef.current = null
        setStatus('ready')
        return
      }
      if (!res.ok) {
        const message = await errorMessage(res)
        if (stale()) return
        failed = true
        reportError(message, { uncertain: isCommitUncertain(res) })
        return
      }
      const state = await res.json()
      if (stale()) return
      // Only a confirmed save ends the migration; a failed one retries as a
      // seed, so it still yields to another browser's first save.
      seedRef.current = null
      versionRef.current = Number(state?.version) || versionRef.current
      baselineRef.current = { ...baselineRef.current, ...changes }
      errorShownRef.current = false
      setStatus('ready')
    } catch (e) {
      if (!stale()) {
        failed = true
        reportError(e?.message || 'network error')
      }
    } finally {
      if (inFlightRef.current === epoch) inFlightRef.current = null
      if (stale()) {
        // The account changed while this was out: its retry and follow-up
        // belong to the previous account and are not scheduled.
      } else if (failed) {
        // The retry sends everything still unsaved, a queued flush included.
        flushPendingRef.current = false
        failuresRef.current += 1
        const delay = calculateBackoffDelay(failuresRef.current, RETRY_BASE_MS, RETRY_MAX_MS)
        if (retryTimerRef.current) clearTimeout(retryTimerRef.current)
        retryTimerRef.current = setTimeout(() => {
          retryTimerRef.current = null
          writeRef.current()
        }, delay)
      } else {
        failuresRef.current = 0
        if (flushPendingRef.current) {
          // The tab was hidden while this save was out: what changed since
          // goes now, kept alive past the page, not after the debounce.
          flushPendingRef.current = false
          if (timerRef.current) { clearTimeout(timerRef.current); timerRef.current = null }
          writeRef.current({ keepalive: true })
        } else {
          // Anything changed while the request was out is picked up next.
          setWriteTick(t => t + 1)
        }
      }
    }
  }, [reportError])
  const writeRef = useRef(write)
  writeRef.current = write

  // Debounced write of whatever differs from what the server holds.
  const serialized = JSON.stringify(current)
  // A failure does not re-arm this (only an edit or a completed save does);
  // retries after a failure go through the backoff timer above.
  useEffect(() => {
    if (!active || baselineRef.current === null) return
    if (statusRef.current !== 'ready' && statusRef.current !== 'error') return
    if (failuresRef.current > 0 && retryTimerRef.current) return
    if (timerRef.current) clearTimeout(timerRef.current)
    timerRef.current = setTimeout(() => {
      timerRef.current = null
      write()
    }, WRITE_DEBOUNCE_MS)
    return () => {
      if (timerRef.current) { clearTimeout(timerRef.current); timerRef.current = null }
    }
  }, [active, serialized, writeTick, write])

  useEffect(() => () => {
    if (retryTimerRef.current) clearTimeout(retryTimerRef.current)
    if (loadRetryTimerRef.current) clearTimeout(loadRetryTimerRef.current)
  }, [])

  // An edit still inside the debounce window when the tab is closed or
  // hidden is sent at once, so it is not lost and reverted on the next load.
  // The request is started synchronously inside the event and kept alive past
  // the page; if the page survives (bfcache, tab switch) its result is
  // handled like any other write.
  useEffect(() => {
    if (!active) return undefined
    const flush = () => {
      if (inFlightRef.current !== null) {
        // A save is out, and a second one now would be refused (it is based
        // on the same version). Queue the rest and send it as soon as that
        // save returns, instead of dropping it with the debounce timer.
        if (timerRef.current) { clearTimeout(timerRef.current); timerRef.current = null }
        flushPendingRef.current = true
        return
      }
      if (!timerRef.current) return
      clearTimeout(timerRef.current)
      timerRef.current = null
      writeRef.current({ keepalive: true })
    }
    const onVisibility = () => { if (document.visibilityState === 'hidden') flush() }
    window.addEventListener('pagehide', flush)
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      window.removeEventListener('pagehide', flush)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [active])

  // A load that failed is retried with backoff, and at once on the next local
  // change; until it succeeds nothing is written (the server may be newer).
  // `keys` names the settings the user explicitly chose, for a choice that
  // may leave the shown value unchanged (re-picking the current model).
  const noteLocalChange = useCallback((keys) => {
    if (baselineRef.current === null) {
      // Called before the change is applied, so this is the pre-edit state.
      if (!localChangeRef.current) pristineRef.current = { ...latest.current.current }
      localChangeRef.current = true
      if (Array.isArray(keys)) for (const k of keys) explicitKeysRef.current.add(k)
    }
    if (status === 'error' && baselineRef.current === null && active && ready
        && identityRef.current === user) hydrate(user, epochRef.current)
  }, [status, active, ready, user, hydrate])

  return { status, noteLocalChange }
}

export default useWorkingContextSync
