# OIDC Login, Confidential-Client Authentication, and Delegated Credentials

Last updated: 2026-12-15

Atlas can authenticate users itself as an OpenID Connect relying party, instead
of trusting an identity header set by a reverse proxy. This is an **opt-in
alternative** to the existing trusted-header mode described in
[Authentication & Authorization](authentication.md) -- that mode is unchanged
and remains the default.

The feature is three related capabilities, each independently switchable:

1. **OIDC login** -- Authorization Code flow with PKCE.
2. **Confidential-client authentication** -- Atlas authenticates *itself* to the
   IdP with a client secret or, preferably, a private key assertion.
3. **Delegated downstream authorization** -- RFC 8693 token exchange or
   Microsoft Entra ID On-Behalf-Of, so downstream services (including MCP
   servers) receive a short-lived, audience-specific token rather than the
   user's own.

## Deployment shapes

Atlas supports two parallel deployment models, and this feature adds the second:

| | Trusted-header mode (existing) | OIDC mode (new) |
| --- | --- | --- |
| Who terminates login | Reverse proxy (nginx, ALB) | Atlas |
| How Atlas learns the user | `X-User-Email` header or ALB JWT | Atlas's own session cookie |
| Reverse proxy required | Yes | No (works with or without nginx) |
| Selected by | Default | `FEATURE_OIDC_AUTH_ENABLED=true` |

The two coexist. With OIDC enabled, a request carrying a live Atlas session
authenticates on that basis; anything without one still falls through to the
header path, so a mixed rollout does not break existing traffic.

### OIDC-only mode

That fall-through means a request with no OIDC session can still authenticate
by presenting the identity header (plus the proxy secret, when
`FEATURE_PROXY_SECRET_ENABLED` is on). Once the rollout is done, turn header
auth off so OIDC is the only way in:

```bash
FEATURE_OIDC_AUTH_ENABLED=true
FEATURE_HEADER_AUTH_ENABLED=false
```

With header auth disabled Atlas never reads `AUTH_USER_HEADER`, on HTTP or on
the `/ws` handshake -- not with a valid proxy secret, and not in debug mode
(the `test@test.com` and `?user=` fallbacks are off too). A request without a
live OIDC session gets:

| Request | Response |
| --- | --- |
| API call (`/api/...`) | `401` |
| Browser navigation | `302` to `/auth/oidc/login?next=<path>` |
| WebSocket `/ws` | Handshake rejected before it is accepted (HTTP `403`; browsers report close code `1006`) |

Signed file-download links (`/mcp/files/download/...` and
`/api/files/download/...` with a capability `token`) keep working, because
they authenticate with the token rather than with a header. The proxy secret
(`FEATURE_PROXY_SECRET_ENABLED` / `PROXY_SECRET`) is not checked in this mode:
it only exists to make the identity header trustworthy, so an OIDC-only
deployment needs no reverse proxy and no `PROXY_SECRET`.

Atlas refuses to start when no login mode is left: with
`FEATURE_HEADER_AUTH_ENABLED=false` and `FEATURE_OIDC_AUTH_ENABLED=false`, or
with header auth disabled and OIDC disabled at startup for missing
configuration (see below). The startup error names which case applies.

## Login flow

```
Browser -> Atlas /auth/oidc/login -> IdP (Authorization Code + PKCE)
        -> Atlas /auth/oidc/callback -> Atlas session
```

PKCE (S256) is always used, even though Atlas is a confidential client: it
protects the authorization code independently of client authentication, and
OAuth 2.1 requires it for the code grant. The `state` parameter carries CSRF
protection and the `nonce` binds the ID token to this browser's request; both
are single-use and cleared before the code is redeemed.

**Token material never reaches the browser.** The HMAC-SHA256-signed cookie holds
only an opaque session id; access tokens, refresh tokens, and validated ID token
claims live in a server-side store inside the Atlas credential boundary. Agents
and MCP servers never see them.

### Routes

| Route | Purpose |
| --- | --- |
| `GET /auth/oidc/login` | Start the flow. Optional `?next=/path` returns the user to a same-site path afterwards. |
| `GET /auth/oidc/callback` | Complete the flow and establish the session. |
| `GET /auth/oidc/logout` | A *Sign out?* confirmation page. Changes nothing. |
| `POST /auth/oidc/logout` | Drop the Atlas session, and the IdP session where the provider advertises `end_session_endpoint`. Requires the session's CSRF token (form field `csrf_token`, or header `X-CSRF-Token`). |
| `GET /api/auth/oidc/status` | Whether OIDC is enabled and whether this browser is logged in, plus `logout_csrf_token` for a same-origin script that signs out. Never returns token material. |
| `DELETE /api/auth/oidc/delegated-tokens` | Discard the current user's cached delegated credentials. |

### Configuration

```bash
FEATURE_OIDC_AUTH_ENABLED=true
OIDC_ISSUER=https://idp.example.gov/realms/atlas
OIDC_CLIENT_ID=atlas
OIDC_REDIRECT_URI=https://atlas.example.gov/auth/oidc/callback
OIDC_SESSION_SECRET=<python -c "import secrets; print(secrets.token_urlsafe(32))">
OIDC_SCOPES="openid profile email"
OIDC_USERNAME_CLAIM=email          # falls back to preferred_username, then sub
OIDC_SESSION_MAX_AGE_SECONDS=28800
OIDC_COOKIE_SECURE=                # auto: on when OIDC_REDIRECT_URI is https
```

Endpoints are discovered from `<OIDC_ISSUER>/.well-known/openid-configuration`
and cached for an hour. The document's own `issuer` claim must match the
configured issuer, so a redirect on the discovery URL cannot substitute another
provider's endpoints.

`OIDC_ISSUER` must be an absolute `https://` URL. For local development only,
`http://` is also accepted on `localhost`, loopback addresses (`127.0.0.0/8`,
`::1`), and RFC 6761 `*.localhost` names (for example `http://keycloak.localhost`
behind a local ingress); Atlas logs a warning at login when it is used. The
check is on the name, not on the address it resolves to.

The endpoints the discovery document advertises (`authorization_endpoint`,
`token_endpoint`, `jwks_uri`, `userinfo_endpoint`, `end_session_endpoint`) are
held to the same rule: under an `https://` issuer every one of them must be
`https://`, and `http://` endpoints are accepted only under an `http://`
loopback issuer and only on loopback hosts. A provider that advertises a
plaintext endpoint behind an `https://` issuer (usually a reverse proxy that
does not forward `X-Forwarded-Proto`) is refused, because the token request
carries the client secret; fix the provider's frontend URL rather than the
issuer. The rule applies wherever Atlas reads the discovery document -- login,
access-token refresh, logout, and delegated credentials when
`OIDC_DELEGATION_TOKEN_ENDPOINT` is unset. After upgrading against such a
provider, new logins are refused; existing Atlas sessions stay valid until
`OIDC_SESSION_MAX_AGE_SECONDS`, but their access tokens can no longer be
refreshed, so delegated MCP credentials stop once the current access token
expires, and logout skips the IdP sign-out. Each case logs the discovery error
naming the field and host. A malformed or rejected issuer or endpoint makes login fail with
`oidc_error=discovery_failed`, and the server log names the field, the host,
and the reason.

Atlas refuses to enable OIDC login without `OIDC_SESSION_SECRET`, `OIDC_ISSUER`,
and `OIDC_CLIENT_ID`; it logs the reason at startup and falls back to
header-based auth rather than starting a half-configured login flow. In
OIDC-only mode (`FEATURE_HEADER_AUTH_ENABLED=false`) there is nothing to fall
back to, so startup fails instead.

### Running more than one replica

Each login is a server-side session: the browser's cookie holds only an opaque
session id, signed with `OIDC_SESSION_SECRET`. Where that session lives decides
whether more than one Atlas replica can serve it (issue #1292):

```bash
SESSION_REPOSITORY_TYPE=redis      # the shared Redis pool (see session-store.md)
REDIS_URL=rediss://user:pass@redis.example.gov:6380/0
OIDC_SESSION_STORE=auto            # auto | redis | memory
OIDC_SESSION_ENCRYPTION_KEY=       # optional; see "Encryption" below
```

| `OIDC_SESSION_STORE` | Behavior |
| --- | --- |
| `auto` (default) | Shared through Redis when `SESSION_REPOSITORY_TYPE=redis`, otherwise in-process. |
| `redis` | Shared through Redis. Startup fails if the Redis pool is not configured, so a deployment that needs shared sessions can never boot into per-replica ones. |
| `memory` | In-process. Correct for exactly one replica (and one uvicorn worker); a restart signs every user in again silently. |

Requirements for a multi-replica deployment:

- **Shared store.** `SESSION_REPOSITORY_TYPE=redis` and `REDIS_URL` on every
  replica, with `OIDC_SESSION_STORE` left at `auto` or set to `redis`.
- **Identical secrets.** `OIDC_SESSION_SECRET` (and
  `OIDC_SESSION_ENCRYPTION_KEY`, if set) must be byte-for-byte the same on every
  replica: the secret verifies the cookie and names the stored sessions, the key
  decrypts them. Distribute them from one Secret.
- **One public callback.** `OIDC_REDIRECT_URI` is the load balancer's URL, the
  same on every replica, and registered once at the IdP. The callback may land
  on any replica; it does not have to be the one that started the login.
- **No sticky sessions.** Not required, and not relied upon: login, callback,
  API calls, WebSocket handshakes and logout may each reach a different
  replica.

What is shared, and how:

- **Sessions.** Every replica can authenticate every session. Restarting or
  replacing a replica signs nobody out. Sessions expire in Redis at
  `OIDC_SESSION_MAX_AGE_SECONDS`, and one user holds at most 25 live sessions
  (a newer login ends the oldest), so repeated logins cannot grow Redis
  without bound.
- **Refresh.** One replica at a time refreshes a session's access token, under
  a lock held in Redis. Others keep using the still-valid token or wait briefly
  for the new one, so a provider that rotates refresh tokens never sees the
  same refresh token twice. Updates are compare-and-set, and an `invalid_grant`
  for a refresh token that another replica had already rotated does not end
  the session. The post-failure cooldown is shared too.
- **Logout and revocation.** Logout on any replica deletes the shared session,
  so the cookie stops working everywhere at once, and open chat sockets on
  other replicas close with 4401 on their next message. Delegated credentials
  are cached per replica; logout (and `DELETE /api/auth/oidc/delegated-tokens`)
  writes a new per-user revocation generation (a random value, so it can never
  repeat) that every replica checks before it next uses or mints a delegated
  credential for that user, and again after a token exchange, so an exchange
  in flight on another replica during the logout is discarded.

**Encryption.** Stored sessions are encrypted with Fernet (AES-128-CBC with an
HMAC-SHA256 tag). Redis keys name sessions and users by an HMAC-SHA256 of the
session id and user id, so neither the cookie's session id, nor the user's
email, nor any token is readable in Redis, its backups or its memory. By
default the key is derived (HKDF-SHA256) from `OIDC_SESSION_SECRET` under a
label of its own. Set `OIDC_SESSION_ENCRYPTION_KEY` to use a separate key: a
comma-separated list of Fernet keys or long random strings (at least 32
random bytes; a guessable passphrase is not stretched like a password), the
first of which encrypts and all of which decrypt. To rotate it, put the new key first, keep
the old one listed for `OIDC_SESSION_MAX_AGE_SECONDS`, then remove it.
Rotating `OIDC_SESSION_SECRET` itself signs everyone out.

**Fail closed.** When Redis cannot be reached, or a stored session does not
decrypt (replicas with different secrets or keys), a request carrying a login
cookie is refused with `503` and `Retry-After` -- not authenticated, not
answered with 401, and not redirected to the IdP -- and the cookie is kept, so
the same session works again as soon as the store answers. A page load gets a
small self-contained page that reloads itself every 10 seconds (against
Atlas, never the IdP); API calls get JSON. A stored record that is incomplete
or malformed is treated the same way, never as "signed out". WebSocket
handshakes and open sockets close with code 1013 ("try again later"), which
the chat UI treats as a dropped connection and retries with backoff, not as a
sign-out. The log line is `[AUTH] OIDC session store unavailable`.

Logout ends the session and replaces the revocation generation in one atomic
Redis step, so a delegated-token exchange on another replica can never see
the logout while the session still exists. Logout is a `POST` that must
carry a per-session CSRF token. The token is kept in the signed session
cookie, so any replica can check it. A link, image or form on another site,
including a sibling subdomain, cannot sign a user out, and neither can a
request without Fetch Metadata headers. Opening `/auth/oidc/logout` shows a
confirmation form. A session record that exists but cannot be read
(incomplete, malformed, or not decryptable) still fails authentication closed,
but logout deletes it and revokes the owner it names. Logout fails closed the
other way: if the shared session cannot be removed,
or the other replicas cannot be told to drop the user's delegated
credentials, the browser keeps its cookie and gets a *Sign-out not completed*
page (503) with a retry button, instead of a logout that other replicas never
saw. `DELETE /api/auth/oidc/delegated-tokens` likewise answers 503. Revocation
markers stay in Redis for at least seven days (or
`OIDC_SESSION_MAX_AGE_SECONDS`, if longer), longer than delegated credentials
live, so a replica that is idle through a logout still applies it before any
delegated credential minted earlier can be reused.

**Sign-in loop guard.** If a browser starts six sign-ins within two minutes
without completing one (whatever keeps failing after the IdP), the next
`/auth/oidc/login` answers with a *Sign-in paused* page (HTTP 429) instead of
redirecting to the IdP again; its **Try signing in again** link starts a fresh
count. The count lives in the signed cookie, so it holds whichever replica
serves the browser, and a completed login clears it.

### Session lifetime and refresh-on-use

With OIDC login enabled, authenticated HTTP requests, WebSocket handshakes, and
incoming messages on OIDC-authenticated sockets refresh the access token when
it is expired or within the existing 60-second refresh margin. Concurrent uses
share a per-session refresh lock, including delegated calls -- held in Redis
when sessions are shared, so it spans every replica. This is the default
behavior, with no separate setting or background refresh task: a request needing
refresh waits for the IdP. Static files and unauthenticated health checks do not
refresh sessions.

An `invalid_grant` client-error response ends that Atlas session and discards the
user's cached delegated credentials using the same cleanup as logout. The current
request is no longer authenticated by that session: browsers return to sign-in,
APIs receive 401, and an open chat socket receives a `session_ended` message
before closing with code 4401, and the chat UI offers a link to sign in again.
The existing trusted-header authentication fallback is unchanged. Reloading the
browser can start a new login without manually visiting the logout URL.

The cleanup ends with the login session: delegated credentials are revoked
user-wide only when the refused session was the user's **last live one that can
still discover a refusal** -- a session with a refresh token and a known
access-token expiry. A stale tab whose grant is refused therefore cannot tear
down the delegated credentials a newer, healthy session is using, and a session
that cannot refresh never keeps the cleanup waiting. If the IdP refused the
user's whole grant, each refresh-capable session discovers that at its own next
refresh, and the last one out revokes. Sessions that outlive a refused one keep
working for everything that does not need a delegated credential.

Network failures, IdP 5xx responses, and other refresh errors retain the Atlas
session and retry on later use; delegated calls cannot use an expired token.
After a transient refresh failure the session pauses IdP attempts for a short
cooldown (10 seconds), so an outage does not make every queued request wait
behind its own serialized refresh timeout; an access token that has not
actually expired yet keeps working during the cooldown. Refresh bookkeeping
(cooldowns and per-session locks) is dropped whenever the session leaves the
store; with a shared store both are shared, so a cooldown started by one
replica applies on all of them. Configure the IdP to issue refresh tokens and report access-token expiry.
Without a refresh token or known expiry, Atlas cannot track the IdP session this
way; the Atlas maximum age remains the limit. Refresh does not extend
`OIDC_SESSION_MAX_AGE_SECONDS`.

A refresh the IdP rejects with any other client error (for example Entra's
`invalid_request`) is logged as `Could not refresh the OIDC access token: Token
endpoint returned 400 (invalid_request) [error_codes=<n>; trace_id=...;
correlation_id=...]`. Only the provider's numeric `error_codes` and its trace
and correlation IDs are kept -- the free-text `error_description` is never
logged, since it can echo request data. For Entra, `error_codes` are AADSTS
numbers (`error_codes=9002313` is `AADSTS9002313`). Give the code and IDs to the
Entra administrator to find the request in the sign-in logs. Such a session is
kept and retried, but delegated calls fail until the user signs in again; the
LiteLLM team picker shows a **Sign in again** link for this case (chat errors
from the same cause show the "Please sign in again" text only). The link is
also shown when the refresh failed because the IdP is unreachable; signing in
cannot succeed until the IdP is back, so retry later in that case. Signing in again
creates a fresh session that delegation prefers, with no server restart.
`invalid_client`, `unauthorized_client`, and `unsupported_grant_type` describe
Atlas's client registration instead; the log says so, and a new sign-in will
not help.

An active session normally detects IdP revocation by the next refresh, provided
the IdP refuses the grant. This is not immediate logout propagation: idle
browsers are checked only when used again, already-running work is not cancelled,
and back-channel/front-channel logout endpoints are not implemented. Choose an
access-token lifetime shorter than the IdP idle timeout if active Atlas use
should keep the IdP session alive.

## Confidential-client authentication

Atlas is a server-side application and never behaves as a public client. Pick
one method with `OIDC_CLIENT_AUTH_METHOD`:

| Method | Configuration | Notes |
| --- | --- | --- |
| `client_secret_basic` (default) | `OIDC_CLIENT_SECRET` | Credentials in the HTTP Basic header. |
| `client_secret_post` | `OIDC_CLIENT_SECRET` | Credentials in the form body, for IdPs that require it. |
| `private_key_jwt` | `OIDC_PRIVATE_KEY_PATH`, `OIDC_PRIVATE_KEY_ID`, `OIDC_PRIVATE_KEY_ALGORITHM` | **Preferred.** RFC 7523 signed assertion; no shared secret is transmitted or stored at the IdP. |

```bash
OIDC_CLIENT_AUTH_METHOD=private_key_jwt
OIDC_PRIVATE_KEY_PATH=/etc/atlas/oidc-client-key.pem
OIDC_PRIVATE_KEY_ID=key-1
OIDC_PRIVATE_KEY_ALGORITHM=RS256
```

The assertion's audience is the token endpoint, its lifetime is five minutes,
and each carries a fresh `jti`, so one captured in transit cannot be replayed
against a different endpoint or reused. The private key is read once, cached in
memory, and only ever used to sign; rotate by replacing the file and restarting.

## Delegated downstream authorization

Atlas **never forwards a user's inbound access token to a downstream service.**
When a downstream call needs the user's authority, Atlas exchanges the user's
token for a new one that is short-lived, bound to that specific audience, and
scoped to what the call needs.

```
User -> OIDC login -> Atlas
Atlas -> RFC 8693 Token Exchange -> downstream service
Atlas -> Entra On-Behalf-Of      -> downstream service   (Entra deployments)
```

```bash
FEATURE_OIDC_DELEGATION_ENABLED=true
OIDC_DELEGATION_PROVIDER=token_exchange      # or: entra_obo
# Defaults to the token endpoint discovered from OIDC_ISSUER
OIDC_DELEGATION_TOKEN_ENDPOINT=
OIDC_DELEGATION_MIN_TTL_SECONDS=60
```

The two mechanisms are interchangeable plugins selected by name, so a
deployment picks one by configuration and a third can be added without touching
call sites:

- **`token_exchange`** -- RFC 8693. Sends `grant_type=...token-exchange` with the
  user's token as `subject_token` plus `audience`/`resource` and `scope`.
- **`entra_obo`** -- Microsoft Entra ID. Entra predates RFC 8693 and uses the JWT
  bearer grant with `requested_token_use=on_behalf_of`, expressing the target
  through the scope; a configured audience becomes `<audience>/.default` when no
  explicit scope is given.

Delegated tokens are cached per user, audience, resource, and scope, and
re-minted once fewer than `OIDC_DELEGATION_MIN_TTL_SECONDS` remain. A token
whose issuer advertises no expiry is never cached across calls. Logging out
discards the user's cached delegated tokens along with the session. Cache misses
for the same user, audience, resource and scope are exchanged one at a time, and
a waiting request reuses the token the first one cached, or exchanges its own
when that token had no expiry and so was not cached; misses for any other
combination are exchanged in parallel, so a slow identity provider response
holds up only the requests waiting for that token.

The token Atlas exchanges comes from the user's newest login session that still
has a usable access token, whichever browser the request comes from. A user
signed in more than once (two browsers, an old tab) can have an older session
whose IdP session has ended, so its refresh is refused; that session is passed
over rather than blocking the newer sign-in. Signing out in one browser ends only
that browser's session; later calls use the newest session left.

### Delegated MCP servers

Give an MCP server `auth_type: "delegated"` in `mcp.json` and Atlas mints its
credential per user rather than asking the user to upload one:

```json
{
  "protected-tools": {
    "url": "https://tools.example.gov/mcp",
    "auth_type": "delegated",
    "delegation": {
      "audience": "api://tools.example.gov",
      "scope": "tools.read tools.invoke"
    }
  }
}
```

`audience` defaults to the server's URL, which is the canonical resource
identifier the MCP authorization specification uses.

**Tool discovery.** The startup discovery sweep runs with the process-level
client, before any user has logged in, so there is no session to delegate
from: a delegated server that also requires authorization on
`initialize`/`tools/list` registers no tools there. Atlas retries such servers
lazily with the user's own client on their next request, minting a delegated
token for the attempt, and caches the result per (user, server). The tools
appear once a user with a valid OIDC session has loaded the app; until then
the server is listed with no tools rather than being hidden.

An HTTP 401 during startup tool or prompt discovery for an
`auth_type: "delegated"` server is logged as a **warning**, explaining that the
process-level client has no user session for OBO. Startup discovery does **not**
need to succeed before delegated tool discovery can work; do not grant anonymous
access to the MCP server just to eliminate this warning. The retry after login
is for tools, not prompt discovery. Other failures (such as connection errors,
HTTP 403, or HTTP 500) retain their existing diagnostics.

If tools remain unavailable after login, check that the user has a valid OIDC
session, delegation is enabled, and the configured audience, scope, and IdP
permissions allow the token exchange. A startup 401 alone does not establish
whether the OBO configuration is correct.

If delegation is disabled,
the user has no OIDC session, or the exchange fails, the server simply reports
as unauthenticated -- exactly as an unauthenticated bearer server does today.
A tool call never fails with a delegation stack trace.

## Security notes

- **The proxy secret.** With OIDC enabled, a request backed by a live Atlas
  session skips the `PROXY_SECRET` gate. That gate exists to stop a caller who
  reaches the backend directly from spoofing an identity *header*; an Atlas
  session cannot be spoofed that way, since the cookie is signed and its id only
  resolves against Atlas's own session store. This is what lets OIDC mode run
  with no reverse proxy at all. Requests with no session still face the gate
  unchanged.
- **The session cookie.** It is the login credential, so it carries `Secure`
  whenever `OIDC_REDIRECT_URI` is https (override with `OIDC_COOKIE_SECURE`),
  `HttpOnly`, and `SameSite=Lax`. Without `Secure`, a hostname that also has an
  http listener -- an http-to-https redirect, typically -- would leak the cookie
  in plaintext before the redirect fires.
- **Token lifetime.** The IdP's access token usually expires long before the
  Atlas session does, so it is refreshed on demand, with one in-flight refresh
  per session across all replicas. The refresh token never leaves Atlas's
  server-side store and is never returned by any API.
- **Revoking delegated credentials.** Logout and
  `DELETE /api/auth/oidc/delegated-tokens` clear all three places a delegated
  credential is held: the delegation cache, the encrypted token store, and any
  MCP client already built around it. Tokens the user uploaded themselves are
  left alone. Session termination on `invalid_grant` uses the same cleanup.
  Pending delegated-token exchanges are invalidated too, so a late IdP response
  cannot restore a credential after revocation.
- **Session storage.** With one replica, sessions stay in process memory; a
  restart forces a fresh (silent) IdP round trip. With shared sessions they
  are stored in Redis encrypted, under HMAC-derived key names (see
  [Running more than one replica](#running-more-than-one-replica)). Restrict
  Redis access as you would any credential store anyway: a reader cannot use
  the encrypted sessions, but a writer could delete them (signing users out).
  Token material is never written to logs, never returned by
  `/api/auth/oidc/status` (it reports only `has_refresh_token`), and never
  reaches agents, tools or MCP servers, which only ever receive delegated,
  audience-bound tokens.
- **WebSockets.** The chat socket honours the same login session, so no separate
  token is needed for the socket.
- **Open redirect.** The `?next=` parameter is constrained to a same-site
  absolute path; anything else returns the user to `/`.
- **Error reporting.** Only an allowlist of OAuth error codes is echoed back to
  the SPA or written to the log, so an IdP-supplied string cannot be reflected
  into a redirect URL.

## Troubleshooting

| Symptom | Cause |
| --- | --- |
| `/auth/oidc/login` returns 404 | `FEATURE_OIDC_AUTH_ENABLED` is false, or startup disabled it -- check the log for the reason. |
| Redirect to `/?oidc_error=discovery_failed` | The issuer's discovery document is unreachable, its `issuer` claim does not match, `OIDC_ISSUER` is malformed or not `https://`, or the document advertises a non-`https://` endpoint under an `https://` issuer (check that the proxy in front of the IdP forwards `X-Forwarded-Proto`). The server log names the field and host. |
| Redirect to `/?oidc_error=invalid_state` | The session cookie was lost between login and callback, or could not be verified: `OIDC_SESSION_SECRET` changed, or differs between the replica that started the login and the one that received the callback. Before issue #1266, an unauthenticated stylesheet or script request could also start a second login that overwrote the first one's state; sub-resources now get a 401 instead. |
| Tab left open overnight shows *Your session expired. Sign in again* | The automatic sign-in redirect already ran and no probe has succeeded since, so the tab is still unauthenticated and the page waits for the user instead of looping. Search the log for `[AUTH]` lines, and see [Session expiry and connection recovery](authentication.md#session-expiry-and-connection-recovery). |
| Redirect to `/?oidc_error=token_exchange_failed` | Client authentication was rejected, or the ID token failed validation. Check the redirect URI is registered exactly. |
| Redirect to `/?oidc_error=misconfigured` | Client credentials could not be built -- e.g. `private_key_jwt` with an unreadable key file. |
| LiteLLM picker: `Your sign-in session has no token to present to LiteLLM gateway ...` after hours idle | The session's refresh failed. Use the **Sign in again** link, then search the log for `Could not refresh the OIDC access token`; an `invalid_grant` ended the session, anything else carries the IdP's `error_codes` (AADSTS numbers on Entra) and trace/correlation IDs to look up in the Entra sign-in logs. |
| Requests fail with `503 Authentication service temporarily unavailable`; chat sockets close with 1013 | The shared OIDC session store (Redis) is unreachable, or a stored session does not decrypt. Check Redis health (`/api/health`, `/admin/coordination/metrics`) and that `OIDC_SESSION_SECRET` / `OIDC_SESSION_ENCRYPTION_KEY` are identical on every replica; the log says `[AUTH] OIDC session store unavailable` or `could not be decrypted`. Sessions resume on their own once the store answers. |
| *Sign-in paused* page (HTTP 429) | Six sign-ins in two minutes did not complete. Check the log for the callback error (`oidc_error=...`) behind it, then use **Try signing in again**. |
| Redirect to `/?oidc_error=session_store_unavailable` | The login succeeded at the IdP but could not be saved because the shared session store was unreachable. |
| Login works, then the next request returns to sign-in (multiple replicas) | Sessions are not shared: `OIDC_SESSION_STORE` resolved to `memory` (no `SESSION_REPOSITORY_TYPE=redis`), or `OIDC_SESSION_SECRET` differs between replicas. The startup log says which store is in use. |
| MCP server shows as unauthenticated | Delegation disabled, no OIDC session for that user, or the exchange was refused by the IdP. |
