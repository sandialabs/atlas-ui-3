import { useEffect } from 'react'

/**
 * Keep the screen on while `active` is true (issue #1276).
 *
 * Dictation uses this so a phone's screen timeout does not turn the screen
 * off mid-recording, which on many devices suspends the page and stops the
 * microphone. It is best effort and never blocks the caller:
 *
 * - Browsers without the Screen Wake Lock API (`navigator.wakeLock`) are left
 *   alone; recording works as before.
 * - The lock is requested when `active` becomes true and released when it
 *   becomes false or the component unmounts. A request still in flight when
 *   that happens is released as soon as it resolves, so a quick start/stop
 *   never leaves the screen pinned on.
 * - The browser drops the lock by itself when the page is hidden (tab switch,
 *   manual screen lock). If `active` is still true when the page becomes
 *   visible again, the lock is requested once more. Each return to the page
 *   gets at most one attempt.
 * - A refusal while the page stayed visible (permissions policy, battery
 *   saver, OS restriction) ends the attempts until `active` turns off and on
 *   again, so a denied request is never retried in a loop. A request that
 *   spanned the page being hidden may have failed (or been dropped) because
 *   of that, so it gets one fresh attempt once the page is visible, even if
 *   the answer only arrives after the page is back.
 *
 * It never acquires a lock while the page is hidden and never overrides the
 * user locking the screen; it only stops the idle timeout.
 */
export function useScreenWakeLock(active) {
  useEffect(() => {
    if (!active) return undefined
    const wakeLock = typeof navigator !== 'undefined' ? navigator.wakeLock : undefined
    if (!wakeLock || typeof wakeLock.request !== 'function') return undefined

    let disposed = false
    let sentinel = null
    let pending = false
    let refused = false
    // Whether the page was hidden at any point while the current request was
    // in flight (the visibility handler cannot act while one is pending).
    let hiddenDuringRequest = false

    const releaseQuietly = (lock) => {
      try {
        Promise.resolve(lock?.release?.()).catch(() => {})
      } catch {
        // Already released.
      }
    }

    const isVisible = () => typeof document === 'undefined' || document.visibilityState !== 'hidden'

    const acquire = async () => {
      if (disposed || pending || sentinel || refused || !isVisible()) return
      pending = true
      hiddenDuringRequest = false
      let retry = false
      try {
        const lock = await wakeLock.request('screen')
        if (disposed) {
          // Recording ended while the request was in flight.
          releaseQuietly(lock)
          return
        }
        if (lock?.released) {
          // Granted, then dropped by the browser (page hidden) before this
          // code saw it; its release event has already fired.
          retry = hiddenDuringRequest
        } else {
          sentinel = lock
          const onRelease = () => {
            if (sentinel === lock) sentinel = null
          }
          if (typeof lock?.addEventListener === 'function') lock.addEventListener('release', onRelease)
          else if (lock) lock.onrelease = onRelease
        }
      } catch {
        // Refused while the page stayed visible: give up for this recording.
        // Refused while hidden, or after a hide and return during the
        // request: the page being hidden may be why, so try again once the
        // page is visible (now, or on the next return).
        if (hiddenDuringRequest || !isVisible()) retry = true
        else refused = true
      } finally {
        pending = false
      }
      // A fresh request: if it is refused with the page visible throughout,
      // that refusal is final. acquire() does nothing while hidden; the next
      // visibilitychange tries then.
      if (retry && !disposed) acquire()
    }

    const onVisibilityChange = () => {
      if (!isVisible()) {
        if (pending) hiddenDuringRequest = true
        return
      }
      acquire()
    }

    acquire()
    document.addEventListener('visibilitychange', onVisibilityChange)

    return () => {
      disposed = true
      document.removeEventListener('visibilitychange', onVisibilityChange)
      const lock = sentinel
      sentinel = null
      if (lock && !lock.released) releaseQuietly(lock)
    }
  }, [active])
}
