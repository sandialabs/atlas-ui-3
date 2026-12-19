/**
 * Per-tool "Always allow" auto-approval (#1310).
 *
 * The auto-approve switch is all or nothing. Always allow lets the user stop
 * being asked about one tool while every other tool still asks. It answers
 * nothing the switch may not: admin-required tools and requests the server
 * kept on the gate (`auto_approvable: false`: a policy escalation or a
 * launched child) still need a person.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import ToolApprovalMessage from '../components/ToolApprovalMessage'
import { useChat } from '../contexts/ChatContext'
import { useToast } from '../components/ui/toastContext'
import {
  MAX_ALLOWLIST_ENTRIES,
  MAX_ALWAYS_ALLOWED_TOOLS,
  alwaysAllowedTools,
  approvalReason,
  autoApprovePublication,
  autoApprovePublicationKey,
  autoApproveToolNamesField,
  alwaysAllowRefusal,
  canOfferAlwaysAllow,
  clientMayAutoApprove,
  toolAlwaysAllowed,
  withToolAlwaysAllowed,
  withoutToolAlwaysAllowed,
} from '../utils/toolApproval'

vi.mock('../contexts/ChatContext', () => ({
  useChat: vi.fn(),
}))

vi.mock('../components/ui/toastContext', () => ({
  useToast: vi.fn(),
}))

const pending = {
  tool_call_id: 'call_1',
  tool_name: 'docs_search',
  arguments: { query: 'leave policy' },
  allow_edit: true,
  admin_required: false,
  auto_approvable: true,
  status: 'pending',
}

const toastError = vi.fn()
const toastInfo = vi.fn()

const setChat = (overrides = {}) => {
  const sendApprovalResponse = overrides.sendApprovalResponse || vi.fn().mockReturnValue(true)
  const updateSettings = overrides.updateSettings || vi.fn()
  const updateToolResult = overrides.updateToolResult || vi.fn()
  useChat.mockReturnValue({
    sendApprovalResponse,
    updateSettings,
    updateToolResult,
    readLatestSettings: overrides.readLatestSettings,
    settings: overrides.settings || { autoApproveTools: false, autoApproveToolNames: [] },
  })
  return { sendApprovalResponse, updateSettings, updateToolResult }
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  useToast.mockReturnValue({ error: toastError, success: vi.fn(), info: toastInfo, dismiss: vi.fn() })
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

describe('Always allow rules', () => {
  it('keeps only clean, unique, sorted tool names', () => {
    const settings = { autoApproveToolNames: ['b_tool', 'a_tool', 'b_tool', '', 7, null, 'x'.repeat(300)] }
    expect(alwaysAllowedTools(settings)).toEqual(['a_tool', 'b_tool'])
    expect(alwaysAllowedTools({ autoApproveToolNames: 'a_tool' })).toEqual([])
    expect(alwaysAllowedTools({})).toEqual([])
  })

  it('matches the exact tool name only', () => {
    const settings = { autoApproveToolNames: ['docs_search'] }
    expect(toolAlwaysAllowed(settings, 'docs_search')).toBe(true)
    expect(toolAlwaysAllowed(settings, 'docs_search_all')).toBe(false)
    expect(toolAlwaysAllowed(settings, 'docs')).toBe(false)
    expect(toolAlwaysAllowed(settings, undefined)).toBe(false)
  })

  it('answers a listed tool but never an admin-required or server-kept request', () => {
    const settings = { autoApproveTools: false, autoApproveToolNames: ['docs_search'] }
    expect(clientMayAutoApprove(pending, settings)).toBe(true)
    expect(clientMayAutoApprove({ ...pending, tool_name: 'mail_send' }, settings)).toBe(false)
    expect(clientMayAutoApprove({ ...pending, admin_required: true }, settings)).toBe(false)
    expect(clientMayAutoApprove({ ...pending, auto_approvable: false }, settings)).toBe(false)
  })

  it('offers Always allow only where it could later answer, and not twice', () => {
    const none = { autoApproveTools: false, autoApproveToolNames: [] }
    expect(canOfferAlwaysAllow(pending, none)).toBe(true)
    expect(canOfferAlwaysAllow({ ...pending, admin_required: true }, none)).toBe(false)
    expect(canOfferAlwaysAllow({ ...pending, auto_approvable: false }, none)).toBe(false)
    expect(canOfferAlwaysAllow({ ...pending, tool_name: '' }, none)).toBe(false)
    expect(canOfferAlwaysAllow(pending, { ...none, autoApproveTools: true })).toBe(false)
    expect(canOfferAlwaysAllow(pending, { ...none, autoApproveToolNames: ['docs_search'] })).toBe(false)
  })

  it('adds and removes without duplicates and refuses to grow past the cap', () => {
    const settings = { autoApproveToolNames: ['b_tool'] }
    expect(withToolAlwaysAllowed(settings, 'a_tool')).toEqual(['a_tool', 'b_tool'])
    expect(withToolAlwaysAllowed(settings, 'b_tool')).toEqual(['b_tool'])
    expect(withoutToolAlwaysAllowed(settings, 'b_tool')).toEqual([])
    const full = { autoApproveToolNames: Array.from({ length: MAX_ALWAYS_ALLOWED_TOOLS }, (_, i) => `t${i}`) }
    expect(withToolAlwaysAllowed(full, 'one_more')).toHaveLength(MAX_ALWAYS_ALLOWED_TOOLS)
    expect(canOfferAlwaysAllow({ ...pending, tool_name: 'one_more' }, full)).toBe(false)
  })

  it('says why a tool cannot be added, so a full list is never confused with a bad name', () => {
    const settings = { autoApproveToolNames: ['b_tool'] }
    expect(alwaysAllowRefusal(settings, 'a_tool')).toBeNull()
    expect(alwaysAllowRefusal(settings, 'b_tool')).toBe('listed')
    expect(alwaysAllowRefusal(settings, '')).toBe('invalid')
    expect(alwaysAllowRefusal(settings, 'x'.repeat(257))).toBe('invalid')
    const full = { autoApproveToolNames: Array.from({ length: MAX_ALWAYS_ALLOWED_TOOLS }, (_, i) => `t${i}`) }
    expect(alwaysAllowRefusal(full, 'one_more')).toBe('full')
    // An invalid name is refused as invalid even when the list is full.
    expect(alwaysAllowRefusal(full, '')).toBe('invalid')
    expect(withToolAlwaysAllowed(settings, '')).toEqual(['b_tool'])
  })

  it('publishes the switch and the list together, with a stable key', () => {
    const a = autoApprovePublication({ autoApproveTools: false, autoApproveToolNames: ['b', 'a'] })
    const b = autoApprovePublication({ autoApproveTools: false, autoApproveToolNames: ['a', 'b', 'a'] })
    expect(a).toEqual({ enabled: false, tool_names: ['a', 'b'] })
    expect(autoApprovePublicationKey(a)).toBe(autoApprovePublicationKey(b))
    expect(autoApprovePublicationKey(a)).not.toBe(
      autoApprovePublicationKey(autoApprovePublication({ autoApproveTools: true, autoApproveToolNames: ['a', 'b'] }))
    )
  })

  it('says nothing about the list when this device holds no choice', () => {
    const unset = autoApprovePublication({ autoApproveTools: false })
    expect(unset).toEqual({ enabled: false, tool_names: null })
    expect(autoApproveToolNamesField(unset)).toEqual({})
    // An empty list is a choice (the last entry was removed) and is sent.
    const cleared = autoApprovePublication({ autoApproveTools: false, autoApproveToolNames: [] })
    expect(autoApproveToolNamesField(cleared)).toEqual({ auto_approve_tool_names: [] })
    expect(autoApprovePublicationKey(unset)).not.toBe(autoApprovePublicationKey(cleared))
  })

  it('refuses control characters in a tool name, so no name can blur two lists', () => {
    expect(alwaysAllowRefusal({}, 'a\nb')).toBe('invalid')
    expect(alwaysAllowRefusal({}, 'a\u0085b')).toBe('invalid')
    expect(alwaysAllowedTools({ autoApproveToolNames: ['a\nb', 'a\u0000', 'ok'] })).toEqual(['ok'])
    expect(canOfferAlwaysAllow({ ...pending, tool_name: 'docs\tsearch' }, {})).toBe(false)
  })

  it('keys a publication so different lists never share a key', () => {
    // Even lists a caller builds by hand, bypassing the name check.
    const joined = autoApprovePublicationKey({ enabled: false, tool_names: ['a\nb'] })
    const split = autoApprovePublicationKey({ enabled: false, tool_names: ['a', 'b'] })
    expect(joined).not.toBe(split)
  })

  it('treats a list over the cap as empty, as the server does', () => {
    const over = { autoApproveToolNames: Array.from({ length: MAX_ALWAYS_ALLOWED_TOOLS + 1 }, (_, i) => `t${i}`) }
    expect(alwaysAllowedTools(over)).toEqual([])
    expect(toolAlwaysAllowed(over, 't0')).toBe(false)
    expect(clientMayAutoApprove({ ...pending, tool_name: 't0' }, over)).toBe(false)
    // Counted after cleaning: duplicates and junk do not push a list over.
    const padded = {
      autoApproveToolNames: [
        ...Array.from({ length: MAX_ALWAYS_ALLOWED_TOOLS }, (_, i) => `t${i}`), 't0', '', 'bad\nname',
      ],
    }
    expect(alwaysAllowedTools(padded)).toHaveLength(MAX_ALWAYS_ALLOWED_TOOLS)
  })

  it('refuses a stored list longer than the entry bound, as the server does', () => {
    const junk = { autoApproveToolNames: [...Array(MAX_ALLOWLIST_ENTRIES).fill('t0'), 't1'] }
    expect(alwaysAllowedTools(junk)).toEqual([])
    const padded = {
      autoApproveToolNames: [
        ...Array.from({ length: MAX_ALWAYS_ALLOWED_TOOLS }, (_, i) => `t${i}`),
        ...Array(MAX_ALLOWLIST_ENTRIES - MAX_ALWAYS_ALLOWED_TOOLS).fill('t0'),
      ],
    }
    expect(alwaysAllowedTools(padded)).toHaveLength(MAX_ALWAYS_ALLOWED_TOOLS)
  })

  it('starts a device without a list from its own first choice (last writer wins)', () => {
    // A second browser holds no list, so its first Always allow publishes
    // just that tool; the server then applies it to running conversations.
    const fresh = { autoApproveToolNames: null }
    expect(withToolAlwaysAllowed(fresh, 'docs_search')).toEqual(['docs_search'])
    expect(autoApprovePublication({ ...fresh, autoApproveToolNames: ['docs_search'] }).tool_names)
      .toEqual(['docs_search'])
  })

  it('explains why an always-allowed tool still asks', () => {
    const settings = { autoApproveTools: false, autoApproveToolNames: ['docs_search'] }
    expect(approvalReason({ ...pending, auto_approvable: false }, settings)).toMatch(/Always allow, but this call needs your answer/)
    expect(approvalReason({ ...pending, admin_required: true }, settings)).toMatch(/administrator/)
    expect(approvalReason(pending, { autoApproveTools: false })).toMatch(/Choose Always allow/)
  })
})

describe('Always allow on the approval prompt', () => {
  it('approves the call and saves the tool to the list', () => {
    const { sendApprovalResponse, updateSettings, updateToolResult } = setChat()
    render(<ToolApprovalMessage message={pending} compact={true} />)

    fireEvent.click(screen.getByRole('button', { name: 'Always allow' }))

    expect(sendApprovalResponse).toHaveBeenCalledWith(
      expect.objectContaining({ tool_call_id: 'call_1', approved: true, arguments: pending.arguments })
    )
    expect(updateToolResult).toHaveBeenCalledWith('call_1', { status: 'approved', auto_approved: false })
    expect(updateSettings).toHaveBeenCalledWith({ autoApproveToolNames: ['docs_search'] })
    expect(screen.getByText('APPROVED')).toBeInTheDocument()
  })

  it('saves nothing when the approval could not be sent', () => {
    const { updateSettings } = setChat({ sendApprovalResponse: vi.fn().mockReturnValue(false) })
    render(<ToolApprovalMessage message={pending} compact={true} />)

    fireEvent.click(screen.getByRole('button', { name: 'Always allow' }))

    expect(updateSettings).not.toHaveBeenCalled()
    expect(toastError).toHaveBeenCalled()
    expect(screen.getByRole('button', { name: 'Always allow' })).toBeInTheDocument()
  })

  it('is offered in the classic layout too', () => {
    setChat()
    render(<ToolApprovalMessage message={pending} compact={false} />)
    expect(screen.getByRole('button', { name: 'Always allow' })).toBeInTheDocument()
  })

  it('is not offered for an admin-required tool', () => {
    setChat()
    render(<ToolApprovalMessage message={{ ...pending, admin_required: true }} compact={true} />)
    expect(screen.queryByRole('button', { name: 'Always allow' })).not.toBeInTheDocument()
  })

  it('is not offered for a request the server kept on the gate', () => {
    setChat()
    render(<ToolApprovalMessage message={{ ...pending, auto_approvable: false }} compact={true} />)
    expect(screen.queryByRole('button', { name: 'Always allow' })).not.toBeInTheDocument()
  })

  it('builds the saved list from the latest settings, not render state', () => {
    // This tab rendered with old_tool on the list; another tab removed it
    // since. Allowing docs_search must not put old_tool back.
    localStorage.setItem('chatui-settings', JSON.stringify({ autoApproveTools: false, autoApproveToolNames: [] }))
    const { updateSettings } = setChat({
      settings: { autoApproveTools: false, autoApproveToolNames: ['old_tool'] },
      readLatestSettings: () => JSON.parse(localStorage.getItem('chatui-settings')),
    })
    render(<ToolApprovalMessage message={pending} compact={true} />)

    fireEvent.click(screen.getByRole('button', { name: 'Always allow' }))

    expect(updateSettings).toHaveBeenCalledWith({ autoApproveToolNames: ['docs_search'] })
  })

  it('saves nothing new when another tab already covers the tool', () => {
    localStorage.setItem('chatui-settings', JSON.stringify({ autoApproveTools: false, autoApproveToolNames: ['docs_search'] }))
    const { sendApprovalResponse, updateSettings } = setChat({
      readLatestSettings: () => JSON.parse(localStorage.getItem('chatui-settings')),
    })
    render(<ToolApprovalMessage message={pending} compact={true} />)

    fireEvent.click(screen.getByRole('button', { name: 'Always allow' }))

    expect(sendApprovalResponse).toHaveBeenCalledTimes(1)
    expect(updateSettings).not.toHaveBeenCalled()
  })

  it('still saves the tool when another tab turned the all-tools switch on', () => {
    // The switch is a separate choice that can be turned off later; the user
    // asked for this tool, so it goes on the list anyway.
    localStorage.setItem('chatui-settings', JSON.stringify({ autoApproveTools: true, autoApproveToolNames: [] }))
    const { sendApprovalResponse, updateSettings } = setChat({
      readLatestSettings: () => JSON.parse(localStorage.getItem('chatui-settings')),
    })
    render(<ToolApprovalMessage message={pending} compact={true} />)

    fireEvent.click(screen.getByRole('button', { name: 'Always allow' }))

    expect(sendApprovalResponse).toHaveBeenCalledTimes(1)
    expect(updateSettings).toHaveBeenCalledWith({ autoApproveToolNames: ['docs_search'] })
  })

  it('approves but tells the user when another tab filled the list', () => {
    const full = Array.from({ length: MAX_ALWAYS_ALLOWED_TOOLS }, (_, i) => `tool_${String(i).padStart(3, '0')}`)
    localStorage.setItem('chatui-settings', JSON.stringify({ autoApproveTools: false, autoApproveToolNames: full }))
    const { sendApprovalResponse, updateSettings } = setChat({
      readLatestSettings: () => JSON.parse(localStorage.getItem('chatui-settings')),
    })
    render(<ToolApprovalMessage message={pending} compact={true} />)

    fireEvent.click(screen.getByRole('button', { name: 'Always allow' }))

    expect(sendApprovalResponse).toHaveBeenCalledTimes(1)
    expect(updateSettings).not.toHaveBeenCalled()
    expect(toastInfo).toHaveBeenCalledTimes(1)
    expect(toastInfo.mock.calls[0][0]).toMatch(/list is full/)
  })

  it('sends one answer even when the saved choice re-arms auto-approval', async () => {
    vi.useFakeTimers()
    // The store update for the row has not landed yet (status still
    // pending, no auto_approved), but the new setting has.
    const { sendApprovalResponse } = setChat({ updateToolResult: vi.fn() })
    const { rerender } = render(<ToolApprovalMessage message={pending} compact={true} />)

    fireEvent.click(screen.getByRole('button', { name: 'Always allow' }))
    setChat({
      sendApprovalResponse,
      settings: { autoApproveTools: false, autoApproveToolNames: ['docs_search'] },
    })
    rerender(<ToolApprovalMessage message={{ ...pending }} compact={true} />)
    await vi.advanceTimersByTimeAsync(500)

    expect(sendApprovalResponse).toHaveBeenCalledTimes(1)
  })

  it('is not offered while the arguments are being edited', () => {
    setChat()
    render(<ToolApprovalMessage message={pending} compact={true} />)
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }))
    expect(screen.queryByRole('button', { name: 'Always allow' })).not.toBeInTheDocument()
  })
})

describe('An always-allowed tool on the approval prompt', () => {
  const allowed = { autoApproveTools: false, autoApproveToolNames: ['docs_search'] }

  it('is approved without a prompt', async () => {
    vi.useFakeTimers()
    const { sendApprovalResponse, updateToolResult } = setChat({ settings: allowed })
    const { container } = render(<ToolApprovalMessage message={pending} compact={true} />)

    expect(container).toBeEmptyDOMElement()
    await vi.advanceTimersByTimeAsync(200)
    expect(sendApprovalResponse).toHaveBeenCalledWith(
      expect.objectContaining({ tool_call_id: 'call_1', approved: true })
    )
    expect(updateToolResult).toHaveBeenCalledWith('call_1', { auto_approved: true })
  })

  it('still asks about a different tool', async () => {
    vi.useFakeTimers()
    const { sendApprovalResponse } = setChat({ settings: allowed })
    render(<ToolApprovalMessage message={{ ...pending, tool_name: 'mail_send' }} compact={true} />)

    await vi.advanceTimersByTimeAsync(200)
    expect(sendApprovalResponse).not.toHaveBeenCalled()
    expect(screen.getByText('APPROVAL REQUIRED')).toBeInTheDocument()
  })

  it('still asks when an administrator requires approval', async () => {
    vi.useFakeTimers()
    const { sendApprovalResponse } = setChat({ settings: allowed })
    render(<ToolApprovalMessage message={{ ...pending, admin_required: true }} compact={true} />)

    await vi.advanceTimersByTimeAsync(200)
    expect(sendApprovalResponse).not.toHaveBeenCalled()
    expect(screen.getByText('APPROVAL REQUIRED')).toBeInTheDocument()
  })

  it('does not answer after another tab removed the tool', async () => {
    vi.useFakeTimers()
    localStorage.setItem('chatui-settings', JSON.stringify({ autoApproveTools: false, autoApproveToolNames: [] }))
    const { sendApprovalResponse } = setChat({ settings: allowed })
    render(<ToolApprovalMessage message={pending} compact={true} />)

    await vi.advanceTimersByTimeAsync(200)
    expect(sendApprovalResponse).not.toHaveBeenCalled()
  })
})
