# Per-tool Always Allow

Date: 2026-12-14. Last updated: 2026-12-26

Issue #1310. Builds on server-side auto-approve (PR #1171).

## Problem

Auto-approve was all or nothing. A user who wanted a read-only lookup to run
unattended had to let every tool run unattended, including tools that write,
delete or send. The safer choice, leaving the switch off, meant approving the
same harmless call over and over.

A remembered approval is a permission, so it has to stay with the person who
gave it, end when they take it back, and cover only what they approved.

## Design

The server keeps, per user, which tools are set to **Always allow** and the
fingerprint of the definition the user approved.

- **One way in.** An approval is written only when the user answers a tool's
  approval card with **Always allow** (`always_allow: true` on the normal
  `tool_approval_response`). The server takes the tool name and the
  fingerprint from its own pending request, never from the browser. There is
  no endpoint that adds one and no frame that carries a list, so an old tab or
  another device has nothing it could restore.
- **Checked on every call.** `check_always_allow` in
  `atlas/application/chat/always_allow.py` reads the tool's live definition,
  then the user's approval, and compares the two. Nothing is cached. The
  approval is read last, so one removed during the definition check no longer
  counts.
- **Any doubt asks.** The definition changed or cannot be read, or the store
  cannot be read: the user gets the card.
- **Same place as the switch.** It is consulted only where the all-tools switch
  is: after admin-required tools, hook escalations (`require_approval`) and
  launched children have been kept on the gate. With the switch on, neither
  the definition nor the store is read.
- **Exact names.** The match is on the name the approval request carries
  (`server_tool`). A deprecated alias, or a same-named tool on another server,
  does not match and asks.

### What the fingerprint covers

`tool_definition_fingerprint` hashes the tool's name, description, input schema
and annotations with the identity of its server: configured name, transport,
URL, command and working directory. Credentials are left out, so rotating a
token does not void approvals.

`current_tool_fingerprint` asks the MCP server for its tool list at that
moment, past any response cache. ATLAS's own copy is not used because it is
mostly read at startup, and a server updated on its own would go unnoticed.

The fingerprint saved is the one read before the card was shown. If the tool
changes while the card is open, the approval covers the old definition and the
next call asks again.

### Frames

| Frame | Field | Meaning |
| --- | --- | --- |
| `tool_approval_request` | `can_always_allow` | The definition was read and there is somewhere to keep the choice, so the card may offer it |
| `tool_approval_request` | `asking_again` | `definition_changed` or `definition_unverified` when the user had allowed this tool |
| `tool_approval_response` | `always_allow` | The user chose **Always allow**. Ignored on a rejection, and when the request did not offer it |
| `tool_approval_request` | `definition_fingerprint` | What the answer would approve. Read back from the server's own copy of the request; a value sent by the page is ignored |
| `tool_always_allow_result` | `saved`, `reason` | Sent to the page that answered. `reason` is `list_full`, `storage_failed`, or `already_answered` when another tab's answer counted |

An answer may reach a replica that does not own the run. The replica that takes
it saves the approval at once, with the tool name and fingerprint from the
shared copy of the request. The replica running the call never saves one: if it
stalled, it could write an old answer after the user had removed the tool.

### Reading and removing

`GET /api/tool-approvals` lists the user's tools. `DELETE
/api/tool-approvals/{tool_name}` and `DELETE /api/tool-approvals` remove one or
all. The Settings panel keeps no copy: it loads the list each time it opens. A
removal that could not be confirmed answers 503, and the panel keeps showing
the tool.

## Storage

Table `tool_approvals` (migration 007): one row per user and tool, with the
fingerprint and the time. It is created wherever the persistent database is.

| Deployment | Where approvals live |
| --- | --- |
| Persistent database running | The database |
| No database, no Redis | Memory, until the server restarts |
| Redis but no database | Nowhere: **Always allow** is not offered |
| Database configured but failed to start | Nowhere, until it is back |

Memory is limited to a single server because a removal on one replica would
not reach the others. A user can hold 500 tools; past that the card says the
list is full.

## Horizontal scaling

The shared rows are the only copy, and each call reads them, so an approval or
a removal made through any replica counts on the next call everywhere,
including in conversations already running.
`test/multireplica/test_always_allow_across_replicas.py` covers this with two
real processes.

## Observability

A call the server approves logs `source=switch` or `source=always_allow`, sets
the same value as the `auto_approval_source` attribute on the `tool.call` span,
and emits a `tool_auto_approved` metric with `tool_name` and `source`. An
**Always allow** approval is always answered by the server, so that source is
complete. The switch can also be answered by the open page, right after it is
turned on, and those calls are not counted.

## Costs and limits

- One extra `tools/list` for a call whose card could offer the choice or that
  an approval covers. A slow server delays the call by at most the check's
  timeout (10 seconds), and then the user is asked.
- A server that changes what a tool does without changing its definition cannot
  be detected this way.
- If a definition changes back to the approved one, the approval matches again.
- Cards for the same tool that were already on screen still need an answer.
- Several server processes with neither Redis nor a database each keep their own
  memory, so a removal reaches only the process that handled it. Such a
  deployment needs the database.

## Not in scope

- Allowing a tool only for some arguments or some conversations.
- Making the all-tools switch per user (#1180).
- Recording in the audit trail which choice approved a call.
