import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ChatProvider } from '../contexts/ChatContext'
import { ThemeProvider, useTheme } from '../contexts/ThemeContext'
import { WORKING_CONTEXT_OWNER_KEY } from '../utils/workingContext'

const h = vi.hoisted(() => ({ enabled: true, user: 'alice@example.test', empty: [] }))
vi.mock('../hooks/chat/useChatConfig', () => ({
  useChatConfig: () => ({
    user: h.user, features: { user_settings_sync: h.enabled },
    fullConfigLoaded: true, currentModelAuto: true, ragServers: h.empty,
    tools: h.empty, prompts: h.empty, models: h.empty,
  }),
}))
vi.mock('../contexts/WSContext', () => {
  const ws = { isConnected: false, addMessageHandler: () => () => {} }
  return { useWS: () => ws }
})

const path = '/api/user-settings'
const reply = (body, status = 200) => ({ status, ok: status === 200, json: async () => body })
const mount = () => renderHook(() => useTheme(), {
  wrapper: ({ children }) => <ThemeProvider><ChatProvider>{children}</ChatProvider></ThemeProvider>,
})
const flush = () => act(async () => { await vi.advanceTimersByTimeAsync(800) })
const patches = () => fetch.mock.calls.filter(([url, init]) => url === path && init.method === 'PATCH')
  .map(([, init]) => JSON.parse(init.body))

beforeEach(() => {
  vi.useFakeTimers()
  localStorage.clear()
  h.enabled = true
  h.user = 'alice@example.test'
  localStorage.setItem(WORKING_CONTEXT_OWNER_KEY, h.user)
})
afterEach(() => {
  cleanup()
  localStorage.clear()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

describe('account theme preferences', () => {
  it('saves changes once, then applies the record in a fresh browser cache', async () => {
    let state = { settings: {}, version: 0 }
    vi.stubGlobal('fetch', vi.fn(async (url, init) => {
      if (url !== path) return reply([])
      if (init.method !== 'PATCH') return reply(state)
      const { changes, expected_version } = JSON.parse(init.body)
      expect(expected_version).toBe(state.version)
      state = { settings: { ...state.settings, ...changes }, version: state.version + 1 }
      return reply(state)
    }))
    const first = mount()
    await flush()
    expect(patches()).toEqual([])
    act(() => {
      first.result.current.setTheme('warm-paper')
      first.result.current.setCustomization({ accent: 'rose', density: 'compact', width: 'narrow', font: 'serif' })
    })
    await flush()
    const settings = {
      theme: 'warm-paper', theme_accent: 'rose', theme_density: 'compact', theme_width: 'narrow', theme_font: 'serif',
    }
    expect(patches()).toEqual([{ changes: settings, expected_version: 0 }])
    first.unmount()
    localStorage.clear()
    localStorage.setItem('atlas-theme', 'light')
    const second = mount()
    await flush()
    expect(second.result.current.theme).toBe('warm-paper')
    expect(localStorage.getItem('atlas-theme')).toBe('warm-paper')
    expect(document.documentElement.getAttribute('data-atlas-accent')).toBe('rose')
    expect(document.documentElement.getAttribute('data-atlas-density')).toBe('compact')
    expect(document.documentElement.getAttribute('data-atlas-width')).toBe('narrow')
    expect(document.documentElement.getAttribute('data-atlas-font')).toBe('serif')
    expect(patches()).toHaveLength(1)
    act(() => second.result.current.setCustomization({ font: 'theme' }))
    await flush()
    expect(patches()[1]).toEqual({ changes: { theme_font: 'theme' }, expected_version: 1 })
  })

  it('keeps a local edit made during hydration, without replacing untouched settings', async () => {
    let finishLoad
    const load = new Promise(resolve => { finishLoad = resolve })
    vi.stubGlobal('fetch', vi.fn(async (url, init) => {
      if (url !== path) return reply([])
      if (init.method !== 'PATCH') return load
      return reply({ version: 4, settings: { theme: 'warm-paper', theme_font: 'mono', theme_density: 'compact' } })
    }))
    const tab = mount()
    act(() => tab.result.current.setCustomization({ font: 'mono' }))
    await flush()
    expect(patches()).toEqual([])
    await act(async () => finishLoad(reply({
      version: 3, settings: { theme: 'warm-paper', theme_font: 'serif', theme_density: 'compact' },
    })))
    await flush()
    expect(tab.result.current.theme).toBe('warm-paper')
    expect(tab.result.current.customization).toMatchObject({ font: 'mono', density: 'compact' })
    expect(patches()).toEqual([{ expected_version: 3, changes: { theme_font: 'mono' } }])
  })

  it('keeps a disallowed retro choice without rendering or writing back its fallback', async () => {
    vi.stubGlobal('fetch', vi.fn(async url => url === path
      ? reply({ settings: { theme: 'win95', theme_density: 'compact' }, version: 1 })
      : reply([])))
    const tab = mount()
    await flush()
    expect(tab.result.current.selectedTheme).toBe('win95')
    expect(tab.result.current.theme).toBe('light')
    expect(localStorage.getItem('atlas-theme')).toBe('win95')
    expect(document.querySelector('link[href*="win95"]')).toBeNull()
    expect(patches()).toEqual([])
  })

  it('keeps this browser\'s theme when an existing record has none, and saves only what is then chosen', async () => {
    let state = { settings: { rag_enabled: true }, version: 5 }
    vi.stubGlobal('fetch', vi.fn(async (url, init) => {
      if (url !== path) return reply([])
      if (init.method !== 'PATCH') return reply(state)
      const { changes, expected_version } = JSON.parse(init.body)
      expect(expected_version).toBe(state.version)
      state = { settings: { ...state.settings, ...changes }, version: state.version + 1 }
      return reply(state)
    }))
    localStorage.setItem('atlas-theme', 'warm-paper')
    localStorage.setItem('atlas-theme-customization', JSON.stringify({ accent: 'rose', font: 'serif' }))
    const tab = mount()
    await flush()
    await flush()
    // Not reset to the defaults, and not pushed to the other devices.
    expect(tab.result.current.theme).toBe('warm-paper')
    expect(tab.result.current.customization).toMatchObject({ accent: 'rose', font: 'serif' })
    expect(patches()).toEqual([])
    act(() => tab.result.current.setCustomization({ density: 'compact' }))
    await flush()
    expect(patches()).toEqual([{ changes: { theme_density: 'compact' }, expected_version: 5 }])
    // Choosing the theme already shown is what saves it.
    act(() => tab.result.current.setTheme('warm-paper'))
    await flush()
    expect(patches()[1]).toEqual({ changes: { theme: 'warm-paper' }, expected_version: 6 })
    expect(patches()).toHaveLength(2)
  })

  it('keeps this browser\'s theme when its cache has no owner and the account has none saved', async () => {
    vi.stubGlobal('fetch', vi.fn(async url => url === path ? reply({ settings: {}, version: 0 }) : reply([])))
    localStorage.removeItem(WORKING_CONTEXT_OWNER_KEY)
    localStorage.setItem('atlas-theme', 'nord')
    localStorage.setItem('atlas-theme-customization', JSON.stringify({ width: 'narrow' }))
    const tab = mount()
    await flush()
    await flush()
    expect(tab.result.current.theme).toBe('nord')
    expect(localStorage.getItem('atlas-theme')).toBe('nord')
    expect(tab.result.current.customization.width).toBe('narrow')
    expect(patches()).toEqual([])
  })

  it('migrates a changed theme with the first save of an account that has nothing saved', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url, init) => {
      if (url !== path) return reply([])
      if (init.method !== 'PATCH') return reply({ settings: {}, version: 0 })
      return reply({ settings: JSON.parse(init.body).changes, version: 1 })
    }))
    localStorage.setItem('atlas-theme', 'nord')
    const tab = mount()
    await flush()
    await flush()
    expect(tab.result.current.theme).toBe('nord')
    // Only what differs from the built-in defaults is seeded.
    expect(patches()).toEqual([{ changes: { theme: 'nord' }, expected_version: 0 }])
  })

  it('reports an option reset by an unrecognized value as an edit', async () => {
    let state = { settings: { theme_font: 'mono', theme_density: 'compact' }, version: 2 }
    vi.stubGlobal('fetch', vi.fn(async (url, init) => {
      if (url !== path) return reply([])
      if (init.method !== 'PATCH') return reply(state)
      state = { settings: { ...state.settings, ...JSON.parse(init.body).changes }, version: state.version + 1 }
      return reply(state)
    }))
    const tab = mount()
    await flush()
    expect(tab.result.current.customization).toMatchObject({ font: 'mono', density: 'compact' })
    act(() => tab.result.current.setCustomization({ font: 'not-a-font' }))
    await flush()
    expect(tab.result.current.customization.font).toBe('theme')
    expect(patches()).toEqual([{ changes: { theme_font: 'theme' }, expected_version: 2 }])
    act(() => tab.result.current.setCustomization({ density: 'huge', width: 'narrow', unknown: 'x' }))
    await flush()
    expect(tab.result.current.customization).toMatchObject({ density: 'comfortable', width: 'narrow' })
    expect(patches()[1]).toEqual({ changes: { theme_density: 'comfortable', theme_width: 'narrow' }, expected_version: 3 })
    act(() => tab.result.current.setCustomization({ unknown: 'x' }))
    await flush()
    expect(patches()).toHaveLength(2)
  })

  it('keeps theme edits browser-local when sync is disabled', async () => {
    h.enabled = false
    vi.stubGlobal('fetch', vi.fn(async () => reply([])))
    localStorage.setItem('atlas-theme', 'light')
    const tab = mount()
    expect(tab.result.current.theme).toBe('light')
    act(() => {
      tab.result.current.toggleTheme()
      tab.result.current.setCustomization({ width: 'narrow' })
    })
    await flush()
    expect(localStorage.getItem('atlas-theme')).toBe('dark')
    expect(document.documentElement.getAttribute('data-atlas-width')).toBe('narrow')
    expect(fetch.mock.calls.some(([url]) => url === path)).toBe(false)
  })
})
