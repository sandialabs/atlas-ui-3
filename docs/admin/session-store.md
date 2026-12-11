# Session Store Configuration

Last updated: 2026-12-09

## Overview

Atlas keeps a session for every chat WebSocket: the in-memory conversation
history the next turn is built from, the file map (attachments and tool
artifacts), the conversation, workspace and data-classification bindings, and
the incognito state. The session repository that holds them is selected at
startup by `SESSION_REPOSITORY_TYPE`:

| Value | Scope | Use for |
|-------|-------|---------|
| `memory` (default) | One process | Development and single-instance deployments |
| `redis` | Shared by every replica | Multi-replica deployments (issue #1091) |

Conversations themselves are always stored by
[chat history](chat-history.md) (DuckDB or PostgreSQL). The session store is a
cache of live state on top of that record, not a second record: losing it
loses only state a reconnecting client rebuilds from the database. The
exception is a run still executing: its turn is written only when it ends, and
losing Redis for longer than the run lease (default 30 s, `RUN_LEASE_SECONDS`) cancels it (see
[Outages](#outages)).

## Process-local store (`memory`)

The default keeps sessions in a dictionary inside the API process. A client
that reconnects to the same process resumes its session; a client that lands
on another replica starts a new one and its next turn reloads the conversation
from chat history. Multi-replica deployments on this store need sticky
sessions so a user's sockets reach the same process.

## Shared store (`redis`)

```bash
SESSION_REPOSITORY_TYPE=redis
REDIS_URL=rediss://atlas:${REDIS_PASSWORD}@redis.internal:6380/0
REDIS_KEY_PREFIX=atlas-prod
```

| Variable | Default | Meaning |
|----------|---------|---------|
| `REDIS_URL` | (none; required) | `redis://`, `rediss://` (TLS) or `unix://`. Credentials go in the URL; logs and `/api/health` print it with the password masked. |
| `REDIS_KEY_PREFIX` | `atlas` | Namespace for every key. Give each deployment sharing a Redis server its own prefix. |
| `REDIS_MAX_CONNECTIONS` | `20` | Connections each process may hold. The pool blocks rather than growing past it. |
| `REDIS_POOL_TIMEOUT` | `5` | Seconds a command waits for a free pooled connection before failing. |
| `REDIS_SOCKET_TIMEOUT` | `5` | Seconds to wait for a reply. |
| `REDIS_CONNECT_TIMEOUT` | `5` | Seconds to wait when opening a connection. |
| `REDIS_HEALTH_CHECK_INTERVAL` | `30` | Seconds between liveness checks on an idle pooled connection (`0` disables). |
| `REDIS_TLS_CA_CERTS` | (none) | CA bundle that signs the server certificate, for `rediss://`. |
| `SESSION_TTL_SECONDS` | `86400` | A stored session expires this long after its last write. |

Each API process opens one bounded pool, shared by every Redis-backed feature.
The deployment's Redis connection budget is:

```
replicas x uvicorn workers per replica x REDIS_MAX_CONNECTIONS
```

Keep it below the server's `maxclients` with room for administration.

### Startup and shutdown

Startup pings Redis before the app takes traffic. If it is unreachable the
process exits with `STARTUP FAILED: Redis at ... is unreachable`; it never
falls back to the process-local store, because a replica serving sessions
other replicas cannot see would bring back the problem the setting removes.
A missing or malformed `REDIS_URL` fails the same way. Shutdown closes the
pool.

### What is stored

One hash per session, `<prefix>:session:<session id>`, with two fields:
`data` (the session as JSON) and `version`. Every write refreshes the key's
TTL.

Only serializable session data is written: identity and owner, history,
and JSON-shaped context entries. Process-local runtime handles (a turn's
citation register, task or channel objects) are left out; any context entry
that cannot be expressed as JSON is dropped from the stored copy with a
warning naming the key. **Messages sent while incognito are never
stored**: incognito promises the conversation is not stored. While a session
is incognito only its context (the incognito flag and bindings) is written,
and a resumed incognito session continues with an empty history, as a
reconnect always did. After the user opts back in, the stored history is
what chat history itself would save: the messages after the leading
incognito prefix. (As with chat history, incognito turns taken in the middle
of an already-saved conversation are part of that history once the user
turns incognito off again.)

### OIDC login sessions

With the shared store configured, [OIDC login](oidc-authentication.md)
sessions are kept in the same Redis (`OIDC_SESSION_STORE=auto`, issue #1292),
under `<prefix>:oidc:`. They are separate from chat sessions: a login session
holds the user's identity and IdP tokens, is encrypted (Fernet, key derived
from `OIDC_SESSION_SECRET` or set with `OIDC_SESSION_ENCRYPTION_KEY`), and is
named by an HMAC of the session id, so no token, cookie value or user email is
readable in Redis. Keys:

| Key | Holds | Expires |
|-----|-------|---------|
| `<prefix>:oidc:session:<hmac>` | encrypted session, version, owner (HMAC) and a refresh-capable flag | `OIDC_SESSION_MAX_AGE_SECONDS` |
| `<prefix>:oidc:user:<hmac>` | the user's session names, by creation time (at most 25) | with the newest session |
| `<prefix>:oidc:refresh-lock:<hmac>` | the replica refreshing the access token | about 55 s |
| `<prefix>:oidc:refresh-cooldown:<hmac>` | pause after a failed refresh | 10 s |
| `<prefix>:oidc:revoked:<hmac>` | random generation replaced by each logout of the user | 7 days, or `OIDC_SESSION_MAX_AGE_SECONDS` if longer |

Unlike chat sessions, login sessions are fail-closed: while Redis is
unreachable a request with a login cookie gets `503` and is not authenticated
(see [Outages](#outages)). Flushing Redis signs every OIDC user out.

### Concurrent updates

Each write carries the version the copy was read at and is applied in a Redis
transaction (`WATCH`/`MULTI`) only if the stored version still matches.
A stale copy is refused (`SessionConflictError`, logged and counted as
`session_conflicts`) instead of replacing newer state. Writes from one process
to one session are serialized, so a process never conflicts with itself.
Recreating a session under its id (New Chat, conversation restore) is refused
when the stored record names a different connection as its owner, so a
superseded connection cannot take the session back. The process-local store
applies the same owner rule, and refuses a write through an object the
session has been replaced with since.

Inside a process the chat pipeline mutates the session object it was handed.
The repository returns the same object for sessions that are live on that
replica (created there, or resumed there by a reconnecting client, and still
active) and reads other sessions from Redis. Writing a copy of a session that
is live elsewhere does not make it live locally, so a replica does not
accumulate other replicas' sessions. `ChatService` passes its session object to the
orchestrator explicitly, so a turn never depends on two lookups returning the
same object.

Sessions are written at turn boundaries: after every turn (completed,
stopped, or failed in the model call), after attaching a file, after
restoring a conversation, on New Chat, after a tracked run hands its files
back, and when the socket closes.

### Reconnecting to another replica

The browser remembers the session id the server sends in a
`connection_session` frame and names it when its socket reconnects
(`/ws?resume_session=<id>`). The replica that receives the reconnect, any
replica, resumes the session when:

- it exists in the store,
- it belongs to the authenticated user (another user's id is refused and
  logged),
- it is a connection's session, not a tracked run's, and
- its previous connection has finished tearing down (the session is marked
  inactive). A session still held by a live connection, or by one whose turn
  is still unwinding, is not taken over: the reconnect starts fresh instead
  of racing it. A replica that crashes without tearing down leaves its
  sessions held until `SESSION_TTL_SECONDS` expires them; reconnects from
  those users start fresh and reload their conversations from chat history.

The new connection works on a detached copy of the session, so a turn of the
old connection that is still finishing cannot reach it.

A resumed session still names the conversation its previous connection was in,
but the client may have started a new chat while it was disconnected, so that
its `reset_session` frame never arrived. To keep the next message out of the
old conversation, the resume decides once, before the session is adopted: if
the conversation store may hold the carried conversation, the session is
rebound to a fresh conversation id with an empty history (its restore marker,
lineage, classification binding and save floor go with it).

The wire contract for `chat` frames after a resume follows from that:

- A frame that names no `conversation_id` runs in the fresh conversation, so
  it can never run in, or be saved over, the old one.
- A frame that names the old conversation continues it, hydrated from the
  store as before. A client that continues a saved conversation after a
  reconnect must therefore send its `conversation_id` on every chat frame.
- "May hold" fails closed: a record of any owner, a store that cannot be
  reached, and a store that cannot answer ownership questions all count as
  stored. Only "no conversation store" or "the store has no such record" (a New
  Chat that was never saved, with files already attached) leaves the session as
  it was.
- The store lookup waits at most 5 seconds, then the conversation counts as
  stored. Each server process runs at most 4 lookups at a time on a thread
  pool of their own; further lookups queue, and one still queued when its 5
  seconds are over does not query the store. At most 64 lookups are running
  or queued per process: a resume past that is not queued and counts the
  conversation as stored right away. A lookup that outlives its wait keeps its
  thread, and the pooled database connection it may hold, until the store
  call returns. A database that hangs while clients reconnect therefore parks
  at most 4 lookup threads per process, and those lookups no longer take
  threads from the pool the rest of the process uses for `asyncio.to_thread`
  work. While all 4 are parked, later resumes on that process wait the 5
  seconds, or none once 64 are running or queued, and count the conversation as
  stored.
- An off-record (incognito) session is guarded the same way. The shared store
  never holds its messages, so it resumes with an empty history already.
- The decision is part of the adopted snapshot. There is no per-frame state, so
  a frame refused for any reason (run limit, upload size, store outage) leaves
  the session bound to the fresh conversation; a connection that is not a
  resume never consults the conversation store.

Resuming stamps the new connection as the session's owner and writes it, so
the old connection's late teardown leaves it alone, and its stale copy can no
longer overwrite it.

With chat history enabled, the resumed session takes its context (files,
bindings, workspace, incognito state) from the snapshot but its messages from
the database: the snapshot's messages are dropped, and the next turn reloads
the conversation from chat history. The snapshot can trail the database --
the old connection may still have been committing an interrupted turn when
the client reconnected -- and the database is the record. Without chat
history the snapshot's messages are kept, since there is nothing else to
resume from. The resumed turn is still subject to the conversation's
recorded data classification, which travels with the session. Anything that
fails (unknown id, refused, store unreachable, lost write race) starts a fresh
session, which reloads the conversation from chat history on its next turn.

A page reload starts a new UI and a new session; only reconnects within a
page resume.

#### Navigation frames while disconnected

The browser holds one `reset_session` or `restore_conversation` frame that it
could not send (socket closed, connecting, or open but unwritable) and sends it
first on the next open, before any other frame. The frame carries a
`request_id`; the server copies it onto the reply (`session_reset`,
`conversation_restored`, or an `error` when the restore is refused), and the
browser drops the frame only when that reply arrives. A frame that is written
but not answered within 10 seconds, or held for more than 2 minutes (a restore
carries the transcript), is dropped and the user is told the server session may
not match the screen. The 2-minute limit restarts each time the frame is
written to a socket, with a hard cap of 8 minutes since it was first held. A
matching reply that arrives after the browser gave up still counts as
confirmation. Replies without a `request_id` (an older server) are matched by
type and conversation id, both while waiting and after the browser gave up.

While a navigation frame is unconfirmed, and after one was refused or timed
out, expired or was discarded by a 1008 close, the browser refuses `chat`
frames and tells the user, because a message
would run in whichever conversation the server session is still in. A new
navigation that the server confirms lifts this.

A replayed `reset_session` or `restore_conversation` simply runs again through
the normal handler, with all its checks. That is safe because the browser sends
no chat frame while a navigation is unconfirmed. A reply whose session write
the store refused (an outage, or a newer copy from another connection) is an
`error` frame, not a success, so the browser keeps chat blocked.

When the login session ends (a `session_ended` frame or close code 4401) the
held frame is discarded, new navigation frames are refused until the user signs
in again, and the next connection starts a new server session instead of
resuming the old one. A 1008 close (proxy secret, origin or authentication
problem) discards the held frame, tells the user, and keeps chat blocked until
they navigate again, but does not mark the session ended: navigation is still
accepted and the session id is kept.

### Outages

| Situation | Behavior |
|-----------|----------|
| Redis down at startup | Startup fails. |
| Redis down, session live on this replica | Turns already running continue from the local copy; each session write fails, is logged at ERROR and counted. The conversation is still saved to chat history. A session whose socket closes during the outage is dropped from memory. |
| Redis down, new turn or run | **Refused (fail closed).** Run admission needs Redis to enforce `MAX_CONCURRENT_RUNS_PER_USER` and one run per conversation across replicas, so it is not attempted: WebSocket turns get an `error` frame with `error_type: run_coordination_unavailable`, the agent-runs API and `atlas_launch_subagent` get HTTP 503 `unavailable`. Retry once Redis is back. See [run coordination](../developer/run-coordination.md). |
| Redis down longer than the run lease (default 30 s, `RUN_LEASE_SECONDS`), run still executing | **The run is cancelled and its unsaved turn is lost.** A run whose lease lapses without proof of ownership is fenced, because nothing can show that no other replica took it over. It stops at its next tool call or write, or when Redis returns and refuses its claim, and its partial turn is not written to chat history (a save replaces the stored message set). The user sees the conversation go idle with a notice that the response was interrupted and not saved, and sends the message again; in the history list the run shows as Interrupted. Tool calls that finished stay in the run's execution record, and no tool is retried. A first-turn conversation that was never saved is gone. The log has `Run ... lost its claim` and `Not saving the turn of a run that lost its claim`. |
| Redis failover that loses recent writes, flush, or an evicting `maxmemory-policy` | The same cancellation, with no outage at all: a run whose claim record is missing or expired is refused at its next renewal and fenced. Set `maxmemory-policy noeviction` (the default when `maxmemory` is unset), and treat a promotion that can lose acknowledged writes as an outage for every run in flight. |
| Redis down, session not on this replica | Reads raise `SessionStoreUnavailableError`; a reconnect starts a fresh session and the next turn rebuilds context from chat history. |
| Redis restarted or flushed | Stored sessions are gone; live replicas re-store their sessions on the next write. Reconnects start fresh. |
| Redis down, request with an OIDC login cookie | **Refused (fail closed)** with `503` and `Retry-After`; WebSockets close with 1013. The browser is not sent to sign in and its cookie is kept, so the login works again when Redis returns. New logins cannot be completed (`oidc_error=session_store_unavailable`). |
| Session idle past the TTL | Expired; a replica still holding it live re-stores it on the next write. |

Nothing falls back to a process-local store, and no write silently replaces
newer state.

### Observability

`GET /api/health` is unauthenticated, so with the shared store configured it
adds only a `session_store` block with `backend`, `status` and `latency_ms`.
An unreachable store reports `"status": "degraded"` with HTTP 200, so a load
balancer does not pull every replica during a Redis outage; alert on the
field instead.

`GET /admin/session-store` (admin group) returns the detail for the replica
that answers: the masked URL, key prefix, pool size, command error count and
last error type, `session_conflicts`, `session_expired_while_live`,
`session_decode_errors`, and the number of sessions live on that replica.
Store errors and refused writes are also logged (ERROR and WARNING).

### Kubernetes notes

- Run Redis as a managed service or a StatefulSet with persistence matching
  how much a Redis restart may cost. Losing session state costs only
  resumable state, but an outage longer than the run lease (default 30 s, `RUN_LEASE_SECONDS`) also cancels
  every in-flight run and discards its unsaved turn (see [Outages](#outages)).
  Set `maxmemory-policy noeviction`: evicting a run's claim record fences the
  run. Use `rediss://` across untrusted networks.
- Redis must be one logical primary (optionally with replicas or Sentinel).
  The run-coordination scripts touch several keys at once, so Redis Cluster is
  not supported. A failover that loses the last acknowledged writes has the
  same effect on in-flight runs as an outage (see [Outages](#outages)).
- Set `REDIS_KEY_PREFIX` per environment if environments share a Redis.
- Size `REDIS_MAX_CONNECTIONS` from the budget formula above.
- Rolling deploys: a replica that is stopping closes its sockets; clients
  reconnect to a remaining replica and resume. Runs are not drained: every run
  in flight on a replaced pod is recorded as failed (`end_reason:
  replica_shutdown`) and its unsaved turn is lost, so a rollout interrupts the
  runs on each pod it replaces. uvicorn is started without
  `timeout_graceful_shutdown`, so a connection that stays open can hold the
  shutdown until the platform's grace period ends and the process is killed.
- A complete staging overlay (three replicas, probes, migrations, validation
  of cross-replica resume) is in `deploy/kubernetes/`; see
  [Multi-Replica Staging on Kubernetes/OpenShift](kubernetes-staging.md).

## Limits of the shared store

The shared store moves **session state**. It does not move live work:

- **Tracked agent runs** (parallel conversation runs) execute on one replica,
  but other replicas can work with them. The per-user run cap and one run per
  conversation hold cluster-wide, every replica reads a run's status, and
  stop, steer, tool approval and the auto-approve switch sent to any replica
  are routed to the replica that owns the run (see
  [Parallel Conversation Runs](parallel-conversation-runs.md) and
  [run coordination](../developer/run-coordination.md)). No sticky sessions
  are needed for these. What stays on the owning replica: the transcript of a
  run that has not yet been saved (opening that conversation on another
  replica shows it as running, with the tool rows so far but no streamed text,
  and loads the saved turn when the run ends), the Agent Runs
  API follow-up and listing endpoints, the `atlas_get_subagent_result` and
  `atlas_get_subagent_runs` tools, and MCP elicitation prompts.
- **An in-flight plain turn** (one that runs on the connection's own session,
  not a background run) is cancelled when its socket closes, and its
  completed work committed, as before; the resumed session carries the
  committed state.
- **MCP client sessions** in the backend are per process; a resumed session
  opens new ones on the replica it lands on.
- **`MCP_STATE_BACKEND=redis`** is a separate, older setting for the
  FastMCP server-side state of bundled MCP servers (`MCP_REDIS_URL`). It does
  not share Atlas sessions, and `SESSION_REPOSITORY_TYPE=redis` does not
  configure it. Pointing both at one Redis is fine; keep them on separate
  database numbers or rely on the `REDIS_KEY_PREFIX` namespace.

## Adding another store

A further implementation registers in
`atlas.infrastructure.sessions.factory.create_session_repository` and must
satisfy the `SessionRepository` protocol in `atlas.interfaces.sessions`
(`get`, `create`, `update`, `delete`, `exists`). An unknown type fails at
startup rather than falling back to the in-memory store. A shared store must
handle `update` of a stale copy (refuse it or merge it), refuse `create` over
a record another connection owns, and must not return process-local objects
from another process.

Three optional methods are used when present, and a store that resumes
sessions across processes should provide them:

- `adopt(session)`: write a resumed session and serve that object to later
  lookups in this process (without it, resume falls back to `update`).
- `discard_local(session_id)`: forget a local working copy when the final
  write failed.
- `stats()`: extra fields for `/admin/session-store`.

## Related

- [Chat History Persistence](chat-history.md) - The durable conversation
  record and the PostgreSQL connection budget.
- [Issue #1091](https://github.com/sandialabs/atlas-ui-3/issues/1091) -
  Multi-replica readiness.
- [Issue #760](https://github.com/sandialabs/atlas-ui-3/issues/760) - Client
  disconnect cancels and discards the in-flight turn.
