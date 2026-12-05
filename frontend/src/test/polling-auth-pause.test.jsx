/**
 * Issue #1266: while sign-in is required, background pollers skip their
 * requests (each would be a 401), count no failure for the skipped pass, and
 * resume at their normal cadence once the login is back.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import React from 'react'
import { render, act } from '@testing-library/react'
import { usePollingWithBackoff } from '../hooks/usePollingWithBackoff'
import { authRecovery } from '../utils/authRecovery'

const originalRandom = Math.random

function TestPoller({ fetchFn, normalInterval = 5000 }) {
  usePollingWithBackoff(fetchFn, { normalInterval, maxBackoffDelay: 60000 })
  return <div>poller</div>
}

describe('usePollingWithBackoff while sign-in is required', () => {
  let authRequired

  beforeEach(() => {
    vi.useFakeTimers()
    Math.random = () => 0.5
    authRequired = true
    vi.spyOn(authRecovery, 'isAuthRequired').mockImplementation(() => authRequired)
  })

  afterEach(() => {
    vi.runOnlyPendingTimers()
    vi.useRealTimers()
    vi.restoreAllMocks()
    Math.random = originalRandom
  })

  const advance = (ms) => act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })

  it('skips its requests, re-checks slowly, and resumes at the normal cadence', async () => {
    const fetchFn = vi.fn()
    await act(async () => {
      render(<TestPoller fetchFn={fetchFn} />)
      await vi.advanceTimersByTimeAsync(0)
    })
    // Not even the mount fetch goes out.
    expect(fetchFn).not.toHaveBeenCalled()

    // The skip waits the 30 s auth re-check, not the 5 s poll interval.
    await advance(29_000)
    expect(fetchFn).not.toHaveBeenCalled()
    expect(authRecovery.isAuthRequired).toHaveBeenCalledTimes(1)
    await advance(1_000)
    expect(authRecovery.isAuthRequired).toHaveBeenCalledTimes(2)
    expect(fetchFn).not.toHaveBeenCalled()

    // Signed in again: the next re-check polls, and the cadence is the normal
    // one (no backoff was built up by the skipped passes).
    authRequired = false
    await advance(30_000)
    expect(fetchFn).toHaveBeenCalledTimes(1)
    await advance(5_000)
    expect(fetchFn).toHaveBeenCalledTimes(2)
  })

  it('a poll slower than the re-check keeps its own interval', async () => {
    const fetchFn = vi.fn()
    await act(async () => {
      render(<TestPoller fetchFn={fetchFn} normalInterval={60_000} />)
      await vi.advanceTimersByTimeAsync(0)
    })
    authRequired = false
    await advance(30_000)
    expect(fetchFn).not.toHaveBeenCalled()
    await advance(30_000)
    expect(fetchFn).toHaveBeenCalledTimes(1)
  })
})
