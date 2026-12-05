/**
 * Keeps the open conversation across a sign-in round trip (issue #1266).
 *
 * Signing in again is a full-page navigation, so the transcript on screen is
 * gone when the tab comes back -- and with nothing saved (the default mode)
 * there is no other copy. Just before the navigation the transcript is put in
 * sessionStorage: it stays in this tab, is never sent anywhere, and is
 * removed on the way back once the conversation is on screen again.
 *
 * It is handed back only to the same user, confirmed by the server after the
 * sign-in, and only within REAUTH_SNAPSHOT_MAX_AGE_MS. A different person
 * signing in on the same tab gets nothing, and the copy is discarded.
 */

export const REAUTH_SNAPSHOT_KEY = 'atlas-reauth-conversation'
export const REAUTH_SNAPSHOT_MAX_AGE_MS = 30 * 60 * 1000

const browserSessionStorage = () => {
  try {
    return typeof window !== 'undefined' ? window.sessionStorage : null
  } catch {
    return null
  }
}

/** Stores `snapshot` for `user`. Returns false when it could not be kept. */
export function saveReauthSnapshot(snapshot, user, {
  storage = browserSessionStorage(),
  now = () => Date.now(),
} = {}) {
  if (!storage || !user || !snapshot || !Array.isArray(snapshot.messages) || snapshot.messages.length === 0) {
    return false
  }
  try {
    storage.setItem(REAUTH_SNAPSHOT_KEY, JSON.stringify({ user, savedAt: now(), snapshot }))
    return true
  } catch {
    // Over quota or storage disabled: the sign-in still goes ahead.
    return false
  }
}

/** Whether a stored snapshot is waiting (cheap; does not read the body). */
export function hasReauthSnapshot({ storage = browserSessionStorage() } = {}) {
  try {
    return !!storage?.getItem(REAUTH_SNAPSHOT_KEY)
  } catch {
    return false
  }
}

const parseFor = (raw, user, now) => {
  if (!raw || !user) return null
  try {
    const stored = JSON.parse(raw)
    if (stored?.user !== user) return null
    if (typeof stored.savedAt !== 'number' || now() - stored.savedAt > REAUTH_SNAPSHOT_MAX_AGE_MS) return null
    const snapshot = stored.snapshot
    if (!snapshot || !Array.isArray(snapshot.messages) || snapshot.messages.length === 0) return null
    return snapshot
  } catch {
    return null
  }
}

/**
 * Returns the stored snapshot when it belongs to `user` and is recent
 * enough, without removing it: the caller removes it (discardReauthSnapshot)
 * only once the conversation is back on screen, so a restore that fails
 * part-way keeps the only copy for the next attempt. A snapshot that is for
 * someone else, too old or unreadable can never be used and is removed here.
 */
export function peekReauthSnapshot(user, {
  storage = browserSessionStorage(),
  now = () => Date.now(),
} = {}) {
  if (!storage || !user) return null
  let raw
  try {
    raw = storage.getItem(REAUTH_SNAPSHOT_KEY)
  } catch {
    return null
  }
  if (!raw) return null
  const snapshot = parseFor(raw, user, now)
  if (!snapshot) discardReauthSnapshot({ storage })
  return snapshot
}

/**
 * Removes the stored snapshot and returns it when it belongs to `user` and is
 * recent enough; null otherwise. One read only, whatever the outcome.
 */
export function takeReauthSnapshot(user, {
  storage = browserSessionStorage(),
  now = () => Date.now(),
} = {}) {
  if (!storage) return null
  let raw
  try {
    raw = storage.getItem(REAUTH_SNAPSHOT_KEY)
    storage.removeItem(REAUTH_SNAPSHOT_KEY)
  } catch {
    return null
  }
  return parseFor(raw, user, now)
}

/** Drops a stored snapshot unread (the user has moved on). */
export function discardReauthSnapshot({ storage = browserSessionStorage() } = {}) {
  try {
    storage?.removeItem(REAUTH_SNAPSHOT_KEY)
  } catch {
    // Nothing stored, or storage unavailable.
  }
}
