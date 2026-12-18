/**
 * Tests for useSettings hook
 */

import { renderHook, act } from '@testing-library/react'
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useSettings } from '../hooks/useSettings.js'

// Mirror of useSettings' DEFAULT_SETTINGS. Tests reference this (and spread it
// for overrides) instead of re-listing every key, so adding a new default does
// not require touching a dozen literal assertions.
const DEFAULTS = {
  llmTemperature: 0.7,
  maxIterations: 10,
  autoApproveTools: false,
  autoApproveToolNames: null,
  debugMode: false,
  compactMessages: true,
  reduceHelpText: false,
  // Audio button preferences (#1251): null until the user chooses.
  showSttButton: null,
  showTtsButton: null,
  // Automatic sending of dictated messages (#1269): off by default.
  autoSubmitDictation: false,
  ttsPlaybackRate: 1,
}

// Mock localStorage
const localStorageMock = {
  getItem: vi.fn(),
  setItem: vi.fn(),
  removeItem: vi.fn(),
  clear: vi.fn(),
}

Object.defineProperty(window, 'localStorage', {
  value: localStorageMock,
  writable: true,
})

// Mock console.error to avoid noise in tests
const consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})

describe('useSettings', () => {
  // A write-through store: the hook stops overlaying a value once its write
  // succeeded, so a mock whose writes vanish would lose every earlier update.
  // `clearAllMocks` keeps implementations, so a test that makes `setItem`
  // throw must not leak into the next one either.
  let store
  beforeEach(() => {
    vi.clearAllMocks()
    store = {}
    localStorageMock.getItem.mockImplementation((key) => store[key] ?? null)
    localStorageMock.setItem.mockImplementation((key, value) => {
      store[key] = value
    })
  })

  afterEach(() => {
    consoleErrorSpy.mockClear()
  })

  describe('initialization', () => {
    it('should initialize with default settings when localStorage is empty', () => {
      const { result } = renderHook(() => useSettings())

      expect(result.current.settings).toEqual(DEFAULTS)
      expect(result.current.isLoaded).toBe(true)
      expect(localStorageMock.getItem).toHaveBeenCalledWith('chatui-settings')
    })

    it('should load settings from localStorage when available', () => {
      const savedSettings = {
        ...DEFAULTS,
        llmTemperature: 0.5,
        maxIterations: 15,
        autoApproveTools: true,
      }
      localStorageMock.getItem.mockReturnValue(JSON.stringify(savedSettings))

      const { result } = renderHook(() => useSettings())

      expect(result.current.settings).toEqual(savedSettings)
      expect(result.current.isLoaded).toBe(true)
    })

    it('should merge saved settings with defaults', () => {
      const partialSettings = {
        llmTemperature: 0.9,
        maxIterations: 20
      }
      localStorageMock.getItem.mockReturnValue(JSON.stringify(partialSettings))

      const { result } = renderHook(() => useSettings())

      expect(result.current.settings).toEqual({
        ...DEFAULTS,
        llmTemperature: 0.9,
        maxIterations: 20,
      })
    })

    it('should handle invalid JSON in localStorage gracefully', () => {
      localStorageMock.getItem.mockReturnValue('invalid json')

      const { result } = renderHook(() => useSettings())

      expect(result.current.settings).toEqual(DEFAULTS)
      expect(consoleErrorSpy).toHaveBeenCalledWith('Failed to parse saved settings:', expect.any(Error))
    })

    it('should start with isLoaded as false and set to true after initialization', () => {
      const { result } = renderHook(() => useSettings())

      // After the effect runs, isLoaded should be true
      expect(result.current.isLoaded).toBe(true)
    })
  })

  describe('updateSettings', () => {
    it('should update settings and save to localStorage', () => {
      const { result } = renderHook(() => useSettings())

      const expected = { ...DEFAULTS, llmTemperature: 0.8, maxIterations: 12 }

      act(() => {
        const updatedSettings = result.current.updateSettings({
          llmTemperature: 0.8,
          maxIterations: 12
        })

        expect(updatedSettings).toEqual(expected)
      })

      expect(result.current.settings).toEqual(expected)

      expect(localStorageMock.setItem).toHaveBeenCalledWith(
        'chatui-settings',
        JSON.stringify(expected)
      )
    })

    it('should merge new settings with existing settings', () => {
      const { result } = renderHook(() => useSettings())

      // First update
      act(() => {
        result.current.updateSettings({ llmTemperature: 0.8 })
      })

      // Second update
      act(() => {
        result.current.updateSettings({ maxIterations: 15 })
      })

      expect(result.current.settings).toEqual({
        ...DEFAULTS,
        llmTemperature: 0.8,
        maxIterations: 15,
      })
    })

    it('should handle updating with empty object', () => {
      const { result } = renderHook(() => useSettings())

      act(() => {
        result.current.updateSettings({})
      })

      expect(result.current.settings).toEqual(DEFAULTS)
    })

    it('should handle updating with null values', () => {
      const { result } = renderHook(() => useSettings())

      act(() => {
        result.current.updateSettings({ llmTemperature: null })
      })

      expect(result.current.settings.llmTemperature).toBeNull()
    })

    it('merges a context-only update onto settings written behind the hook', () => {
      const { result } = renderHook(() => useSettings())

      // Simulate the Settings panel saving a draft directly to storage after
      // this hook instance was created.
      localStorageMock.getItem.mockReturnValue(JSON.stringify({
        ...DEFAULTS,
        llmTemperature: 0.9,
        maxIterations: 20,
      }))

      act(() => {
        result.current.updateSettings({ reduceHelpText: true })
      })

      expect(result.current.settings.llmTemperature).toBe(0.9)
      expect(result.current.settings.maxIterations).toBe(20)
      expect(result.current.settings.reduceHelpText).toBe(true)
    })

    it('keeps following stored changes for keys this hook has not changed', () => {
      const { result } = renderHook(() => useSettings())

      act(() => {
        result.current.updateSettings({ reduceHelpText: true })
      })

      // Another tab writes an unrelated switch and a draft value.
      localStorageMock.getItem.mockReturnValue(JSON.stringify({
        ...DEFAULTS,
        reduceHelpText: true,
        autoApproveTools: true,
        maxIterations: 20,
      }))

      act(() => {
        result.current.updateSettings({ llmTemperature: 0.8 })
      })

      expect(result.current.settings.reduceHelpText).toBe(true)
      expect(result.current.settings.llmTemperature).toBe(0.8)
      expect(result.current.settings.autoApproveTools).toBe(true)
      expect(result.current.settings.maxIterations).toBe(20)
    })
  })

  describe('resetSettings', () => {
    it('should reset settings to defaults and save to localStorage', () => {
      const { result } = renderHook(() => useSettings())

      // First, update settings
      act(() => {
        result.current.updateSettings({
          llmTemperature: 0.9,
          maxIterations: 20,
          autoApproveTools: true
        })
      })

      // Then reset
      act(() => {
        const resetSettings = result.current.resetSettings()

        expect(resetSettings).toEqual(DEFAULTS)
      })

      expect(result.current.settings).toEqual(DEFAULTS)

      expect(localStorageMock.setItem).toHaveBeenLastCalledWith(
        'chatui-settings',
        JSON.stringify(DEFAULTS)
      )
    })
  })

  describe('getSetting', () => {
    it('should return the current value for existing settings', () => {
      const { result } = renderHook(() => useSettings())

      expect(result.current.getSetting('llmTemperature')).toBe(0.7)
      expect(result.current.getSetting('maxIterations')).toBe(10)
      expect(result.current.getSetting('autoApproveTools')).toBe(false)
    })

    it('should return default value for non-existent settings', () => {
      const { result } = renderHook(() => useSettings())

      expect(result.current.getSetting('nonExistentSetting')).toBeUndefined()
    })

    it('should return default value when current setting is undefined', () => {
      const { result } = renderHook(() => useSettings())

      // Update settings to have undefined value
      act(() => {
        result.current.updateSettings({ llmTemperature: undefined })
      })

      expect(result.current.getSetting('llmTemperature')).toBe(0.7) // default value
    })

    it('should return current value even if it differs from default', () => {
      const { result } = renderHook(() => useSettings())

      act(() => {
        result.current.updateSettings({ llmTemperature: 0.9 })
      })

      expect(result.current.getSetting('llmTemperature')).toBe(0.9)
    })
  })

  describe('edge cases', () => {
    it('should handle localStorage throwing errors', () => {
      localStorageMock.getItem.mockImplementation(() => {
        throw new Error('localStorage not available')
      })

      const { result } = renderHook(() => useSettings())

      expect(result.current.settings).toEqual(DEFAULTS)
    })

    it('should handle setItem throwing errors during update', () => {
      localStorageMock.setItem.mockImplementation(() => {
        throw new Error('localStorage quota exceeded')
      })

      const { result } = renderHook(() => useSettings())

      // Should still update the state even if localStorage fails
      act(() => {
        result.current.updateSettings({ llmTemperature: 0.8 })
      })

      expect(result.current.settings.llmTemperature).toBe(0.8)
    })

    it('keeps an in-memory change when a failed write is followed by another update', () => {
      localStorageMock.setItem.mockImplementation(() => {
        throw new Error('localStorage quota exceeded')
      })

      const { result } = renderHook(() => useSettings())

      act(() => {
        result.current.updateSettings({ llmTemperature: 0.8 })
      })
      act(() => {
        result.current.updateSettings({ maxIterations: 15 })
      })

      // The second call read the old stored snapshot, but the in-memory
      // change must still win.
      expect(result.current.settings.llmTemperature).toBe(0.8)
      expect(result.current.settings.maxIterations).toBe(15)
    })

    it('should handle complex nested objects in settings', () => {
      const complexSettings = {
        ...DEFAULTS,
        customConfig: {
          nested: {
            value: 'test'
          }
        }
      }

      const { result } = renderHook(() => useSettings())

      act(() => {
        result.current.updateSettings(complexSettings)
      })

      expect(result.current.settings).toEqual(complexSettings)
    })
  })

  describe('integration scenarios', () => {
    it('should work correctly with multiple updates and resets', () => {
      const { result } = renderHook(() => useSettings())

      // Multiple updates
      act(() => {
        result.current.updateSettings({ llmTemperature: 0.8 })
      })

      act(() => {
        result.current.updateSettings({ maxIterations: 15 })
      })

      act(() => {
        result.current.updateSettings({ autoApproveTools: true })
      })

      expect(result.current.settings).toEqual({
        ...DEFAULTS,
        llmTemperature: 0.8,
        maxIterations: 15,
        autoApproveTools: true,
      })

      // Reset
      act(() => {
        result.current.resetSettings()
      })

      expect(result.current.settings).toEqual(DEFAULTS)
    })

    it('should maintain consistency between getSetting and direct access', () => {
      const { result } = renderHook(() => useSettings())

      act(() => {
        result.current.updateSettings({ llmTemperature: 0.9 })
      })

      expect(result.current.getSetting('llmTemperature')).toBe(result.current.settings.llmTemperature)
      expect(result.current.getSetting('maxIterations')).toBe(result.current.settings.maxIterations)
    })
  })
  describe('cross-tab sync', () => {
  // A cross-tab write as the browser delivers it. Built on a plain Event so
  // the test does not depend on the environment's StorageEvent constructor.
  const storageEvent = (key, newValue) => {
    const event = new Event('storage')
    Object.defineProperties(event, { key: { value: key }, newValue: { value: newValue } })
    return event
  }

    it('adopts another tab\'s newer write, even for a key this tab changed', () => {
      localStorageMock.getItem.mockReturnValue(JSON.stringify({ autoApproveTools: true }))
      const { result } = renderHook(() => useSettings())
      act(() => {
        result.current.updateSettings({ autoApproveTools: true })
      })
      expect(result.current.settings.autoApproveTools).toBe(true)

      // Another tab turns the switch off.
      const written = JSON.stringify({ ...DEFAULTS, autoApproveTools: false })
      localStorageMock.getItem.mockReturnValue(written)
      act(() => {
        window.dispatchEvent(storageEvent('chatui-settings', written))
      })

      expect(result.current.settings.autoApproveTools).toBe(false)
      expect(result.current.readLatestSettings().autoApproveTools).toBe(false)
    })

    it('ignores unrelated keys and unparseable values', () => {
      localStorageMock.getItem.mockReturnValue(JSON.stringify({ autoApproveTools: true }))
      const { result } = renderHook(() => useSettings())
      act(() => {
        window.dispatchEvent(storageEvent('other', '{"autoApproveTools":false}'))
        window.dispatchEvent(storageEvent('chatui-settings', 'not json'))
      })
      expect(result.current.settings.autoApproveTools).toBe(true)
    })

    it('a persisted off-toggle wins over this tab\'s earlier on, before its storage event arrives', () => {
      localStorageMock.getItem.mockReturnValue(JSON.stringify(DEFAULTS))
      const { result } = renderHook(() => useSettings())
      act(() => {
        result.current.updateSettings({ autoApproveTools: true })
      })
      expect(result.current.settings.autoApproveTools).toBe(true)
      // Another tab turned it off and wrote storage; this tab has not yet
      // processed the storage event. The write above succeeded, so the
      // persisted value, not this tab's in-memory copy, is the latest.
      localStorageMock.getItem.mockReturnValue(JSON.stringify({ ...DEFAULTS, autoApproveTools: false }))
      expect(result.current.readLatestSettings().autoApproveTools).toBe(false)
    })

    it('keeps a value in memory only while its write failed', () => {
      localStorageMock.getItem.mockReturnValue(JSON.stringify(DEFAULTS))
      const { result } = renderHook(() => useSettings())
      localStorageMock.setItem.mockImplementationOnce(() => {
        throw new Error('quota')
      })
      act(() => {
        result.current.updateSettings({ autoApproveTools: true })
      })
      // Storage still holds the old value; the failed write stays on top.
      expect(result.current.readLatestSettings().autoApproveTools).toBe(true)
    })

    it('readLatestSettings reads the persisted value, not render state', () => {
      localStorageMock.getItem.mockReturnValue(JSON.stringify({ autoApproveTools: true }))
      const { result } = renderHook(() => useSettings())
      // Storage changed without an event reaching this tab yet.
      localStorageMock.getItem.mockReturnValue(JSON.stringify({ autoApproveTools: false }))
      expect(result.current.settings.autoApproveTools).toBe(true)
      expect(result.current.readLatestSettings().autoApproveTools).toBe(false)
    })
  })
})
