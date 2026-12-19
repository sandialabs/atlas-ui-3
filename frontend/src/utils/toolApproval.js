// Whether a tool call was (or is about to be) approved without a human in the
// loop. The approval decision is history, so it is persisted on the message as
// `auto_approved` once it is made, and that persisted value always wins — a
// transcript must not re-render differently just because the user later toggled
// the auto-approve setting (#762). The live setting is only consulted for a row
// that is still pending, i.e. before the decision has been recorded; a resolved
// row without the field predates it and is treated as a manual approval.
export const resolveAutoApproved = (message, settings) => {
  if (typeof message?.auto_approved === 'boolean') return message.auto_approved
  if (message?.status !== 'pending') return false
  return clientMayAutoApprove(message, settings)
}

// Per-tool "Always allow" (#1310). The user can stop being asked about one
// tool while the switch stays off, so a read-only lookup runs unattended and
// a tool that writes or sends still asks. The list is the exact names the
// approval request carries (`server_tool`). The same rule as the server's
// normalize_tool_allowlist (atlas/domain/tool_auto_approval.py), which
// validates the list again, so both sides agree on what a stored list means.
export const MAX_ALWAYS_ALLOWED_TOOLS = 500
// Entries a stored list may hold before it is refused unread, as
// MAX_ALLOWLIST_ENTRIES on the server.
export const MAX_ALLOWLIST_ENTRIES = 4 * MAX_ALWAYS_ALLOWED_TOOLS

// Where the switch and the Always allowed tools list live, named the same way
// in the approval reason, the button tooltip and the list-full toast.
export const AUTO_APPROVE_SETTINGS_LOCATION = 'Tools and Settings > General'
const MAX_TOOL_NAME_LENGTH = 256

// C0, DEL and C1 control characters never belong in a tool name.
// eslint-disable-next-line no-control-regex
const CONTROL_CHARACTER = /[\u0000-\u001f\u007f-\u009f]/

// A string a tool could be named. Same test as is_tool_name on the server.
export const isToolName = (name) => (
  typeof name === 'string' &&
  name.length > 0 &&
  name.length <= MAX_TOOL_NAME_LENGTH &&
  !CONTROL_CHARACTER.test(name)
)

// Whether this device holds an Always allow choice at all. A device where
// the user never chose (a second browser, cleared storage) has none, and
// says nothing about the list, so it cannot revoke choices made elsewhere.
// An empty list is a choice: the user removed the last entry.
export const hasAlwaysAllowChoice = (settings) => Array.isArray(settings?.autoApproveToolNames)

// The stored list, cleaned: tool names only, no duplicates, sorted, so two
// tabs holding the same choices publish the same frame. More than the cap
// after cleaning, or more than MAX_ALLOWLIST_ENTRIES entries at all, means
// nothing is allowed, as on the server: a list the server would refuse
// whole must not still answer prompts here.
export const alwaysAllowedTools = (settings) => {
  const raw = settings?.autoApproveToolNames
  if (!Array.isArray(raw) || raw.length > MAX_ALLOWLIST_ENTRIES) return []
  const names = new Set()
  for (const name of raw) {
    if (!isToolName(name)) continue
    names.add(name)
    if (names.size > MAX_ALWAYS_ALLOWED_TOOLS) return []
  }
  return Array.from(names).sort()
}

export const toolAlwaysAllowed = (settings, toolName) =>
  isToolName(toolName) && alwaysAllowedTools(settings).includes(toolName)

// Why `toolName` cannot be added to the list, or null when it can:
// 'invalid' (not a tool name), 'listed' (already on it) or 'full' (at the
// cap). Adding past the cap is refused rather than evicting an older choice
// the user made. The one place the add rule lives.
export const alwaysAllowRefusal = (settings, toolName) => {
  if (!isToolName(toolName)) return 'invalid'
  const current = alwaysAllowedTools(settings)
  if (current.includes(toolName)) return 'listed'
  if (current.length >= MAX_ALWAYS_ALLOWED_TOOLS) return 'full'
  return null
}

// The list with one tool added or removed, for an `autoApproveToolNames`
// settings patch. A refused add returns the list unchanged. The list is this
// device's: on a device that holds none yet, the first add is that one tool,
// and publishing it replaces the list another device set for running
// conversations (last writer wins; see the per-tool auto-approve design note).
export const withToolAlwaysAllowed = (settings, toolName) => {
  const current = alwaysAllowedTools(settings)
  if (alwaysAllowRefusal(settings, toolName)) return current
  return [...current, toolName].sort()
}

export const withoutToolAlwaysAllowed = (settings, toolName) =>
  alwaysAllowedTools(settings).filter(name => name !== toolName)

// Whether the user's own choices (the switch, or this tool on the list)
// cover the request. Says nothing about the server's exclusions.
export const userChoiceCovers = (message, settings) => Boolean(
  settings?.autoApproveTools || toolAlwaysAllowed(settings, message?.tool_name)
)

// Whether the user's choices may answer this request in the browser.
// The server sends `auto_approvable: false` for a request it deliberately
// left on the gate even with the switch on: a policy hook escalated it to
// "ask", or it belongs to a model-launched child conversation. Answering it
// here would undo that. Admin-required tools are never the user's to answer,
// whether by the switch or by "Always allow".
export const clientMayAutoApprove = (message, settings) => Boolean(
  userChoiceCovers(message, settings) &&
  !message?.admin_required &&
  message?.auto_approvable !== false
)

// Whether "Always allow" may answer this request at all, whatever the
// user's settings: never an admin-required tool or a request the server
// kept on the gate.
export const alwaysAllowEligible = (message) => Boolean(
  isToolName(message?.tool_name) &&
  !message?.admin_required &&
  message?.auto_approvable !== false
)

// Whether a pending request may offer "Always allow": only a request the
// user's choices could answer in future, and only when they do not already.
export const canOfferAlwaysAllow = (message, settings) => Boolean(
  alwaysAllowEligible(message) &&
  !settings?.autoApproveTools &&
  alwaysAllowRefusal(settings, message.tool_name) === null
)

// What the server is told: the switch and the list travel together, on the
// chat frame at admission and on the `auto_approve_tools` control frame when
// either changes, so every run applies both at once. `tool_names` is null
// when this device holds no choice; the frame then leaves the field out and
// the server keeps the list it has.
export const autoApprovePublication = (settings) => ({
  enabled: settings?.autoApproveTools === true,
  tool_names: hasAlwaysAllowChoice(settings) ? alwaysAllowedTools(settings) : null,
})
// The frame fields for a publication: `auto_approve_tool_names` only when
// the device has a choice to state.
export const autoApproveToolNamesField = (publication) => (
  Array.isArray(publication?.tool_names) ? { auto_approve_tool_names: publication.tool_names } : {}
)
// Identifies what a publication says, to skip sending the same thing twice.
// JSON, so no tool name can make two different lists share a key.
export const autoApprovePublicationKey = (publication) => JSON.stringify([
  publication?.enabled === true,
  Array.isArray(publication?.tool_names) ? publication.tool_names : null,
])

// One wording for what Auto-Approve Tool Calls does, shared by the settings
// toggle, the Active Tools strip and the approval row, so the three never
// disagree about what "off" means. No app name: deployments rename the app.
//
// The server applies the same switch without a connected browser. This copy
// still describes the boundary the switch does not cross: it never answers a
// tool an administrator marked (per-tool require_approval, or
// FORCE_TOOL_APPROVAL_GLOBALLY), a call a policy hook escalated to "ask", or a
// tool call in a conversation an agent launched. A policy hook or an agent
// launch can still skip the prompt on its own. The copy makes no "always"
// promise.
export const AUTO_APPROVE_OFF_TEXT =
  'Tool calls ask for your approval before they run, unless your deployment\'s policy or an agent launch you approved already covers them. This is the default.'
export const AUTO_APPROVE_ON_TEXT =
  'Tool calls run without asking, including after you leave the page or close the browser. Auto-approve never answers tools an administrator has marked as requiring approval; those still ask.'
export const describeAutoApprove = (on) => (on ? AUTO_APPROVE_ON_TEXT : AUTO_APPROVE_OFF_TEXT)

// Why a pending approval row is asking at all. A pending row whose
// `auto_approved` is recorded as false is one the automatic send already
// tried and failed (socket closed); keyed on the row, not just the live
// setting, so a row is never mislabelled by a later toggle.
export const approvalReason = (message, settings) => {
  if (message?.admin_required) {
    return 'An administrator has marked this tool as requiring approval, so auto-approve does not answer it.'
  }
  if (message?.auto_approvable === false && settings?.autoApproveTools) {
    return 'Auto-approve is on, but this call needs your answer: a policy check asked for review, or it runs in a conversation an agent launched.'
  }
  if (message?.auto_approvable === false && toolAlwaysAllowed(settings, message?.tool_name)) {
    return 'This tool is set to Always allow, but this call needs your answer: a policy check asked for review, or it runs in a conversation an agent launched.'
  }
  if (message?.auto_approved === false && settings?.autoApproveTools) {
    return 'Auto-approve is on, but this call could not be approved automatically. Approve or reject it here.'
  }
  if (message?.auto_approved === false && toolAlwaysAllowed(settings, message?.tool_name)) {
    return 'This tool is set to Always allow, but this call could not be approved automatically. Approve or reject it here.'
  }
  // Points only at Settings: the Active Tools bar is hidden when no tools
  // are selected, which is exactly when an agent launch can still ask.
  if (canOfferAlwaysAllow(message, settings)) {
    return `Asking because Auto-Approve Tool Calls is off. Choose Always allow to stop being asked about this tool only, or turn auto-approve on in ${AUTO_APPROVE_SETTINGS_LOCATION}.`
  }
  return `Asking because Auto-Approve Tool Calls is off. You can turn it on in ${AUTO_APPROVE_SETTINGS_LOCATION}.`
}
