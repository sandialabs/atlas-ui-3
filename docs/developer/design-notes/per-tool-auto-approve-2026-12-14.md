# Per-tool Always Allow

Date: 2026-12-14

Issue #1310. Builds on server-side auto-approve (PR #1171).

## Problem

Auto-approve was all or nothing. A user who wanted a read-only lookup to run
unattended had to let every tool run unattended, including tools that write,
delete or send. The safer choice, leaving the switch off, meant approving the
same harmless call over and over.

## Design

The user keeps a list of tool names marked **Always allow**. It is a second
input to the same decision the switch already feeds, not a new path:

- **One rule.** `server_auto_approves_user_tool(session_context, tool_name)`
  answers true when the switch is on or the tool is on the list. It is only
  consulted where the switch was: after admin-required tools, hook escalations
  (`require_approval`) and launched children have been kept on the gate. The
  browser mirror, `clientMayAutoApprove` in `frontend/src/utils/toolApproval.js`,
  applies the same exclusions, so neither side can answer what the other kept.
- **Same transport as the switch.** The list rides on the chat frame
  (`auto_approve_tool_names`) and is recorded on the `RunRecord` at admission
  (`note_auto_approve`). A change goes out on the existing `auto_approve_tools`
  control frame together with the switch, and `set_auto_approve` routes both
  to every replica that owns one of the user's runs (`run_control.AUTO_APPROVE`
  carries `tool_names`). A run never holds a switch from one moment and a list
  from another.
- **Absent means unchanged.** A frame or command without the field leaves the
  stored list alone, so an older client or replica cannot clear choices a newer
  one made. An empty list is an explicit revoke. The browser stores the list
  per device and leaves the field out until that device holds a choice
  (`autoApproveToolNames` is `null` by default), so a second browser or
  cleared storage cannot revoke the list another device set.
- **Last writer wins across devices.** A publication replaces the stored list
  whole; there is no merge. A device that holds no list publishes nothing, but
  its first **Always allow** publishes that one tool, which replaces the list
  another device set for the user's running conversations. This fails closed:
  a tool missing from the newer list asks again. A conversation admitted later
  carries the list of the device that started it. A merge would need the
  server to hand each device the current list and an add/remove protocol;
  whole per-device lists keep every frame a complete statement of one
  device's choice.
- **One validation rule, applied at every boundary.** A tool name is a
  non-empty string of at most 256 characters with no control characters (C0,
  DEL, C1). A list keeps only tool names, de-duplicated, and if more than 500
  remain it is refused whole (empty) rather than cut to an arbitrary prefix.
  `normalize_tool_allowlist` in `atlas/domain/tool_auto_approval.py` and
  `alwaysAllowedTools` in `frontend/src/utils/toolApproval.js` implement the
  same rule, so the browser never shows or answers a list the server would
  refuse. The websocket handler, the service (for direct callers), and the
  run-control owner (the command crossed a process boundary) each normalize
  what they receive. The browser's duplicate-send key is the JSON of the
  publication, so no tool name can make two different lists share a key.
- **Exact names.** The match is on the name the approval request carries
  (`server_tool`). A deprecated alias of an allowed tool, or a same-named tool
  from another server, does not match and still asks. Failing toward a prompt
  is the safe direction.

## Observability

A call the server approves logs `source=switch` or `source=always_allow`, sets
the same value as the `auto_approval_source` attribute on the `tool.call` span,
and emits a `tool_auto_approved` metric with `tool_name` and `source`. When
both choices cover a call the switch is reported, since it would have answered
alone. A call the browser answers is neither tagged nor counted in
`tool_auto_approved`: the response frame does not say which choice sent it.
That happens when the server has not yet seen the user's switch or list (for
example right after a toggle), so the metric is a lower bound on auto-approved
calls, not a total.

## Storage

The list lives in the user's browser settings (`autoApproveToolNames`, next to
`autoApproveTools`) and is announced on connect, as the switch is. It is not
stored server-side beyond the live run records and session context, which is
the same durability the switch has today.

## Horizontal scaling

No new shared state. The list is held on run records owned by one replica and
reaches other owners through the existing run-control bus, exactly like the
switch. A replica running an older build ignores the extra command field and
keeps asking for listed tools, which fails closed.

## Not in scope

- Pinning an allowed tool to its definition (description and input schema),
  so a server that changes a tool after the user allowed it is asked about
  again. The approval request does not carry a definition hash today; this
  would be a follow-up.
- Allowing a tool only for some arguments or some conversations.
