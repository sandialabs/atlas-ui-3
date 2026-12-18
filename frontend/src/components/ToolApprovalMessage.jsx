import { useState, useEffect, useRef } from 'react'
import { useChat } from '../contexts/ChatContext'
import { useToast } from './ui/toastContext'
import {
  AUTO_APPROVE_SETTINGS_LOCATION,
  alwaysAllowEligible,
  alwaysAllowRefusal,
  approvalReason,
  canOfferAlwaysAllow,
  clientMayAutoApprove,
  resolveAutoApproved,
  userChoiceCovers,
  withToolAlwaysAllowed,
} from '../utils/toolApproval'
import { FOCUS_RING } from '../utils/focusRing'
import ToolNameLabel from './ToolNameLabel'

// Inline tool-approval prompt rendered as a chat message. Extracted from
// Message.jsx. `compact` (default true) renders the dense single-line row added
// in #673; when the user turns compact messages off it falls back to the
// classic full-bubble approval layout.
//
// Auto-approved calls render nothing (#762): the row said "we approved a thing
// we are about to report anyway", and the tool_call row that follows names the
// same tool a moment later. The component still mounts — it owns the effect
// that sends the auto-approval — it just has no visible output. The
// APPROVAL REQUIRED path is unchanged.
function approvalIdentity(message) {
  const extra = {}
  if (message.run_id) extra.run_id = message.run_id
  if (message.conversation_id) extra.conversation_id = message.conversation_id
  if (message.invocation_id) extra.invocation_id = message.invocation_id
  if (message.step != null) extra.step = message.step
  return extra
}

function resultPatch(message, patch) {
  return message.invocation_id ? { ...patch, invocation_id: message.invocation_id } : patch
}

const ToolApprovalMessage = ({ message, compact = true }) => {
  const { sendApprovalResponse, settings, updateSettings, readLatestSettings, updateToolResult } = useChat()
  const toast = useToast()
  // Keep a stable handle for the effect: the no-provider useToast fallback
  // returns a fresh object every call, and putting `toast` in the effect deps
  // would re-arm the auto-approval timer on every render.
  const toastRef = useRef(toast)
  toastRef.current = toast
  // The websocket handler defaults this to {}, but guard anyway so a malformed
  // payload can't crash the row on Object.keys/Object.entries.
  const args = message.arguments || {}
  const [isEditing, setIsEditing] = useState(false)
  const [editedArgs, setEditedArgs] = useState(args)
  const [reason, setReason] = useState('')
  // Once the user approves or rejects, the decision is final — there's no
  // "undo" on the server side, and the backend doesn't echo a status change
  // back. We record the choice on the message in the global store (keyed by the
  // stable tool_call_id) so it survives this row remounting — the message list
  // keys by array index, so an earlier message appearing/collapsing would
  // otherwise reset local state and resurrect the Approve/Reject buttons. A
  // local mirror gives an instant update before the dispatch propagates.
  const [decision, setDecision] = useState(null)
  // Guards the auto-approval effect against re-sending when `sendApprovalResponse`
  // changes identity (it is `sendMessage` from WSContext and is not memoized).
  // After a successful send, status stays `pending` until tool_start overwrites
  // it, so deps can re-fire; this ref + the `auto_approved` gate stop a second
  // `tool_approval_response` for the same call. The manual buttons set it too:
  // once any answer for this call is on the wire, the effect must not send
  // another (Always allow flips `mayAutoApprove` on in the same click).
  const autoApprovalSentRef = useRef(false)
  // A server-settled outcome (tool_approval_settled) is the decision that won,
  // so it overrides a local click that lost, e.g. an approval after the
  // request expired.
  const resolvedStatus = message.already_resolved && message.status !== 'pending'
    ? message.status
    : (decision || message.status)
  const resolvedReason = message.rejection_reason || (decision === 'rejected' ? reason : '')
  const autoApproved = resolveAutoApproved({ ...message, status: resolvedStatus }, settings)
  // The backend reuses this tool_call_id for the execution lifecycle: once the
  // call is approved and runs, tool_start/tool_complete overwrite this message's
  // status to calling/in_progress/completed/failed. So anything that isn't
  // 'pending' means the call already went through — it's resolved, and the
  // Approve/Reject controls must stay gone (even if this row remounts and loses
  // the local `decision` mirror). Only an explicit 'rejected' is a denial.
  const isPending = resolvedStatus === 'pending'
  const isExpired = resolvedStatus === 'expired'
  const isRejected = resolvedStatus === 'rejected' || isExpired
  const settledLabel = isExpired ? 'EXPIRED' : (isRejected ? 'REJECTED' : 'APPROVED')
  // Calls that need human review always open expanded — a reviewer shouldn't
  // have to expand to see what they're approving. Since #762 the only rows this
  // component renders are review-required ones (auto-approved calls render
  // nothing), so there is no persisted collapse preference to honour: this is
  // per-message local state that starts expanded every time.
  const [reviewCollapsed, setReviewCollapsed] = useState(false)
  const isExpanded = !reviewCollapsed
  const toggleCollapsed = () => setReviewCollapsed(c => !c)
  // The user's choices (switch on, or this tool set to Always allow) answer
  // this request, within the server's exclusions. One boolean, so the
  // effect below depends on the rule rather than on each setting it reads.
  const mayAutoApprove = clientMayAutoApprove(message, settings)
  const offerAlwaysAllow = isPending && !isEditing && canOfferAlwaysAllow(message, settings)

  useEffect(() => {
    // A boolean `auto_approved` means the decision was already recorded
    // (true = sent successfully; false = send failed or manual path took over).
    // Do not auto-send again in either case.
    if (typeof message.auto_approved === 'boolean') return
    if (autoApprovalSentRef.current) return
    // clientMayAutoApprove: the switch, or this tool set to Always allow
    // (#1310), and never a request the server kept on the gate on purpose
    // (`auto_approvable: false`: hook escalation, launched child) or an
    // admin-required tool.
    if (mayAutoApprove && message.status === 'pending') {
      const timer = setTimeout(() => {
        if (autoApprovalSentRef.current) return
        // Another tab may have persisted Off, or revoked this tool, after
        // this row rendered.
        try {
          const saved = JSON.parse(localStorage.getItem('chatui-settings') || 'null')
          if (saved && !userChoiceCovers({ tool_name: message.tool_name }, saved)) return
        } catch {
          // Unreadable storage: keep this tab's value.
        }
        // Only record a successful auto-approve once the server has actually
        // been told. `sendApprovalResponse` returns false when the WebSocket
        // isn't open; persisting `auto_approved: true` before the send would
        // leave the row stuck hidden with no approval in flight.
        const sent = sendApprovalResponse({
          type: 'tool_approval_response',
          tool_call_id: message.tool_call_id,
          approved: true,
          arguments: message.arguments,
          ...(message.run_id ? { run_id: message.run_id } : {}),
          ...(message.conversation_id ? { conversation_id: message.conversation_id } : {}),
          ...(message.invocation_id ? { invocation_id: message.invocation_id } : {}),
          ...(message.step != null ? { step: message.step } : {}),
        })
        if (sent) {
          autoApprovalSentRef.current = true
          updateToolResult?.(message.tool_call_id, message.invocation_id
            ? { auto_approved: true, invocation_id: message.invocation_id }
            : { auto_approved: true })
        } else {
          // Force the review row visible so the user can approve manually.
          // `resolveAutoApproved` treats a boolean false as "not auto", which
          // also un-hides the Message wrapper that keys off the same helper.
          updateToolResult?.(message.tool_call_id, message.invocation_id
            ? { auto_approved: false, invocation_id: message.invocation_id }
            : { auto_approved: false })
          toastRef.current.error(
            'Auto-approve failed (not connected). Approve manually, or reconnect and try again.'
          )
        }
      }, 100)
      return () => clearTimeout(timer)
    }
  }, [mayAutoApprove, message.tool_name, message.status, message.auto_approved, message.tool_call_id, message.arguments, message.run_id, message.conversation_id, message.invocation_id, message.step, sendApprovalResponse, updateToolResult])

  const handleApprove = () => {
    if (resolvedStatus !== 'pending') return
    // Persist terminal state only after a successful send — same rule as the
    // auto path. A dropped socket must leave the controls available to retry.
    const sent = sendApprovalResponse({
      type: 'tool_approval_response',
      tool_call_id: message.tool_call_id,
      approved: true,
      arguments: isEditing ? editedArgs : message.arguments,
      ...approvalIdentity(message),
    })
    if (!sent) {
      toastRef.current.error('Could not send approval (not connected). Try again when reconnected.')
      return
    }
    autoApprovalSentRef.current = true
    setDecision('approved')
    updateToolResult?.(message.tool_call_id, resultPatch(message, { status: 'approved', auto_approved: false }))
  }

  // Approve this call and stop asking about this tool (#1310). The call is
  // answered first: a dropped socket must not leave a saved choice with the
  // call still waiting. The setting then publishes the list to the server,
  // so later calls of this tool run unattended within the same exclusions
  // as the switch. Undone from Tools and Settings > General.
  const handleAlwaysAllow = () => {
    if (resolvedStatus !== 'pending' || autoApprovalSentRef.current) return
    // One snapshot of the settings for the whole click, read now rather than
    // at render: another tab may have changed them since, and a list built
    // from render state would quietly put back a tool that tab removed. The
    // guard itself depends only on the request, so a cross-tab change can
    // neither let through a call that must ask nor block one that may not.
    if (!alwaysAllowEligible(message)) return
    const latest = readLatestSettings?.() || settings
    const sent = sendApprovalResponse({
      type: 'tool_approval_response',
      tool_call_id: message.tool_call_id,
      approved: true,
      arguments: message.arguments,
      ...approvalIdentity(message),
    })
    if (!sent) {
      toastRef.current.error('Could not send approval (not connected). Try again when reconnected.')
      return
    }
    autoApprovalSentRef.current = true
    setDecision('approved')
    updateToolResult?.(message.tool_call_id, resultPatch(message, { status: 'approved', auto_approved: false }))
    // The save checks just the per-tool entry, even if another tab turned
    // the all-tools switch on: the user asked for this tool, and that tab may
    // turn the switch off again. alwaysAllowRefusal owns the add rule, so the
    // toast and the save cannot disagree about why a tool was left off.
    const refusal = alwaysAllowRefusal(latest, message.tool_name)
    if (refusal === 'full') {
      toastRef.current.info(
        `Approved this call, but ${message.tool_name} was not saved: the Always allowed tools list is full. Remove a tool in ${AUTO_APPROVE_SETTINGS_LOCATION} to make room.`
      )
      return
    }
    // 'listed': another tab already saved it. 'invalid' cannot reach here
    // (alwaysAllowEligible checks the name), and there is nothing to save.
    if (refusal) return
    updateSettings?.({ autoApproveToolNames: withToolAlwaysAllowed(latest, message.tool_name) })
  }

  const alwaysAllowButton = offerAlwaysAllow ? (
    <button
      type="button"
      onClick={handleAlwaysAllow}
      title={`Approve this call and stop asking about this tool. Other tools still ask. Undo in ${AUTO_APPROVE_SETTINGS_LOCATION}.`}
      className={`px-3 py-1.5 text-sm bg-gray-700 hover:bg-gray-600 text-gray-200 rounded border border-gray-600 transition-colors whitespace-nowrap shrink-0 ${FOCUS_RING}`}
    >
      Always allow
    </button>
  ) : null

  const handleReject = () => {
    if (resolvedStatus !== 'pending') return
    const rejectionReason = reason || 'User rejected the tool call'
    const sent = sendApprovalResponse({
      type: 'tool_approval_response',
      tool_call_id: message.tool_call_id,
      approved: false,
      reason: rejectionReason,
      ...approvalIdentity(message),
    })
    if (!sent) {
      toastRef.current.error('Could not send rejection (not connected). Try again when reconnected.')
      return
    }
    autoApprovalSentRef.current = true
    setDecision('rejected')
    updateToolResult?.(message.tool_call_id, resultPatch(message, { status: 'rejected', rejection_reason: rejectionReason, auto_approved: false }))
  }

  const handleArgumentChange = (key, value) => {
    setEditedArgs(prev => ({
      ...prev,
      [key]: value
    }))
  }

  // Shared editor used in both layouts when "Edit" is active.
  const argsEditor = (
    <div className="space-y-3 max-h-[60vh] overflow-y-auto">
      {Object.entries(editedArgs).map(([key, value]) => (
        <div key={key} className="bg-gray-900 border border-gray-700 rounded-lg p-3">
          <label className="block text-sm font-medium text-gray-300 mb-1">
            {key}
          </label>
          <textarea
            aria-label={`Argument ${key}`}
            value={typeof value === 'object' ? JSON.stringify(value, null, 2) : String(value)}
            onChange={(e) => {
              const newValue = e.target.value
              if ((newValue.trim().startsWith('{') && newValue.trim().endsWith('}')) ||
                  (newValue.trim().startsWith('[') && newValue.trim().endsWith(']'))) {
                try {
                  const parsed = JSON.parse(newValue)
                  handleArgumentChange(key, parsed)
                  return
                } catch {
                  // Not valid JSON yet, use string value
                }
              }
              handleArgumentChange(key, newValue)
            }}
            className="w-full bg-gray-800 text-gray-200 border border-gray-600 rounded px-3 py-2 text-sm font-mono focus:outline-none focus:ring-2 focus:ring-blue-500"
            rows={Math.max(3, Math.min(20, (typeof value === 'object' ? JSON.stringify(value, null, 2) : String(value)).split('\n').length))}
          />
        </div>
      ))}
    </div>
  )

  // Auto-approved calls contribute no transcript row at all (#762). The hooks
  // above still run — including the effect that sends the approval — so this
  // must come after them, not as an early bail-out. The auto-approve toggle
  // that used to live on this row now sits on the Active Tools strip above the
  // composer, where one indicator replaces one per call.
  if (autoApproved) return null

  // ---- Classic (non-compact) layout: full bubble, pre-#673 styling ----
  if (!compact) {
    if (!isPending) {
      return (
        <div className="text-gray-200">
          <div className="flex items-center gap-2 mb-2">
            <span className={`px-2 py-1 rounded text-xs font-medium ${
              isRejected ? 'bg-red-600 text-white' : 'bg-green-700 text-white'
            }`}>
              {settledLabel}
            </span>
            <ToolNameLabel toolName={message.tool_name} className="font-medium" />
          </div>
          {isRejected && resolvedReason && (
            <div className="text-sm text-gray-400">Reason: {resolvedReason}</div>
          )}
        </div>
      )
    }

    return (
      <div className="text-gray-200">
        <div className="flex items-center gap-2 mb-3">
          <span className="px-2 py-1 rounded text-xs font-medium bg-yellow-600 text-black">
            APPROVAL REQUIRED
          </span>
          <ToolNameLabel toolName={message.tool_name} className="font-medium" />
        </div>
        <p className="text-xs text-gray-400 -mt-2 mb-3">{approvalReason(message, settings)}</p>

        {/* Arguments Section */}
        <div className="mb-4">
          <div className="border-l-4 border-yellow-500 pl-4">
            <button
              type="button"
              onClick={toggleCollapsed}
              className={`w-full text-left text-sm font-semibold atlas-fg-warning mb-2 flex items-center gap-2 hover:underline rounded ${FOCUS_RING}`}
              aria-expanded={isExpanded}
            >
              <span aria-hidden="true" className={`transform transition-transform duration-200 ${isExpanded ? 'rotate-90' : 'rotate-0'}`}>
                ▶
              </span>
              Tool Arguments {!isExpanded ? `(${Object.keys(args).length} params)` : ''}
            </button>

            {isExpanded && (
              <>
                {message.allow_edit !== false && (
                  <div className="mb-2 flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => setIsEditing(!isEditing)}
                      className={`px-3 py-1 text-xs bg-blue-600 hover:bg-blue-700 text-white rounded transition-colors ${FOCUS_RING}`}
                    >
                      {isEditing ? 'View Mode' : 'Edit Arguments'}
                    </button>
                  </div>
                )}

                {!isEditing ? (
                  <div className="bg-gray-900 border border-gray-700 rounded-lg p-3 max-h-96 overflow-y-auto">
                    <pre className="text-xs text-gray-300 overflow-x-auto whitespace-pre-wrap">
                      {JSON.stringify(args, null, 2)}
                    </pre>
                  </div>
                ) : argsEditor}
              </>
            )}
          </div>
        </div>

        {/* Action Buttons and Rejection Reason.
            The row wraps and the buttons opt out of shrinking: the transcript
            containment rule clears min-width on every button, so in a nowrap
            row the fixed-width actions would absorb all the shrinkage and
            render as "Ap"/"Re" while the text input held its intrinsic
            minimum. The input keeps a legible floor and drops to its own line
            instead of becoming a sliver (#747). */}
        <div className="flex flex-wrap gap-2 items-center">
          <button
            type="button"
            onClick={handleApprove}
            className={`px-3 py-1.5 text-sm bg-blue-600 hover:bg-blue-700 text-white rounded transition-colors whitespace-nowrap shrink-0 ${FOCUS_RING}`}
          >
            Approve {isEditing ? '(with edits)' : ''}
          </button>
          {alwaysAllowButton}
          <button
            type="button"
            onClick={handleReject}
            className={`px-3 py-1.5 text-sm bg-gray-700 hover:bg-gray-600 text-gray-200 rounded border border-gray-600 transition-colors whitespace-nowrap shrink-0 ${FOCUS_RING}`}
          >
            Reject
          </button>
          <input
            type="text"
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            placeholder="Rejection reason (optional)..."
            aria-label="Rejection reason (optional)"
            className="flex-1 min-w-[12rem] bg-gray-900 text-gray-200 border border-gray-700 rounded px-3 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
          />
        </div>
      </div>
    )
  }

  // ---- Compact (default) layout ----
  if (!isPending) {
    return (
      <div className="text-gray-200 flex items-center gap-2 flex-wrap">
        <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
          isRejected ? 'bg-red-600 text-white' : 'bg-green-700 text-white'
        }`}>
          {settledLabel}
        </span>
        <ToolNameLabel toolName={message.tool_name} className="font-medium text-sm" />
        {isRejected && resolvedReason && (
          <span className="text-sm text-gray-400">— {resolvedReason}</span>
        )}
      </div>
    )
  }

  const argCount = Object.keys(args).length

  return (
    <div className="text-gray-200">
      {/* Single-line summary: collapse toggle + status + tool name */}
      <div className="flex items-center gap-2 flex-wrap">
        <button
          type="button"
          onClick={toggleCollapsed}
          className={`flex items-center gap-2 text-left hover:text-gray-50 transition-colors cursor-pointer rounded ${FOCUS_RING}`}
          aria-expanded={isExpanded}
        >
          <span aria-hidden="true" className={`text-gray-400 text-xs transform transition-transform duration-200 ${isExpanded ? 'rotate-90' : 'rotate-0'}`}>
            ▶
          </span>
          <span className="px-1.5 py-0.5 rounded text-[10px] font-medium bg-yellow-600 text-black">
            APPROVAL REQUIRED
          </span>
          <ToolNameLabel toolName={message.tool_name} className="font-medium text-sm" />
          {!isExpanded && argCount > 0 && (
            <span className="text-gray-400 text-xs">· {argCount} param{argCount !== 1 ? 's' : ''}</span>
          )}
        </button>
      </div>

      {/* Why this call is waiting on the user: the setting is off, or an
          admin gate overrides it. Without this the row never said the user
          could stop being asked. */}
      <p className="mt-1 ml-5 text-xs text-gray-400">{approvalReason(message, settings)}</p>

      {/* Expanded arguments (view / edit) */}
      {isExpanded && (
        <div className="mt-2 ml-5 border-l-2 border-yellow-500 pl-3">
          <div className="flex items-center justify-between mb-1">
            <div className="text-xs font-semibold atlas-fg-warning">Input Arguments</div>
            {/* Hide the edit affordance when the server disallows edits — any
                edits would be ignored server-side, so showing it is misleading. */}
            {message.allow_edit !== false && (
              <button
                type="button"
                onClick={() => setIsEditing(!isEditing)}
                className={`px-2 py-0.5 text-xs bg-blue-600 hover:bg-blue-700 text-white rounded transition-colors ${FOCUS_RING}`}
                title={isEditing ? 'Show the arguments read-only' : 'Change the arguments before approving'}
              >
                {isEditing ? 'View' : 'Edit'}
              </button>
            )}
          </div>

          {!isEditing ? (
            <div className="bg-gray-900 border border-gray-700 rounded-lg p-3 max-h-64 overflow-y-auto">
              <pre className="text-xs text-gray-300 overflow-x-auto whitespace-pre-wrap">
                {JSON.stringify(args, null, 2)}
              </pre>
            </div>
          ) : argsEditor}
        </div>
      )}

      {/* Action Buttons and Rejection Reason - Compact Layout.
          Wraps and pins the button widths for the same reason as the classic
          layout above (#747). */}
      <div className="flex flex-wrap gap-2 items-center mt-2 ml-5">
        <button
          type="button"
          onClick={handleApprove}
          className={`px-3 py-1.5 text-sm bg-blue-600 hover:bg-blue-700 text-white rounded transition-colors whitespace-nowrap shrink-0 ${FOCUS_RING}`}
        >
          Approve {isEditing ? '(with edits)' : ''}
        </button>
        {alwaysAllowButton}
        <button
          type="button"
          onClick={handleReject}
          className={`px-3 py-1.5 text-sm bg-gray-700 hover:bg-gray-600 text-gray-200 rounded border border-gray-600 transition-colors whitespace-nowrap shrink-0 ${FOCUS_RING}`}
        >
          Reject
        </button>
        <input
          type="text"
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          placeholder="Rejection reason (optional)..."
          aria-label="Rejection reason (optional)"
          className="flex-1 min-w-[12rem] bg-gray-900 text-gray-200 border border-gray-700 rounded px-3 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
        />
      </div>
    </div>
  )
}

export default ToolApprovalMessage
