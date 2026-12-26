/**
 * Tests for stale selection validation logic (issue #269)
 * Validates that tools, prompts, and marketplace servers that no longer
 * exist in backend config are detected and removed from persisted selections.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest'
import { renderHook, act } from '@testing-library/react'
import { useSelections } from '../hooks/chat/useSelections'
import { findStaleSelectedTools } from '../utils/toolSelectionValidation'

// In-memory localStorage mock (per-test isolated)
const createLocalStorageMock = () => {
  let store = {}
  return {
    getItem: vi.fn(key => (key in store ? store[key] : null)),
    setItem: vi.fn((key, value) => { store[key] = String(value) }),
    removeItem: vi.fn(key => { delete store[key] }),
    clear: vi.fn(() => { store = {} }),
    _dump: () => ({ ...store }),
  }
}

/**
 * Mirrors the stale prompt detection logic from ChatContext.jsx.
 */
function findStalePrompts(configPrompts, selectedPromptKeys) {
  const validPromptKeys = new Set(
    configPrompts.flatMap(server =>
      server.prompts.map(p => `${server.server}_${p.name}`)
    )
  )
  return [...selectedPromptKeys].filter(key => !validPromptKeys.has(key))
}

/**
 * Mirrors the stale marketplace server detection logic from MarketplaceContext.jsx.
 */
function findStaleServers(configTools, configPrompts, selectedServers) {
  const toolServers = configTools.map(t => t.server)
  const promptServers = configPrompts.map(p => p.server)
  const allServers = new Set([...toolServers, ...promptServers])
  return [...selectedServers].filter(s => !allServers.has(s))
}

describe('stale tool detection', () => {
  it('detects tools from removed servers', () => {
    const configTools = [
      { server: 'atlas', tools: ['canvas', 'sleep', 'search'] },
    ]
    const selected = new Set(['atlas_canvas', 'calculator_add', 'calculator_multiply'])

    const stale = findStaleSelectedTools(configTools, selected)
    expect(stale).toEqual(['calculator_add', 'calculator_multiply'])
  })

  it('detects individual removed tools within an existing server', () => {
    const configTools = [
      { server: 'math', tools: ['add'] }, // 'multiply' was removed
    ]
    const selected = new Set(['math_add', 'math_multiply'])

    const stale = findStaleSelectedTools(configTools, selected)
    expect(stale).toEqual(['math_multiply'])
  })

  it('returns empty array when all selected tools are valid', () => {
    const configTools = [
      { server: 'atlas', tools: ['canvas', 'sleep', 'search'] },
      { server: 'math', tools: ['add', 'multiply'] },
    ]
    const selected = new Set(['atlas_canvas', 'math_add'])

    const stale = findStaleSelectedTools(configTools, selected)
    expect(stale).toEqual([])
  })

  it('returns empty array when no tools are selected', () => {
    const configTools = [
      { server: 'atlas', tools: ['canvas', 'sleep', 'search'] },
    ]
    const selected = new Set()

    const stale = findStaleSelectedTools(configTools, selected)
    expect(stale).toEqual([])
  })

  it('detects all tools as stale when config has no tool servers', () => {
    const configTools = []
    const selected = new Set(['math_add', 'atlas_canvas'])

    // Note: in ChatContext, the early return prevents this case,
    // but the logic itself would correctly flag them as stale
    const stale = findStaleSelectedTools(configTools, selected)
    expect(stale).toEqual(['math_add', 'atlas_canvas'])
  })

  it('handles tool names with underscores correctly', () => {
    const configTools = [
      { server: 'ui-demo', tools: ['create_form', 'submit_form'] },
    ]
    const selected = new Set(['ui-demo_create_form', 'ui-demo_delete_form'])

    const stale = findStaleSelectedTools(configTools, selected)
    expect(stale).toEqual(['ui-demo_delete_form'])
  })

  it('preserves selections for auth-gated servers temporarily reporting empty tools', () => {
    const configTools = [
      { server: 'atlas', tools: ['canvas'] },
      { server: 'oauth_svc', auth_required: true, auth_type: 'oauth', tools: [] },
      { server: 'delegated_svc', auth_required: false, auth_type: 'delegated', tools: [] },
    ]
    const selected = new Set([
      'atlas_canvas',
      'oauth_svc_search',
      'delegated_svc_query',
      'removed_srv_ping',
    ])

    const stale = findStaleSelectedTools(configTools, selected)
    expect(stale).toEqual(['removed_srv_ping'])
  })

  it('still prunes removed tools when an auth-gated server returns a populated catalogue', () => {
    const configTools = [
      { server: 'oauth_svc', auth_required: true, auth_type: 'oauth', tools: ['search'] },
    ]
    const selected = new Set(['oauth_svc_search', 'oauth_svc_deprecated'])

    const stale = findStaleSelectedTools(configTools, selected)
    expect(stale).toEqual(['oauth_svc_deprecated'])
  })
})

describe('stale prompt detection', () => {
  it('detects prompts from removed servers', () => {
    const configPrompts = [
      { server: 'helper', prompts: [{ name: 'greeting' }] },
    ]
    const selected = new Set(['helper_greeting', 'removed_server_farewell'])

    const stale = findStalePrompts(configPrompts, selected)
    expect(stale).toEqual(['removed_server_farewell'])
  })

  it('detects individual removed prompts within an existing server', () => {
    const configPrompts = [
      { server: 'helper', prompts: [{ name: 'greeting' }] }, // 'farewell' removed
    ]
    const selected = new Set(['helper_greeting', 'helper_farewell'])

    const stale = findStalePrompts(configPrompts, selected)
    expect(stale).toEqual(['helper_farewell'])
  })

  it('returns empty array when all prompts valid', () => {
    const configPrompts = [
      { server: 'helper', prompts: [{ name: 'greeting' }, { name: 'farewell' }] },
    ]
    const selected = new Set(['helper_greeting'])

    const stale = findStalePrompts(configPrompts, selected)
    expect(stale).toEqual([])
  })
})

describe('stale marketplace server detection', () => {
  it('detects servers no longer in config', () => {
    const configTools = [{ server: 'canvas', tools: ['canvas'] }]
    const configPrompts = []
    const selected = new Set(['canvas', 'removed_server'])

    const stale = findStaleServers(configTools, configPrompts, selected)
    expect(stale).toEqual(['removed_server'])
  })

  it('keeps servers that appear in either tools or prompts', () => {
    const configTools = [{ server: 'tool_server', tools: ['t1'] }]
    const configPrompts = [{ server: 'prompt_server', prompts: [{ name: 'p1' }] }]
    const selected = new Set(['tool_server', 'prompt_server'])

    const stale = findStaleServers(configTools, configPrompts, selected)
    expect(stale).toEqual([])
  })

  it('detects all servers as stale when config is empty', () => {
    const stale = findStaleServers([], [], new Set(['old_server_1', 'old_server_2']))
    expect(stale).toEqual(['old_server_1', 'old_server_2'])
  })
})

describe('useSelections removeTools/removePrompts', () => {
  let localStorageMock

  beforeEach(() => {
    vi.clearAllMocks()
    localStorageMock = createLocalStorageMock()
    Object.defineProperty(window, 'localStorage', {
      value: localStorageMock,
      writable: true,
    })
  })

  it('removeTools removes only specified keys', () => {
    const { result } = renderHook(() => useSelections())

    act(() => {
      result.current.addTools(['atlas_canvas', 'math_add', 'math_multiply'])
    })

    expect(result.current.selectedTools.has('math_add')).toBe(true)
    expect(result.current.selectedTools.has('math_multiply')).toBe(true)

    act(() => {
      result.current.removeTools(['math_add', 'math_multiply'])
    })

    expect(result.current.selectedTools.has('atlas_canvas')).toBe(true)
    expect(result.current.selectedTools.has('math_add')).toBe(false)
    expect(result.current.selectedTools.has('math_multiply')).toBe(false)
  })

  it('removePrompts removes only specified keys', () => {
    const { result } = renderHook(() => useSelections())

    act(() => {
      result.current.addPrompts(['server_greeting', 'server_farewell'])
    })

    act(() => {
      result.current.removePrompts(['server_farewell'])
    })

    expect(result.current.selectedPrompts.has('server_greeting')).toBe(true)
    expect(result.current.selectedPrompts.has('server_farewell')).toBe(false)
  })

  it('clearActivePrompt resets active prompt key', () => {
    const { result } = renderHook(() => useSelections())

    act(() => {
      result.current.makePromptActive('server_greeting')
    })
    expect(result.current.activePromptKey).toBe('server_greeting')

    act(() => {
      result.current.clearActivePrompt()
    })
    expect(result.current.activePromptKey).toBe(null)
    expect(result.current.activePrompts).toEqual([])
  })

  it('removeTools with empty array is a no-op', () => {
    const { result } = renderHook(() => useSelections())

    act(() => {
      result.current.addTools(['atlas_canvas'])
    })

    act(() => {
      result.current.removeTools([])
    })

    expect(result.current.selectedTools.has('atlas_canvas')).toBe(true)
  })
})
