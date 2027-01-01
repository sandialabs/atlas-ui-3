# Configuration Architecture

Last updated: 2026-12-15

The application uses a layered configuration system that loads settings from two primary sources in the following order of precedence:

1.  **Environment Variables (`.env`)**: Highest priority. These override any settings from files.
2.  **User Config (`config/`)**: For custom, instance-specific configurations. Created by `atlas-init` and not checked into version control. Overrides package defaults.
3.  **Package Defaults (`atlas/config/`)**: The base configuration shipped with the package.

**Note**: The definitive source for all possible configuration options and their default values is the `AppSettings` class within `atlas/modules/config/config_manager.py`. This class dictates how the application reads and interprets all its settings.

## Key Config Files

To customize your instance, place your own versions of the configuration files in the `config/` directory (created by `atlas-init`). User config in `config/` overrides package defaults in `atlas/config/`. The most common files to customize are:

*   **`mcp.json`**: Registers and configures the MCP (tool) servers that provide capabilities to the LLM.
*   **`llmconfig.yml`**: Defines the list of available Large Language Models and their connection details.
*   **`compliance-levels.json`**: Defines the security compliance levels (e.g., Public, Internal, HIPAA) and the rules for how they can interact.
*   **`help.md`**: Populates the content of the "Help" page in the user interface (Markdown). The `HELP_DISPLAY_MODE` and `HELP_CONTENT_URL` settings can point the Help page at externally hosted documentation instead -- see [Help Page](help-config.md).
*   **`splash-config.json`**: Configures the startup splash screen for displaying policies and information to users.
*   **`messages.txt`**: Defines the text for system-wide banner messages that can be displayed to all users.

## The `.env` File

This file is crucial for setting up your instance. Start by copying the example file:

```bash
cp .env.example .env
```

Key settings in the `.env` file include:

*   **API Keys**: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, etc.
*   **Authentication Header**: `AUTH_USER_HEADER` configures the HTTP header name used to extract the authenticated username from your reverse proxy (default: `X-User-Email`).
*   **Feature Flags**: Enable or disable major features like `FEATURE_AGENT_MODE_AVAILABLE`.
*   **Branding Flags**: Control frontend branding such as `VITE_APP_NAME`, the optional `VITE_FEATURE_POWERED_BY_ATLAS` badge on the welcome screen, and `VITE_WELCOME_MESSAGE`, which replaces the instructional text under the welcome-screen logo (see [Welcome Screen Message](#welcome-screen-message)).
*   **S3 Connection**: Configure the connection to your S3-compatible storage. For local testing, you can set `USE_MOCK_S3=true` to use an in-memory mock instead of a real S3 bucket. **This mock must never be used in production.**
*   **Log Level**: The `LOG_LEVEL` variable controls logging verbosity and whether sensitive data (user input/output) is logged. Set to `INFO` for production to avoid logging sensitive content, or `DEBUG` for development/testing. See [Logging and Monitoring](logging-monitoring.md) for details.
*   **Log Directory**: The `APP_LOG_DIR` variable points to the folder where the application log file (`app.jsonl`) will be stored. This path must be updated to a valid directory in your deployment environment.
*   **Security Headers**: Configure Content Security Policy (CSP) and other security headers. See the Security Configuration section below for details.
*   **RAG**: Enable RAG using `FEATURE_RAG_ENABLED=true` and configure sources in `rag-sources.json`. When disabled, the backend does not initialize RAG services and does not load `rag-sources.json`. RAG discovery is best-effort: a single failing source will not block others. See [RAG Configuration](external-rag-api.md) for details.

### Retro Themes

The Retro Design System theme gallery (issue #1119) has a build-time and a
run-time flag, so an administrator can remove it from a build or hide it from a
running deployment:

| Variable | When it applies | Default | Effect |
|---|---|---|---|
| `VITE_FEATURE_RETRO_THEMES` | `npm run build` with `frontend/.env` / `frontend/.env.local`, shell environment, or Docker build (`ARG`) | `true` | Only the literal `false` compiles the 53 retro themes, their window chrome CSS, and the gallery out. Explicit shell/Docker variables override Vite env-file values. The bundle then ships just Light and Dark (about 133 kB of CSS instead of about 380 kB). |
| `FEATURE_RETRO_THEMES_ENABLED` | backend start-up | `false` | Exposed as `features.retro_themes` by `/api/config/shell` and `/api/config`. When false the gallery is hidden even in a build that contains it. |
| `ATLAS_ALLOWED_THEMES` | backend start-up (no frontend rebuild) | `light,dark` | Administrator-approved theme IDs. Light/Dark always stay permitted; only explicitly listed, recognized retro themes appear in the gallery when both feature gates allow. Exposed as `features.allowed_themes` and stamped on `index.html` before first paint. |

```
# Ship the catalog in the image (default) but keep it hidden:
VITE_FEATURE_RETRO_THEMES=true
FEATURE_RETRO_THEMES_ENABLED=false
ATLAS_ALLOWED_THEMES=light,dark
```

To permit selected retro styles without rebuilding the frontend, set the
runtime flag and allowlist on the backend, for example:

```
FEATURE_RETRO_THEMES_ENABLED=true
ATLAS_ALLOWED_THEMES=light,dark,windows-xp-luna,dos-cga
```

The modern and accessibility themes (issue #1308: OLED Black, Warm Paper,
Focus Minimal, Nord, Catppuccin, Tokyo Night, Gruvbox, Solarized, Rose Pine,
High Contrast and Colorblind-Safe) are not governed by these settings: like
Light and Dark they are always bundled and always offered, and listing them in
`ATLAS_ALLOWED_THEMES` has no effect. They are generated palettes applied
through the same CSS custom properties as Light/Dark, with no extra
stylesheet, remote asset or window chrome. Users can also pick an accent
preset, density, message width and body font; these are fixed enum choices
stored in the browser, never free-form CSS.

Unlisted or unrecognized retro theme IDs are never selectable. If a user's saved
choice is revoked, Atlas shows that theme's safe Light/Dark base instead of
rendering a restricted stylesheet. The saved choice and favorites remain in
local storage so re-authorizing the theme restores the prior preference.
The allowlist is read from the backend on each deployment restart; an image
rebuild is not required. The server stamps its authoritative permitted IDs in
`data-allowed-themes` before first paint, so a stale cached browser config
cannot briefly show a revoked theme.

`ATLAS_ALLOWED_THEMES` is a presentation policy, not an authorization or
security boundary. It decides what the Settings gallery offers and what a
normal page load applies, so a deployment can keep its branding and keep
classification banners prominent. It does not stop a determined user from
styling their own browser: every bundled retro stylesheet is still served
from `/assets/retro/`, and anyone can set `data-atlas-theme` or the
`atlas-theme` local-storage key in their own tab. Classification banners do
not depend on theme styling. To remove the retro styles from the served
assets entirely, build with `VITE_FEATURE_RETRO_THEMES=false`.

When either flag is off, a user whose saved theme is a retro theme sees its base
Light or Dark mode. The inline bootstrap script applies that fallback before
React mounts (it reads the build flag from its `data-retro-themes` attribute and
the run-time flag from `data-retro-runtime`, which the backend adds to that tag
whenever it serves `index.html`), so there is no flash of the retro theme, even
on the first load after the flag changes. Behind the Vite dev server, which does
not add the attribute, the bootstrap falls back to the config cached by the
previous visit. The saved choice is kept and returns if the themes are turned back on.
Classic Light and Dark are always available.

### MCP Auto-Reconnect Settings

Atlas UI can automatically retry failed MCP server connections using exponential backoff. This is controlled by environment variables in `.env`.

```bash
# Enable automatic reconnection for failed MCP servers (default: false)
FEATURE_MCP_AUTO_RECONNECT_ENABLED=false

# Base interval in seconds between reconnect attempts (default: 60)
MCP_RECONNECT_INTERVAL=60

# Maximum interval in seconds between reconnect attempts (caps exponential backoff, default: 300)
MCP_RECONNECT_MAX_INTERVAL=300

# Multiplier for exponential backoff (default: 2.0)
MCP_RECONNECT_BACKOFF_MULTIPLIER=2.0

# Timeout in seconds for MCP discovery: connecting to a server at startup, and each
# list_tools / list_prompts call (default: 30)
MCP_DISCOVERY_TIMEOUT=30

# Timeout in seconds for MCP tool calls (default: 120)
MCP_CALL_TIMEOUT=120
```

`MCP_DISCOVERY_TIMEOUT` also bounds the connection attempt itself during startup discovery. A server that never completes the MCP handshake (for example a stdio process that exits or stays silent after it is spawned) is recorded as failed with `Timeout connecting to MCP server` after that many seconds, and startup continues with the other servers instead of waiting indefinitely. Tools and prompts are discovered in two passes and servers are handled in parallel within each pass, so one server that never connects delays startup by about twice `MCP_DISCOVERY_TIMEOUT`. The upper bound is four times that value, for a server that connects just inside the deadline and then never answers `list_tools` / `list_prompts`.

When `FEATURE_MCP_AUTO_RECONNECT_ENABLED=true`, the backend starts a background task that periodically retries connections for servers that previously failed to initialize.

- The effective delay after the *n*-th failure is:

	$$\text{delay} = \min(\text{MCP\_RECONNECT\_INTERVAL} \times \text{MCP\_RECONNECT\_BACKOFF\_MULTIPLIER}^{(n-1)},\ \text{MCP\_RECONNECT\_MAX\_INTERVAL})$$

- This avoids hammering flaky or down MCP servers while still ensuring they are retried over time.
- You can monitor this behavior via `GET /admin/mcp/status`, which reports per-server backoff details and whether the auto-reconnect loop is currently running.

### Agent Sleep Tool

Agent mode has a built-in `atlas_sleep` tool (part of the built-in `atlas` server, alongside
`atlas_canvas`, `atlas_search` and `atlas_discover_sources`) that pauses a turn so the model can wait for
long-running external work (a simulation, a submitted job) before checking on it again. It runs
in process rather than through an MCP server, so `MCP_CALL_TIMEOUT` does not apply to it.
The pre-consolidation name `atlas_agent_sleep` is still accepted (see issue #855).

```bash
# Maximum seconds a single atlas_sleep call may wait (default: 7200 = 2 hours).
# Requests above this are shortened to it; 0 disables the tool entirely.
AGENT_SLEEP_MAX_SECONDS=7200

# Maximum seconds one turn may spend sleeping across all calls (default: 7200).
# The per-call cap alone bounds nothing, because the model may call the tool again
# on every step; this is the limit that decides how long a turn can hold resources.
AGENT_SLEEP_MAX_TURN_SECONDS=7200
```

- **Kill switch**: `AGENT_SLEEP_MAX_SECONDS=0` removes the tool from the tools panel, from tool
  authorization, and from the schema sent to the model, and refuses it at execution.
- **Step budget**: a sleep consumes one agent step, so `AGENT_MAX_STEPS` also bounds how many
  times a turn can wait. Clients cannot request more steps than `AGENT_MAX_STEPS`.
- **Stopping a run** cancels an in-flight sleep immediately.
- **Reverse proxies**: a turn holds its WebSocket open for the whole wait and sends nothing
  during it. If your proxy has an idle timeout shorter than the waits you allow, it will drop
  the connection before the sleep returns - either raise the proxy timeout or lower these caps
  to fit it.
- **Deploys**: a turn parked in a long sleep delays graceful shutdown; expect such turns to be
  killed by a rolling restart.

### Subagents / Sub-Conversations (`atlas_launch_subagent`)

A conversation can delegate work to subagents through the built-in `atlas_launch_subagent`
tool (issue #925). A subagent is a sub-conversation: the model supplies a `workspace`, a
`model` and a `prompt`; the call returns the new conversation's id and a run id immediately
and does not wait for it to finish. The child's transcript is its own conversation in the
user's history.

`atlas_discover_subagent_options` returns the models the main chat model picker offers the
user: the static `models` their groups allow plus the team models of each Enterprise LiteLLM
gateway they may use (issue #1227). With compliance levels enabled, only models approved for the
conversation's current level are listed, since launching on any other is refused.

#### Tool names and the deprecated aliases

The subagent tools were renamed in issue #1141, because `atlas_launch` read as starting an
ATLAS instance rather than delegating a task. The tools panel lists them under a
**Subagents** heading:

| Tool | Shown as | Deprecated alias |
|---|---|---|
| `atlas_launch_subagent` | Launch Subagent | `atlas_launch` |
| `atlas_get_subagent_runs` | Get Subagent Runs | `atlas_get_runs` |
| `atlas_get_subagent_result` | Get Subagent Result | `atlas_result` |
| `atlas_follow_up_subagent` | Follow Up Subagent | `atlas_follow_up` |
| `atlas_discover_subagent_options` | Discover Subagent Options | `atlas_discover_launch_options` |

Parameters and return values are unchanged. The `get_subagent_*` tools only ever cover the
sub-conversations the calling conversation launched, which is why they carry the subagent
name; runs started from the browser or through the [agent-runs API](agent-runs-api.md) are
not subagents and are not reachable through them.

**Transition.** The old names remain callable as deprecated aliases, so existing agents,
saved prompts, stored tool selections, saved workspaces and API clients keep working without
changes:

- A tool call under an old name runs the renamed tool. Each such call is logged at INFO as
  `Deprecated tool name <old> called; running it as <new>`, so you can see what still
  depends on an alias.
- A tool selection that carries an old name enables the renamed tool. Only the new names
  are advertised to the model and listed in the tools panel.
- A [hook](hooks.md) matcher written against either spelling fires for a call under the
  other one, so a deny or approval policy is neither retired by the rename nor bypassed
  through an alias.
- A mandatory-approval rule written under either spelling applies to a call under the other
  one. In `mcp.json` these rules use the tool's short name under its server, not the
  fully qualified name in the table above: `"atlas": {"require_approval": ["launch_subagent"]}`
  (an existing `["launch"]` keeps working).
- Tool-call hook payloads (`PreToolUse`, `PermissionRequest`, `PostToolUse`) report the
  tool's current name in `tool_name` even when the model called a deprecated alias, and
  the spelling actually used in `tool_name_called`. A hook script that compares
  `tool_name` against an old name should be updated to the new one.
- `UserPromptSubmit` payloads list `selected_tools` as the client sent them, so they may
  hold either spelling. A script that keeps its own list of built-in tools (for example a
  copy of `hook-examples/user_prompt_submit_strip_implied_search.py`) should add the new
  names; until it does it treats them as unknown tools.

Move prompts, hook scripts and clients to the new names when convenient. No removal is
scheduled; if the aliases are ever retired, the release that does it will list the removal
under Breaking Changes.

The settings below keep their existing names (`FEATURE_ATLAS_LAUNCH_ENABLED`,
`ATLAS_LAUNCH_MAX_DEPTH`, `ATLAS_LAUNCH_MAX_CHILDREN_PER_RUN`); no configuration change is
needed.

```bash
# Expose the atlas_launch_subagent tool (default: false). Only effective when chat history and
# agent mode are also enabled, since a launched run is a background run.
FEATURE_ATLAS_LAUNCH_ENABLED=false

# How deep sub-conversations may nest (default: 2). A user-started run is depth 0, the
# sub-conversation it launches is depth 1; a launch past this depth is refused.
ATLAS_LAUNCH_MAX_DEPTH=2

# How many sub-conversations one run may have in flight at once (default: 3).
ATLAS_LAUNCH_MAX_CHILDREN_PER_RUN=3
```

- **The workspace is the capability boundary.** The child gets that workspace's tools and data
  sources and nothing else, and cannot reach another user's workspaces at all. The tool list is
  re-filtered through the caller's ACLs at launch time; the data sources are authorized per
  source by group (and compliance level) when the child actually queries them, exactly as they
  are for a turn the user runs themselves. Either way a workspace cannot widen what its owner
  can already reach.
- **`MAX_CONCURRENT_RUNS_PER_USER` still applies** on top of the caps above, so this feature
  does not raise a user's ceiling on concurrent runs.
- **Stopping a conversation stops the ones it launched**, including deeper descendants, and the
  same cascade applies when a run is stopped by `MAX_RUN_WALL_CLOCK_SECONDS`.
- **Tool approval**: approving the `atlas_launch_subagent` call is the approval for the sub-conversation's
  own tool calls - and a launched run now appears in the history list while it executes (titled
  by its prompt), so an approval that does pause it has a visible place to be answered from.
  Tools an admin has pinned to mandatory approval (`FORCE_TOOL_APPROVAL_GLOBALLY` or
  per-tool config) are exempt from that approval and from the client's auto-approve: they still
  prompt inside the sub-conversation, which pauses until the user opens it. Only those tools
  prompt; the sub-conversation's other tools run without asking. Keep such tools out of
  workspaces you expect to hand off. A running sub-conversation cannot be steered: a message sent
  to it is refused until it finishes (stop it, or wait).
  **Contract for admins:** one approval of the launch call authorizes every tool in the chosen
  workspace that is not admin-gated, and the sub-conversation runs those tools unattended, on
  arguments the model picks, with no further prompt. The launch approval prompt shows the task and
  workspace, not a per-tool list. If a tool must never run without a person looking at each call,
  pin it with `require_approval: true` (or set `FORCE_TOOL_APPROVAL_GLOBALLY`); if the policy cannot
  be read, every tool is treated as pinned.
- **Follow-ups**: the same flag also exposes `atlas_follow_up_subagent`, which sends the next message
  to a finished sub-conversation. It runs as a new turn of that sub-conversation on the model,
  tools and data sources it was launched with, re-checked against the user's access at that
  moment (a tool it loses stays lost; a data source that cannot be authorized for one turn is
  skipped for that turn and named in the result), and counts against
  `ATLAS_LAUNCH_MAX_CHILDREN_PER_RUN` like a launch while it runs. A follow-up to a
  sub-conversation that is still working, or from a turn at a different compliance level, is
  refused. Sub-conversations stay reachable for follow-ups for 30 minutes after they finish.
- **Cost**: every launched run is a full agent run on the model it names. Raising the caps
  raises the worst-case spend of a single user message multiplicatively, and every follow-up
  is another full agent run.

### External Agent Runs API

A trusted service can launch, poll, follow up and cancel agent runs on behalf of any user over
REST, authenticated by one master key (issue #1105). See
[Agent Runs REST API](agent-runs-api.md) for the endpoints, approval rules and limits.

```bash
# Off by default; also requires chat history and agent mode.
FEATURE_AGENT_RUNS_API_ENABLED=false
# Master bearer key, at least 32 characters. Grants launching runs as any user.
AGENT_RUNS_API_KEY=
```

### Agent Mode Availability and Step Budget

- `FEATURE_AGENT_MODE_AVAILABLE` (default `true`) is the admin kill switch for agent mode in the
  web UI: when `false`, the toggle is hidden and turns are never sent with `agent_mode` set, even
  for browsers whose saved preference has agent mode enabled.
- Agent mode is **on by default** in the web UI (issue #849). A browser that has never made a
  choice starts enabled; a stored explicit "off" preference is honored, and users can still turn
  it off. Only browsers with no stored choice see the new default.
- `AGENT_MAX_STEPS` (default `10`) is the ceiling on loop steps per turn. Client-supplied step
  counts are clamped to it server-side, and the value is exposed as `agent_max_steps` by
  `/api/config` and `/api/config/shell` so the web UI's **Max Agent Iterations** slider (Tools and
  Settings → General) can bound itself to the same ceiling -- the slider's upper end always shows
  the configured ceiling, and stored user values above it are clamped in the UI and in the request
  payload.

### LLM Retry on Transient Failures

High-traffic LLM services can reject calls with rate-limit (429), timeout, or server (5xx) errors.
Atlas retries those transient failures automatically with exponential backoff (1s base, doubling
per attempt, up to 0.5s of jitter) on both streaming and non-streaming calls (issue #919).
Deterministic failures -- rejected requests (400), authentication errors, and context-window
overflows -- are never retried.

```bash
# Number of retries AFTER the first attempt (default: 5, so up to 6 calls).
# 0 disables retries entirely.
LLM_MAX_RETRIES=5

# Cap on the CUMULATIVE time spent waiting between attempts, in seconds
# (default: 300 = 5 minutes). The final sleep is shortened so the total never
# exceeds this; once the budget is spent, the underlying error surfaces.
LLM_RETRY_MAX_WAIT_SECONDS=300
```

- **Scope**: retries cover the streaming path (the main chat flow) and plain/RAG/tools calls. Once
  a streaming response has already yielded a token to the user, a later failure is reported
  instead of retried -- restarting the stream would duplicate the partial answer.
- **User experience**: during backoff the chat shows nothing for that turn, then either the answer
  begins normally or the usual error message arrives. The maximum user-visible wait per LLM call is
  therefore roughly `LLM_RETRY_MAX_WAIT_SECONDS` plus the provider latency of each attempt; with
  the defaults and a 1s base delay, five retries wait about 31s in total, well under the cap.
- **Reverse proxies**: same consideration as `atlas_sleep` above -- a turn waiting out a backoff
  sends nothing over its WebSocket; keep proxy idle timeouts longer than the cap you configure.

### HTTPS on the ATLAS Port

ATLAS serves plain HTTP by default and expects a proxy in front to terminate
HTTPS. To encrypt the hop between that proxy and ATLAS as well, give it a
certificate:

```bash
# PEM certificate chain and its private key (not encrypted). Set both or neither.
ATLAS_TLS_CERT_FILE=/etc/atlas/tls/tls.crt
ATLAS_TLS_KEY_FILE=/etc/atlas/tls/tls.key
```

- The port then serves only HTTPS and WSS. Switch the proxy's upstream and any
  health check to `https` at the same time. The certificate should name the host the
  proxy connects to, and the proxy should trust its CA.
- **Renewal**: when the files change, new connections get the new certificate
  within about 10 seconds. Open connections, such as chats, are not interrupted. If the
  new files cannot be loaded, ATLAS logs a warning and keeps the previous certificate.
  `atlas-server --reload` and `--workers` need a restart instead.
- ATLAS does not start with only one of the two set, or with files it cannot read. Nor
  does it when started as `uvicorn main:app` (as `agent_start.sh` does), which does not use these
  settings and would serve plain HTTP: use `python main.py` or `atlas-server`.
- TLS 1.2 and 1.3, with forward-secret AEAD cipher suites only.
- Bundled MCP servers that download files from ATLAS over
  `CHATUI_BACKEND_BASE_URL` (default `http://127.0.0.1:8000`) need it set to an
  `https` URL whose name is in the certificate. For a private CA, also set both
  `REQUESTS_CA_BUNDLE` and `SSL_CERT_FILE` (the servers use different HTTP clients) to a
  bundle with that CA and the public ones: it replaces the default bundle, for ATLAS's own
  outgoing connections too. With `BACKEND_PUBLIC_URL` set, downloads go through that URL instead.
- This does not replace the proxy: authentication, HSTS and public certificates stay there.

### WebSocket Keepalive

The server pings every open chat WebSocket to keep intermediaries from idling
it out and to detect browsers that vanished without closing the socket. Two
independent settings control it (issue #1265); both are passed to Uvicorn by
`atlas-server` and `python atlas/main.py`, and both must be positive integers:

```bash
# Seconds between server pings (Uvicorn ws_ping_interval, default: 15).
WEBSOCKET_KEEPALIVE_INTERVAL_SECONDS=15

# Seconds to wait for the client's pong before closing the socket as dead
# (Uvicorn ws_ping_timeout, default: 120).
WEBSOCKET_KEEPALIVE_TIMEOUT_SECONDS=120
```

- **Interval**: keep it below the idle timeout of every proxy and load balancer
  in front of Atlas (often 60s), so a quiet socket -- for example during
  `atlas_sleep` or an LLM retry backoff -- still carries traffic.
- **Timeout**: how long a missing pong is tolerated. A longer timeout avoids
  dropping a slow or briefly suspended browser tab; a shorter one frees the
  resources of dead connections sooner. Before #1265 a single variable set
  both values, so the timeout equalled the interval.
- A socket closed by the timeout reconnects automatically in the browser.

### Dictation and Read-Aloud

Speech-to-text and text-to-speech are optional, off by default, and configured
independently of the chat models with `FEATURE_AUDIO_STT_ENABLED` /
`FEATURE_AUDIO_TTS_ENABLED` and the `AUDIO_STT_*` / `AUDIO_TTS_*` variables.
See [Dictation and Read-Aloud](audio-stt-tts.md) for every setting, a Speaches
example, gateway configuration, limits and retention. Enabling text-to-speech
adds `media-src 'self' blob:` to the Content Security Policy when the policy
has no `media-src` of its own.

### Welcome Screen Message

The paragraph under the logo on the empty chat screen can be replaced per deployment with the `VITE_WELCOME_MESSAGE` frontend build-time variable (issue #1072):

```bash
VITE_WELCOME_MESSAGE="Choose a model to begin. Contact your administrator for help."
```

*   **Build-time only.** Like the other `VITE_*` settings, the value is compiled into the frontend bundle when `npm run build` runs; changing it requires a rebuild. There is no backend setting or runtime API. For container images, pass it as a build argument: `docker build --build-arg VITE_WELCOME_MESSAGE="..." .`
*   **Default.** When the variable is unset, empty, or whitespace-only, the original text is shown unchanged: "Select a model and start chatting. To explore available tools, click the Tools and Settings button (a gear with a wrench) or to view files, click the Folder icon in the top right."
*   **Plain text.** The value is rendered as text, not HTML; any markup in it is displayed literally. Wrapping and styling match the default message.
*   The resolved value is printed with the other branding variables in the `[atlas-ui-3] Vite build-time environment` log at the start of a frontend build.

## Time Injection (issues #823, #1275)

Each user message sent to the model starts with a short tag giving the date and time that
message was sent, for example:

```
<message_time>2026-12-06 14:30 UTC; about 45 minutes after the previous user message</message_time>

What changed since this morning?
```

The latest user message is the current turn, so its tag tells the model what "now" is. When
the gap since the previous user message meets `SYSTEM_PROMPT_TIME_REFRESH_MINUTES`, the tag
also says how long it has been, so the model can reason about long pauses (a status may have
resolved, a deadline may have passed).

```bash
# Turn time injection off entirely (default true). When false the model gets no
# date/time information from ATLAS.
TIME_INJECTION_ENABLED=true
# IANA timezone name for the displayed time (default UTC). Unknown names fall
# back to UTC. No per-user timezone plumbing is required.
SYSTEM_PROMPT_TIMEZONE=UTC
# Add the elapsed-time note when the gap between a user message and the
# previous one meets/exceeds this many minutes (default 5; 0 drops the note
# but still sends the date/time).
SYSTEM_PROMPT_TIME_REFRESH_MINUTES=5
```

- **The system prompt is never changed.** Until #1275 the time was appended to the system
  prompt on every turn. Prompt caching (Anthropic, Bedrock, OpenAI) matches requests by
  exact prefix, so a timestamp in the system prompt meant nothing after it could be read
  from cache once turns were a minute apart. The default prompt, a custom prompt and the
  team-prompt platform message are now sent exactly as written.
- **Earlier turns stay cacheable.** Each tag is rendered from the message's stored
  timestamp, never from the clock, so a message carries the same tag on every later turn
  and the request prefix is byte-identical from one turn to the next. The stored
  conversation history is not modified; the tag is added only to the outgoing request.
- **Attachments**: when images or PDFs are attached inline, the tag sits at the start of
  the message's text block.
- **Searches use the user's words**: the tag is removed before the last user message is
  used as a RAG query (and from the conversation sent to v1 HTTP RAG backends) and before
  it is quoted in the tool-synthesis prompt.
- **Names**: `SYSTEM_PROMPT_TIMEZONE` and `SYSTEM_PROMPT_TIME_REFRESH_MINUTES` keep their
  pre-#1275 names, so existing deployments need no change.

## Security Configuration (CSP and Headers)

The application includes security headers middleware that sets browser security policies. These are configured via environment variables in `.env`.

### Content Security Policy (CSP)

The `SECURITY_CSP_VALUE` environment variable controls the Content Security Policy header, which restricts what resources the browser can load. This is critical for preventing XSS attacks.

**Default Configuration:**
```bash
SECURITY_CSP_VALUE="default-src 'self'; img-src 'self' data: blob:; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-src 'self' blob: data:; frame-ancestors 'self'"
```

**Key Directives:**
- `default-src 'self'` - Only allow resources from the same origin by default
- `img-src 'self' data: blob:` - Allow images from same origin, data URIs, and blob URLs
- `script-src 'self'` - Only allow JavaScript from same origin
- `style-src 'self' 'unsafe-inline'` - Allow CSS from same origin and inline styles
- `frame-src 'self' blob: data:` - Allow iframes from same origin, blob, and data URIs
- `frame-ancestors 'self'` - Prevent the app from being embedded in external iframes

### Allowing External Iframes

**IMPORTANT:** If your MCP tools need to display external content using iframes (dashboards, visualizations, web applications), you MUST add those domains to the `frame-src` directive.

**Example - Allow specific external domains:**
```bash
SECURITY_CSP_VALUE="default-src 'self'; img-src 'self' data: blob:; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-src 'self' blob: data: https://dashboard.example.com https://analytics.corp.com https://www.sandia.gov/; frame-ancestors 'self'"
```

**Security Considerations:**
- Only add domains you trust and control
- Be specific with full URLs (include `https://` and trailing path if needed)
- Wildcard subdomains (`https://*.example.com`) are supported but less secure
- Document which MCP servers require which domains in your `mcp.json` descriptions

**Troubleshooting:** If iframes appear blank or don't load, check your browser's console for CSP violation errors. The error message will tell you which domain needs to be added to `frame-src`.

### Other Security Headers

Additional security headers can be configured in `.env`:

```bash
# Enable/disable specific headers (default: true)
SECURITY_CSP_ENABLED=true
SECURITY_XFO_ENABLED=true
SECURITY_NOSNIFF_ENABLED=true
SECURITY_REFERRER_POLICY_ENABLED=true

# Header values
SECURITY_XFO_VALUE=SAMEORIGIN
SECURITY_REFERRER_POLICY_VALUE=no-referrer
```

For more details on security headers implementation, see `atlas/core/security_headers_middleware.py`.
