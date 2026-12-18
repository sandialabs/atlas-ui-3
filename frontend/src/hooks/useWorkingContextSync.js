import { useCallback, useEffect, useRef, useState } from 'react'
import { diffWorkingContext, describeDropped, rebaseEdits, WORKING_CONTEXT_OWNER_KEY } from '../utils/workingContext'
import { isKnownUser } from '../utils/userStorage'
import { calculateBackoffDelay } from './usePollingWithBackoff'

export { WORKING_CONTEXT_OWNER_KEY }

const WRITE_DEBOUNCE_MS = 700
// A failed save is retried on its own schedule, with exponential backoff and
// jitter, so an idle tab does not hammer storage that is down.
const RETRY_BASE_MS = 2000
const RETRY_MAX_MS = 120000
const MAX_CONFLICT_ROUNDS = 3
const ENDPOINT = '/api/user-settings'
const COMMIT_UNCERTAIN_HEADER = 'X-Atlas-Commit-Uncertain'
const LIST_KEYS = ['selected_tools', 'selected_prompts', 'selected_data_sources']
// Every sync request has a deadline. A half-open connection would otherwise
// leave a load pending (nothing is ever written) or a save in flight (every
// later save waits behind it) for the rest of the session.
export const REQUEST_TIMEOUT_MS = 20000

class RequestTimeout extends Error {
  constructor() {
    super('the server did not answer in time')
    this.name = 'RequestTimeout'
  }
}

async function fetchWithDeadline(url, init = {}) {
  const controller = new AbortController()
  let timedOut = false
  const timer = setTimeout(() => { timedOut = true; controller.abort() }, REQUEST_TIMEOUT_MS)
  try {
    const res = await fetch(url, { ...init, signal: controller.signal })
    // The deadline covers the body too: a response whose body stalls would
    // otherwise hold the request open just the same. The body is read once,
    // here, and handed back as is.
    let body
    let bodyError = null
    try { body = await res.json() } catch (e) {
      if (timedOut) throw e
      bodyError = e
    }
    return {
      ok: res.ok,
      status: res.status,
      headers: res.headers,
      json: async () => { if (bodyError) throw bodyError; return body },
    }
  } catch (e) {
    if (timedOut) throw new RequestTimeout()
    throw e
  } finally {
    clearTimeout(timer)
  }
}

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

function withHeldItems(changes, held, record) {
  const out = { ...changes }
  for (const [k, items] of Object.entries(held)) {
    if (!Array.isArray(out[k])) continue
    // Only entries the account still holds are carried: one removed on
    // another device since (as last seen here) is not brought back. A save
    // based on an older record is refused anyway, and held entries are
    // recomputed from the newer record before it is re-sent.
    const saved = record && Array.isArray(record[k]) ? record[k] : null
    const keep = saved ? items.filter(x => saved.includes(x)) : items
    out[k] = [...out[k], ...keep.filter(x => !out[k].includes(x))]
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
 *
 * `keepLocal` maps device-presentation keys (the theme and its options) to
 * their built-in defaults. While the account has no saved value for one, the
 * browser keeps showing its own: it is not replaced by a default (not even
 * when the cache belongs to another account), and it is not written over an
 * existing record just because this browser loaded first, which would push
 * one device's look to every other. It is saved when the user chooses it,
 * or with the one-time seed of an account that has nothing saved yet.
 */
export function useWorkingContextSync({ enabled, user, ready, current, apply, revalidate, defaults, keepLocal, toast }) {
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
  // The account's saved record as last seen (load, refused save, confirmed
  // save), so a held-back key can be restored once this device can use it.
  const serverRef = useRef(null)
  // Scalar keys whose saved value this device held back at load (it could
  // not use or judge it yet). Only these are offered to reconsiderHeldBack.
  const heldKeysRef = useRef(new Set())
  // A reconsideration asked for while a save was out; run when it returns.
  const reconsiderPendingRef = useRef(false)
  const statusRef = useRef(status)
  statusRef.current = status
  const [writeTick, setWriteTick] = useState(0)

  const active = !!enabled && isKnownUser(user)

  const latest = useRef({ current, apply, revalidate, defaults, keepLocal, toast, active, user })
  latest.current = { current, apply, revalidate, defaults, keepLocal, toast, active, user }
  // Values applied from the record that this render may not show yet. A
  // render shows every state update made before it, so each one clears it.
  const unrenderedRef = useRef({})
  unrenderedRef.current = {}

  const reportError = useCallback((message, { loading = false, uncertain = false } = {}) => {
    setStatus('error')
    if (errorShownRef.current) return
    errorShownRef.current = true
    // Server details usually end in a period already: one sentence end only.
    const text = String(message).trim().replace(/\.+$/, '')
    latest.current.toast?.error?.(loading
      ? `Your saved selections could not be loaded from your account: ${text}. This browser's selections are used and are not saved to your account until loading succeeds.`
      : uncertain
        ? `Saving your selections to your account was not confirmed: ${text}. They are kept in this browser, and saving is retried.`
        : `Your selections could not be saved to your account: ${text}. They are kept in this browser only until saving succeeds.`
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
      res = await fetchWithDeadline(ENDPOINT)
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
    // A security level the user chose while loading wins over the saved one
    // (local-edit precedence, below), so the saved selections are judged
    // against that level: entries it excludes are held back and stay saved,
    // instead of being applied and then pruned and saved away.
    let checked = server
    if (localChangeRef.current) {
      const live = latest.current.current
      const early = diffWorkingContext(live, pristineRef.current || atStart)
      const levelChosen = 'compliance_level_filter' in early
        || (explicitKeysRef.current.has('compliance_level_filter') && 'compliance_level_filter' in live)
      if (levelChosen) checked = { ...server, compliance_level_filter: live.compliance_level_filter }
    }
    const { settings: usable, dropped } = latest.current.revalidate(checked)
    heldItemsRef.current = heldListItems(server, usable)
    serverRef.current = { ...server }

    // Saved keys revalidation removed are held back: this device keeps its own
    // value and the account keeps its. A default must not stand in for them,
    // or the default would be recorded as saved and written over the account.
    const withheld = new Set(Object.keys(server).filter(k => !(k in usable)))
    heldKeysRef.current = new Set([...withheld].filter(k => !LIST_KEYS.includes(k)))
    const defaultsHere = Object.fromEntries(Object.entries(latest.current.defaults || {})
      .filter(([k]) => !withheld.has(k)))
    const target = foreignCache ? { ...defaultsHere, ...usable } : usable
    // Keys this browser keeps while the account has none saved (`keepLocal`).
    // Recording the shown value as already saved keeps it out of the next
    // write. Only an account with nothing saved at all is seeded from this
    // browser's own cache: there the built-in default is the baseline, so a
    // value the user had changed is migrated like the rest of the cache.
    const keepDefaults = latest.current.keepLocal || {}
    const seeding = versionRef.current === 0 && !foreignCache
    const keptLocal = (live, edited = {}) => Object.fromEntries(Object.keys(keepDefaults)
      .filter(k => !(k in server) && !(k in edited) && (seeding || k in live))
      .map(k => [k, seeding ? keepDefaults[k] : live[k]]))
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
      // Nothing saved yet: a key the user did not touch and that still has
      // its built-in default is not a choice, so it is not seeded.
      const unchosenDefaults = foreignCache ? {} : Object.fromEntries(
        Object.entries(defaultsHere).filter(([k]) => !(k in edited)))
      baselineRef.current = { ...unchosenDefaults, ...keptLocal(live, edited), ...server, ...untouched, ...held }
      // Nothing saved yet: the untouched rest of the cache is a migration,
      // which yields if another browser saves first. Another account's cache
      // was replaced by the defaults, which are not a migration.
      seedRef.current = versionRef.current > 0 || foreignCache ? null : { ...before, ...untouched }
    } else {
      const held = heldBackKeys(server, target, latest.current.current)
      const kept = keptLocal(latest.current.current)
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
        // A key the record does not hold yet starts at its built-in default:
        // a default is not a choice, so it is not saved over the account
        // (and from there to other devices) just because this browser shows
        // it. A value that differs from the default still is.
        baselineRef.current = { ...defaultsHere, ...kept, ...server, ...target, ...held }
        seedRef.current = null
      } else if (foreignCache) {
        baselineRef.current = { ...kept, ...target }
        seedRef.current = null
      } else {
        // Only what differs from the built-in defaults is written: a value
        // the user never changed (e.g. "not saved", auto-approval off) is not
        // a choice, and saving it would override another browser's real one.
        baselineRef.current = { ...defaultsHere, ...kept }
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
    serverRef.current = null
    heldKeysRef.current = new Set()
    reconsiderPendingRef.current = false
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
    serverRef.current = null
    heldKeysRef.current = new Set()
    reconsiderPendingRef.current = false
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
    let changes = diffWorkingContext({ ...latest.current.current, ...unrenderedRef.current }, baselineRef.current)
    if (Object.keys(changes).length === 0) return
    const epoch = epochRef.current
    // Late results for an account that is no longer signed in are dropped.
    const stale = () => epochRef.current !== epoch
    inFlightRef.current = epoch
    let failed = false
    // The server refused the change itself as invalid (422): retrying the
    // same body cannot succeed, so it waits for the next local change.
    let rejected = false
    // Values this save applied to the tab (adopting a lost seed's record)
    // count as shown at once: the tab may not have re-rendered before the
    // next conflict round reads it.
    let applied = {}
    const liveView = () => ({ ...latest.current.current, ...unrenderedRef.current, ...applied })
    const send = (expected) => fetchWithDeadline(ENDPOINT, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ changes: withHeldItems(changes, heldItemsRef.current, serverRef.current), expected_version: expected }),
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
            const reread = await fetchWithDeadline(ENDPOINT)
            if (reread.ok) current = await reread.json()
          } catch { /* reported below as unconfirmed */ }
        }
        if (stale()) return
        if (current && typeof current === 'object') {
          versionRef.current = Number(current.version) || 0
          const server = current.settings || {}
          serverRef.current = { ...server }
          // Local edits are recomputed now, not taken from the request that
          // was refused: anything changed while it was in flight is this
          // tab's choice too and must not be replaced by the server's value.
          // A refused seed only keeps what the user changed after it was
          // sent; the rest of the cache yields to the saved values.
          const since = seedRef.current
            ? { ...baselineRef.current, ...seedRef.current }
            : baselineRef.current
          const edits = diffWorkingContext(liveView(), since)
          // Held entries are judged against the level that stays in effect
          // in this tab: its own, unless it is adopting a lost seed's record
          // (where the saved level applies unless the user changed it).
          const liveNow = liveView()
          const keepsOwnLevel = 'compliance_level_filter' in liveNow
            && (!seedRef.current || 'compliance_level_filter' in edits)
          const judged = keepsOwnLevel
            ? { ...server, compliance_level_filter: liveNow.compliance_level_filter }
            : server
          heldItemsRef.current = heldListItems(server, latest.current.revalidate(judged).settings)
          // An edit the record already holds (this tab's own save that did
          // land, or the same choice made elsewhere) needs no re-send.
          const unsaved = diffWorkingContext(withHeldItems(edits, heldItemsRef.current, server), server)
          const local = Object.fromEntries(Object.entries(edits).filter(([k]) => k in unsaved))
          const others = Object.fromEntries(Object.entries(server).filter(([k]) => !(k in local)))
          if (seedRef.current) {
            // A refused seed: this tab only showed the browser's old cache
            // (the account was empty when it loaded), so the values another
            // browser saved first are the account's and are adopted.
            const { settings: usable } = latest.current.revalidate(others)
            const held = heldBackKeys(others, usable, liveView())
            if (Object.keys(usable).length) {
              latest.current.apply(usable)
              applied = { ...applied, ...usable }
            }
            // The prior baseline stays under it: a key the record does not
            // hold (a default never saved) is still recorded as unchanged,
            // so it is not sent as an account choice.
            baselineRef.current = { ...baselineRef.current, ...server, ...usable, ...held }
            // Saved values first seen here and held back are offered to
            // reconsiderHeldBack, like those held back at load.
            for (const k of Object.keys(held)) {
              if (!LIST_KEYS.includes(k)) heldKeysRef.current.add(k)
            }
          } else {
            // Another device's values for keys this tab did not change are
            // not pushed into this open tab (its model or security level
            // must not switch mid-conversation): the tab keeps what it
            // shows, that is recorded as already saved so it is not written
            // over the account, and the newer values appear on the next load.
            const live = liveView()
            const kept = Object.fromEntries(Object.keys(others)
              .filter(k => k in live)
              .map(k => [k, live[k]]))
            // The prior baseline stays under it, as above.
            baselineRef.current = { ...baselineRef.current, ...server, ...kept }
          }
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
        // Refused as invalid or too large: the same body cannot succeed.
        if (res.status === 422 || res.status === 413) {
          rejected = true
          reportError(`the server refused them as invalid (${message}); this is not retried until you change a selection`)
          return
        }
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
      serverRef.current = state && typeof state.settings === 'object' && state.settings
        ? { ...state.settings }
        : { ...(serverRef.current || {}), ...withHeldItems(changes, heldItemsRef.current, serverRef.current) }
      errorShownRef.current = false
      setStatus('ready')
    } catch (e) {
      if (!stale()) {
        failed = true
        // A save that timed out may still have been stored: the retry is
        // based on the same version, so if it landed the retry is refused
        // and the record it carries shows the change is already saved.
        const timedOut = e instanceof RequestTimeout
        reportError(e?.message || 'network error', { uncertain: timedOut })
      }
    } finally {
      if (inFlightRef.current === epoch) inFlightRef.current = null
      if (stale()) {
        // The account changed while this was out: its retry and follow-up
        // belong to the previous account and are not scheduled.
      } else if (rejected) {
        // Nothing is retried; the next edit is sent normally.
        flushPendingRef.current = false
        failuresRef.current = 0
      } else if (failed && flushPendingRef.current) {
        // The tab was hidden while this save was out: it may not live until
        // a backoff retry, so what is unsaved is sent now, kept alive past
        // the page. If that fails too, it schedules the retry as usual.
        flushPendingRef.current = false
        failuresRef.current += 1
        if (retryTimerRef.current) { clearTimeout(retryTimerRef.current); retryTimerRef.current = null }
        if (timerRef.current) { clearTimeout(timerRef.current); timerRef.current = null }
        writeRef.current({ keepalive: true })
      } else if (failed) {
        // The retry sends everything still unsaved.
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
        if (reconsiderPendingRef.current) {
          reconsiderPendingRef.current = false
          reconsiderRef.current?.()
        }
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

  // An edit still inside the debounce window, or waiting to retry after a
  // failed save, when the tab is closed or hidden is sent at once, so it is
  // not lost and reverted on the next load.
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
      // Something is still unsent: an edit inside the debounce window, or a
      // failed save waiting for its backoff retry. Either is sent now; the
      // page may not live until the timer fires. A keepalive write that
      // fails again schedules the next retry as usual.
      if (!timerRef.current && !retryTimerRef.current) return
      if (timerRef.current) { clearTimeout(timerRef.current); timerRef.current = null }
      if (retryTimerRef.current) { clearTimeout(retryTimerRef.current); retryTimerRef.current = null }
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
    } else if (Array.isArray(keys) && serverRef.current) {
      // After hydration, an explicit choice for a key whose saved value is
      // held back on this device replaces that saved value, even when the
      // choice is the value already shown (re-picking the default prompt
      // over a persona not yet restorable). Recording the saved value as the
      // baseline makes the choice a change: it is written, and a later
      // reconsiderHeldBack no longer restores the saved value over it.
      const server = serverRef.current
      const same = (a, b) => JSON.stringify(a) === JSON.stringify(b)
      let replaced = false
      const next = { ...baselineRef.current }
      for (const k of keys) {
        // A kept-local key the account has not saved: choosing it, even at
        // the value already shown, is what saves it.
        if (!(k in server) && k in (latest.current.keepLocal || {}) && k in next) {
          delete next[k]
          replaced = true
          continue
        }
        if (LIST_KEYS.includes(k) || !(k in server) || same(next[k], server[k])) continue
        next[k] = server[k]
        replaced = true
      }
      if (replaced) {
        baselineRef.current = next
        setWriteTick(t => t + 1)
      }
    }
    if (status === 'error' && baselineRef.current === null && active && ready
        && identityRef.current === user) hydrate(user, epochRef.current)
  }, [status, active, ready, user, hydrate])

  // Something this device could not judge at load time is now known (e.g.
  // the persona list arrived after the saved settings, or the user switched
  // to a security level that allows a saved tool). A saved value that was
  // held back is restored if this device can use it now -- but only while
  // the user has not chosen something else for that key since: their choice
  // is the baseline differing from the live value, and it wins.
  // Held list entries that became usable are put back into the selection,
  // where the user can see them, and stop being held: from then on removing
  // one is a deliberate deselect and is saved like any other.
  const reconsiderHeldBack = useCallback(() => {
    if (baselineRef.current === null || serverRef.current === null) return
    if (inFlightRef.current !== null) {
      // The save's result may change the record or the baseline: try again
      // once it returns rather than dropping the attempt.
      reconsiderPendingRef.current = true
      return
    }
    if (!latest.current.active || latest.current.user !== identityRef.current) return
    const server = serverRef.current
    const baseline = baselineRef.current
    const live = { ...latest.current.current, ...unrenderedRef.current }
    const same = (a, b) => JSON.stringify(a) === JSON.stringify(b)
    const restore = {}
    const candidates = Object.fromEntries(Object.keys(server)
      .filter(k => heldKeysRef.current.has(k) && k in live
        && !same(baseline[k], server[k]) && same(live[k], baseline[k]))
      .map(k => [k, server[k]]))
    if (Object.keys(candidates).length) {
      const { settings: usable } = latest.current.revalidate(candidates)
      for (const k of Object.keys(candidates)) {
        if (k in usable) restore[k] = usable[k]
      }
    }
    const heldLists = heldItemsRef.current
    const nextHeld = { ...heldLists }
    const baselineLists = {}
    const listKeys = Object.keys(heldLists).filter(k => Array.isArray(live[k]))
    if (listKeys.length) {
      // Judged at the level in effect in this tab, not the saved one.
      const level = 'compliance_level_filter' in live
        ? { compliance_level_filter: live.compliance_level_filter }
        : {}
      const { settings: usable } = latest.current.revalidate({
        ...Object.fromEntries(listKeys.map(k => [k, heldLists[k]])), ...level })
      for (const k of listKeys) {
        if (!Array.isArray(usable[k])) continue
        const back = heldLists[k].filter(x => usable[k].includes(x))
        if (!back.length) continue
        const still = heldLists[k].filter(x => !back.includes(x))
        if (still.length) nextHeld[k] = still
        else delete nextHeld[k]
        restore[k] = [...live[k], ...back.filter(x => !live[k].includes(x))]
        const base = Array.isArray(baseline[k]) ? baseline[k] : []
        baselineLists[k] = [...base, ...back.filter(x => !base.includes(x))]
      }
    }
    if (!Object.keys(restore).length) return
    latest.current.apply(restore)
    // Shown at once to any save that runs before the next render (a queued
    // flush right after this), so it is not read as a removal.
    unrenderedRef.current = { ...unrenderedRef.current, ...restore }
    for (const k of Object.keys(restore)) heldKeysRef.current.delete(k)
    heldItemsRef.current = nextHeld
    // Restored from the record, so nothing is written back (a list keeps
    // any unsaved local edit: it is still the difference from the baseline).
    const scalars = Object.fromEntries(Object.entries(restore).filter(([k]) => !LIST_KEYS.includes(k)))
    baselineRef.current = { ...baselineRef.current, ...scalars, ...baselineLists }
  }, [])
  const reconsiderRef = useRef(reconsiderHeldBack)
  reconsiderRef.current = reconsiderHeldBack

  return { status, noteLocalChange, reconsiderHeldBack }
}

export default useWorkingContextSync
