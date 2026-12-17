# Authentication & Authorization

Last updated: 2026-12-16

This page describes Atlas's **default** authentication mode: the application
operates behind a reverse proxy and trusts an identity header injected by an
upstream authentication service, rather than logging users in itself.

Atlas can alternatively terminate login itself as an OpenID Connect relying
party -- see [OIDC Login & Delegated Credentials](oidc-authentication.md). That
mode is opt-in (`FEATURE_OIDC_AUTH_ENABLED`), works with or without a reverse
proxy, and leaves everything on this page unchanged when it is off.

Header auth itself can be switched off with `FEATURE_HEADER_AUTH_ENABLED=false`
(default `true`) to run OIDC-only: the identity header is then ignored
everywhere, and startup fails unless OIDC login is enabled and fully
configured. See [OIDC-only mode](oidc-authentication.md#oidc-only-mode).

## Production Authentication Flow

The intended flow for user authentication in a production environment is as follows:

```
   +-----------+      +-----------------+      +----------------+      +--------------------+
   |           |      |                 |      |                |      |                    |
   |   User    |----->|  Reverse Proxy  |----->|  Auth Service  |----->|  Atlas UI Backend  |
   |           |  1.  |                 |  2.  |                |  3.  |                    |
   +-----------+      +-----------------+      +----------------+      +--------------------+
```

1.  The user makes a request to the application's public URL, which is handled by the **Reverse Proxy**.
2.  The Reverse Proxy communicates with an **Authentication Service** (e.g., an SSO provider, an OAuth server) to validate the user's credentials (like cookies or tokens).
3.  Once the user is authenticated, the Reverse Proxy **injects the user's identity** (e.g., their email address) into an HTTP header and forwards the request to the **Atlas UI Backend**.

The backend application reads this header to identify the user. The header name is configurable via the `AUTH_USER_HEADER` environment variable (default: `X-User-Email`). This allows flexibility for different reverse proxy setups that may use different header names (e.g., `X-Authenticated-User`, `X-Remote-User`). This model is secure only if the backend is not directly exposed to the internet, ensuring that all requests are processed by the proxy first.

If using AWS Application Load Balancer (ALB) as the Auth Service, the following authentication configuration should be used:

```
    AUTH_USER_HEADER=x-amzn-oidc-data
    AUTH_USER_HEADER_TYPE=aws-alb-jwt
    AUTH_AWS_EXPECTED_ALB_ARN=arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/your-alb-name/...
    AUTH_AWS_REGION=us-east-1
```

This configuration will decode the base64-encoded JWT passed in the x-amzn-oidc-data header, validate it, and extract the user's email address from the validated JWT.

## Development Behavior

In a local development environment (when `DEBUG_MODE=true` in the `.env` file), the system falls back to using a default `test@test.com` user if the configured authentication header is not present.

Debug is off in shipped templates and newly initialized installations. To opt in
for local development, set `DEBUG_MODE=true`, `ENVIRONMENT=development`, and
`ATLAS_HOST=127.0.0.1` (or another loopback address). Startup rejects debug mode
when the environment is `production` or the effective bind address is not
loopback, including an address supplied with `atlas-server --host`.

Two independent overrides exist, both off by default. `ALLOW_DEBUG_NON_LOOPBACK=true`
permits debug mode on a non-loopback bind, and `ALLOW_DEBUG_PRODUCTION=true`
permits debug mode when `ENVIRONMENT=production`; one does not imply the other.
Neither restores authentication: anyone reaching that listener can impersonate
users and gain debug administrator access. Never use these overrides on an
untrusted network. Debug mode always logs a security warning; the separate
authorization-bypass guards still apply.

**Production Mode (`DEBUG_MODE=false`):** HTTP routes raise HTTP 401 ("Not authenticated: missing user identity") if `user_email` is not set on the request state. There is no fallback to a default user — requests that bypass auth middleware are rejected.

## WebSocket Authentication

WebSocket connections follow the same authentication model as HTTP requests:

**Production Mode (`DEBUG_MODE=false`):**
- WebSocket connections **require** the configured auth header (e.g., `X-User-Email`)
- Connections without a valid auth header are **rejected before accepting** with a 1008 (Policy Violation) close code
- Query parameter authentication (`/ws?user=...`) is **disabled** in production
- Test user fallback is **disabled** in production

**Debug Mode (`DEBUG_MODE=true`):**
- Primary: Uses configured auth header if present
- Fallback 1: Uses `?user=` query parameter if no header
- Fallback 2: Uses `TEST_USER` from config (default: `test@test.com`)
- Mock admin authorization uses `ADMIN_TEST_USER` (default: `admin@example.com`)

**Security Note:** The WebSocket endpoint validates authentication **before** accepting the connection. This prevents unauthenticated users from establishing a connection that could receive error messages or timing information.

**Frontend Behavior on Authentication Failure:**
- If the `/api/config` endpoint returns an error (e.g., 401) on first load, the UI displays "Chat UI (Unauthenticated)" with user shown as "Unauthenticated"
- A refused upgrade reaches the browser as a bare 1006 close (the same code a dropped network gives), so the page never decides from the close code alone. It asks `GET /api/auth/session` instead; see [Session Expiry and Connection Recovery](#session-expiry-and-connection-recovery)

### Session Expiry and Connection Recovery

A tab left open overnight, a backend restart, a network drop and an expired login all look alike from inside the page. The frontend (`frontend/src/utils/authRecovery.js`, wired into `WSContext`) settles each suspected failure with one probe of `GET /api/auth/session`, an ordinary authenticated route that does no other work and is fetched with `redirect: 'manual'`:

| Probe answer | Meaning | What the page does |
| --- | --- | --- |
| `200` | Signed in; the problem is connectivity | Reconnects the WebSocket (resuming its server session) |
| `401`, or any redirect (an authenticating proxy bouncing to the IdP) | The login expired | Sends the tab through sign-in once (see below) |
| Network error, `5xx`, timeout | The server is unreachable | Backs off with jitter (5 s doubling to 30 s) and retries |
| `403` | Signed in but refused | Handled as a server problem, with a console warning. Signing in again would not fix a real refusal, so a proxy that answers unauthenticated requests with `403` instead of `401` (or a redirect) is not supported. |

The probe runs when the socket drops or a reconnect is refused, when any same-origin `/api/` call gets a 401 or fails outright (throttled to one probe per 10 s), and when the tab wakes after sitting dormant: hidden for 60 s or more, restored from the back-forward cache, back online, or a timer that fired far too late because the machine slept. On wake, an open socket is also sent a `connection_ping`; a socket that does not answer within 10 s is treated as dead and replaced.

**Signing in again.** A confirmed expired login triggers a top-level navigation to the page the user is on. The server (or the reverse proxy in front of it) answers that unauthenticated page load with its normal sign-in redirect, so the same flow works in proxy and OIDC mode, and the user returns to the same URL. Just before the navigation the open conversation is copied to the tab's `sessionStorage` and restored on return, but only to the same user, as confirmed by the probe, and only within 30 minutes.

**No redirect loops.** Each automatic redirect is recorded in the tab's `sessionStorage`, which survives the round trip, and the record stays until a probe succeeds; the page probes on load whenever one is present, so a working sign-in clears it at once. While a record is present (up to 30 minutes, long enough for a slow sign-in at the identity provider) no second automatic redirect is made. If the tab returns from the identity provider and the probe still fails, the page stops, shows *Your session expired. Sign in again*, and waits for the user. It stays in that state, with no further automatic redirects, until a probe succeeds (for example after the user signs in from another tab) or the user clicks the link. While sign-in is required, the composer is disabled, background pollers skip their requests, and the socket re-checks slowly (30 s doubling to 5 min, plus whenever the user returns to the tab) instead of polling a 401. Only same-origin sign-in destinations are followed; any other URL handed to the sign-in action is ignored and the page itself is reloaded instead.

**After signing in again.** A WebSocket is authenticated once, at its upgrade. When a probe succeeds after a confirmed authentication failure (for example the user signed in again in another tab), an open socket is closed and reopened under the current login, so the socket never keeps acting as an earlier login while HTTP requests use the new one; the conversation carries across through `resume_session`. When a probe names a different user than the last successful one (someone else signed in from another tab), the whole page is reloaded instead: the socket, the configuration and the conversation on screen all belonged to the previous user, and nothing of theirs is kept for the new one. The conversation kept for the sign-in round trip is removed from `sessionStorage` only once it is back on screen; a server copy that does not arrive within 10 s, or that is missing turns the kept copy has (the turn that ran into the expired login may never have been saved), is skipped in favor of the kept copy, which then comes back display-only with a note that the assistant may not have those messages in context.

**Sub-resources are never redirected.** Only a page navigation (`Sec-Fetch-Mode: navigate` with destination `document`, or a client that sends no Fetch Metadata) is redirected to sign in. An unauthenticated stylesheet, script, image or `fetch()` gets a `401` with `Cache-Control: no-store`. A redirected stylesheet would only be blocked by the Content Security Policy at the identity provider, and with OIDC login enabled it would also start a login of its own, overwriting the state of the real one, which then fails with `invalid_state`. If your reverse proxy authenticates requests itself, configure it the same way: redirect page loads, answer other requests with 401. A same-origin `/api/` call that a proxy answers by redirecting to a same-origin sign-in page (which `fetch` follows, ending in a `200` HTML page) is also detected and settled by the probe.

**Embedding Atlas in an iframe.** A frame load is sent with `Sec-Fetch-Dest: iframe`, not `document`, so an unauthenticated Atlas page loaded inside an iframe gets a bare `401` instead of the sign-in redirect. This is deliberate: most identity providers refuse to be framed (`X-Frame-Options` / `frame-ancestors`), so the redirect would end in a blocked frame anyway, and it would start a login flow that overwrites the state of one running in the top-level window. If you embed Atlas in a portal, users must sign in to Atlas in a top-level tab first (or the portal must open Atlas in a new tab when it gets the 401).

**Telling the two apart in logs.** Backend authentication failures are logged with an `[AUTH]` prefix (`[AUTH] Missing authentication for API endpoint`, `[AUTH] WebSocket authentication failed`, `[AUTH] OIDC session behind an open WebSocket ended`) and socket closes with `[CONN]` (`[CONN] WebSocket closed code=...`). The browser console uses the same `[auth]` and `[conn]` prefixes.

**Multiple replicas.** The probe and the recovery logic keep no per-replica state. A reconnect resumes its session on any replica through the shared session store. One limitation remains in OIDC login mode: its session store is in-process (see [OIDC authentication](oidc-authentication.md)), so without sticky sessions a request routed to a replica that did not handle the login is unauthenticated. The loop guard above turns that into one sign-in prompt instead of a redirect loop. Multi-replica OIDC deployments should terminate login at the proxy (trusted-header mode) or route each session to one replica.

### WebSocket Origin Validation

A WebSocket upgrade is not covered by a CORS preflight, so the same-origin
policy does not protect `/ws` the way it protects `fetch`. Without an explicit
check, any page a logged-in user visits could open a socket to Atlas; the
browser would attach their session cookies, the reverse proxy would
authenticate the upgrade on their behalf, and the attacker's page would hold a
live session able to read conversations and call tools as that user. This is
called cross-site WebSocket hijacking.

Atlas therefore validates the `Origin` header before accepting a chat
WebSocket. An upgrade is allowed when the origin is:

- **loopback** (`localhost`, `127.0.0.1`, `::1`) **and the target is also
  loopback** — that is, the `Host` header names a loopback address too. A
  loopback origin is *not* trusted against a production hostname, so a
  malicious page served by another application on the user's own machine
  cannot open the production socket, or
- **the same host the request was addressed to**, compared against the `Host`
  header, or
- **listed in `WEBSOCKET_ALLOWED_ORIGINS`**.

Anything else is rejected with close code 1008 before authentication runs.

Matching is by **hostname only** — scheme and port are ignored. This is looser
than the browser's own definition of an origin, and deliberately so: behind a
TLS-terminating proxy the backend sees plain HTTP on an internal port and
cannot reconstruct the browser-facing origin, and cookies are not isolated by
port in any case. The consequence is that a *different* application on another
port of the same hostname is treated as same-site; do not share a hostname
between Atlas and untrusted applications.

`WEBSOCKET_ALLOWED_ORIGINS` accepts either bare hostnames or full origins —
`atlas.example.com` and `https://atlas.example.com` are equivalent, and any
scheme or port in an entry is discarded.

**Troubleshooting a rejected upgrade.** The origin check runs *before* the
connection is accepted, so the browser cannot receive the 1008 close code and
its reason — it reports a bare 1006 ("abnormal closure") with no explanation,
and the UI can only surface reasons for 1008. A socket that fails to connect
with 1006 and no further detail is the expected symptom. The reason is in the
backend log:

```
WS rejected disallowed origin=https://example.com client=...
```

If you see that for an origin that should be valid, your proxy is likely
rewriting `Host`; add the browser-facing hostname to
`WEBSOCKET_ALLOWED_ORIGINS`.

A request with **no** `Origin` header is allowed. Browsers always send the
header on an upgrade, so its absence means a non-browser client — a CLI, a
test harness, a service integration — and those carry no ambient cookies for
an attacker page to borrow.

| Variable | Default | Purpose |
|----------|---------|---------|
| `FEATURE_WEBSOCKET_ORIGIN_CHECK_ENABLED` | `true` | Master switch for the check |
| `WEBSOCKET_ALLOWED_ORIGINS` | *(empty)* | Extra hostnames to accept |

**A normal deployment needs no configuration here.** The same-origin rule
covers the case where the browser and the backend agree on the hostname. Set
`WEBSOCKET_ALLOWED_ORIGINS` only if your proxy rewrites `Host` to an internal
name (for example `proxy_set_header Host backend.internal`), so that the
browser's origin no longer matches what the backend sees. Disabling the check
entirely re-opens the hijacking path and should be a last resort.

## Configuring the Authentication Header

Different reverse proxy setups use different header names to pass authenticated user information. The application supports configuring the header name via the `AUTH_USER_HEADER` environment variable.

**Default Configuration:**
```
AUTH_USER_HEADER=X-User-Email
```

**Common Alternative Headers:**
```
# For Apache mod_auth setups
AUTH_USER_HEADER=X-Remote-User

# For some SSO providers
AUTH_USER_HEADER=X-Authenticated-User

# For custom reverse proxy configurations
AUTH_USER_HEADER=X-Custom-Auth-Header
```

This setting allows the application to work with various authentication infrastructures without code changes.

## Proxy Secret Authentication (Enabled by Default)

The application requires a secret value in a specific header to validate that requests are coming from your trusted reverse proxy. This prevents direct access to the backend application from spoofing the authentication header (e.g., `X-User-Email`).

**Proxy secret validation is enabled by default.** In production mode (`DEBUG_MODE=false`), if `PROXY_SECRET` is not configured, all requests are rejected with HTTP 503 (fail-closed). This ensures the backend cannot accidentally be exposed without proxy secret protection.

**When to Disable Proxy Secret Authentication:**
- When the backend is guaranteed to be network-isolated (not reachable from untrusted networks)
- Set `FEATURE_PROXY_SECRET_ENABLED=false` explicitly in `.env`

**Configuration:**

Add the following to your `.env` file:

```bash
# Enable proxy secret validation
FEATURE_PROXY_SECRET_ENABLED=true

# Header name for the proxy secret (default: X-Proxy-Secret)
PROXY_SECRET_HEADER=X-Proxy-Secret

# The actual secret value - use a strong, randomly generated value
PROXY_SECRET=your-secure-random-secret-here

# Optional: Customize the redirect URL for failed authentication (default: /auth)
AUTH_REDIRECT_URL=/auth
```

**Reverse Proxy Configuration:**

Configure your reverse proxy to inject the secret header with every request. Examples:

**NGINX:**
```nginx
location / {
    proxy_pass http://backend:8000;
    proxy_set_header X-Proxy-Secret "your-secure-random-secret-here";
    proxy_set_header X-User-Email $remote_user;
    # ... other headers
}
```

**Apache:**
```apache
<Location />
    RequestHeader set X-Proxy-Secret "your-secure-random-secret-here"
    RequestHeader set X-User-Email %{REMOTE_USER}e
    ProxyPass http://backend:8000/
    ProxyPassReverse http://backend:8000/
</Location>
```

**Behavior:**
- When enabled, the middleware validates the proxy secret on every request (except static files and the auth endpoint)
- If the secret is missing or incorrect:
  - **API endpoints** (`/api/*`): Return 401 Unauthorized
  - **Page navigations**: Redirect to the configured auth URL
  - **Sub-resources** (stylesheets, scripts, images, `fetch()` outside `/api/`): Return 401 Unauthorized, never a redirect
- **Debug mode** (`DEBUG_MODE=true`): Proxy secret validation is automatically disabled for local development

**Security Best Practices:**
- Generate a strong, random secret (e.g., 32+ characters)
- Store the secret securely in environment variables, not in configuration files
- Use different secrets for different environments (dev, staging, production)
- Rotate the secret periodically as part of your security policy
- Never commit the secret to version control

**Startup Warnings:**
In production mode (`DEBUG_MODE=false`), the application logs security messages at startup if:
- `FEATURE_PROXY_SECRET_ENABLED=false` - warns that proxy secret validation is disabled and the auth header can be spoofed via direct access
- `FEATURE_PROXY_SECRET_ENABLED=true` but `PROXY_SECRET` is empty - logs an error that all requests will be rejected (fail-closed)

## Restricting Who May Sign In

ATLAS does not restrict users by email domain. Every user who authenticates, through the
trusted identity header or an OIDC login, is admitted; what they may then use is decided by the
authorization groups described below (models, MCP servers, RAG sources, admin access).

The email domain whitelist that used to do this was **removed** (issue #1331).
`FEATURE_DOMAIN_WHITELIST_ENABLED`, its legacy alias `FEATURE_DOE_LAB_CHECK_ENABLED`, and
`domain-whitelist.json` are no longer read: leaving them in `.env`, Helm values or `config/`
has no effect, and they can be deleted. The agent-runs API no longer checks the target user's
domain either, and its `403 user_not_allowed` refusal is gone.

**Before upgrading**, a deployment that relied on the whitelist must enforce the same
restriction upstream, or users from any domain the identity provider authenticates will be
admitted:

- **Identity provider:** limit which accounts may sign in to the ATLAS OIDC client or SSO
  application (user or group assignment, conditional access, tenant restrictions).
- **Reverse proxy:** reject requests whose authenticated identity is outside the allowed
  domains before they reach ATLAS.
- **Agent-runs API:** restrict which `user` values the calling service sends (see
  [Agent Runs REST API](agent-runs-api.md)).

## Customizing Authorization

**IMPORTANT: For production deployments, configuring authorization is essential.** The default implementation is a mock and **must be replaced** with your organization's actual authorization system. You have two primary methods to achieve this:

### Recommended Method: HTTP Endpoint

You can configure the application to call an external HTTP endpoint to check for group membership. This is the most flexible and maintainable solution, requiring no code changes to the application itself.

1.  **Configure the Endpoint in `.env`**:
    Add the following variables to your `.env` file:
    ```
    # The URL of your authorization service
    AUTH_GROUP_CHECK_URL=https://your-auth-service.example.com/api/check-group

    # The API key for authenticating with your service
    AUTH_GROUP_CHECK_API_KEY=your-secret-api-key
    ```

2.  **Endpoint Requirements**:
    Your authorization endpoint must:
    *   Accept a `POST` request.
    *   Expect a JSON body with `user_id` and `group_id`:
        ```json
        {
          "user_id": "user@example.com",
          "group_id": "admin"
        }
        ```
    *   Authenticate requests using a bearer token in the `Authorization` header.
    *   Return a JSON response with a boolean `is_member` field:
        ```json
        {
          "is_member": true
        }
        ```

### Admin Authorization: `ADMIN_GROUP` + `ADMIN_USERS`

Admin access is granted when **either** of these is true:

1. the identity is listed in `ADMIN_USERS`, or
2. the identity is a member of `ADMIN_GROUP` according to the normal membership check (the external authorizer when one is configured, otherwise the static table or the debug mock table).

That means a deployment that already resolves group membership elsewhere only has to name the group:

```
ADMIN_GROUP=my-org-atlas-admins
```

No static member enumeration is required, and `AUTH_STATIC_GROUPS` is **not** the place to put a bare group name — it only declares explicit `group:user1,user2` mappings, and an entry without a colon is skipped with a warning.

Add a small hand-written override list when you also want an allowlist independent of that group logic:

```
ADMIN_GROUP=my-org-atlas-admins
ADMIN_USERS=alice@example.org,bob@example.org
```

`ADMIN_USERS` is an **override, not a fallback**: it is honoured even when `AUTH_GROUP_CHECK_URL` is configured, and even when that endpoint denies, errors, or is unreachable. This is deliberate — it is the emergency path that has to keep working when the authorization service is the thing that broke. It only ever *grants*, it applies only to the configured `ADMIN_GROUP`, and it has no effect on any other group.

Because it is a break-glass path, a grant that actually overrides the authorization service is logged as a warning naming the identity, the group, and `ADMIN_USERS` as the source — so after an incident an override grant is distinguishable from real group membership. The line is throttled to once per identity and group per hour, since admin-gated routes are polled and a line per request would bury the signal. (With no authorizer configured, `ADMIN_USERS` is simply how admins are set up, and it logs at info level instead.)

What the two signals look like — the startup line, and a grant that overrode the authorization service:

```
WARNING  atlas.modules.config.settings  ADMIN_USERS is set alongside AUTH_GROUP_CHECK_URL: 2 identity/ies now hold admin ('admin') regardless of what the authorization service answers. Before issue #945 these entries were inert while an authorizer was configured -- review the list and remove anyone who should no longer have break-glass admin.
WARNING  atlas.core.auth  Admin override: granting admin group 'admin' to user 'alice@example.org' via ADMIN_USERS, bypassing the configured authorization service.
```

> **Upgrading:** before this change, `ADMIN_USERS` was inert whenever `AUTH_GROUP_CHECK_URL` was configured. If your deployment sets both, those entries are now live admin grants — review the list and remove anyone, de-provisioned staff especially, who should no longer hold break-glass admin. Atlas logs a startup warning whenever both are set.


The three mechanisms are distinct:

| Setting | What it is | Honoured when an external authorizer is configured? |
| --- | --- | --- |
| `ADMIN_GROUP` | Name of the admin group; membership is resolved **dynamically** by the normal check | Yes — the authorizer answers |
| `ADMIN_USERS` | Static admin **override list** | Yes — grants admin regardless of the authorizer's answer |
| `AUTH_STATIC_GROUPS` | Explicit **static membership mappings** (`group:user1,user2`) | No — the authorizer stays authoritative |

### Static Configuration Without an Authorization Service

For deployments that do not run an authorization service, group membership can be configured statically. This is consulted **after** `AUTH_GROUP_CHECK_URL` and **before** the debug-only mock table, and — unlike the mock table — it works with `DEBUG_MODE=false`.

**Admins only** (the common case):

```
ADMIN_USERS=alice@example.org,bob@example.org
```

Everyone listed satisfies a check against `ADMIN_GROUP` (whatever it is named).

**Arbitrary groups**, which is what makes a `groups` restriction on an MCP server or model meaningful outside debug mode:

```
AUTH_STATIC_GROUPS=admin:alice@example.org,bob@example.org;mcp_advanced:alice@example.org
```

Semicolons separate groups, a colon separates the group name from its members, and commas separate members. On this no-authorizer path `ADMIN_USERS` behaves like a single `<ADMIN_GROUP>:` entry; when both are set the memberships are unioned. (With an authorizer configured the two diverge: only `ADMIN_USERS` still grants.)

Notes:

- **Matching is case-insensitive and whitespace-tolerant** on both group names and identities, since the values come from IdP claims and hand-edited config. This applies to every source Atlas evaluates itself — the `ADMIN_USERS` override, the static table, the `users` short-circuit and the debug mock table. It does **not** apply to `AUTH_GROUP_CHECK_URL`: that service is sent the identity and group exactly as received, because it owns its own matching rules and rewriting the values could change its answer.
- **An external authorizer stays authoritative**, with one documented exception. When `AUTH_GROUP_CHECK_URL` is configured, its verdict is final and the `AUTH_STATIC_GROUPS` table is not consulted as an additional grant. This holds even if `AUTH_GROUP_CHECK_API_KEY` is missing: an endpoint configured without a usable key fails closed rather than falling back to static grants. The exception is `ADMIN_USERS`, which is an explicit admin override and grants `ADMIN_GROUP` either way — see the section above.
- **Static config only ever grants.** Users not listed keep the existing behaviour — they are in `users` and nothing else.
- A malformed `AUTH_STATIC_GROUPS` entry is skipped with a warning rather than failing startup; the effect is denial, not a partially-parsed grant.
- If `DEBUG_MODE=false`, no `AUTH_GROUP_CHECK_URL` is set, and neither variable is configured, Atlas logs a startup warning: in that combination no user can be an admin and any group-restricted MCP server is hidden from everyone.

If `AUTH_GROUP_CHECK_URL` is not set, the application will fall back to the mock implementation in `atlas/core/auth.py`.

When using the mock implementation (no external endpoint configured), **all users are treated as part of the `users` group by default**. This ensures that basic, non-privileged features remain available even without an authorization service. Higher-privilege groups such as `admin` require explicit membership via your real authorization system. The mock group table (which grants admin access to the configured test user) is **only active when `DEBUG_MODE=true`**. In production mode, no admin privileges are granted via the mock — only the default `users` group is available.

### Local Setup Shortcut: `SKIP_AUTHORIZATION_CHECKS`

By default, even in debug mode, the mock authorization table only grants admin access to two hardcoded identities (`ADMIN_TEST_USER`, default `admin@example.com`, and `test@test.com`). A new contributor running locally with their real email would normally need to set `ADMIN_TEST_USER` to match it before reaching admin-gated routes.

Setting `SKIP_AUTHORIZATION_CHECKS=true` skips that step: every authorized-group check (`is_user_in_group`) returns `True` for every user, so any locally authenticated user has full access, including admin. It does **not** affect authentication — you still need a valid identity (real header, or the `DEBUG_MODE` test-user fallback described above). Note that in debug mode a request with no auth header is assigned the configured `test_user` identity, so with this flag on a headerless request is effectively an administrator.

**Blast radius.** The bypass is not limited to admin pages — `is_user_in_group` is the single authorization gate for every group-restricted surface in the app, so enabling it unlocks:

- **Admin routes** (the `/admin/*` config and log endpoints).
- **Group-restricted models** — any model in `llmconfig.yml` whose `required_groups` lists a non-`users` group becomes available to every caller (`atlas/core/model_access.py`).
- **Restricted MCP servers** — any MCP server gated by `required_groups` becomes reachable (`mcp_execution.py`), including advanced tool servers that would otherwise require an elevated group.
- **Feedback/capture routes** and any other endpoint that gates on group membership.

Each request that is granted by the bypass also emits a `logger.warning` at the point of the check (`atlas/core/auth.py`), so the audit trail can distinguish a bypass-granted admin action from one that passed a real group check.

Guardrails:
- Only takes effect when `DEBUG_MODE=true`. The application **refuses to start** if `SKIP_AUTHORIZATION_CHECKS=true` and `DEBUG_MODE=false`.
- Refuses to start if `ENVIRONMENT=production`, even when `DEBUG_MODE=true` -- the bypass is a development-environment convenience only.
- Mutually exclusive with `AUTH_GROUP_CHECK_URL`: the app refuses to start if both are set, so the bypass can only ever override the mock group table, never a configured external authorization service.
- Defaults to `false` — strictly opt-in.
- Logs a startup warning whenever it's active, plus a per-request warning at the bypass point.
- **Never enable this in production.** It grants every group-restricted surface — admin routes, restricted models, restricted MCP servers, and feedback routes — to every request.

### Legacy Method: Modifying the Code

For advanced use cases, you can still directly modify the `is_user_in_group` function located in `atlas/core/auth.py`. The default implementation is a mock and **must be replaced** if you are not using the HTTP endpoint method. Every feature uses your version, including the team prompt library, which calls it through `check_user_in_group` (that wrapper only adds an "unknown" answer when the built-in HTTP endpoint method cannot reach the authorization service).
