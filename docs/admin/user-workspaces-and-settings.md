# Workspaces and Roaming User Settings

Last updated: 2026-12-15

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
| `FEATURE_USER_SETTINGS_SYNC_ENABLED` | `true` | Stores the working context per user (`/api/user-settings`). Effective only when chat history or workspaces is enabled, i.e. only on a deployment that already uses a persistent database; set `false` to keep selections browser-only. |
| `CHAT_HISTORY_DB_URL` (or `DB_*`) | `duckdb:///data/chat_history.db` | The one persistent database. Workspaces, user settings and conversations share it; no separate database is created. |

The persistent database is initialized when **any** of chat history,
workspaces or settings sync is effective. Which repositories exist depends on
the flags:

| Chat history | Workspaces | Database initialized | Conversations stored | `/api/conversations` | `/api/workspaces` | `/api/user-settings` |
| --- | --- | --- | --- | --- | --- | --- |
| off | off | no | no | disabled | 404 | 404 |
| off | on | yes | **no** | disabled | yes | yes (sync on) |
| on | off | yes | yes | yes | 404 | yes (sync on) |
| on | on | yes | yes | yes | yes | yes (sync on) |

Custom prompts and the team prompt library still require chat history.

## Database and migrations

- Workspaces use the existing `user_workspaces` table (migration 003);
  existing rows are untouched by the upgrade.
- Roaming settings use one row per user in `user_settings` (migration 006),
  holding a closed JSON shape and a `version` counter.
- Run migrations as before: the Helm chart's `migrate` init container now runs
  whenever chat history **or** workspaces is enabled on PostgreSQL, and
  `python -m atlas.modules.chat_history.schema_migration` is unchanged.

## Multiple replicas

All state lives in PostgreSQL; nothing is held per process. Every replica sees
the same workspaces and settings, and a request may land on any replica.

Concurrent writes are guarded by the database, not by in-process locks: a
settings write carries the `version` it was based on and is applied with a
conditional `UPDATE ... WHERE version = ?` (the first save is a primary-key
insert). A client that is behind gets HTTP 409 with the current state, adopts
the newer values for keys it did not change, and re-sends only its own change,
so a stale browser tab can never overwrite a newer setting saved elsewhere.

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
  one that did not is sent again.
- A settings value that is present but invalid (a blank or over-length model,
  workspace or prompt key) is ignored rather than stored as a clear; only an
  explicit `null` clears a saved value.
- In the browser, a failed settings save shows an error toast and keeps the
  change cached locally until the next save succeeds; a failed load uses the
  browser's selections and writes nothing until loading succeeds. A failed
  load is retried automatically with backoff (and at once on the next
  selection change), and a workspace list that failed to load is flagged on
  the closed workspace switcher, not only inside its menu.
- An edit still waiting to be saved when the tab is closed or hidden is sent
  at once (a `keepalive` request), so it is not lost. If another save is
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
  history is off; each stays saved for the devices that can use it.
- The conversation save mode (not saved, this browser, server) roams like the
  selections. A browser that stored a save mode before roaming settings
  existed keeps it and saves it to the account, so upgrading never silently
  stops saving conversations; a brand-new browser, or one last used by
  another account, starts from "not saved" without saving that as a choice.
- Tool auto-approval roams too, and starts off: a browser's cached "on"
  (from before roaming settings, or from another account) is never carried
  into an account, so a user who turned it off elsewhere is asked again.
  Other display and chat preferences in **Settings** stay per browser.
- Signing out stops all pending saves and retries for that account, and the
  browser's cached selections are marked as the signed-in account's as soon as
  it is known, so another account never inherits them, even during an outage.

## Security

- Every query is scoped to the authenticated user (normalized e-mail). Another
  user's workspace id answers 404, so ids cannot be probed.
- Workspaces and settings store references (tool, source, prompt and model
  keys), never credentials or permission grants. When a context is restored,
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
- [Deploying with Helm](helm-chart.md)
