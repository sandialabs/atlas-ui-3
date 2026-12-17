import { describe, it, expect, beforeEach } from 'vitest'
import { renderHook, act } from '@testing-library/react'
import { useSelections } from '../hooks/chat/useSelections'

describe('useSelections useMemory', () => {
  beforeEach(() => localStorage.clear())

  it('defaults to off', () => {
    const { result } = renderHook(() => useSelections('a@b.c'))
    expect(result.current.useMemory).toBe(false)
  })

  it('persists an explicit true and treats anything else as off', () => {
    const { result, unmount } = renderHook(() => useSelections('a@b.c'))
    act(() => result.current.setUseMemory(true))
    expect(result.current.useMemory).toBe(true)
    unmount()
    expect(localStorage.getItem('chatui-use-memory:a@b.c')).toBe('true')
    localStorage.setItem('chatui-use-memory:a@b.c', JSON.stringify('yes'))
    const again = renderHook(() => useSelections('a@b.c'))
    expect(again.result.current.useMemory).toBe(false)
  })

  it('is remembered per user, so a shared browser never carries one opt-in to the next user', () => {
    const alice = renderHook(() => useSelections('alice@x.com'))
    act(() => alice.result.current.setUseMemory(true))
    alice.unmount()
    expect(renderHook(() => useSelections('bob@x.com')).result.current.useMemory).toBe(false)
    expect(renderHook(() => useSelections('alice@x.com')).result.current.useMemory).toBe(true)
  })

  it('ignores the old browser-wide switch and stays off until the user is known', () => {
    localStorage.setItem('chatui-use-memory', 'true')
    expect(renderHook(() => useSelections('bob@x.com')).result.current.useMemory).toBe(false)
    expect(renderHook(() => useSelections(null)).result.current.useMemory).toBe(false)
  })
})
