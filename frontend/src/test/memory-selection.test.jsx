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
    expect(localStorage.getItem('chatui-use-memory')).toBe('true')
    localStorage.setItem('chatui-use-memory', JSON.stringify('yes'))
    const again = renderHook(() => useSelections('a@b.c'))
    expect(again.result.current.useMemory).toBe(false)
  })
})
