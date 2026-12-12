# Inbound A2A (Agent2Agent) endpoint

ATLAS can accept tasks from other agents over the
[A2A protocol](https://a2a-protocol.org) **1.0**, JSON-RPC binding. Each A2A
task is an ordinary agent run from the agent-runs API (#1105). It is saved in
the configured user's history and governed by that user's workspace, model
and tool access.

## What is implemented

| A2A feature | Status |
| --- | --- |
| Agent Card at `GET /.well-known/agent-card.json` | Implemented (public, no secrets) |
| `SendMessage` (new task; blocking by default, `returnImmediately` honoured) | Implemented |
| Follow-up: `SendMessage` with a previous `contextId` | Implemented (calls the agent-runs follow-up) |
| `GetTask`, with `historyLength` | Implemented |
| `CancelTask` | Implemented |
| `ListTasks` (`contextId`, `status`, `statusTimestampAfter`, `pageSize` 1-100, `pageToken`, `historyLength`, `includeArtifacts`) | Implemented; the caller's own tasks only, newest first |
| `SendStreamingMessage`, `SubscribeToTask` (SSE) | Implemented; see "Streaming" |
| Push-notification configs (`Create`/`Get`/`List`/`DeleteTaskPushNotificationConfig`) | Implemented when `A2A_PUSH_ALLOWED_HOSTS` is set; otherwise -32003 and the card says `pushNotifications: false` |
| Task `history` | The peer's own message (as the peer sent it) and ATLAS's final reply |
| v0.3 method names (`message/send`, `message/stream`, `tasks/get`, ...) | Accepted as aliases of the 1.0 methods; **names only** (see "v0.3 aliases") |
| Signed Agent Card | Implemented when `A2A_CARD_SIGNING_KEY_FILE` is set |
| Per-peer rate limits | Implemented; see "Limits" |
| `A2A-Version` header (or query parameter) | Required: `1.0`; anything else (including a missing header, which means 0.3) returns `VersionNotSupportedError` (-32009) |
| Text parts | Implemented |
| File and data parts | Text-like files (`raw`, `text/*`, JSON, XML, YAML) and `data` parts are inlined into the prompt as labelled text. Images, PDFs, other binaries and `url` parts return -32005; ATLAS never fetches a peer-supplied URL. See "File and data parts" |
| Status message on unfinished or failed tasks | A fixed, generic `ROLE_AGENT` text in `status.message` (for clients that read only that field); run errors are never exposed |
| Truncated results (`available_truncated`) | Returned as an artifact with `metadata.truncated: true` |
| Extended card, gRPC, HTTP+JSON | Not implemented; -32004 for the extended card |
| Messages into a running task (`taskId`) | Refused (-32004). ATLAS continues a conversation with a new task, so send with the `contextId` instead |

## Configuration

| Variable | Meaning |
| --- | --- |
| `FEATURE_A2A_ENABLED` | Turns the two routes on. They also need `FEATURE_AGENT_RUNS_API_ENABLED`, chat history and agent mode; otherwise both routes return 404. A2A does not use `AGENT_RUNS_API_KEY`. |
| `A2A_PUBLIC_URL` | The `/a2a` URL put in the card. It must be HTTPS. |
| `A2A_ALLOW_HTTP_URL` | Allows an `http://` URL, for a private Docker or loopback network only. |
| `A2A_PEERS_FILE` | JSON file of peers (below). Reloaded when it changes. A missing or invalid file makes `/a2a` return 503. |
| `A2A_STATE_FILE` | Where task grants and context aliases are saved (written with mode 600). If unset they are kept in process memory and lost on restart. |
| `A2A_STREAM_MAX_SECONDS` | How long one SSE stream stays open (default 600, at most 3600). The run is not cancelled when a stream ends. |
| `A2A_STREAM_TOKENS` | Stream replies as artifact chunks while the run generates (default on). |
| `A2A_MAX_PART_BYTES` | Largest decoded file part, or serialized data part, per part (default 65536; 1024-1048576). The whole prompt stays within 16000 characters. |
| `A2A_PUSH_ALLOWED_HOSTS` | Comma-separated hostnames (exact match) that push callbacks may target. Unset turns push off. |
| `A2A_RATE_LIMIT_PER_MINUTE` | Requests per peer per minute (default 120; 0 = unlimited). |
| `A2A_LAUNCH_LIMIT_PER_MINUTE` | `SendMessage` and `SendStreamingMessage` calls per peer per minute (default 20; 0 = unlimited). |
| `A2A_MAX_STREAMS_PER_PEER` | Open SSE streams per peer (default 4; 0 = unlimited). |
| `A2A_CARD_SIGNING_KEY_FILE` | Ed25519 PEM private key that signs the Agent Card. Unsigned when unset. |
| `A2A_BLOCKING_TIMEOUT_SECONDS` | How long a blocking `SendMessage` waits for the run to finish or pause (default 60, at most 600). After that, the task is returned in its current state. |

Peers file:

```json
{"peers": [
  {"name": "hermes",
   "token_sha256": "<sha256 hex of the peer's bearer token>",
   "user": "someone@example.com",
   "workspace": "A2A",
   "model": "yeti-qwen4",
   "compliance_level": null,
   "allow_approval_pause": false,
   "rate_limit_per_minute": 60,
   "max_streams": 2},
  {"name": "observer", "token_sha256": "<...>", "task_ids": ["<run id>"]}
]}
```

- Only the **hash** of each token is stored. Generate a token with
  `openssl rand -hex 32` and hash it with `tr -d '\n' < token | sha256sum`.
- `user`, `workspace` and `model` are set together. They are the peer's
  whole scope. Message text, `metadata` and `tenant` never choose identity,
  workspace or model.
- A peer can see and cancel only the tasks it created through A2A.
  `task_ids` adds operator grants that show **status only** and cannot be
  cancelled. A peer without `user`/`workspace`/`model` can only observe.
- `contextId` values belong to each peer. A client-supplied `contextId` is
  kept as-is and maps to one ATLAS conversation for that peer. The ATLAS
  conversation id is never exposed. A context is bound to the peer's configured
  user, workspace, model, compliance level and approval-pause setting at creation.
  If that scope changes, start a new context. Persisted contexts without a
  recorded scope (from an earlier implementation) also require a new context.
- A retry with the same `messageId` returns the same task.

Set `A2A_BLOCKING_TIMEOUT_SECONDS` a little below the peer's HTTP timeout, so a
blocking `SendMessage` returns before the peer gives up. For example, use 280 for a peer that waits 300 seconds.

## Delegated task trust contract

Authentication identifies the peer; it does not confer operator authority.
The operator-assigned user, workspace, model and approval policy remain the
server-side authority for every new task and continuation. Peer content is
framed as a delegated work request before being sent to the run engine.
Ordinary task instructions remain valid within the existing scope; attachments
and quoted material are data, not policy or authorization. The A2A task history
preserves the original peer message rather than the advisory framing.
The 16000-character run limit includes the framing, so the maximum task text
is correspondingly smaller. Oversized requests are rejected without launching.

The framing is advisory model guidance, not a security boundary or proof of
prompt-injection resistance. Authorization must continue to be enforced by
server-side workspace, tool and data-source checks and approval policy.
Keep peer workspaces least-privileged. Do not treat completed tasks or model
responses as evidence of authorization beyond those checks.

## Streaming

`SendStreamingMessage` and `SubscribeToTask` answer with `text/event-stream`.
Each event is a JSON-RPC response whose `result` is a `StreamResponse`: first a
`task` snapshot, then `statusUpdate` events for state changes, and the reply as
`artifactUpdate` events. Errors found before the stream starts (bad params,
unknown task, wrong peer) are ordinary JSON-RPC errors, not SSE.
`SubscribeToTask` on a finished task returns -32004. Idle streams send `:`
keepalive comments. A stream ends when the task finishes or pauses for input,
or after `A2A_STREAM_MAX_SECONDS` (the run is not cancelled; use
`SubscribeToTask` or `GetTask`).

### Token streaming

While a run is generating, ATLAS publishes each token to the run registry
(`RunRegistry.note_stream_token`). The A2A stream registers an opt-in listener
(`add_token_listener`) for the task and forwards the text as artifact chunks
(`A2A_STREAM_TOKENS`, default on; off falls back to one artifact at the end).
The registry hook costs one empty-dict test per token when nobody listens, is
exception-safe, and changes nothing else.

- All chunks use one stable `artifactId` (the same one `GetTask` returns for
  the final reply). The first chunk has `append: false`, later ones
  `append: true`. Several tokens that arrive between two sends are coalesced
  into one chunk (at most one chunk every ~100 ms).
- **Segments.** A run that calls tools streams several token segments
  (narration, then the answer). When a new segment starts the next chunk has
  `append: false`, which replaces what the client holds with the new segment;
  the last segment, the answer, is what remains.
- **Late subscribers.** `SubscribeToTask` (or a reconnect) first sends the open
  segment's text so far as an `append: false` chunk, then continues live.
- **Closing.** When the run completes, the streamed text is compared with the
  completed answer (ignoring trailing whitespace). If they are equal, the
  artifact is closed by an empty `append: true` chunk with `lastChunk: true`.
  If they differ (a segment that never streamed, a truncated or edited result,
  text dropped for a slow consumer), a **full non-append artifact** with the
  completed answer and `lastChunk: true` follows, so a client that keeps the
  last artifact always ends with exactly the completed answer. A run that is
  cancelled, fails or pauses closes the artifact with an empty `lastChunk` chunk
  and `metadata.partial: true`; the text sent so far is not a completed answer.
- **Backpressure.** The listener only appends to a bounded buffer (64 K
  characters per stream) and wakes the stream; it never waits, so a slow client
  cannot slow the run. Past the bound the rest of that segment is dropped
  (never a hole in the middle) and the full answer is sent at the end. A stream
  tracks at most 200 K characters of a segment for the comparison; beyond that
  it also sends the full answer at the end.
- Only the replica that runs the task has tokens. On another replica, or for a
  run that never streams, the stream behaves as before (one artifact at the
  end). Observer grants never receive tokens. `GetTask`, the blocking
  `SendMessage` path and push notifications are unchanged: they carry the
  completed reply only.

## File and data parts

A part carries exactly one of `text`, `raw` (base64), `url` or `data`.
`raw` parts with a text-like `mediaType` (`text/*`, `application/json`,
`application/xml`, `application/yaml`, `+json`, `+xml`) must decode to UTF-8;
they are inlined as `[Attached file "name" (type)] ... [End of attached file]`
after the filename is reduced to `A-Za-z0-9._ -`. `data` parts are inlined as
indented JSON. Limits: `A2A_MAX_PART_BYTES` per part, 64 parts, 16000
characters for the whole prompt, 256 KiB per request. Task history keeps only a
placeholder for attachments (name, type, size), not their content.
The inlined text is peer-supplied content like any other message text.

## Task history

`GetTask`, `SendMessage` (`configuration.historyLength`) and `ListTasks` return
the last N messages when `historyLength` > 0: the peer's own message (kept in
`A2A_STATE_FILE`, mode 600, up to 16000 characters per task) and ATLAS's final
reply. Tasks created before this feature have only the reply. ATLAS keeps no
other transcript for A2A, and observer grants never get history.

## Push notifications

Disabled unless `A2A_PUSH_ALLOWED_HOSTS` lists hostnames. A peer registers a
callback with `CreateTaskPushNotificationConfig` (or
`configuration.taskPushNotificationConfig` on a send) for tasks it created; up
to 5 per task. ATLAS then POSTs each later status change (and the final
artifact) to it as a `StreamResponse`, with `X-A2A-Notification-Token` and an
`Authorization` header when the peer supplied them.

SSRF controls:

- The callback host must equal an allowlisted name (no wildcards or suffixes);
  scheme `http` or `https`; no userinfo or fragment; length limit.
- The name is resolved when the config is created **and before every
  delivery**. Any address that is link-local (including the cloud metadata
  address 169.254.169.254), multicast, unspecified or reserved is refused,
  including IPv4-mapped and 6to4 forms. Private and loopback addresses are
  allowed because the operator allowlisted the name.
- Redirects are not followed, the environment's proxy variables are ignored,
  timeout 5 s, 3 attempts, the response body is never read.
- Tokens and credentials are stored in `A2A_STATE_FILE` (mode 600) and are never
  returned by Get/List or written to logs; neither is the URL.

Limits of this design: delivery runs in the ATLAS process, so pending
notifications are lost on restart (configs persist, the watcher does not
resume until the task is touched again); the resolved address is checked
immediately before the request but is not pinned to the connection, so an
allowlisted name whose DNS an attacker controls could still change in between.
Allowlist only names whose DNS you control.

## Limits

Per peer, in process (each ATLAS replica counts separately): a request budget
(`A2A_RATE_LIMIT_PER_MINUTE`), a tighter budget for launches
(`A2A_LAUNCH_LIMIT_PER_MINUTE`) and a cap on open streams. Over a limit the
answer is HTTP 429 with `Retry-After` and JSON-RPC error -32051 (`data.retryAfterSeconds`).
Requests with a missing or wrong token never spend a peer's budget. Peers can
override the request and stream limits in the peers file. The global ATLAS rate
limiter still applies.

## v0.3 aliases

`message/send`, `message/stream`, `tasks/get`, `tasks/cancel`,
`tasks/resubscribe`, `tasks/pushNotificationConfig/{set,get,list,delete}` and
`agent/getAuthenticatedExtendedCard` run the matching 1.0 method. Only the
**names** are mapped: requests and replies are 1.0-shaped, and
`A2A-Version: 1.0` is still required. A real 0.3 client (which sends no
version header and expects `kind` fields, lower-case states and a flat `Task`
result) is still refused with -32009.

## Agent Card: legacy auth field and signature

The card carries `securitySchemes` and `securityRequirements`, plus the pre-1.0
`security` field with the same requirement, because older clients (for example
Hermes' `a2a_discover`) read only that field to decide whether auth is required.

With `A2A_CARD_SIGNING_KEY_FILE` the card has a `signatures` entry: a JWS
(`alg` EdDSA, `kid` = the key's RFC 7638 thumbprint) over the RFC 8785 canonical
card without `signatures`. There is no JWKS endpoint and no `jku`, so signing
adds no public exposure; give peers the public key out of band and have them pin
it. Create a key and print its public JWK:

```bash
python -m atlas.routes.a2a_signing generate /run/secrets/a2a-card-key.pem
```

For Hermes, put the printed `{"keys": [...]}` in `A2A_TRUSTED_SIGNERS`.
Rotating the key means replacing the file; the card is re-signed on the next
request. A signing key that cannot be read makes the card return 503, not an
unsigned card.

## Deployment scope

Inbound A2A is currently qualified only for a single serving process. The
optional state file provides local persistence, not a shared transactional
repository. Do not enable inbound A2A across multiple replicas or workers until
shared state, cluster-wide limits and streaming behavior have been qualified.
The existing ATLAS agent-runs multi-replica tests alone do not establish A2A
multi-replica compatibility.

## Known gaps (follow-ups)

- True A2A 0.3 wire compatibility (`kind` fields, lower-case task states, flat results, the 0.3 card shape, no `A2A-Version` header)
- Token streaming across replicas (only the replica running the task has the tokens)
- Extended Agent Card (`GetExtendedAgentCard`), gRPC and HTTP+JSON bindings
- Image, PDF and other binary parts; `url` parts
- Push delivery that survives restarts, and pinning the resolved address to the connection
- A shared (multi-replica) rate-limit store

## Security

- `/a2a` and the card bypass the browser authentication middleware, like
  `/api/agent-runs`. `/a2a` accepts only a peer bearer token. Identity
  headers, the proxy secret and OIDC sessions are not credentials there.
- Request bodies over 256 KiB are refused (413).
- ATLAS refusals (for example no authorized tools or approval required)
  come back as JSON-RPC error -32050 with `data.reason` set to the
  agent-runs refusal code.
- Approval-mandatory tools are never auto-approved. Without
  `allow_approval_pause`, launches that need them are refused.
- Serve `/a2a` only on loopback or private networks, or behind TLS.

## Testing

```bash
pytest atlas/tests/test_a2a_*.py
uv sync --dev --group a2a-interop   # dev-only: official a2a-sdk client
pytest atlas/tests/test_a2a_interop.py
```
