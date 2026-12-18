# AGENTS.md

Last updated: 2026-12-18

This project is developed for the U.S. Department of Energy (DOE). Operational security (OPSEC) requirements apply to all project artifacts -- see the Security section for details. Note: `AGENTS.md` is an industry-standard configuration format recognized by all major AI coding agents. The filename itself is not an OPSEC violation.

This file provides guidance to AI coding agents (Claude Code, GitHub Copilot, Google Gemini, etc.) when working with code in this repository.

## Ground Rule: Investigate Before Answering

**Always investigate the actual repository before answering any diagnostic, architectural, or debugging question.** Do not rely on memory, prior conversation context, or assumptions about how the code "probably" works. Read the relevant files, grep for the real symbols, run the tests, and check git history as needed. If you are asked *why* something behaves a certain way, *where* something lives, *how* a flow is wired, or *what* is broken — open the code and verify before responding. A confident-sounding answer built on stale assumptions is worse than a short delay to check. When an investigation would be expensive, say so and ask the user before guessing.

## Product Direction: The Agent Loop Is a First-Class Citizen

The in-app agent loop inside ATLAS is a **first-class citizen** of the product, on equal footing with the core capabilities — **chat, RAG, and MCP tools**. The ATLAS app invests in the in-chat agent loop directly: agent mode, multi-step tool use, streaming, and the surrounding UX are primary surfaces, not secondary ones. Requests that deepen the in-chat agent loop (new tool-use behaviors, richer agent UX, better step/progress surfacing, agent-scoped governance hooks) are in-scope and welcome.

## Project Overview

Atlas UI 3 is a full-stack LLM chat interface with Model Context Protocol (MCP) integration, supporting multiple LLM providers (OpenAI, Anthropic Claude, Google Gemini), RAG, and agentic capabilities.

**Tech Stack:**
- Backend: FastAPI + WebSockets, LiteLLM, FastMCP
- Frontend: React 19 + Vite 7 + Tailwind CSS
- Python Package Manager: **uv** (NOT pip!)
- Configuration: Pydantic with YAML/JSON configs

**PyPI Packaging**: CI bundles the frontend into `atlas/static/` before building the wheel; at runtime `atlas/main.py` checks `atlas/static/` first (package install) then falls back to `frontend/dist/` (local dev).

**Dependency Management**: All Python dependencies are in `pyproject.toml` (single source of truth); no `requirements.txt`. Use `uv pip install -e ".[dev,mcp-demos]"` for development. The `mcp-demos` extra holds the data-science and document packages the bundled demo MCP servers import at startup (e.g. `pptx_generator` needs `python-pptx`); without it those servers fail tool discovery.

**Version Bumps**: Update both `pyproject.toml` and `atlas/version.py` atomically in the same commit.

**LLM Streaming**: The frontend buffers tokens with `setTimeout(30ms)` -- never use `requestAnimationFrame` for token flushing as it breaks progressive rendering.

## Installation

### As a Python Package

```bash
pip install atlas-chat       # or: uv pip install atlas-chat
atlas-chat "Hello" --model gpt-4o
atlas-server --port 8000

# Programmatic use
from atlas import AtlasClient
client = AtlasClient()
result = await client.chat("Hello!")
```

### For Development

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh   # one-time
uv venv && source .venv/bin/activate
uv pip install -e ".[dev,mcp-demos]"   # mcp-demos: deps the bundled demo MCP servers need
bash agent_start.sh   # builds frontend, starts backend, seeds/mocks
```

Manual alternative:
```bash
cd frontend && npm install && npm run build
cd atlas && python main.py  # don't use uvicorn --reload
```

## Style and Conventions

**No Emojis**: No emojis anywhere in the codebase. If you find one, remove it.

**File Naming**: Use descriptive names (e.g., `chat_service.py`, `mcp_tool_manager.py`), not generic ones (`utils.py`, `helpers.py`). Exception: top-level entry points like `atlas/main.py`.

**File Size**: Prefer 400 lines or fewer.

**Documentation**: PRs must update relevant docs in `/docs` (architecture, features, API, config, troubleshooting). The docs tree is organized by audience and lifecycle — see [`docs/README.md`](./docs/README.md) for the area map and the "Where does a new doc go?" table. In short: operator guides → `admin/`; durable contributor reference → `developer/`; end-user feature how-tos → `user-guide/`; dated records of how a feature was built → `developer/design-notes/`; proposals for unstarted work → `planning/`; shipped/abandoned plans → `archive/` (excluded from the AI doc bundle). Add every new doc to its directory's `README.md` index — `scripts/check-docs.sh` (run in the Build Artifacts workflow) fails the build on orphaned docs or broken relative links. Filenames are `kebab-case`.

**Changelog**: Do **not** edit `CHANGELOG.md` in normal PRs. Add a changelog fragment at `changes/<id>.<type>.md` instead — `<id>` is the issue or PR number and `<type>` is one of `breaking`, `feature`, `fix`, `security`, `internal` (e.g. `changes/1042.feature.md`). Write 1-2 sentences of user-facing release notes; see [`changes/README.md`](./changes/README.md). At release time the workflows compose the fragments into `CHANGELOG.md` grouped by type, so `CHANGELOG.md` is generated, never a merge hotspot. CI validates fragment names/types and fails a normal PR that edits `CHANGELOG.md` directly (release branches are exempt).

**Releases**: Atlas ships from `main` on a weekly, fully automated cadence via `release-weekly.yml` (Mondays 14:00 UTC, plus `workflow_dispatch`). A release is a version-bump PR, then a tag, then a GitHub Release — no stabilization branch, no back-merge. The workflow skips a week with no `## [Unreleased]` entries and no `changes/` fragments. Full runbook at [docs/developer/release-process.md](./docs/developer/release-process.md).

What the automation does each week (and the manual fallback, if it is broken):

1. Determine the next version from the **highest *published* release** (`gh release list` / git tags / PyPI), not from `pyproject.toml` on `main` — the bump lands on `main`, so `main` already equals the *last shipped* version. The automated bump defaults to MINOR.
2. One commit bumping `atlas/version.py` and `pyproject.toml` together, plus `CHANGELOG.md`: the `changes/` fragments are first composed into `## [Unreleased]` (grouped by type, consumed files deleted), then `## [Unreleased]` becomes `## [X.Y.Z] - YYYY-MM-DD` with a fresh empty `## [Unreleased]` above it, plus a refreshed `uv.lock`. The workflow opens this as a PR and merges it once CI is green.
3. Tag the merge commit `vX.Y.Z` and push the tag. This triggers `quay-publish.yml`.
4. `gh release create vX.Y.Z --verify-tag --notes-file <that CHANGELOG section>`. Publishing the Release triggers `pypi-publish.yml`, which builds the frontend, bundles it into the wheel, uploads to PyPI, and attaches the dists to the Release.

CI on the bump PR is the gate. The version bump, change check, and release-note extraction live in `scripts/release_bump.py`. `pypi-publish.yml` builds the artifact that actually ships, so **don't build a wheel locally** — the only manual confidence step beyond CI is the optional real-LLM smoke test in the runbook. Publishing is one-way: PyPI versions cannot be replaced, only yanked and superseded by a patch release.

`release-cut.yml` is now manual-only and opens a draft `release/YYYY.MM` PR with a checklist. Use it only when a release genuinely needs a stabilization window — a freeze with cherry-picks while `main` keeps moving. For an ordinary release, the weekly automation is the flow; the branch, the checklist PR, and the back-merge are overhead that buys nothing when `main` is already shippable.

**Date Stamps**: Point-in-time records (anything in `developer/design-notes/` or `archive/`) carry a `YYYY-MM-DD` date in the filename (`topic-YYYY-MM-DD.md`). Evergreen reference docs instead carry a `Last updated: YYYY-MM-DD` line near the top — don't date their filenames, so links stay stable as they're revised.

## Claude Code Agents

**test-report-runner**: Run frequently after code changes to verify tests pass.

**final-checklist-reviewer**: Run once at the end of a PR to validate requirements, standards, and quality gates.

## Tests

Run all tests before marking work as finished:

```bash
bash run_test_shortcut.sh          # quick shortcut
./test/run_tests.sh all            # full suite (~2 min, NEVER CANCEL)
./test/run_tests.sh backend        # ~5 seconds
./test/run_tests.sh frontend       # ~6 seconds
./test/run_tests.sh e2e            # ~70 seconds (may need auth config)
cd frontend && npm test            # Vitest directly
```

**Linting (run before every commit):**
```bash
ruff check atlas/ || (uv pip install ruff && ruff check atlas/)
cd frontend && npm run lint
```

**Before committing:** lint, test, build frontend, verify in browser at http://localhost:8000.

**Before creating/merging a PR:** run `cd frontend && npm run lint` and any PR validation scripts.

## Architecture Overview

### Backend: Clean Architecture Pattern

```
atlas/
   main.py              # FastAPI app + WebSocket endpoint at /ws, serves frontend/dist
   __init__.py          # Package exports (AtlasClient, ChatResult)
   atlas_client.py      # Python API client for programmatic use
   atlas_chat_cli.py    # CLI tool entry point
   server_cli.py        # Server CLI entry point (atlas-server)
   infrastructure/
      app_factory.py    # Dependency injection - wires LLM (LiteLLM), MCP, RAG, files, config
   application/
      chat/
         service.py     # ChatService - main orchestrator and streaming
         agent/         # Native agentic loop (single tool_choice=auto strategy)
         utilities/     # Helper functions
   domain/
      messages/         # Message and conversation models
      sessions/         # Session models
      rag_mcp_service.py # RAG over MCP discovery/search/synthesis
   interfaces/          # Protocol definitions (abstractions)
      llm.py            # LLMProtocol
      tools.py          # ToolManagerProtocol
      transport.py      # ChatConnectionProtocol
   modules/
      llm/              # LiteLLM integration
      mcp_tools/        # FastMCP client, tool/prompt discovery, auth filtering
      rag/              # RAG client
      file_storage/     # S3 storage (mock and MinIO)
      prompts/          # Prompt provider
      config/
         config_manager.py  # Pydantic configs + layered search
   core/
      middleware.py     # Auth, logging
      auth.py           # Authorization
      compliance.py     # Compliance-levels load/validate/allowlist
      otel_config.py    # OpenTelemetry
   routes/              # HTTP endpoints
```

### Frontend: Context-Based State Management

```
frontend/src/
   contexts/         # React Context API (no Redux)
      ChatContext    # Chat state (messages, selections, canvas)
      WSContext      # WebSocket lifecycle
      MarketplaceContext  # MCP server discovery
   components/       # UI components
   hooks/            # Custom hooks (useMessages, useSelections, etc.)
   handlers/         # WebSocket message handlers
```

### Key Architectural Patterns

1. **Protocol-Based DI**: Uses Python `Protocol` (structural subtyping) instead of ABC for loose coupling

2. **Single Native Agent Loop**: Agent mode uses one loop — the `agentic` strategy. The model receives the real user tools with `tool_choice="auto"` and manages its own control flow: it calls one or more tools (executed in parallel), sees the results, and decides again; a text-only response (no tool calls) signals completion. There are no scaffolding "control tools" (`finished`, `agent_decide_next`) and tool choice is never forced. The older `react`/`think-act`/`act` strategies were removed (PR #664) because forced `tool_choice="required"` was unsupported by several providers and the control-tool parsing was fragile. `AGENT_LOOP_STRATEGY` (and the `agent_loop_strategy` request field) are still accepted for backward compatibility but always resolve to the agentic loop.

3. **MCP Transport Auto-Detection**: Detects stdio, HTTP, or SSE based on config

4. **Two-Layer Configuration**: User config in `config/` (created by `atlas-init`) overrides package defaults in `atlas/config/`. Set `APP_CONFIG_DIR` to customize. `atlas-server` auto-detects a `config/` directory next to the loaded `.env` file.

5. **Multi-Tool Calling**: All agent loops execute multiple tool calls from a single LLM response in parallel via `asyncio.gather`; individual failures become error `ToolResult`s so other tools still succeed.

### Frontend Patterns

**Config Loading**: Three-phase startup: (1) localStorage cache, (2) `/api/config/shell` for feature flags/models, (3) full `/api/config`. New UI-affecting config fields should go in the shell endpoint.

**Polling**: All polling must use exponential backoff with jitter. Use `usePollingWithBackoff` hook. Never use bare `setInterval`.

**RAG+Tools**: When both RAG and tools are active, RAG `is_completion=True` responses must NOT short-circuit the LLM call; inject as context so tools remain available.

**RAG Activation vs Selection**: Data sources are only sent to backend when RAG is explicitly activated (`ragEnabled` toggle or one or more selected sources). Selecting sources only marks availability.

**User Settings Roam With the User (issue #1306)**: Anything a user chooses for themselves -- selections, model, toggles, preferences -- must follow them across browsers and devices when roaming settings are enabled (`FEATURE_USER_SETTINGS_SYNC_ENABLED`, opt-in). Store it per user on the server (the `user_settings` row via `/api/user-settings`, `atlas/modules/chat_history/user_settings_repository.py`), keyed by the authenticated identity; `localStorage` is only a cache, never the source of truth. To add a setting: add the key to the closed shape in `user_settings_repository.py` and `user_settings_routes.py`, to `WORKING_CONTEXT_KEYS` in `frontend/src/utils/workingContext.js`, and to the snapshot/apply wiring in `ChatContext.jsx`; revalidate restored references against what the user may use, never write before hydrating from the server, and surface save failures to the user. Purely per-device presentation (sidebar width, collapsed panels) may stay browser-local; say so in a comment.

## UI Design Principles

These principles apply to all new or changed frontend work. You do not need to rewrite existing components just to follow them.

### Consistent Interaction Patterns and Progressive Disclosure

The same type of interaction should work the same way throughout ATLAS. If a user learns how something works in one place, they should be able to apply that knowledge of how it works to the rest of the application.

- Use the same pattern for menus, selectors, popovers, dialogs and information panels.
- Keep the main interface simple and show additional details only when the user asks for them.
- If a menu item needs more information, use the same information affordance everywhere, such as an `(i)` icon.
- Show additional information the same way for tools, models, personas, prompts, and any other selectable item.
- Add an `(i)` icon only if the description is longer than one line. Short, obvious items do not need one.

For example: if the tools panel or menu shows a description behind an `(i)` icon, the model selector and the prompt selector should do the same. One should not use a floating box while another shows a paragraph on the screen.

Principle: Consistency is more important than optimizing each screen separately. Therefore, extra complexity should appear when it is needed, not for all users all the time.

### One Concept, One Interaction

When the same concept appears in several places, it should use the same interaction and, ideally, the same shared component.

- Before building something new, check `frontend/src/components/` and `frontend/src/hooks/` in case something already does the job.
- Keep selection, search, filtering, disabled states, keyboard navigation, and access to additional information the same across the application.
- Create a new interaction pattern only when the existing ones cannot reasonably cover the need.
- If you make an intentional exception, explain it in the PR description and in a comment next to the component.

Examples: tool selectors should behave the same wherever the user chooses tools. Entering per-user LLM keys already reuses `TokenInputModal` instead of a separate dialog. Periodic checks already go through `usePollingWithBackoff` instead of a different timer in each feature.

Principle: Learn an interaction once and use it everywhere.

### Conversation Over Instructions and Configuration

**The chat interface should prioritize conversation over instructions and configuration.** Avoid persistent instructional text, redundant labels, and secondary configuration controls that unnecessarily compete with the conversation. Prefer contextual help, tooltips, and progressive disclosure where appropriate.

For example, the composer no longer shows a persistent "Press Shift + Enter for new line" hint (issue #1270); the shortcut still works.

### Agent Scope, Actions, and Authority Stay Visible

**Clearly communicating the scope, actions, and authority of AI agents is critical for national security applications.** The interface must enable users to understand what an agent is authorized to do, what tools and resources it can access, what actions it is taking or has taken, and when human approval is required. Security-relevant information, data classification, approval state, and meaningful changes in agent permissions must remain clear and discoverable. UI simplification must not come at the expense of transparency, accountability, or informed human oversight.

Distinguish between unnecessary interface clutter and information essential to understanding and controlling agent behavior.

### Security-Level Restrictions Disable; Authorization Restrictions Hide

**Security-level restrictions should disable discoverable resources rather than hide them. Authorization restrictions should prevent unauthorized discovery entirely. The interface should clearly communicate why a resource is unavailable without exposing unauthorized information.** (issue #1333)

These are two different rules and must not be merged into one "is it visible" check:

- **Security level (compliance level)**: a model, MCP server (with its tools and prompts) or data source the user may discover but the selected level does not permit stays listed, greyed out and unselectable, with the fixed explanation `SECURITY_LEVEL_UNAVAILABLE` ("Unavailable at the selected security level.") from `frontend/src/utils/complianceAccess.js`. Use that constant and `isSecurityLevelRestricted`; do not write a second wording or a second rule. Resource lists stay the same when the level changes; only availability changes. A selection that becomes incompatible is deselected and the user is told (`utils/securityLevelNotice.js`).
- **Authorization (`groups`, per-user ACLs)**: a resource the user is not authorized for is filtered out on the server and never reaches the browser -- no row, no name, no description, no classification. Never return such a resource "disabled" and never explain its absence in a way that reveals it exists.
- **Other availability problems** (missing API key, server waiting on sign-in, server unreachable) keep their own wording so a user can tell them from a security-level restriction.
- **The server is the boundary.** Disabling a control in the UI enforces nothing. Every turn is checked server-side (`application/chat/policies/classification_policy.py`, the RAG services, the authorization filters), independently of what the client displays or sends. `atlas/tests/test_security_level_restricted_discovery.py` pins both halves: restricted-but-authorized resources are listed with their classifications, unauthorized ones are absent, and a crafted turn is refused.

## Configuration

### Config Files
- **LLM**: `atlas/config/llmconfig.yml` (user overrides in `config/llmconfig.yml`)
- **MCP Servers**: `atlas/config/mcp.json` (user overrides in `config/mcp.json`)
- **RAG Sources**: `atlas/config/rag-sources.json` (user overrides in `config/rag-sources.json`)
- **Help**: `atlas/config/help.md` (Markdown; user override in `config/help.md`)
- **Compliance Levels**: `atlas/config/compliance-levels.json`
- **MCP Examples**: `atlas/config/mcp-example-configs/`
- **Environment**: `.env` (copy from `.env.example`)
- **Helm chart**: `deploy/helm/values.yaml` (`env`, `secrets`) and `deploy/helm/files/config/` mirror all of the above; see "Helm Chart" below

### Feature Flags (AppSettings)
- `FEATURE_TOOLS_ENABLED` - MCP tools
- `FEATURE_RAG_MCP_ENABLED` - RAG over MCP
- `FEATURE_COMPLIANCE_LEVELS_ENABLED` - Compliance level enforcement
- `FEATURE_COMPLIANCE_LEVEL_REQUIRED` - Require a concrete compliance level per turn (no "All Levels"); `COMPLIANCE_DEFAULT_LEVEL` picks the starting level
- `FEATURE_AGENT_MODE_AVAILABLE` - Agent mode UI toggle
- `FEATURE_WORKSPACES_ENABLED` - Named workspaces in the persistent database; independent of `FEATURE_CHAT_HISTORY_ENABLED` (which still alone decides whether conversations are stored)
- `FEATURE_USER_SETTINGS_SYNC_ENABLED` - Per-user working context stored server-side (opt-in, default off; effective only with chat history or workspaces enabled)
- `FEATURE_AUDIO_STT_ENABLED` / `FEATURE_AUDIO_TTS_ENABLED` - Dictation and read-aloud over OpenAI-compatible audio endpoints (`AUDIO_STT_*` / `AUDIO_TTS_*`; independent of the chat models; see `docs/admin/audio-stt-tts.md`)
- `VITE_FEATURE_ANIMATED_LOGO` - Animated logo (build-time Vite flag; must also be added to `Dockerfile` ARG and `test_docker_env_sync.py` exclusion list)
- `VITE_FEATURE_RAG_CITATIONS` - Perplexity-style inline citations & collapsible Sources section for RAG responses (build-time Vite flag; defaults to `false`; must also be added to `Dockerfile` ARG and `test_docker_env_sync.py` exclusion list)
- `FEATURE_RETRO_THEMES_ENABLED` - Retro Design System theme gallery in Settings (run-time; defaults to `false`; a saved retro theme falls back to its Light/Dark base mode when off)
- `VITE_FEATURE_RETRO_THEMES` - Includes the 53 retro themes and their CSS in the bundle (build-time Vite flag; defaults to on, only `false` compiles them out; in `Dockerfile` ARG and `test_docker_env_sync.py` exclusion list)

### Helm Chart: Keep Every Setting and Config File in Sync

`deploy/helm/` is the supported Kubernetes/OpenShift deployment (guide: `docs/admin/helm-chart.md`). **Every environment variable and every config file or config option ATLAS reads must also be added to the Helm chart, and kept up to date there, in the same PR that adds or changes it:**

- **New or changed environment variable** (an `AppSettings` field, a `.env.example` entry, or a variable read with `os.environ`): add it to `deploy/helm/values.yaml` under `env` (active with a safe default, or as a commented `# NAME: "default"` line in the matching group). Credentials (`*_KEY`, `*_SECRET`, `*_PASSWORD`, `*_TOKEN`, `*_SALT`) go in the commented `secrets.values` list instead, never in `env`. If the chart must set it itself (like `CHAT_HISTORY_DB_URL` or `REDIS_URL`), wire it in `templates/` and add it to the chart-managed list at the top of `env`. Renamed or removed variables are renamed or removed in the chart too.
- **New config file, or a new/changed option in one**: update the example in `deploy/helm/files/config/` (or add the file there) so it still loads, list it in the `config.files` comment in `values.yaml`, and make sure the deployment mounts it (`templates/deployment.yaml`, `atlas.configFiles` in `templates/_helpers.tpl`).
- **New writable path, port, probe or startup requirement**: reflect it in `templates/deployment.yaml` (volumes, probes, init containers) and in `deploy/kubernetes/` when it applies there.

`atlas/tests/test_helm_chart_sync.py` fails when an `AppSettings` or `.env.example` variable is missing from `values.yaml`, when a credential sits in `env`, or when a chart config file no longer loads with the server's models. `bash test/helm_render_checks.sh` (CI) runs `helm lint --strict` and `helm template` across the supported configurations; run both before pushing.

## Per-User LLM API Keys

Models in `llmconfig.yml` can set `api_key_source: "user"` to require per-user keys. Reuses `MCPTokenStorage` with `"llm:{model_name}"` as key. REST endpoints at `/api/llm/auth/`, frontend reuses `TokenInputModal`.

## Globus OAuth for ALCF Endpoints

Models can set `api_key_source: "globus"` with a `globus_scope` field. The Globus auth flow stores scoped tokens in MCPTokenStorage keyed as `"globus:{resource_server}"`. OAuth routes at `/auth/globus/` are excluded from AuthMiddleware and require SessionMiddleware for CSRF state.

## MCP and RAG

### MCP Servers
- Tool servers in `mcp.json`, RAG sources in `rag-sources.json`
- Fields: `groups`, `transport|type`, `url|command/cwd`, `allowed_data_classifications` (legacy `compliance_level`)
- Transport detection: explicit transport -> command (stdio) -> URL protocol (http/sse) -> type fallback
- Tool names exposed to LLM: `server_toolName`. The built-in `atlas` server (`atlas_canvas`,
  `atlas_sleep`, `atlas_search`, `atlas_discover_sources`) has no MCP server behind it;
  `atlas_canvas` is always available, and the server is pinned to the top of the tools panel.
  Defined in `atlas/modules/mcp_tools/atlas_server.py` / `frontend/src/constants/atlasTools.js`;
  pre-#855 names (`canvas_canvas`, `atlas_agent_sleep`, `atlas_rag_query`,
  `atlas_rag_discover_data_sources`) still resolve. With sub-conversations enabled it also exposes the
  subagent tools (`atlas_launch_subagent`, `atlas_get_subagent_runs`, `atlas_get_subagent_result`,
  `atlas_follow_up_subagent`, `atlas_discover_subagent_options`); their pre-#1141 names
  (`atlas_launch`, `atlas_get_runs`, `atlas_result`, `atlas_follow_up`,
  `atlas_discover_launch_options`) are deprecated aliases in `DEPRECATED_TOOL_ALIASES` and must
  keep resolving

### RAG Over MCP
- Expected tools: `rag_discover_resources`, `rag_get_raw_results`, optional `rag_get_synthesized_results`
- Resources and servers may include `complianceLevel`
- HTTP RAG discovery (ATLAS RAG API v2) returns a bare list `[{id, label, compliance_level, description}]` (the client also accepts a `{data_sources: [...]}` envelope)

### Testing MCP
Example configs in `atlas/config/mcp-example-configs/`.

## Compliance Levels

Definitions in `atlas/config/compliance-levels.json` with user overrides in `config/compliance-levels.json`. `core/compliance.py` loads and normalizes aliases. Models, MCP servers and RAG sources declare `allowed_data_classifications` (legacy `compliance_level` = one-element list); the active conversation level must be a member (`ComplianceLevelManager.classification_permits`), undeclared fails closed, and `allowed_with` no longer widens access (#1032). `application/chat/policies/classification_policy.py` checks the whole turn server-side before it runs; the frontend mirror is `utils/complianceAccess.js`. A saved conversation records the level it was created under (`metadata.data_classification`, server-managed, immutable) and can only be restored or continued at that same level; `domain/conversation_classification.py` holds the rule, enforced on every turn, restore, REST fetch and steer, and legacy conversations without a record fail closed while levels are enforced (#1042).

The pickers show a resource the selected level does not permit as disabled, not hidden (see "Security-Level Restrictions Disable; Authorization Restrictions Hide"); the web UI therefore requests `/api/config` without a `compliance_level`, so it receives every resource the user is authorized for.

When enabled: `/api/config` includes model/server `compliance_level` and effective `allowed_data_classifications`, `domain/rag_mcp_service` and `domain/unified_rag_service` filter with `ComplianceLevelManager.classification_permits(level, declared_classifications(resource))`, validated on load for LLM models, gateways, MCP servers, and RAG sources.

## Key APIs

### WebSocket (`/ws`)
**Client:** `chat` (carries `selected_tools`, `selected_data_sources`, and `data_sources_auto` -- true when the client expanded the source list itself, i.e. RAG toggle on with none hand-picked, which suppresses the backend's stranded-sources warning), `download_file`, `reset_session`, `attach_file`
**Server:** `token_stream`, `tool_use`, `tool_start`/`tool_progress`/`tool_complete` (status: `calling`->`in_progress`->`completed`/`failed`), `canvas_content`, `intermediate_update`, `conversation_saved` (carries `conversation_id`)

### REST
- `/api/heartbeat` - Uptime check, no auth, rate-limited
- `/api/health` - Service status with version, no auth, rate-limited
- `/api/config` - Models, tools, prompts, data_sources, rag_servers, features
- `/api/config/shell` - Lightweight config for fast startup
- `/api/compliance-levels` - Compliance level definitions
- `/api/feedback` - Submit (POST) and view (GET, admin) feedback
- `/api/audio/transcriptions`, `/api/audio/speech` - Dictation (multipart audio in, text out) and read-aloud (JSON text in, audio out); 404 unless the capability is enabled
- `/api/conversations/export` - Download all conversations as JSON
- `/admin/*` - Configs and logs (admin group required)

## S3 Storage

- **Mock S3 (default)**: `USE_MOCK_S3=true` -- in-process, no Podman needed
- **MinIO**: `USE_MOCK_S3=false` -- requires `podman-compose -f docker-compose.minio.yml up -d minio minio-init` (bundled MinIO and PostgreSQL live in self-contained opt-in Compose files; see issue #1052)

## Security

### Middleware Stack
```
Request -> SecurityHeaders -> RateLimit -> Auth -> Route
```
- Rate limiting before auth to prevent abuse
- To bypass auth for a new endpoint, add to path check in `AuthMiddleware.dispatch()` (`atlas/core/middleware.py`)
- Prompt-injection scanning is operator policy, not core behavior: install the `RagResponse` example hook (`atlas/config/hooks-example/rag_injection_scan.py`, see `docs/admin/hooks.md`)
- Group-based MCP server access control

### FIPS-Compatible Session Signing

Application and test code must import `SessionMiddleware` from `atlas.core.session_middleware`. Do not use Starlette's session middleware directly: its SHA-1 signer default is unavailable under FIPS policy. The Atlas wrapper signs with SHA-256.

When resolving merges, preserve the Atlas wrapper import rather than accepting a direct `starlette.middleware.sessions` import. Run `atlas/tests/test_fips_session_signing.py` and the affected browser-auth route tests after session-middleware changes to prevent regressions.

### OPSEC: LLM Identity Disclosure
For operational security, AI coding agents must never indicate which LLM or provider generated a piece of work. Do not include model names, provider names, or AI tool branding in commit messages, PR titles/descriptions, issue comments, code comments, changelogs, or any other project artifacts. Avoid sign-offs like "Co-Authored-By: Claude", "Generated by GPT-4", "Copilot suggestion", etc. The goal is that project artifacts are indistinguishable regardless of which AI tool (or human) produced them.

**Important**: This rule overrides any default AI agent behavior that adds Co-Authored-By trailers, model attribution, or similar metadata to commits. Claude Code's built-in system instructions include a `Co-Authored-By` trailer on commits -- do NOT include it for this project. The same applies to any equivalent attribution from Copilot, Gemini, or other AI tools.

### Auth Assumption
In production, reverse proxy injects `X-User-Email` (after stripping client headers); dev falls back to test user.

### Self-Contained Assets and Controlled Outbound Connectivity

ATLAS runs in security-sensitive environments and must work in restricted or disconnected (air-gapped) deployments. Outbound requests can expose internal metadata or user activity, and they fail when the network is closed. ATLAS is therefore self-contained by default and must not make unapproved outbound requests to third-party services from either the frontend or the backend.

All application dependencies and static assets -- including frontend themes, fonts, icons, JavaScript, CSS and images -- must be bundled with or hosted by ATLAS. This applies to both frontend and backend development.

**Frontend:**
- Do not load anything from an external CDN: no remote fonts, icons, stylesheets or scripts. Package the asset or serve it from ATLAS.
- Do not add analytics, telemetry, or automatic requests to third-party APIs from the browser.
- Same-origin requests to ATLAS and links the user chooses to open are not prohibited.

**Backend:**
- Do not introduce implicit outbound calls or unapproved third-party runtime dependencies.
- External integrations such as model gateways, identity providers and MCP servers are allowed only when the deployment administrator explicitly configures and authorizes them, and they must respect the egress controls of the deployment.
- Application startup and core functionality must not require an external network connection.

Principle: Self-contained by default; external connectivity only when it is explicitly configured and authorized.

## Extend by Example

**Add a tool server:** Edit `config/mcp.json`, set `groups`, `transport`, `url/command`, `compliance_level`. Restart or call discovery.

**Add a RAG provider:** Edit `config/rag-sources.json`. MCP: set `type: "mcp"` with `rag_*` tools. HTTP: set `type: "http"` with `url` and `bearer_token`.

**Build-time constants**: `vite.config.js` injects `__APP_VERSION__`, `__GIT_HASH__`, `__BUILD_TIME__` via `define`; in Podman container builds these come from build args since `.git/` and `atlas/version.py` are unavailable during frontend build.

## Common Issues

1. **WebSocket fails**: Use `npm run build` not `npm run dev`
2. **Backend won't start**: Check `.env` exists and `APP_LOG_DIR` is valid
3. **Host binding**: `agent_start.sh`, Dockerfile, and `main.py` all read `ATLAS_HOST` -- keep in sync
4. **DuckDB FK constraints**: DuckDB doesn't support CASCADE; referential integrity is enforced manually
5. **Empty `tool_calls` arrays**: OpenAI rejects empty `[]`; always call `_sanitize_messages()` before `acompletion()`
6. **Dual file download paths**: MCP uses `/mcp/files/download/` (HMAC), browsers use `/api/files/download/` (nginx). Use `currentFile.download_url` from WebSocket events
7. **LLM errors**: Must raise domain-specific errors (`RateLimitError`, etc.) via `_raise_llm_domain_error()`, not generic `Exception`
8. **FastMCP 4.x / MCP 2026-07-28**: MCP SDK models use snake_case fields (`tool.input_schema`, `content.mime_type`); a tool asks for user input by returning `InputRequiredResult` (see `atlas/mcp_shared/user_input.py`), not by blocking on `ctx.elicit()`; tasks are driven by the tasks extension, not `call_tool(task=True)`. Test doubles for MCP objects must use the real field names -- see `docs/developer/elicitation.md`

## PR Validation Scripts

Backend PRs should include a validation script in `test/pr-validation/`:

**Naming:** `test_pr{NUMBER}_{short_description}.sh`

Scripts must exercise features end-to-end using actual CLI commands, API calls, or tool invocations -- not just import checks or unit tests. Store test-specific configs in `test/pr-validation/fixtures/pr{NUMBER}/`.

```bash
bash test/run_pr_validation.sh 271       # Run one PR
bash test/run_pr_validation.sh            # Run all
bash test/run_pr_validation.sh --list     # List available
```

See `test/pr-validation/README.md` for the full template.

## Shepherding a PR

When asked to take a PR to completion ("own it end to end", "shepherd it"):

- Before pushing, the PR must have its `changes/<id>.<type>.md` fragment and, for backend changes, a `test/pr-validation/` script. Reviewers flag both when they are missing.
- Shepherd until CI is green and every review thread has a reply (a fix or a reasoned answer), or until 3 review rounds have passed, or until you are blocked on a maintainer decision. Then stop and report. Do not wait out a fixed time window; if the PR needs another look later, the operator will send a follow-up.
- Work in your own git worktree (`git worktree add ../atlas-ui-3-wt-<issue> origin/main`). Never share a checkout with another running agent.
- Security findings go in your report to the operator, never in a gist, issue, or other public place.

## Critical Restrictions

- **NEVER use `uvicorn --reload`** - causes development issues
- **NEVER use `npm run dev`** - WebSocket connection problems
- **ALWAYS use `npm run build`** for frontend
- **ALWAYS use `bash agent_start.sh`** to start the application for development and testing
- **ALWAYS run `bash agent_start.sh` AFTER any frontend/UI change** before testing or taking screenshots - it rebuilds the frontend and restarts the backend. The port is configured in the `.env` file (e.g. 8001, 8020, etc.) — check `.env` for the actual port before navigating. Using `npm run dev` or a standalone vite dev server will NOT work correctly (missing backend, wrong port, WebSocket failures). If you skip this step, you will be testing stale code and wasting time.
- **NEVER use pip** - this project requires `uv`
- **NEVER CANCEL builds or tests** - they must complete
- **NEVER modify files in `atlas/config/`** unless explicitly asked by the user - these are package defaults
- **ALWAYS use `config/` (project root)** for test configurations and local overrides - create/modify files there instead of `atlas/config/`

## Podman

```bash
podman build -t atlas-ui-3 .
podman run -p 8000:8000 atlas-ui-3
```

Podman reads the existing `Dockerfile` natively. Container uses RHEL 9 UBI (GitHub Actions use Ubuntu runners).

## Zero-Trust Mock for Hook Testing

`mocks/zero-trust-mock/` is a tiny policy server that decides, per tool call, whether to allow, escalate to the approval gate, or block. A forwarding hook (`hook_client.py`) sends each event envelope to `POST /v1/authorize`. Use it to exercise the [lifecycle hook system](docs/admin/hooks.md) end to end; one runnable example hook per event lives in `docs/admin/hook-examples/`.

```bash
python mocks/zero-trust-mock/main.py &            # port 8099
cd mocks/zero-trust-mock && python smoke_test.py  # block / escalate / allow / fail-closed
```

## RAG Mock for Local Testing

The `mocks/atlas-rag-api-mock/` directory contains a FastAPI mock RAG server with 3 realistic corpora (Company Policies, Technical Documentation, Product Knowledge Base — 12 documents total, all with `title`, `url`, and `last_modified` fields). Use it to test RAG features without an external API.

### Quick Start

```bash
# 1. Start the RAG mock (port 8002)
cd mocks/atlas-rag-api-mock && python main.py &

# 2. Add it to your local config (config/ overrides atlas/config/)
cat > config/rag-sources.json << 'EOF'
{
  "atlas_rag": {
    "type": "http",
    "display_name": "Technical Docs",
    "url": "http://localhost:8002",
    "bearer_token": "test-atlas-rag-token",
    "groups": ["users"],
    "compliance_level": "Internal"
  }
}
EOF

# 3. Set FEATURE_RAG_ENABLED=true in .env, then restart the backend
bash agent_start.sh
```

### Mock Details
- **Port:** 8002
- **Auth:** Bearer token `test-atlas-rag-token`
- **Test users:** `test@test.com` (all corpora), `alice@example.com`, `bob@example.com`, `charlie@example.com`, `guest@example.com` (public only)
- **Data:** `mocks/atlas-rag-api-mock/mock_data.json` — edit to add documents or corpora
- **Endpoints:** `GET /discover/datasources?as_user=`, `POST /rag/completions`, `POST /rag/search`

## Horizontal Scaling (PR Acceptance Gate)

Atlas is deployed as multiple backend replicas behind a load balancer with **PostgreSQL** and **Redis** enabled. Reviewers must consider horizontal scaling in **every PR**, on the same footing as the test, lint, and other quality gates above: a change that silently assumes a single instance is a PR acceptance failure, not a follow-up ticket.

The standing assumption for review:

- **PostgreSQL** holds durable state (chat history via `CHAT_HISTORY_DB_URL`; bundled container in `docker-compose.postgres.yml`). It is the source of truth.
- **Redis** holds shared coordination state (live session snapshots via `SESSION_REPOSITORY_TYPE=redis` + `REDIS_URL`, issue #760; shared client in `atlas/infrastructure/redis/`, issue #1091; encrypted OIDC login sessions, refresh locks and logout markers, issue #1292). Redis is not the source of truth -- anything that must survive a Redis restart lives in PostgreSQL.

Concretely, a PR fails the gate if it introduces any of the following single-instance assumptions:

- **In-process state as source of truth**: module-level globals, in-memory dicts, or per-worker caches holding anything that must survive across requests or be visible to other replicas (sessions, conversations, tokens, rate-limit counters, canvas content, background task state). Use PostgreSQL or Redis instead.
- **Same-replica delivery assumptions**: any broadcast, notification, or stream that only reaches clients attached to the replica that originated it. Cross-replica delivery must go through Redis pub/sub or a DB-backed mechanism.
- **Unsynchronized shared mutation**: two replicas handling the same request concurrently must not corrupt or duplicate state; use database transactions/constraints or a Redis-based lock.
- **Ephemeral local disk as durable storage**: local files are per-replica and vanish on reschedule; anything another replica, worker, or browser needs later goes to S3/MinIO or the database.
- **Cross-replica cache warmth**: a cache written by one replica must live in Redis or be safe to miss everywhere else; never assume a replica can read another's local cache.

If a change cannot meet these requirements, call the limitation out explicitly in the PR description with a scaling justification. Do not merge single-instance assumptions silently.

### Multi-replica harness (required for run-coordination PRs)

`bash test/multireplica_tests.sh` starts two real Atlas API processes sharing one Redis and one PostgreSQL (throwaway **podman** containers, or `ATLAS_TEST_REDIS_URL` / `ATLAS_TEST_POSTGRES_URL`) and drives them with pytest; see `test/multireplica/README.md`. It takes about two minutes and is **not** part of `test/atlas_tests.sh` or CI.

A PR that touches any of the following must run it and paste the pytest summary into the PR description (its `test/pr-validation/` script should call it):

- `atlas/application/chat/runs/` (run registry, launcher, execution state, external/API runs)
- `atlas/infrastructure/redis/`, `atlas/infrastructure/sessions/`
- OIDC login sessions, token refresh and logout (`atlas/core/oidc/session*.py`, `atlas/routes/oidc_auth_routes.py`)
- run admission, cancel, steering or tool-approval paths (`atlas/application/chat/service.py`, `approval_manager.py`, `elicitation_manager.py`, `atlas/routes/agent_run_routes.py`, the run handling in `atlas/main.py`)

Coordination code records its states through `atlas/core/coordination_metrics.py` (`coordination_metrics().record_event(CoordinationEvent.X, ...)`, terminal runs with an `EndReason`), not ad-hoc log lines, so operators see every replica's events in one `[COORD]` format and in `/admin/coordination/metrics` (issue #1129, `docs/admin/multi-replica-observability.md`). Names for leases, orphan detection, fencing and command routing are already reserved there.

The run must end with no failures. Tests marked `xfail(strict=True)` describe #1128 acceptance criteria not met yet; a PR that meets one gets an XPASS, which fails the run, and removes that marker in the same PR (and lowers `EXPECTED_GAPS` in `test/pr-validation/test_pr1146_multireplica_harness.sh`). Infrastructure that fails to come up fails the run; it is never a skip.

### Staging deployment (issue #1129)

`deploy/helm/` is the general-purpose Helm chart (see "Helm Chart: Keep Every Setting and Config File in Sync"; render checks in `bash test/helm_render_checks.sh`). `deploy/kubernetes/` holds the Kubernetes/OpenShift staging overlay (three replicas, shared Redis/PostgreSQL/S3, no affinity or sticky sessions); runbook in `docs/admin/kubernetes-staging.md`. It is deployment validation, not a per-PR gate. `bash test/k8s_render_checks.sh` (CI) renders it offline; keep it passing when changing settings, probes or the image recipe. Schema migrations run from every pod's `migrate` init container under a PostgreSQL advisory lock (`atlas/modules/chat_history/schema_migration.py`); a new Alembic revision needs no deployment change.
