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

// A chat message that carries something: non-blank text, or non-text
// content (a multimodal message is an array of parts, not a string).
const isChatTurn = (m, role) => {
  if (m?.role !== role || !(m.message_type == null || m.message_type === 'chat')) return false
  if (typeof m.content === 'string') return m.content.trim() !== ''
  if (Array.isArray(m.content)) return m.content.length > 0
  return m.content != null
}

// The conversation as turns: each prompt with whether an answer followed it
// before the next prompt. Anything before the first prompt is turn -1, which
// no comparison needs.
const turnsOf = (messages) => {
  const turns = []
  for (const m of messages) {
    if (isChatTurn(m, 'user')) turns.push({ answered: false })
    else if (isChatTurn(m, 'assistant') && turns.length > 0) turns[turns.length - 1].answered = true
  }
  return turns
}

/**
 * Whether a server record fetched on the way back holds everything the kept
 * copy does, so the kept copy can be replaced by it and dropped.
 *
 * The turn that ran into the expired login may never have been saved, and a
 * save can fail part-way through a conversation too. Replacing the kept copy
 * with a record that lacks any of its turns would delete the only copy of
 * them. The two are compared turn by turn, by position: turn N is the Nth
 * prompt and whatever answered it. Text is not compared, because the stored
 * copy of a message need not match its on-screen text byte for byte.
 *
 *   - The record must have every prompt the kept copy has.
 *   - Every kept turn that was answered must be answered in the record too.
 *     The one exception is the record's last turn while its run is still
 *     writing (`in_flight`): the reopen refreshes it when the run ends.
 *
 * A record with more (a run finished while the user was signing in) covers
 * the kept copy.
 */
export function serverRecordCoversSnapshot(record, snapshotMessages) {
  if (!Array.isArray(record?.messages)) return false
  const stored = turnsOf(record.messages)
  const kept = turnsOf(Array.isArray(snapshotMessages) ? snapshotMessages : [])
  if (stored.length < kept.length) return false
  const stillWriting = record.in_flight === true
  return kept.every((turn, i) =>
    !turn.answered || stored[i].answered || (stillWriting && i === stored.length - 1))
}
