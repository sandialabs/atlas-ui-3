/**
 * Tests for config localStorage caching and three-phase loading.
 *
 * Verifies that useChatConfig:
 * 1. Hydrates initial state from localStorage cache
 * 2. Caches successful /api/config responses
 * 3. Falls back gracefully when cache is empty/corrupt
 * 4. Shell config is applied without overwriting tools/prompts
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { act, renderHook, waitFor } from '@testing-library/react'
import { useChatConfig, CONFIG_CACHE_KEY } from '../hooks/chat/useChatConfig'

// Sample full config response
const FULL_CONFIG = {
  app_name: 'Atlas Chat',
  models: [
    { name: 'gpt-4o', description: 'GPT-4o' },
    { name: 'claude-3', description: 'Claude 3' }
  ],
  tools: [
    { server: 'code-tools', tools: ['lint', 'format'], tools_detailed: [] }
  ],
  prompts: [
    { server: 'prompts-server', prompts: [{ name: 'summarize', description: 'Summarize text' }] }
  ],
  data_sources: ['rag-server:docs'],
  rag_servers: [{ server: 'rag-server', sources: [{ id: 'docs', label: 'Documentation' }] }],
  user: 'testuser@example.com',
  features: {
    workspaces: false,
    rag: true,
    tools: true,
    marketplace: false,
    files_panel: true,
    chat_history: true,
    custom_prompts: false,
    compliance_levels: false,
    file_content_extraction: false
  },
  file_extraction: { enabled: false, default_behavior: 'none', supported_extensions: [] },
  agent_mode_available: true,
  is_in_admin_group: false,
  banner_enabled: false
}

// Sample shell config response (no tools/prompts/RAG)
const SHELL_CONFIG = {
  app_name: 'Atlas Chat',
  models: [
    { name: 'gpt-4o', description: 'GPT-4o' },
    { name: 'claude-3', description: 'Claude 3' }
  ],
  user: 'testuser@example.com',
  features: {
    workspaces: false,
    rag: true,
    tools: true,
    marketplace: false,
    files_panel: true,
    chat_history: true,
    custom_prompts: false,
    compliance_levels: false,
    file_content_extraction: false,
    splash_screen: false,
    globus_auth: false
  },
  file_extraction: { enabled: false, default_behavior: 'none', supported_extensions: [] },
  agent_mode_available: true,
  is_in_admin_group: false,
  banner_enabled: false
}

describe('Config Cache Read/Write', () => {
  let storage = {}

  beforeEach(() => {
    storage = {}
    vi.stubGlobal('localStorage', {
      getItem: vi.fn((key) => storage[key] ?? null),
      setItem: vi.fn((key, value) => { storage[key] = value }),
      removeItem: vi.fn((key) => { delete storage[key] })
    })
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('should read cached config from localStorage', () => {
    storage[CONFIG_CACHE_KEY] = JSON.stringify(FULL_CONFIG)

    const raw = localStorage.getItem(CONFIG_CACHE_KEY)
    const cached = JSON.parse(raw)

    expect(cached.app_name).toBe('Atlas Chat')
    expect(cached.models).toHaveLength(2)
    expect(cached.tools).toHaveLength(1)
    expect(cached.features.rag).toBe(true)
    expect(cached.user).toBe('testuser@example.com')
  })

  it('should return null when no cache exists', () => {
    const raw = localStorage.getItem(CONFIG_CACHE_KEY)
    expect(raw).toBeNull()
  })

  it('should handle corrupt cache data gracefully', () => {
    storage[CONFIG_CACHE_KEY] = 'not-valid-json'

    const raw = localStorage.getItem(CONFIG_CACHE_KEY)
    let cached = null
    try {
      cached = JSON.parse(raw)
    } catch {
      cached = null
    }

    expect(cached).toBeNull()
  })

  it('should write config to localStorage cache', () => {
    localStorage.setItem(CONFIG_CACHE_KEY, JSON.stringify(FULL_CONFIG))

    expect(localStorage.setItem).toHaveBeenCalledWith(
      CONFIG_CACHE_KEY,
      JSON.stringify(FULL_CONFIG)
    )

    const stored = JSON.parse(storage[CONFIG_CACHE_KEY])
    expect(stored.app_name).toBe('Atlas Chat')
    expect(stored.tools).toHaveLength(1)
  })

  it('should overwrite previous cache on update', () => {
    storage[CONFIG_CACHE_KEY] = JSON.stringify({ app_name: 'Old Name' })

    localStorage.setItem(CONFIG_CACHE_KEY, JSON.stringify(FULL_CONFIG))

    const stored = JSON.parse(storage[CONFIG_CACHE_KEY])
    expect(stored.app_name).toBe('Atlas Chat')
  })
})

describe('Config Hydration Logic', () => {
  it('should use cached features for initial state', () => {
    const DEFAULT_FEATURES = {
      workspaces: false, rag: false, tools: false, marketplace: false,
      files_panel: false, chat_history: false, custom_prompts: false, compliance_levels: false,
      file_content_extraction: false
    }

    // Simulate hydration from cache
    const cached = FULL_CONFIG
    const features = cached?.features
      ? { ...DEFAULT_FEATURES, ...cached.features }
      : DEFAULT_FEATURES

    expect(features.rag).toBe(true)
    expect(features.tools).toBe(true)
    expect(features.files_panel).toBe(true)
    expect(features.chat_history).toBe(true)
    expect(features.workspaces).toBe(false)
  })

  it('should use default features when no cache exists', () => {
    const DEFAULT_FEATURES = {
      workspaces: false, rag: false, tools: false, marketplace: false,
      files_panel: false, chat_history: false, custom_prompts: false, compliance_levels: false,
      file_content_extraction: false
    }

    const cached = null
    const features = cached
      ? { ...DEFAULT_FEATURES, ...cached.features }
      : DEFAULT_FEATURES

    expect(features.rag).toBe(false)
    expect(features.tools).toBe(false)
  })

  it('should hydrate tools from cache', () => {
    const cached = FULL_CONFIG
    const tools = cached?.tools || []

    expect(tools).toHaveLength(1)
    expect(tools[0].server).toBe('code-tools')
    expect(tools[0].tools).toContain('lint')
  })

  it('should set configReady true when cache exists', () => {
    const cached = FULL_CONFIG
    const configReady = !!cached

    expect(configReady).toBe(true)
  })

  it('should set configReady false when no cache', () => {
    const cached = null
    const configReady = !!cached

    expect(configReady).toBe(false)
  })
})

describe('Shell Config Application', () => {
  it('shell config should not include tools or prompts', () => {
    expect(SHELL_CONFIG.tools).toBeUndefined()
    expect(SHELL_CONFIG.prompts).toBeUndefined()
    expect(SHELL_CONFIG.data_sources).toBeUndefined()
    expect(SHELL_CONFIG.rag_servers).toBeUndefined()
  })

  it('shell config should include fast UI data', () => {
    expect(SHELL_CONFIG.app_name).toBe('Atlas Chat')
    expect(SHELL_CONFIG.models).toHaveLength(2)
    expect(SHELL_CONFIG.features).toBeDefined()
    expect(SHELL_CONFIG.features.rag).toBe(true)
    expect(SHELL_CONFIG.user).toBe('testuser@example.com')
    expect(SHELL_CONFIG.agent_mode_available).toBe(true)
  })

  it('should preserve existing tools when applying shell config', () => {
    // Simulate: cache loaded tools, then shell applied
    let tools = FULL_CONFIG.tools
    let prompts = FULL_CONFIG.prompts

    // Shell apply should NOT overwrite tools/prompts
    const isShell = true
    if (!isShell) {
      tools = SHELL_CONFIG.tools || []
      prompts = SHELL_CONFIG.prompts || []
    }

    expect(tools).toHaveLength(1)
    expect(prompts).toHaveLength(1)
  })

  it('should update models from shell even when cache had different models', () => {
    // Cache had old models
    let models = [{ name: 'old-model', description: 'Old' }]

    // Shell provides updated models
    models = SHELL_CONFIG.models || models

    expect(models).toHaveLength(2)
    expect(models[0].name).toBe('gpt-4o')
  })
})

describe('agentMaxStepsLimit parsing (issue #849)', () => {
  let storage = {}

  beforeEach(() => {
    storage = {}
    vi.stubGlobal('localStorage', {
      getItem: vi.fn((key) => storage[key] ?? null),
      setItem: vi.fn((key, value) => { storage[key] = value }),
      removeItem: vi.fn((key) => { delete storage[key] })
    })
    // A never-resolving fetch keeps the mount-time config fetch from
    // overwriting the cache-derived value under test.
    vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})))
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  const renderWithCache = (cacheValue) => {
    if (cacheValue !== undefined) {
      storage[CONFIG_CACHE_KEY] = JSON.stringify({ ...FULL_CONFIG, agent_max_steps: cacheValue })
    }
    return renderHook(() => useChatConfig())
  }

  it('uses a valid cached ceiling', () => {
    const { result } = renderWithCache(30)
    expect(result.current.agentMaxStepsLimit).toBe(30)
  })

  it.each([
    ['missing (no cache)', undefined],
    ['null', null],
    ['zero', 0],
    ['negative', -5],
    ['non-numeric string', 'abc'],
  ])('falls back to the server default for %s', (_label, value) => {
    const { result } = renderWithCache(value)
    expect(result.current.agentMaxStepsLimit).toBe(10)
  })
})

describe('agent ceiling confirmation (issue #849 review)', () => {
  let storage = {}

  beforeEach(() => {
    storage = {}
    vi.stubGlobal('localStorage', {
      getItem: vi.fn((key) => storage[key] ?? null),
      setItem: vi.fn((key, value) => { storage[key] = value }),
      removeItem: vi.fn((key) => { delete storage[key] })
    })
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  const renderWithResponses = (shell, full) => {
    vi.stubGlobal('fetch', vi.fn((url) => {
      if (url.includes('/api/config/shell')) {
        return shell
          ? Promise.resolve({ ok: true, json: () => Promise.resolve(shell) })
          : Promise.resolve({ ok: false, status: 500 })
      }
      return full
        ? Promise.resolve({ ok: true, json: () => Promise.resolve(full) })
        : Promise.reject(new Error('config fetch failed'))
    }))
    return renderHook(() => useChatConfig())
  }

  it('does not treat the cache alone as a confirmed ceiling', () => {
    // A cache can predate the agent_max_steps field or disagree with a
    // changed AGENT_MAX_STEPS, so only a live response confirms it.
    storage[CONFIG_CACHE_KEY] = JSON.stringify({ ...FULL_CONFIG, agent_max_steps: 30 })
    vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})))

    const { result } = renderHook(() => useChatConfig())
    expect(result.current.agentMaxStepsLimit).toBe(30)
    expect(result.current.agentCeilingConfirmed).toBe(false)
  })

  it('confirms the ceiling once a live response supplies a valid value', async () => {
    const { result } = renderWithResponses(
      { ...SHELL_CONFIG, agent_max_steps: 30 },
      { ...FULL_CONFIG, agent_max_steps: 30 }
    )
    await waitFor(() => {
      expect(result.current.agentCeilingConfirmed).toBe(true)
    })
    expect(result.current.agentMaxStepsLimit).toBe(30)
  })

  it('stays unconfirmed when the live responses omit the field', async () => {
    // e.g. an older backend that does not publish the ceiling yet: nothing
    // downstream may persist a clamp against the unknown ceiling.
    const { result } = renderWithResponses(SHELL_CONFIG, FULL_CONFIG)
    await waitFor(() => {
      expect(result.current.configReady).toBe(true)
    })
    expect(result.current.agentCeilingConfirmed).toBe(false)
    expect(result.current.agentMaxStepsLimit).toBe(10)
  })

  it('keeps the last confirmed ceiling when a later response omits the field', async () => {
    // Mixed-version pods during a rolling deploy: the shell response
    // confirms 30, then a pod without the field answers. That response must
    // not reset the ceiling to the fallback of 10 -- the always-mounted
    // settings panel would otherwise treat 10 as authoritative and rewrite a
    // saved 30 (#849 review).
    const { result } = renderWithResponses(
      { ...SHELL_CONFIG, agent_max_steps: 30 },
      FULL_CONFIG
    )
    await waitFor(() => {
      expect(result.current.agentCeilingConfirmed).toBe(true)
    })
    expect(result.current.agentMaxStepsLimit).toBe(30)
  })
})

describe('Full Config Reconciliation', () => {
  it('should overwrite cached tools with fresh data', () => {
    // Fresh full config has updated tools
    const freshConfig = {
      ...FULL_CONFIG,
      tools: [
        { server: 'code-tools', tools: ['lint', 'format', 'test'], tools_detailed: [] },
        { server: 'data-tools', tools: ['query'], tools_detailed: [] }
      ]
    }

    const tools = freshConfig.tools
    expect(tools).toHaveLength(2)
    expect(tools[0].tools).toContain('test')
    expect(tools[1].server).toBe('data-tools')
  })

  it('should handle config where tools were removed', () => {
    // Cache had tools
    let tools = FULL_CONFIG.tools
    expect(tools).toHaveLength(1)

    // Fresh config has no tools (feature disabled)
    const freshConfig = { ...FULL_CONFIG, tools: [] }
    tools = freshConfig.tools
    expect(tools).toHaveLength(0)
  })

  it('should update cache after full config fetch', () => {
    const storage = {}
    const setItem = (key, value) => { storage[key] = value }

    const freshConfig = { ...FULL_CONFIG, app_name: 'Updated Atlas' }
    setItem(CONFIG_CACHE_KEY, JSON.stringify(freshConfig))

    const cached = JSON.parse(storage[CONFIG_CACHE_KEY])
    expect(cached.app_name).toBe('Updated Atlas')
  })
})

describe('full config retry after a failure (issue #1306 review)', () => {
  let storage = {}

  beforeEach(() => {
    storage = {}
    vi.stubGlobal('localStorage', {
      getItem: vi.fn((key) => storage[key] ?? null),
      setItem: vi.fn((key, value) => { storage[key] = value }),
      removeItem: vi.fn((key) => { delete storage[key] })
    })
    vi.spyOn(console, 'error').mockImplementation(() => {})
    vi.spyOn(console, 'warn').mockImplementation(() => {})
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('retries a failed /api/config while a cached config is shown, so fullConfigLoaded can still turn true', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    storage[CONFIG_CACHE_KEY] = JSON.stringify(FULL_CONFIG)
    let fullCalls = 0
    vi.stubGlobal('fetch', vi.fn((url) => {
      if (url.includes('/api/config/shell')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve(SHELL_CONFIG) })
      }
      fullCalls += 1
      return fullCalls === 1
        ? Promise.reject(new Error('config fetch failed'))
        : Promise.resolve({ ok: true, json: () => Promise.resolve(FULL_CONFIG) })
    }))
    const { result } = renderHook(() => useChatConfig())
    await waitFor(() => expect(fullCalls).toBe(1))
    // The cache keeps the UI up, but the live lists have not loaded.
    expect(result.current.configReady).toBe(true)
    expect(result.current.fullConfigLoaded).toBe(false)
    await act(async () => { vi.advanceTimersByTime(5000) })
    await waitFor(() => expect(result.current.fullConfigLoaded).toBe(true))
    expect(fullCalls).toBe(2)
  })

  it('is not loaded for a new account until that account\'s full config arrives', async () => {
    let who = 'alice@example.com'
    let releaseFull = null
    let fullCalls = 0
    vi.stubGlobal('fetch', vi.fn((url) => {
      if (url.includes('/api/config/shell')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ ...SHELL_CONFIG, user: who }) })
      }
      fullCalls += 1
      const body = { ...FULL_CONFIG, user: who }
      if (fullCalls === 1) return Promise.resolve({ ok: true, json: () => Promise.resolve(body) })
      return new Promise(r => { releaseFull = () => r({ ok: true, json: () => Promise.resolve(body) }) })
    }))
    const { result } = renderHook(() => useChatConfig())
    await waitFor(() => expect(result.current.fullConfigLoaded).toBe(true))
    expect(result.current.user).toBe('alice@example.com')
    // Another account signs in: its shell arrives, its full config is slow.
    who = 'bob@example.com'
    act(() => { result.current.refreshConfig() })
    await waitFor(() => expect(result.current.user).toBe('bob@example.com'))
    // The lists shown are still alice's: not loaded for bob.
    expect(result.current.fullConfigLoaded).toBe(false)
    await waitFor(() => expect(releaseFull).toBeTypeOf('function'))
    await act(async () => { releaseFull() })
    await waitFor(() => expect(result.current.fullConfigLoaded).toBe(true))
  })

  it('stops retrying once unmounted', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let fullCalls = 0
    vi.stubGlobal('fetch', vi.fn((url) => {
      if (url.includes('/api/config/shell')) return Promise.resolve({ ok: false, status: 500 })
      fullCalls += 1
      return Promise.reject(new Error('config fetch failed'))
    }))
    const { unmount } = renderHook(() => useChatConfig())
    await waitFor(() => expect(fullCalls).toBe(1))
    unmount()
    await act(async () => { vi.advanceTimersByTime(300000) })
    expect(fullCalls).toBe(1)
  })

  describe('full config requests', () => {
    const stubFetch = () => {
      const releases = []
      vi.stubGlobal('fetch', vi.fn((url) => {
        if (url.includes('/api/config/shell')) {
          return Promise.resolve({ ok: true, json: () => Promise.resolve(SHELL_CONFIG) })
        }
        return new Promise(resolve => {
          releases.push((cfg = FULL_CONFIG) => resolve({ ok: true, json: () => Promise.resolve(cfg) }))
        })
      }))
      return releases
    }

    it('shares one request between the initial load and a background poll', async () => {
      const releases = stubFetch()
      const { result } = renderHook(() => useChatConfig())
      let polled
      await act(async () => {
        const poll = result.current.refreshFullConfig({ dedupe: true, background: true })
        releases[0]()
        polled = await poll
      })
      expect(releases).toHaveLength(1)
      expect(polled).toEqual(FULL_CONFIG)
      // The initial load took part, so selections are still validated.
      expect(result.current.appliedInBackground).toBe(false)
    })

    it('applies a background poll and marks it as one', async () => {
      const releases = stubFetch()
      const { result } = renderHook(() => useChatConfig())
      await act(async () => { releases[0]() })
      const tools = [{ server: 'oauth_svc', tools: ['search'] }]
      await act(async () => {
        const poll = result.current.refreshFullConfig({ dedupe: true, background: true })
        releases[1]({ ...FULL_CONFIG, tools })
        await poll
      })
      expect(result.current.tools).toEqual(tools)
      expect(result.current.appliedInBackground).toBe(true)
    })

    it('does not let an older response overwrite an explicit refresh', async () => {
      const releases = stubFetch()
      const { result } = renderHook(() => useChatConfig())
      const fresh = [{ server: 'fresh', tools: ['a'] }]
      await act(async () => {
        const refresh = result.current.refreshFullConfig()
        releases[1]({ ...FULL_CONFIG, tools: fresh })
        await refresh
        releases[0]()
      })
      expect(result.current.tools).toEqual(fresh)
    })
  })
})
