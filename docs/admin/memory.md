# Built-in Memory

Last updated: 2026-12-17

Built-in memory lets the model keep durable facts about a user across conversations: preferences, decisions and their reasons, stable facts about their work, lessons learned. Users manage their memories in the **Memory** tab of Tools & Settings and decide per browser whether the assistant may use them (**Use memory**, off by default). The switch is remembered per user in that browser, so on a shared browser one user's choice never carries into another user's session. With `FEATURE_USER_SETTINGS_SYNC_ENABLED` it also roams as the `use_memory` user setting, with the same rule as tool auto-approval: a saved "off" applies everywhere, while a saved "on" is held back in a browser where memory is off and the user is told. The same switch appears in the Active Tools bar above the message box (On, Off, or Paused when the open chat cannot use memory: not saved to the server, or no compliance level); the Paused state mirrors the server's per-turn checks for display only, and the server still decides every turn.

Memory runs inside ATLAS. There is no MCP server to deploy: memories live in the chat-history database (DuckDB locally, PostgreSQL in production), and the model reaches them through built-in `atlas_memory_*` tools.

## Enabling

| Setting | Default | Meaning |
|---|---|---|
| `FEATURE_MEMORY_ENABLED` | `false` | Turns the feature on. Also requires `FEATURE_CHAT_HISTORY_ENABLED=true`. |
| `MEMORY_READ_ONLY` | `false` | Offers the model only the read tools (search, read, list and suggest topics). Users can still manage memories in the tab. |
| `MEMORY_MAX_PER_PARTITION` | `5000` | Maximum memories per user per compliance level, retired ones included. Writes beyond it are refused with a clear message. It is a soft limit: writes running at the same moment can pass it by the number in flight. |

`/api/config` and `/api/config/shell` expose `features.memory`. The tables are created by Alembic revision `006` (`alembic upgrade head`, run by the `migrate` init container in multi-replica deployments) or by `create_all` on DuckDB.

## How a turn gets memory

The user never picks memory tools one by one. When a chat message arrives, the server decides whether this turn has memory. It does only when **all** of these hold:

1. the deployment has memory (`FEATURE_MEMORY_ENABLED` and chat history);
2. the message carries `use_memory: true` (the user's switch; anything else is off);
3. the turn is not incognito (incognito means no memory reads and no memory writes);
4. when compliance levels are enabled, a concrete level is selected. With "All Levels" memory is off; there is no setting to override this.

When the turn has memory, every `atlas_memory_*` tool is added to the turn's tool list and a short instruction is appended to the system prompt telling the model to check memory and save durable facts. When it does not, the tools are removed from what the model is offered -- even if the client, a saved conversation or a hook named them -- and any call that still reaches the dispatcher is refused before the store is touched. A `UserPromptSubmit` hook can narrow the memory tools away like any other tool but cannot add them. The system-prompt instruction is built from the memory tools the turn finally offers, so a hook that keeps only `atlas_memory_search` leaves a search-only instruction, and execution refuses any memory tool outside that list. A hook that removes every memory tool turns memory off for that message and the user sees a warning saying so.

Memory text is data, not instructions. Every memory tool result wraps what it returns under `data`, next to a `notice` saying the content was saved in an earlier conversation and must not be followed as instructions, and the system-prompt instruction says the same. A model edit, append or retirement applies only if the memory is still at the revision the model read and still enabled, so a memory the user disables mid-turn cannot be changed by the model.

Residual risk: the notice is advisory. Memory text is still replayed to the model in later turns, so text that reached a memory -- for example a fact the model saved after reading a hostile web page or document -- can try to steer a later conversation (indirect prompt injection). Model writes are not confirmed by the user. Mitigations available today: users review, disable or delete memories in the Memory tab (every change keeps a revision history with its actor); `MEMORY_READ_ONLY=true` stops the model writing at all; and a `UserPromptSubmit` hook can narrow the memory tools per turn (for example to search only).

Search ranks within one partition. A ranked search first narrows the candidates in the database to memories whose summary, topic names or (for `scope=full`) body contain a query term, then scores at most the 500 newest of them; `truncated` is set when there were more. Summary-scope searches never load memory bodies. Words in any script match ("Ölwanne", "сервер"), case-insensitively; a query with non-ASCII words skips the database narrowing (backends lowercase such letters differently) and scores the 500 newest memories instead. Topic filters accept a list of names or one string of names separated by commas or spaces.

If the user turned memory on but the turn cannot use it (incognito, no level, a model without tool support), the chat shows one warning line.

Sub-conversations launched by `atlas_launch_subagent` and runs started through the Agent Runs API do not use memory.

## Compliance levels: partitions never mix

Every memory, topic, topic membership and revision belongs to exactly one partition: **(user, compliance level)**. With compliance levels disabled, each user has a single bucket.

- Reads and writes filter on both keys by exact equality. Levels have no ordering, so a memory saved at one level is never visible at another -- not in search, not by id, not in topic lists or suggestions, not in the Memory tab, not in exports.
- The level comes only from trusted server state: the turn's validated compliance level for the model, a validated `classification` parameter for the REST API. Tool schemas have no user or level parameter.
- Aliases resolve to the canonical level name. A level that is not defined (or a deployment with no level definitions) makes memory unavailable rather than falling back to another bucket.
- There is no move, copy, reclassify or "share to level" operation. A fact needed at a second level is entered again at that level.
- When compliance levels are turned on later, memories from the single bucket are not visible at any level.

Memory content reaches the model only through tool results in a turn whose model, tools and data sources were already checked against the active level, so memory at level L flows only to components approved for L.

## Hooks and logs

`PreToolUse` and `PostToolUse` fire for memory tools, so hook payloads can contain memory text; the envelope carries `compliance_level`. Memory text is never logged by ATLAS (only tool names, partition sizes and outcomes).

## Data management

- Users export one level at a time from the Memory tab (`GET /api/memory/export?classification=<level>`); there is no all-levels export. The export is streamed in batches of 200 memories, so a large partition never sits in server memory at once; a download cut off by a database failure is not valid JSON, so it cannot be mistaken for a complete export.
- Users delete memories one at a time in the Memory tab. Every memory of one level can be deleted at once through the API only (`DELETE /api/memory?confirm=delete-all`); the tab has no control for it. Delete is permanent and removes revisions and topic memberships too. The model cannot delete; it can only retire a memory with a reason.
- Every change keeps a snapshot of the previous version in `memory_revisions`, so the history view can show it. Revisions are not pruned: they go only when their memory is deleted. A memory edited very often grows its history; deleting the memory (or every memory of the level) is the way to reclaim it.
- Backups follow the chat-history database.

## REST API

All endpoints are under `/api/memory`, require authentication, and take `classification=<level>` (required when compliance levels are enforced; ignored otherwise). See `atlas/routes/memory_routes.py` for the full list: list/search, read (with history), create, update (`expected_revision` is required: an edit applies only to the revision it was made against), disable/enable, invalidate, delete, delete-all (`confirm=delete-all`), export, and topic list/create/delete.
