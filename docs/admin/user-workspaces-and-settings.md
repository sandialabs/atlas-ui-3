# Workspaces and Roaming User Settings

Last updated: 2026-12-26

Saved workspaces and each user's current working context (active workspace,
selected tools, prompts and data sources, the RAG toggle, the active prompt,
the selected model, agent mode, the security-level filter, where
conversations are saved and tool auto-approval) are stored per user in ATLAS's persistent
database, so they follow the user across browsers, devices, logins and server
restarts. Browser storage is only a cache of them. Issue #1306.

This storage is **independent of conversation history**: you can enable
workspaces with `FEATURE_CHAT_HISTORY_ENABLED=false`, and no conversation is
persisted because of it.

## Settings

| Variable | Default | Effect |
| --- | --- | --- |
| `FEATURE_WORKSPACES_ENABLED` | `false` | Named workspaces (`/api/workspaces`, header switcher). No longer requires chat history. |
| `FEATURE_USER_SETTINGS_SYNC_ENABLED` | `false` | Opt-in. Stores the working context per user (`/api/user-settings`). Effective only when chat history or workspaces is enabled, i.e. only on a deployment that already uses a persistent database. While off, `/api/user-settings` returns 404, the client never loads or saves it, and selections stay browser-only. |
| `CHAT_HISTORY_DB_URL` (or `DB_*`) | `duckdb:///data/chat_history.db` | The one persistent database. Workspaces, user settings and conversations share it; no separate database is created. |

The persistent database is initialized when **any** of chat history,
workspaces or settings sync is effective. Which repositories exist depends on
the flags:

| Chat history | Workspaces | Database initialized | Conversations stored | `/api/conversations` | `/api/workspaces` | `/api/user-settings` |
| --- | --- | --- | --- | --- | --- | --- |
| off | off | no | no | disabled | 404 | 404 |
| off | on | yes | **no** | disabled | yes | only if sync is on |
| on | off | yes | yes | yes | 404 | only if sync is on |
| on | on | yes | yes | yes | yes | only if sync is on |

Custom prompts and the team prompt library still require chat history.

## Database and migrations

- Workspaces use the existing `user_workspaces` table (migration 003);
  existing rows are untouched by the upgrade.
- Roaming settings use one row per user in `user_settings` (migration 006),
  holding a closed JSON shape and a `version` counter.
- Tools a user set to **Always allow** use one row per user and tool in
  `tool_approvals` (migration 007). See
  [Always allowed tools](#always-allowed-tools).
- Run migrations as before: the Helm chart's `migrate` init container now runs
  whenever chat history **or** workspaces is enabled on PostgreSQL, and
  `python -m atlas.modules.chat_history.schema_migration` is unchanged.

## Always allowed tools

A user can set a single tool to **Always allow** on its approval card
(issue #1310). `/api/tool-approvals` lists and removes these; nothing adds one
except answering the card. Where they are kept depends on the deployment, not
on a flag of their own:

| Deployment | Where approvals are kept |
| --- | --- |
| Persistent database running | `tool_approvals`, shared by every replica |
| No database, no Redis | Server memory, until it restarts |
| Redis but no database | Nowhere. **Always allow** is not offered, and startup logs a warning |
| Database configured but failed to start | Nowhere until it is back; every tool asks |

Each covered call asks the tool's MCP server for its current definition and
asks the user again if it changed since they allowed it. To remove every user's
approval of one tool, delete its rows:
`DELETE FROM tool_approvals WHERE tool_name = '<server_tool>'`. To make a tool
ask everyone every time, list it under `require_approval` for its server in
`mcp.json`, which **Always allow** never answers.

## Multiple replicas

All state lives in PostgreSQL; nothing is held per process. Every replica sees
the same workspaces and settings, and a request may land on any replica.

Concurrent writes are guarded by the database, not by in-process locks: a
settings write carries the `version` it was based on and is applied with a
conditional `UPDATE ... WHERE version = ?` (the first save is a primary-key
insert). A client that is behind gets HTTP 409 with the current state and
re-sends only its own change, so a stale browser tab can never overwrite a
newer setting saved elsewhere. The open tab keeps showing what it shows (its
model or security level never switches mid-conversation); the newer values
apply the next time it loads. The one exception is a browser whose very first
save (a copy of its old cache into an empty account) lost to another
browser's: that tab takes the saved values, since its cache was never the
account's.

DuckDB admits one process per file. It is fine for a single replica; the Helm
chart refuses more than one replica with workspaces or chat history unless
PostgreSQL is configured, and uses the `Recreate` strategy for a DuckDB data
volume.

## Health and failures

`/api/health` reports `checks.user_data` (`ok`, `failed`, `disabled`) beside
`checks.chat_history`; a failed initialization degrades the report, and the
`chat_history_db` probe now runs when either store started.

Failures are never reported as success:

- If the database failed to initialize, `/api/workspaces` and
  `/api/user-settings` answer **503** with the reason (no more empty list
  with HTTP 200).
- A database error during a request answers **503**, worded for what failed:
  a read says the workspaces or saved settings "could not be loaded", a write
  says "your change was not saved". The UI shows the message.
- A workspace or settings write whose commit raised (for example, the
  connection dropped during `COMMIT`) may or may not have been stored. It
  answers **503** with "did not confirm your change; it may have been saved"
  and the header `X-Atlas-Commit-Uncertain: true`. The UI re-reads the
  workspace list instead of inviting a retry that could create a duplicate,
  and re-reads the saved settings: a change that did land is recognized, and
  one that did not is sent again. This applies to the account's first saved
  settings as well as to later changes.
- A settings value that is present but invalid (a blank or over-length model,
  workspace or prompt key) is ignored rather than stored as a clear; only an
  explicit `null` clears a saved value. A selection list must be a real list:
  a non-list, or a non-empty list with no valid entry, is ignored (an empty
  list is a deliberate "nothing selected"). On/off settings must be real
  booleans: a stored `"false"` is ignored, never read as on.
- Settings timestamps (`updated_at`) are returned in UTC, like workspace
  timestamps.
- In the browser, a failed settings save shows an error toast and keeps the
  change cached locally until the next save succeeds; a failed load uses the
  browser's selections and writes nothing until loading succeeds. A failed
  load is retried automatically with backoff (and at once on the next
  selection change), and a workspace list that failed to load is flagged on
  the closed workspace switcher, not only inside its menu.
- Saved settings are restored only once the full `/api/config` and, with
  security levels on, the level definitions have loaded, because they are
  checked against both. Either request that fails is retried with backoff
  until it succeeds (a cached config keeps the UI usable meanwhile), so a
  transient failure delays the restore instead of disabling it for the
  session, and a failed level load is never treated as "no levels defined".
- Every settings request has a 20-second deadline, which covers reading the
  response body. A load that does not answer in time is retried like a
  failed one; a save that does not answer
  in time is reported as unconfirmed and retried (if it did land, the retry
  is refused with the newer record, which shows the change is saved). A save
  the server refuses as invalid or too large (422 or 413) is reported and
  not retried until the user changes a selection again. A save that fails
  while the tab is being hidden is sent again at once as a `keepalive`
  request instead of waiting for its backoff retry.
- Another account signing in on the same tab waits for that account's own
  full `/api/config` before its saved settings are restored, so they are
  never judged against the previous account's tools, prompts and sources.
- `PATCH /api/user-settings` bodies are limited to 1 MiB (413 above that),
  which is above the largest valid change. With the feature off the endpoint
  answers 404 before reading the body.
  A string value may be at most 300 characters (64 for a workspace id) and a
  selection at most 500 entries; a change over those limits is refused with
  422 and nothing is stored.
  The theme keys (`theme`, `theme_accent`, `theme_density`, `theme_width`,
  `theme_font`) are the exception: a value that is not a known theme or
  option, of any type or length, is ignored rather than refused, and the rest
  of the change is stored.
- A setting the account has not saved yet starts at its built-in default
  in the comparison against what is saved, so a default (for example "not
  saved" or auto-approval off) is never written as the account's choice;
  only a value that differs from the default is.
- Storage failures are logged by exception type only (for example
  `OperationalError`); driver messages, which can contain bound values or
  connection details, are not written to the logs. A transient write
  conflict at commit (serialization failure, deadlock, DuckDB write
  conflict) is reported as a definite "not saved", not as "may have been
  saved".
- An edit still waiting to be saved when the tab is closed or hidden is sent
  at once (a `keepalive` request), so it is not lost. That includes a change
  whose save failed and is waiting for its backoff retry. If another save is
  still out at that moment, the edit is sent as soon as that save returns
  (the tab must survive that long; a tab torn down first keeps the edit only
  in its browser cache).
- The security-level filter roams with the selections it governs, so a
  browser that remembers a different level does not prune restored
  selections and save the pruned set over the account. A level this
  deployment does not define is not applied; the browser keeps its own.
  Likewise, a saved custom or team-library active prompt is not applied while
  that feature is off, a saved "All levels" is not applied where a level is
  required, and a saved "Saved to server" mode is not applied where chat
  history is off; each stays saved for the devices that can use it. A saved
  persona is held back until the persona list has loaded (retried after any
  save in progress), and is not restored at all if this deployment does not
  offer it; otherwise it is restored if the level in effect allows it, unless the user picked another prompt in
  the meantime (including re-picking the prompt already shown).
- A saved tool, prompt or data source the level in effect hides is held back:
  it is not shown, and every save carries it along so it stays saved for the
  devices that can use it. When the user switches to a level that allows it
  (or the catalog starts offering it), it is put back into the selection,
  where it can be seen, and deselecting it from then on is saved like any other removal.
- The conversation save mode (not saved, this browser, server) roams like the
  selections. A browser that stored a save mode before roaming settings
  existed keeps it and saves it to the account, so upgrading never silently
  stops saving conversations. Only the first account to sign in on that tab
  gets it: another account signing in later starts from "not saved". A
  brand-new browser, or one last used by another account, starts from "not saved" without saving that as a choice.
- Tool auto-approval roams too, and starts off: a browser's cached "on"
  (from before roaming settings, or from another account) is never carried
  into an account, so a user who turned it off elsewhere is asked again. A
  saved "on" never switches it on by itself in a browser where it is off: the
  user is told it is on in their account and turns it on in **Settings** if
  they want it there. A saved "off" always applies.
- An account's first save stores only what differs from the built-in
  defaults; a default the user never changed (such as "not saved" or
  auto-approval off) is not stored as a choice.
- The theme and its accent, density, message width and font follow the account
  too. They load from `/api/user-settings` after sign-in; the browser keeps a
  cache for first paint. A retro theme that is unavailable here uses its
  light/dark fallback without replacing the saved choice. When sync is off,
  theme preferences stay browser-only. A theme key the account has not saved
  yet is left as each browser has it: it is not reset to a default at
  sign-in (not even in a browser another account used), and a browser does
  not write its own look over an existing record just by loading. It is saved
  when the user chooses it in **Settings**, or with the first save of an
  account that has nothing stored yet. Other display and chat preferences in
  **Settings** remain per browser.
- Signing out stops all pending saves and retries for that account, and the
  browser's cached selections are marked as the signed-in account's as soon as
  it is known, so another account never inherits them, even during an outage.

## Security

- Every query is scoped to the authenticated user (normalized e-mail). An
  identity that is blank once normalized is refused (401), so callers without
  an identity can never share one row. Another
  user's workspace id answers 404, so ids cannot be probed.
- Workspaces and settings store references (tool, source, prompt and model
  keys), never credentials or permission grants. The one stored permission is
  `tool_approvals`, which is separate: it is never part of a saved context, and
  the server checks it against the tool's live definition on every call. When a context is restored,
  the browser keeps only what the current config offers this user (already
  filtered by group and compliance level) and tells the user what it could
  not restore; the server re-checks authorization on every chat turn anyway.
  Saved list entries a device cannot use are kept in the account: when that
  device saves a changed list, it sends them along, so they are still there
  on the devices that can use them.
- Each user can own at most 200 workspaces (a storage-growth guard); creating
  another answers 409 until one is deleted. The check is per request, so
  simultaneous creates on different replicas can exceed it by a few.
- Two accounts on one browser profile do not inherit each other's
  selections: the cache records which account it belongs to and resets to
  defaults for a different account as soon as that account is known, before
  applying its own context. A cache with no owner record (for example one
  written before this feature) is treated the same way, so it never seeds an
  account; a user upgrading from browser-only selections starts from the
  defaults once. Those defaults are not saved as the account's choices; only
  what the user changes is, so a later change of a default still applies. Loads and saves are bound to the signed-in account, and a
  late response for a previous account is discarded.

## Precedence

From lowest to highest:

1. Built-in defaults.
2. The account's saved working context, applied once per sign-in after the
   full config has loaded.
3. Anything the user does in the tab, including opening a conversation whose
   saved workspace is restored. If that happens before the saved context has
   loaded, the saved copy is not applied over it; the local choice is saved
   instead.

Explicit workspace definitions are never changed by temporary selection
changes: only **Update "<name>" with current context** rewrites one.

There is no live push between devices; another device picks up changes the
next time it loads ATLAS.

## Related

- [Workspaces (user guide)](../user-guide/workspaces/README.md)
- [Chat History Persistence](chat-history.md)
- [Per-tool Always Allow (design note)](../developer/design-notes/per-tool-auto-approve-2026-12-14.md)
- [Deploying with Helm](helm-chart.md)
