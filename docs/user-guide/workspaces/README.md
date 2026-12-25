# Workspaces

A **workspace** is a named bundle of the selections that define your chat
context: **the active prompt**, the RAG data sources, and the MCP tools. Save
one per context — `Work`, `Home`, `Project A` — and switch between them in one
click instead of re-picking every selection by hand.

The prompt is a first-class part of a workspace, not an afterthought: switching
workspaces changes which system prompt the model actually runs under, alongside
the tools and sources.

Workspaces are stored per user in ATLAS's persistent database (DuckDB
locally, PostgreSQL in production) and exposed via `/api/workspaces`, so they
are the same in every browser and on every device you sign in from, and they
survive a server restart. They do not depend on conversation history.

## Enabling it

```bash
FEATURE_WORKSPACES_ENABLED=true
# Optional: conversation history is independent of workspaces.
# FEATURE_CHAT_HISTORY_ENABLED=false
```

With workspaces on and chat history off, the database stores workspaces (and
your working context, below) but no conversations. With the flag off the
switcher is hidden and `/api/workspaces` returns 404. Operators: see
[Workspaces and Roaming User Settings](../../admin/user-workspaces-and-settings.md).

## Your selections follow you

Separately from named workspaces, ATLAS remembers your **current** working
context on your account: the active workspace, the selected tools, prompts
and data sources, the RAG toggle, the active prompt, the model, agent
mode, (where security levels are offered) the security-level filter,
where your conversations are saved, whether tools are auto-approved, and
(where offered) whether memory is on.
Choose a workspace and tools on one computer, sign in on another, and
the same context is there (as long as the same tools and sources are
available to you there). Change it on the second computer, reload the first,
and it picks up the change.

- Selections that are not available where you sign in (a tool your groups or
  the security level do not allow there, a source that is gone) are not
  restored, and a notification says what was left out. Restoring never grants
  access to anything.
- If your context cannot be saved, an error says so; the change is kept in
  this browser only until a later save succeeds.
- Opening a saved conversation still restores that conversation's workspace;
  that becomes your current context.
- Changing selections never edits a saved workspace. Use **Update "<name>"
  with current context** for that.
- Another account signing in on the same browser starts from its own saved
  context, not yours.

## Using it

The **Workspace** button sits in the header next to *New Chat* (it turns purple
and shows the name while a workspace is active).

![Workspace switcher](screenshots/ws-01-switcher.png)

Each row shows the workspace name, its description, and a summary of what it
holds — including **which prompt** it carries, by name
(`4 tools · 2 sources · Terse Code Reviewer`) — with rename and delete actions.

1. Select the prompt, data sources, and tools you want, the way you normally
   would.
2. Open the workspace dropdown → **Save current context as workspace**, give it
   a name and an optional description.
3. Switch contexts later by picking a workspace from the same dropdown.
4. **Update "<name>" with current context** overwrites a saved workspace with
   whatever is currently selected. **Rename** and **Delete** are per-row.
5. **No workspace** stops tracking one; your current selections stay as they
   are.

Applying a workspace **replaces** the current selections rather than merging
into them — carrying leftovers over from the previous context would silently
widen which tools and data sources a chat can reach. One click swaps the whole
context; below, the same session under `HR & Policy` and then `Project Atlas`:

![HR & Policy applied](screenshots/ws-02-hr-policy-context.png)

![Project Atlas applied](screenshots/ws-03-project-atlas-context.png)

Note what changed: the data sources (`Company Policies` alone versus
`Technical Documentation` + `Product Knowledge Base`) and the active tools
(`canvas`, `evaluate` versus `canvas`, `read_file`, `write_file`,
`list_directory`). Nothing leaks across.

### The prompt switches too

The active prompt travels with the workspace. Under `Project Atlas` the prompt
picker shows **Terse Code Reviewer** as active; under `HR & Policy`, **Policy
Explainer**:

![Project Atlas prompt](screenshots/ws-07-project-atlas-prompt.png)

![HR and Policy prompt](screenshots/ws-08-hr-policy-prompt.png)

That is not just a label — it is the system prompt the model runs under. The
same question asked in each workspace comes back in the voice each prompt asks
for, against that workspace's own corpus:

![Answer under HR and Policy](screenshots/ws-09-hr-policy-answer.png)

![Answer under Project Atlas](screenshots/ws-10-project-atlas-answer.png)

`HR & Policy` answers in plain language and cites `pol-001.txt` from
`company-policies`; `Project Atlas` answers `Risk: … Fix: …` in two sentences
and cites `tech-002.txt` from `technical-docs`.

Both kinds of prompt are covered. A user-authored prompt from the custom prompt
library is stored as `userprompt:<id>` and **replaces** the system prompt; an
MCP server prompt is stored under its `<server>_<name>` key and is loaded into
`selected_prompts` so it is prepended, exactly as the prompt picker does
outside a workspace.

Saving prompts for a name and an optional description, and deleting asks for
confirmation:

![Save dialog](screenshots/ws-04-save-dialog.png)

![Delete confirmation](screenshots/ws-05-delete-confirm.png)

With the feature disabled the header carries no workspace button at all:

![Header with the feature disabled](screenshots/ws-06-flag-off.png)

## Reopening a conversation restores its workspace

When you reopen a saved conversation from the history sidebar, the workspace
that was active when that conversation was last saved is re-enabled
automatically — you don't have to re-pick the prompt, sources, and tools. The
active workspace id is stored with each conversation (in its metadata on the
server, or in the browser record for locally saved conversations) and applied
on load.

Below: the *Code Review* workspace is active; opening a conversation saved
under *Quarterly Report* switches to it — the workspace pill, its tool
selection, and a notification explaining the switch. The third panel shows a
conversation whose workspace has since been deleted: you are told, and your
current selections are kept.

![Reopening a conversation restores its workspace](screenshots/ws-11-restore-on-reload.png)

Edge cases:

- **A different workspace is active** when you open the old conversation: it
  switches to the conversation's workspace (replacing the current selections,
  as a manual switch does) and a notification tells you which workspace it
  switched to, since the switch replaces selections you may have hand-picked.
- **The workspace has since been deleted** (or is no longer accessible): the
  switch is skipped — best effort — and a notification says the workspace is no
  longer available. Your current selections stay as they are.
- **The conversation never had a workspace** (it was saved before this feature,
  or started without one): the currently active workspace is left untouched.
- **The workspace list (or the app config) hasn't finished loading** when the
  conversation opens: the switch is deferred until it has, so a slow fetch no
  longer drops the restore. Anything you do in the meantime — switching or
  clearing the workspace yourself, or starting a new chat — cancels the pending
  restore, so a late switch never overrides a deliberate choice.
- **Simply opening a conversation never re-binds it.** The stored workspace is
  only rewritten when you actually send a turn, so browsing through history
  cannot silently retag old conversations with whatever workspace is active.

## What a workspace stores

```json
{
  "active_prompt_key": "userprompt:<id> | <mcp-server>_<prompt> | null",
  "selected_tools": ["<server>_<tool>", "..."],
  "selected_prompts": ["<server>_<prompt>", "..."],
  "selected_data_sources": ["<rag-source>", "..."],
  "rag_enabled": true
}
```

The config is a **closed shape**: the API rejects unknown keys (422) and the
repository normalizes values on the way in (deduped, trimmed, capped at 500
entries of at most 300 characters). Adding a new selection dimension is a
deliberate change to `WorkspaceConfig` in `atlas/routes/workspace_routes.py`
and `normalize_config` in
`atlas/modules/chat_history/workspace_repository.py`.

A workspace stores *keys*, not permissions. Switching to one selects tools and
sources you are already authorized for; it never grants access, and a key that
no longer exists is simply inert.

## API

| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/api/workspaces` | List your workspaces, most recently updated first; 503 (never an empty list) when storage is unavailable |
| `POST` | `/api/workspaces` | `{name, description?, config?}`; 409 once you own 200 workspaces (delete one first) |
| `PUT` | `/api/workspaces/{id}` | Any of `name`, `description`, `config`; `config` is replaced wholesale, never merged |
| `DELETE` | `/api/workspaces/{id}` | |

Each user can own at most 200 workspaces. Every query is scoped to the authenticated user, so another user's id returns
404 rather than their data. A database failure returns 503 with a message that
says what failed: the list could not be loaded, or the change was not saved.
If the database could not confirm a save, the message says it may have been
saved, and the workspace list is reloaded so you can check before trying
again.

The working context has its own endpoint:

| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/api/user-settings` | `{settings, version, updated_at}`; `version` 0 and `{}` when nothing is saved yet |
| `PATCH` | `/api/user-settings` | `{changes, expected_version}`; merges the given keys. A stale `expected_version` answers 409 with `detail.current` |

## Where the code lives

| Layer | File |
| --- | --- |
| Table | `atlas/modules/chat_history/models.py` (`UserWorkspaceRecord`), migration `alembic/versions/003_add_user_workspaces.py` |
| Persistence | `atlas/modules/chat_history/workspace_repository.py` |
| REST | `atlas/routes/workspace_routes.py` |
| Gate | `AppSettings.workspaces_effective` / `user_settings_sync_effective` in `atlas/modules/config/settings.py` |
| Working context | `atlas/modules/chat_history/user_settings_repository.py`, `atlas/routes/user_settings_routes.py`, `frontend/src/hooks/useWorkingContextSync.js`, `frontend/src/utils/workingContext.js` |
| Selection snapshot/apply | `frontend/src/hooks/chat/useSelections.js` |
| CRUD hook | `frontend/src/hooks/useWorkspaces.js` |
| UI | `frontend/src/components/WorkspaceSelector.jsx` (rendered from `Header.jsx`) |
| Restore on reload | `loadSavedConversation` / `restoreWorkspace` in `frontend/src/contexts/ChatContext.jsx`; persisted in conversation metadata by `ChatService._save_conversation` (`atlas/application/chat/service.py`) |
