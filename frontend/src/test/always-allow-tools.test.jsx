/**
 * Always allow on the approval card (#1310).
 *
 * The server keeps the list and decides every call. The browser shows the
 * choice when the server offers it, sends the answer, and says why a tool the
 * user had allowed is asking again. It never answers a call on its own.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import ToolApprovalMessage from '../components/ToolApprovalMessage'
import { useChat } from '../contexts/ChatContext'
import { useToast } from '../components/ui/toastContext'
import { createWebSocketHandler } from '../handlers/chat/websocketHandlers'
import { alwaysAllowNotSavedText, approvalReason, canOfferAlwaysAllow } from '../utils/toolApproval'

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
  can_always_allow: true,
  status: 'pending',
}
const OFF = { autoApproveTools: false }

const toastError = vi.fn()

const show = (message, { sent = true, compact = true, settings = OFF } = {}) => {
  const chat = {
    sendApprovalResponse: vi.fn().mockReturnValue(sent),
    updateSettings: vi.fn(),
    updateToolResult: vi.fn(),
    settings,
  }
  useChat.mockReturnValue(chat)
  render(<ToolApprovalMessage message={message} compact={compact} />)
  return chat
}
const button = () => screen.queryByRole('button', { name: 'Always allow' })

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  useToast.mockReturnValue({ error: toastError, success: vi.fn(), info: vi.fn(), dismiss: vi.fn() })
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

describe('Always allow on the approval card', () => {
  it.each([true, false])('approves the call and asks the server to remember it (compact=%s)', (compact) => {
    const { sendApprovalResponse, updateSettings, updateToolResult } = show(pending, { compact })
    fireEvent.click(button())

    expect(sendApprovalResponse).toHaveBeenCalledTimes(1)
    expect(sendApprovalResponse).toHaveBeenCalledWith(expect.objectContaining({
      type: 'tool_approval_response', tool_call_id: 'call_1', approved: true, always_allow: true,
      arguments: pending.arguments,
    }))
    expect(updateToolResult).toHaveBeenCalledWith('call_1', { status: 'approved', auto_approved: false })
    // Nothing is kept in the browser.
    expect(updateSettings).not.toHaveBeenCalled()
    expect(localStorage).toHaveLength(0)
  })

  it('a plain Approve does not ask for anything to be remembered', () => {
    const { sendApprovalResponse } = show(pending)
    fireEvent.click(screen.getByRole('button', { name: /^Approve/ }))
    expect(sendApprovalResponse.mock.calls[0][0]).not.toHaveProperty('always_allow')
  })

  it('keeps the card when the answer could not be sent', () => {
    show(pending, { sent: false })
    fireEvent.click(button())
    expect(toastError).toHaveBeenCalled()
    expect(button()).toBeInTheDocument()
  })

  it.each([
    ['the server cannot keep it', { can_always_allow: false }, OFF],
    ['an older server says nothing about it', { can_always_allow: undefined }, OFF],
    ['an administrator requires approval', { admin_required: true }, OFF],
    ['the server kept the call on the gate', { auto_approvable: false }, OFF],
    ['the switch already covers every tool', { auto_approved: false }, { autoApproveTools: true }],
  ])('is not offered when %s', (_why, patch, settings) => {
    expect(canOfferAlwaysAllow({ ...pending, ...patch }, settings)).toBe(false)
    show({ ...pending, ...patch }, { settings })
    expect(screen.getByText('APPROVAL REQUIRED')).toBeInTheDocument()
    expect(button()).not.toBeInTheDocument()
  })

  it('is not offered while the arguments are being edited', () => {
    show(pending)
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }))
    expect(button()).not.toBeInTheDocument()
  })

  it('never answers by itself, whatever list a browser still has stored', async () => {
    vi.useFakeTimers()
    const stored = { autoApproveTools: false, autoApproveToolNames: ['docs_search'] }
    localStorage.setItem('chatui-settings', JSON.stringify(stored))
    const { sendApprovalResponse } = show(pending, { settings: stored })
    await vi.advanceTimersByTimeAsync(500)
    expect(sendApprovalResponse).not.toHaveBeenCalled()
    expect(screen.getByText('APPROVAL REQUIRED')).toBeInTheDocument()
  })
})

describe('why a tool is asking', () => {
  it('says when an allowed tool changed, and offers the choice again', () => {
    show({ ...pending, asking_again: 'definition_changed' })
    expect(screen.getByText(/definition has changed since then/)).toBeInTheDocument()
    expect(button()).toBeInTheDocument()
  })

  it('says when an allowed tool could not be checked', () => {
    show({ ...pending, can_always_allow: false, asking_again: 'definition_unverified' })
    expect(screen.getByText(/current definition could not be checked/)).toBeInTheDocument()
    expect(button()).not.toBeInTheDocument()
  })

  it('suggests only what would help', () => {
    expect(approvalReason(pending, OFF)).toMatch(/Choose Always allow/)
    expect(approvalReason({ ...pending, can_always_allow: false }, OFF)).not.toMatch(/Always allow/)
    const kept = approvalReason({ ...pending, auto_approvable: false }, OFF)
    expect(kept).toMatch(/policy check asked for review/)
    expect(kept).not.toMatch(/turn it on|Always allow/)
    expect(approvalReason({ ...pending, admin_required: true, asking_again: 'definition_changed' }, OFF))
      .toMatch(/administrator/)
  })

  it('says why a choice was not kept', () => {
    expect(alwaysAllowNotSavedText({ tool_name: null, reason: 'already_answered' }))
      .toMatch(/already answered in another tab, so your Always allow choice was not saved/)
    const full = alwaysAllowNotSavedText({ tool_name: 'docs_search', reason: 'list_full' })
    expect(full).toMatch(/docs_search was not saved: the Always allowed tools list is full/)
    expect(alwaysAllowNotSavedText({ tool_name: 'docs_search', reason: 'storage_failed' }))
      .toMatch(/docs_search could not be saved as always allowed/)
  })
})

describe('frames from the server', () => {
  const handle = (frame, extra = {}) => {
    let rows = []
    const deps = {
      addMessage: (row) => { rows = [...rows, row] },
      mapMessages: (fn) => { rows = fn(rows) },
      setIsThinking: vi.fn(),
      ...extra,
    }
    createWebSocketHandler(deps)(frame)
    return rows
  }

  it('keeps what the server said about Always allow on the card', () => {
    const frame = {
      type: 'tool_approval_request', tool_call_id: 'call_1', tool_name: 'docs_search',
      arguments: {}, can_always_allow: true, asking_again: 'definition_changed',
    }
    expect(handle(frame)[0]).toMatchObject({ can_always_allow: true, asking_again: 'definition_changed' })
    // Absent from an older server: nothing is offered.
    const older = handle({ ...frame, can_always_allow: undefined, asking_again: undefined })[0]
    expect(canOfferAlwaysAllow(older, OFF)).toBe(false)
  })

  it('passes the result of an Always allow answer on', () => {
    const onAlwaysAllowResult = vi.fn()
    const frame = { type: 'tool_always_allow_result', tool_name: 'docs_search', saved: true, reason: null }
    expect(handle(frame, { onAlwaysAllowResult })).toEqual([])
    expect(onAlwaysAllowResult).toHaveBeenCalledWith(frame)
  })
})
