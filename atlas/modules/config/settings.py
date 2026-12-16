"""Application settings: the ``AppSettings`` pydantic-settings model (loaded from env + ``.env``)."""

import logging
import os
from typing import Dict, FrozenSet, Optional

from pydantic import AliasChoices, Field, PrivateAttr, field_validator, model_validator
from pydantic_settings import BaseSettings
from sqlalchemy.engine import make_url

from atlas.core.dotenv_policy import dotenv_loading_disabled
from atlas.core.security_config import validate_capability_secret
from atlas.core.theme_policy import parse_allowed_themes

logger = logging.getLogger(__name__)

# Log-deduplication only (per process): the skipped-.env warning below fires
# once rather than on every AppSettings() construction.
_env_file_skip_state = {"warned": False}


def _warn_env_file_skipped(env_file) -> None:
    """Warn once that ``PYTHON_DOTENV_DISABLED`` made settings skip an env file."""
    if _env_file_skip_state["warned"] or not env_file:
        return
    paths = env_file if isinstance(env_file, (list, tuple)) else [env_file]
    existing = [str(path) for path in paths if path and os.path.isfile(path)]
    if not existing:
        return
    _env_file_skip_state["warned"] = True
    logger.warning(
        "PYTHON_DOTENV_DISABLED is set: settings ignore env file(s) %s; only the "
        "process environment is used.",
        ", ".join(existing),
    )


def warn_removed_agent_portal_settings() -> None:
    """Log if a removed Agent Portal setting is still present in the environment.

    ``FEATURE_AGENT_PORTAL_ENABLED`` and ``AGENT_PORTAL_ALLOWED_ORIGINS`` were
    removed along with the Agent Portal. A leftover value in an operator's
    ``.env`` is harmless but easy to miss, so surface it rather than ignoring it
    silently. Call this *after* the env file has been loaded (e.g. from
    ``main.py``), otherwise values that live only in ``.env`` are invisible.
    """
    leftover = [
        name
        for name in ("FEATURE_AGENT_PORTAL_ENABLED", "AGENT_PORTAL_ALLOWED_ORIGINS")
        if os.environ.get(name)
    ]
    if leftover:
        logger.warning(
            "Ignoring removed Agent Portal setting(s): %s. The Agent Portal "
            "has been removed from Atlas; these variables have no effect and "
            "can be deleted from your .env.",
            ", ".join(leftover),
        )


def parse_identity_list(raw: str) -> FrozenSet[str]:
    """Normalize a comma-separated identity list into a lookup set.

    Identities arrive from IdP claims and hand-edited config, so casing and
    stray whitespace carry no meaning; empty items are dropped.
    """
    cleaned = {item.strip().lower() for item in (raw or "").split(",")}
    cleaned.discard("")
    return frozenset(cleaned)


def parse_static_groups(
    static_groups: str,
    admin_users: str = "",
    admin_group: str = "admin",
) -> Dict[str, FrozenSet[str]]:
    """Parse statically configured group membership into a lookup table.

    ``static_groups`` uses ``group:user1,user2;group2:user3`` -- semicolons
    separate groups, a colon separates the group name from its members, and
    commas separate members. ``admin_users`` is sugar for a single
    ``<admin_group>:`` entry, so a deployment that only needs admins never has
    to learn the longer syntax; the two are unioned when both are set.

    Group names and user identifiers are lower-cased and stripped, because the
    values come from IdP claims and from hand-edited config, where casing and
    stray whitespace are not meaningful.

    Malformed entries are skipped with a warning rather than raising: a typo in
    one group should not take the deployment down, and denying access is the
    safe direction.
    """
    table: Dict[str, set] = {}

    def _add(group: str, members) -> None:
        group = group.strip().lower()
        if not group:
            return
        cleaned = {m.strip().lower() for m in members}
        cleaned.discard("")
        if not cleaned:
            return
        table.setdefault(group, set()).update(cleaned)

    for entry in (static_groups or "").split(";"):
        entry = entry.strip()
        if not entry:
            continue
        if ":" not in entry:
            logger.warning(
                "Ignoring malformed AUTH_STATIC_GROUPS entry (expected "
                "'group:user1,user2'): %r. AUTH_STATIC_GROUPS only declares "
                "explicit static memberships; to name an admin group whose "
                "membership is resolved dynamically, set ADMIN_GROUP instead "
                "(and ADMIN_USERS for a static admin override list).",
                entry,
            )
            continue
        group, _, members = entry.partition(":")
        _add(group, members.split(","))

    _add(admin_group, (admin_users or "").split(","))

    return {group: frozenset(members) for group, members in table.items()}


def build_db_url_from_parts(
    db_driver: str = "postgresql",
    db_host: Optional[str] = None,
    db_port: Optional[int | str] = None,
    db_name: Optional[str] = None,
    db_user: Optional[str] = None,
    db_password: Optional[str] = None,
) -> Optional[str]:
    """Build a SQLAlchemy database URL from DB_* components, if any are set."""
    if not (db_host or db_name or db_user):
        return None

    from urllib.parse import quote

    user_part = ""
    if db_user:
        user_part = quote(db_user, safe="")
        if db_password is not None:
            user_part += ":" + quote(db_password, safe="")
        user_part += "@"

    host_part = db_host or "localhost"
    port_part = f":{db_port}" if db_port else ""
    name_part = f"/{db_name}" if db_name else ""

    return f"{db_driver}://{user_part}{host_part}{port_part}{name_part}"


def normalize_postgres_driver_url(db_url: str) -> str:
    """Name the psycopg (v3) driver explicitly on a bare ``postgresql://`` URL.

    The default driver SQLAlchemy picks for a bare ``postgresql://`` URL
    changed from psycopg2 to psycopg (v3) in 2.1, which pyproject.toml now
    requires. Naming the driver in the URL keeps the choice fixed even when an
    environment provides an older SQLAlchemy anyway (issue #991). URLs that
    already name a driver (``postgresql+psycopg2://``,
    ``postgresql+asyncpg://``, ...) and non-postgres URLs are returned
    unchanged.
    """
    if db_url.startswith("postgresql://"):
        return f"postgresql+psycopg://{db_url.removeprefix('postgresql://')}"
    return db_url


def pop_prepare_threshold_query(db_url: str) -> tuple[str, Dict[str, Optional[int]]]:
    """Pop ``prepare_threshold`` from a psycopg URL's query, re-typed.

    SQLAlchemy passes URL query values to the driver untyped (as strings) and
    psycopg compares the threshold against an int, so a raw ``"0"`` would raise
    ``TypeError`` on the first statement. Returns the URL without the key and
    ``create_engine`` connect args carrying the re-typed value: ``none`` or an
    empty value maps to ``None`` (unlimited), anything else must be an int.
    Repeated query keys use the last value. Returns the URL unchanged and an
    empty dict when the key is absent or the driver is not psycopg (v3).
    """
    url = make_url(db_url)
    if url.get_driver_name() != "psycopg" or "prepare_threshold" not in url.query:
        return db_url, {}
    raw = url.query["prepare_threshold"]
    if isinstance(raw, tuple):
        raw = raw[-1]
    if raw is None or str(raw).strip().lower() in ("", "none"):
        threshold: Optional[int] = None
    else:
        try:
            threshold = int(raw)
        except (TypeError, ValueError):
            raise ValueError(
                f"prepare_threshold in the database URL must be an integer or 'none', got {raw!r}"
            ) from None
    url = url.difference_update_query(["prepare_threshold"])
    # render_as_string, not str(): str() masks the password with "***", and the
    # caller builds the engine from the returned URL.
    return url.render_as_string(hide_password=False), {"prepare_threshold": threshold}


def resolve_migration_db_url() -> Optional[str]:
    """Resolve the chat-history URL for Alembic from the environment.

    ``CHAT_HISTORY_DB_URL`` wins over the ``DB_*`` components, mirroring the
    runtime ``AppSettings`` behavior, and the result is normalized to the
    psycopg (v3) driver so migrations use the same driver as the app
    (issue #991). Returns ``None`` when nothing is set, like
    ``build_db_url_from_parts``.
    """
    db_url = os.environ.get("CHAT_HISTORY_DB_URL") or build_db_url_from_parts(
        db_driver=os.environ.get("DB_DRIVER", "postgresql"),
        db_host=os.environ.get("DB_HOST"),
        db_port=os.environ.get("DB_PORT"),
        db_name=os.environ.get("DB_NAME"),
        db_user=os.environ.get("DB_USER"),
        db_password=os.environ.get("DB_PASSWORD"),
    )
    if db_url is None:
        return None
    return normalize_postgres_driver_url(db_url)


def configured_agent_max_steps(settings) -> int:
    """Return the agent loop step ceiling with the orchestrator's coercion.

    One authority for ``agent_max_steps``: int() with a fallback of 10 for
    missing/non-numeric values, floored at 1 -- the same clamp
    ``ChatOrchestrator._bounded_agent_steps`` applies to chat requests, so the
    value exposed by the config endpoints always matches what a turn will
    actually honor.
    """
    try:
        value = int(getattr(settings, "agent_max_steps", 10) or 10)
    except (TypeError, ValueError):
        value = 10
    return max(value, 1)


def agent_mode_available(settings) -> bool:
    """Whether the deployment's agent-mode kill switch allows agent runs.

    Fail-closed authority for ``FEATURE_AGENT_MODE_AVAILABLE``: with no
    settings object nothing proves the switch is on, so agent mode is
    refused rather than assumed (#849 review). Both consumers -- the chat
    orchestrator's downgrade path and the WebSocket admission path, which
    must agree before a run is admitted -- read this one predicate.
    """
    if settings is None:
        return False
    return bool(getattr(settings, "feature_agent_mode_available", True))


def context_compaction_config(settings) -> dict:
    """The context-compaction settings the chat UI needs (issue #877)."""
    return {
        "enabled": bool(getattr(settings, "feature_context_compaction_enabled", True)),
        "auto_default": bool(getattr(settings, "context_auto_compact_default", True)),
        "threshold_percent": float(getattr(settings, "context_compaction_threshold_percent", 80.0)),
    }


class AppSettings(BaseSettings):
    """Main application settings loaded from environment variables."""

    # Application settings
    app_name: str = "ATLAS"
    port: int = 8000
    debug_mode: bool = False
    allow_debug_non_loopback: bool = Field(
        default=False,
        description="Explicitly permit debug authentication bypass on a non-loopback bind",
    )
    allow_debug_production: bool = Field(
        default=False,
        description="Explicitly permit debug authentication bypass when ENVIRONMENT=production",
        validation_alias="ALLOW_DEBUG_PRODUCTION",
    )
    llm_request_timeout_seconds: float = Field(
        default=120.0,
        gt=0,
        allow_inf_nan=False,
        description="Timeout in seconds for each LLM request, including streaming reads",
        validation_alias="LLM_REQUEST_TIMEOUT_SECONDS",
    )
    skip_authorization_checks: bool = Field(
        False,
        description=(
            "Dev-only convenience: bypass group/authorization checks (is_user_in_group "
            "always returns True) so a new local user does not need to configure "
            "ADMIN_TEST_USER to reach admin-gated routes. Never affects authentication "
            "(identity resolution is unchanged) and only takes effect when DEBUG_MODE=true; "
            "see validate_skip_authorization_checks_dev_only."
        ),
        validation_alias=AliasChoices("SKIP_AUTHORIZATION_CHECKS"),
    )
    # Logging settings
    log_level: str = "INFO"  # Override default logging level (DEBUG, INFO, WARNING, ERROR)
    feature_metrics_logging_enabled: bool = Field(
        False,
        description="Enable metrics logging for user activities (LLM calls, tool calls, file uploads, errors)",
        validation_alias=AliasChoices("FEATURE_METRICS_LOGGING_ENABLED"),
    )
    # Suppress LiteLLM verbose logging (independent of log_level)
    feature_suppress_litellm_logging: bool = Field(
        default=True,
        description="Suppress LiteLLM verbose stdout/debug output by setting LITELLM_LOG=ERROR",
        validation_alias=AliasChoices("FEATURE_SUPPRESS_LITELLM_LOGGING"),
    )

    # RAG Feature Flag
    # When enabled, RAG sources are configured in config/rag-sources.json
    # See docs/admin/external-rag-api.md for configuration details
    feature_rag_enabled: bool = Field(
        False,
        description="Enable RAG (Retrieval-Augmented Generation). Configure sources in rag-sources.json",
        validation_alias=AliasChoices("FEATURE_RAG_ENABLED"),
    )
    feature_atlas_rag_tools_enabled: bool = Field(
        False,
        description=(
            "Expose the atlas_rag pseudo-server/tools when general RAG is enabled. "
            "Requires FEATURE_RAG_ENABLED=true."
        ),
        validation_alias=AliasChoices("FEATURE_ATLAS_RAG_TOOLS_ENABLED"),
    )
    feature_atlas_search_with_outbound_tools: bool = Field(
        True,
        description=(
            "Allow the built-in search tool to be implied by the selected data "
            "sources in a turn that also carries a tool from an MCP server. "
            "Set false to keep an internal corpus and an outbound tool out of "
            "the same turn (the model's own search of the corpus would "
            "otherwise be able to reach an outbound tool in the same turn)."
        ),
        validation_alias=AliasChoices("FEATURE_ATLAS_SEARCH_WITH_OUTBOUND_TOOLS"),
    )

    # Banner settings
    banner_enabled: bool = False

    # Splash screen settings
    feature_splash_screen_enabled: bool = Field(
        False,
        description="Enable startup splash screen for displaying policies and information",
        validation_alias=AliasChoices("FEATURE_SPLASH_SCREEN_ENABLED", "SPLASH_SCREEN_ENABLED"),
    )

    # Agent settings
    # Renamed to feature_agent_mode_available to align with other FEATURE_* flags.
    feature_agent_mode_available: bool = Field(
        True,
        description="Agent mode availability feature flag",
        validation_alias=AliasChoices("FEATURE_AGENT_MODE_AVAILABLE", "AGENT_MODE_AVAILABLE")
    )  # Accept both old and new env var names
    agent_max_steps: int = 10
    agent_sleep_max_seconds: float = Field(
        default=7200.0,
        ge=0,
        description=(
            "Maximum seconds a single atlas_agent_sleep call may wait. Longer "
            "requests are clamped to this value; 0 disables the tool entirely."
        ),
        validation_alias=AliasChoices("AGENT_SLEEP_MAX_SECONDS"),
    )
    agent_sleep_max_turn_seconds: float = Field(
        default=7200.0,
        ge=0,
        description=(
            "Total seconds one turn may spend in atlas_agent_sleep across all "
            "calls. Without it the per-call cap bounds nothing, since the model "
            "is free to call the tool again on every step."
        ),
        validation_alias=AliasChoices("AGENT_SLEEP_MAX_TURN_SECONDS"),
    )
    agent_loop_strategy: str = Field(
        default="agentic",
        description=(
            "Agent loop strategy. Only 'agentic' (native tool_choice=auto loop) "
            "is supported; retained for backward compatibility."
        ),
        validation_alias=AliasChoices("AGENT_LOOP_STRATEGY"),
    )
    # Context tracking and compaction (issue #877). The chat UI shows an
    # estimate of the next request's size against the model's context window;
    # compaction summarizes older context into a checkpoint while the full
    # transcript stays stored. See docs/admin/context-compaction.md.
    feature_context_compaction_enabled: bool = Field(
        default=True,
        description="Show context usage and allow manual/automatic context compaction.",
        validation_alias=AliasChoices("FEATURE_CONTEXT_COMPACTION_ENABLED"),
    )
    context_auto_compact_default: bool = Field(
        default=True,
        description="Whether automatic compaction starts on for a new conversation (users can toggle it per conversation).",
        validation_alias=AliasChoices("CONTEXT_AUTO_COMPACT_DEFAULT"),
    )
    context_compaction_threshold_percent: float = Field(
        default=80.0,
        gt=0,
        le=100,
        description="Compact automatically when the estimated request reaches this percent of the usable context.",
        validation_alias=AliasChoices("CONTEXT_COMPACTION_THRESHOLD_PERCENT"),
    )
    context_compaction_turn_interval: int = Field(
        default=0,
        ge=0,
        description="Also compact automatically every N user turns since the last checkpoint (0 = off).",
        validation_alias=AliasChoices("CONTEXT_COMPACTION_TURN_INTERVAL"),
    )
    context_compaction_keep_recent_percent: float = Field(
        default=25.0,
        ge=0,
        le=90,
        description="Share of the usable context kept verbatim after the checkpoint.",
        validation_alias=AliasChoices("CONTEXT_COMPACTION_KEEP_RECENT_PERCENT"),
    )
    context_compaction_max_retries: int = Field(
        default=2,
        ge=0,
        le=5,
        description="Emergency compactions allowed per request after a context-length error before the error is surfaced.",
        validation_alias=AliasChoices("CONTEXT_COMPACTION_MAX_RETRIES"),
    )
    context_fallback_window_tokens: int = Field(
        default=128000,
        gt=0,
        description="Context window assumed for a model whose window is neither configured nor known to LiteLLM.",
        validation_alias=AliasChoices("CONTEXT_FALLBACK_WINDOW_TOKENS"),
    )

    # Backward compatibility: support old AGENT_MODE_AVAILABLE env if present
    @property
    def agent_mode_available(self) -> bool:
        """Maintain backward compatibility for code still referencing agent_mode_available."""
        return self.feature_agent_mode_available

    # Standard (non-agent) tools mode: how many ADDITIONAL tool-calling rounds
    # the model may take after its first round before the turn is finalized.
    # 0 keeps the classic single-round behavior. The default of 3 lets the model
    # chain a few dependent tool calls (e.g. compute a value, then use it) without
    # enabling full Agent Mode. An anti-loop guard refuses repeated identical tool
    # calls, so this cannot spin on the same tool. Admins tune this with no code
    # change via TOOLS_MODE_MAX_EXTRA_ROUNDS.
    tools_mode_max_extra_rounds: int = Field(
        default=3,
        ge=0,
        description="Max additional tool-calling rounds in standard tools mode (0 = single round).",
        validation_alias=AliasChoices("TOOLS_MODE_MAX_EXTRA_ROUNDS"),
    )

    # Tool approval settings
    require_tool_approval_by_default: bool = False
    # When true, all tools require approval (admin-enforced), overriding per-tool and default settings
    force_tool_approval_globally: bool = Field(default=False, validation_alias="FORCE_TOOL_APPROVAL_GLOBALLY")

    # LLM Health Check settings
    llm_health_check_interval: int = 5  # minutes

    # MCP Health Check settings
    mcp_health_check_interval: int = 300  # seconds (5 minutes)

    # MCP Auto-Reconnect settings
    feature_mcp_auto_reconnect_enabled: bool = Field(
        False,
        description="Enable automatic reconnection to failed MCP servers with exponential backoff",
        validation_alias=AliasChoices("FEATURE_MCP_AUTO_RECONNECT_ENABLED"),
    )
    mcp_reconnect_interval: int = Field(
        default=60,
        description="Base interval in seconds between MCP reconnect attempts",
        validation_alias="MCP_RECONNECT_INTERVAL"
    )
    mcp_reconnect_max_interval: int = Field(
        default=300,
        description="Maximum interval in seconds between MCP reconnect attempts (caps exponential backoff)",
        validation_alias="MCP_RECONNECT_MAX_INTERVAL"
    )
    mcp_reconnect_backoff_multiplier: float = Field(
        default=2.0,
        description="Multiplier for exponential backoff between reconnect attempts",
        validation_alias="MCP_RECONNECT_BACKOFF_MULTIPLIER"
    )
    mcp_discovery_timeout: int = Field(
        default=30,
        description=(
            "Timeout in seconds for MCP discovery: the startup connection attempt "
            "and each list_tools / list_prompts call"
        ),
        validation_alias="MCP_DISCOVERY_TIMEOUT"
    )
    mcp_call_timeout: int = Field(
        default=120,
        description="Timeout in seconds for MCP tool calls (call_tool)",
        validation_alias="MCP_CALL_TIMEOUT"
    )
    mcp_task_timeout: float = Field(
        default=10.0,
        description="Seconds a server-side MCP background task may run before the UI is told the tool call is long-running (capped at half of MCP_CALL_TIMEOUT)",
        validation_alias="MCP_TASK_TIMEOUT"
    )
    mcp_user_client_cache_max_entries: int = Field(
        default=1000,
        description="Maximum cached per-user/per-conversation MCP HTTP clients",
        validation_alias="MCP_USER_CLIENT_CACHE_MAX_ENTRIES",
    )
    mcp_user_client_cache_idle_ttl_seconds: int = Field(
        default=3600,
        description="Seconds before an idle cached MCP HTTP client is evicted",
        validation_alias="MCP_USER_CLIENT_CACHE_IDLE_TTL_SECONDS",
    )
    mcp_user_client_cache_sweep_interval_seconds: int = Field(
        default=300,
        description="Interval in seconds between idle MCP HTTP client cache sweeps",
        validation_alias="MCP_USER_CLIENT_CACHE_SWEEP_INTERVAL_SECONDS",
    )
    mcp_user_client_cache_in_use_window_seconds: int = Field(
        default=60,
        description=(
            "LRU eviction skips cached MCP HTTP clients touched within this many "
            "seconds; tool calls in flight should not have their connection torn "
            "down by the cache-bound enforcer. Allows temporary cache overflow."
        ),
        validation_alias="MCP_USER_CLIENT_CACHE_IN_USE_WINDOW_SECONDS",
    )
    mcp_user_client_close_timeout_seconds: float = Field(
        default=5.0,
        description=(
            "Maximum seconds to wait for a single cached MCP HTTP client to close. "
            "Bounds sweeper iteration and shutdown so a stuck server cannot hang "
            "Atlas teardown."
        ),
        validation_alias="MCP_USER_CLIENT_CLOSE_TIMEOUT_SECONDS",
    )
    websocket_keepalive_interval_seconds: int = Field(
        default=15,
        gt=0,
        description=(
            "Seconds between WebSocket ping keepalives sent by the server; maps "
            "to Uvicorn's ws_ping_interval"
        ),
        validation_alias="WEBSOCKET_KEEPALIVE_INTERVAL_SECONDS",
    )
    websocket_keepalive_timeout_seconds: int = Field(
        default=120,
        gt=0,
        description=(
            "Seconds to wait for the client's pong before closing the WebSocket "
            "as dead; maps to Uvicorn's ws_ping_timeout (issue #1265)"
        ),
        validation_alias="WEBSOCKET_KEEPALIVE_TIMEOUT_SECONDS",
    )

    # Session storage. The default ("memory") is process-local, so a
    # clustered deployment must use sticky sessions or every WebSocket
    # that lands on a different replica loses its session state (issue #760).
    # A deployment that plugs in a distributed implementation (Redis, shared
    # DB, etc.) through this setting removes that undocumented constraint.
    session_repository_type: str = Field(
        default="memory",
        description=(
            "Session store implementation: 'memory' (process-local, default), "
            "'redis' (shared across replicas; needs REDIS_URL) or a custom type "
            "registered in create_session_repository. A shared store is "
            "required for multi-replica deployments without sticky sessions "
            "(issues #760, #1091)."
        ),
        validation_alias="SESSION_REPOSITORY_TYPE",
    )
    session_ttl_seconds: int = Field(
        default=86400,
        ge=60,
        description="Seconds a stored session survives without a write (redis store)",
        validation_alias="SESSION_TTL_SECONDS",
    )

    # Shared Redis (issue #1091). One bounded pool per API process, used by
    # every Redis-backed feature. Not consulted unless a feature needs Redis,
    # so single-instance deployments need none of these.
    redis_url: Optional[str] = Field(
        default=None,
        description="Redis URL (redis://, rediss:// for TLS, or unix://); credentials go in the URL",
        validation_alias="REDIS_URL",
    )
    redis_key_prefix: str = Field(
        default="atlas",
        min_length=1,
        description="Namespace for every Atlas key; give each deployment sharing a Redis its own",
        validation_alias="REDIS_KEY_PREFIX",
    )
    redis_max_connections: int = Field(
        default=20,
        ge=1,
        description="Connections each process may hold open to Redis",
        validation_alias="REDIS_MAX_CONNECTIONS",
    )
    redis_pool_timeout: float = Field(
        default=5.0,
        gt=0,
        description="Seconds a command waits for a free pooled Redis connection before failing",
        validation_alias="REDIS_POOL_TIMEOUT",
    )
    redis_socket_timeout: float = Field(
        default=5.0,
        gt=0,
        description="Seconds to wait for a Redis reply before failing the command",
        validation_alias="REDIS_SOCKET_TIMEOUT",
    )
    redis_connect_timeout: float = Field(
        default=5.0,
        gt=0,
        description="Seconds to wait when opening a Redis connection",
        validation_alias="REDIS_CONNECT_TIMEOUT",
    )
    redis_health_check_interval: int = Field(
        default=30,
        ge=0,
        description="Seconds between liveness checks on an idle pooled connection (0 disables)",
        validation_alias="REDIS_HEALTH_CHECK_INTERVAL",
    )
    redis_tls_ca_certs: Optional[str] = Field(
        default=None,
        description="CA bundle used to verify the Redis server certificate with rediss://",
        validation_alias="REDIS_TLS_CA_CERTS",
    )

    # Run leases (issue #1128). With Redis configured, every run's
    # cluster-wide claim is a lease the owning replica renews every third of
    # this; when it lapses another replica marks the run interrupted (never
    # replayed) and the old owner is fenced out of shared state.
    run_lease_seconds: float = Field(
        default=30.0,
        ge=3,
        le=600,
        description="Seconds a run's claim (ownership lease) lasts without renewal (redis only)",
        validation_alias="RUN_LEASE_SECONDS",
    )

    # MCP Token Storage settings
    mcp_token_storage_dir: Optional[str] = Field(
        default=None,
        description="Directory for storing encrypted user tokens. Defaults to config/secure/",
        validation_alias="MCP_TOKEN_STORAGE_DIR"
    )
    mcp_token_encryption_key: Optional[str] = Field(
        default=None,
        description="Encryption key for user tokens. Required: Atlas refuses to start without it",
        validation_alias="MCP_TOKEN_ENCRYPTION_KEY"
    )
    mcp_oauth_session_secret: Optional[str] = Field(
        default=None,
        description=(
            "Secret backing the browser session that holds in-flight MCP OAuth state. "
            "Only needed when neither OIDC nor Globus login is enabled, since those "
            "already install session middleware."
        ),
        validation_alias="MCP_OAUTH_SESSION_SECRET"
    )
    mcp_oauth_redirect_base_url: Optional[str] = Field(
        default=None,
        description=(
            "Public base URL browsers use to reach Atlas, used to build the MCP OAuth "
            "callback redirect_uri. Falls back to BACKEND_PUBLIC_URL. Never derived from "
            "the inbound Host header, which an attacker controls."
        ),
        validation_alias="MCP_OAUTH_REDIRECT_BASE_URL"
    )

    # Admin settings
    admin_group: str = "admin"
    test_user: str = "test@test.com"  # Test user for development
    admin_test_user: str = Field(
        default="admin@example.com",
        validation_alias="ADMIN_TEST_USER",
        description="Admin test user for development/test auth flows"
    )
    admin_users: str = Field(
        default="",
        validation_alias="ADMIN_USERS",
        description=(
            "Comma-separated identities always granted ADMIN_GROUP. Acts as a "
            "static admin override that is honoured even when "
            "AUTH_GROUP_CHECK_URL is configured, so a deployment keeps an "
            "emergency admin allowlist alongside dynamic ADMIN_GROUP membership."
        ),
    )
    auth_static_groups: str = Field(
        default="",
        validation_alias="AUTH_STATIC_GROUPS",
        description=(
            "Statically configured group membership: "
            "'group:user1,user2;group2:user3'. Consulted after "
            "AUTH_GROUP_CHECK_URL and before the debug-only mock table."
        ),
    )
    auth_group_check_url: Optional[str] = Field(default=None, validation_alias="AUTH_GROUP_CHECK_URL")
    auth_group_check_api_key: Optional[str] = Field(default=None, validation_alias="AUTH_GROUP_CHECK_API_KEY")

    # Trusted-header authentication (AUTH_USER_HEADER set by a reverse proxy).
    # On by default so existing deployments keep working. Turn it off to run
    # OIDC-only: identity headers are then never consulted -- not even with a
    # valid proxy secret, and not in debug mode -- so a request without an
    # OIDC login session cannot authenticate by asserting an identity.
    feature_header_auth_enabled: bool = Field(
        default=True,
        description="Accept the trusted identity header (AUTH_USER_HEADER) from a reverse proxy. "
                    "Set to false to require OIDC login for every request; startup then fails "
                    "unless OIDC login is enabled and fully configured.",
        validation_alias=AliasChoices("FEATURE_HEADER_AUTH_ENABLED"),
    )

    # Authentication header configuration
    auth_user_header: str = Field(
        default="X-User-Email",
        description="HTTP header name to extract authenticated username from reverse proxy",
        validation_alias="AUTH_USER_HEADER"
    )

    # Authentication header configuration
    auth_user_header_type: str = Field(
        default="email-string",
        description="The datatype stored in AUTH_USER_HEADER",
        validation_alias="AUTH_USER_HEADER_TYPE"
    )

    # Authentication AWS expected ALB ARN
    auth_aws_expected_alb_arn: str = Field(
        default="",
        description="The expected AWS ALB ARN",
        validation_alias="AUTH_AWS_EXPECTED_ALB_ARN"
    )

    # Authentication AWS region
    auth_aws_region: str = Field(
        default="us-east-1",
        description="The AWS region",
        validation_alias="AUTH_AWS_REGION"
    )

    # Proxy secret authentication configuration
    feature_proxy_secret_enabled: bool = Field(
        default=True,
        description="Enable proxy secret validation to ensure requests come from trusted reverse proxy. "
                    "Enabled by default to prevent direct backend access from spoofing auth headers. "
                    "Set PROXY_SECRET to a strong random value, or explicitly disable with "
                    "FEATURE_PROXY_SECRET_ENABLED=false if the backend is network-isolated.",
        validation_alias="FEATURE_PROXY_SECRET_ENABLED"
    )
    proxy_secret_header: str = Field(
        default="X-Proxy-Secret",
        description="HTTP header name for proxy secret validation",
        validation_alias="PROXY_SECRET_HEADER"
    )
    proxy_secret: Optional[str] = Field(
        default=None,
        description="Secret value that must be sent by reverse proxy for validation",
        validation_alias="PROXY_SECRET"
    )
    auth_redirect_url: str = Field(
        default="/auth",
        description="URL to redirect to when authentication fails",
        validation_alias="AUTH_REDIRECT_URL"
    )

    # Wormhole authentication settings.
    # A Wormhole-wrapped Atlas receives a JWT carrying a unique subtoken header
    # (default ``x-subtoken``) that must be forwarded to Wormhole-enabled MCP
    # servers as the configured forward header (default ``X-Token``).
    feature_wormhole_enabled: bool = Field(
        default=False,
        description="Enable Wormhole subtoken capture/forwarding for Wormhole-enabled MCP servers",
        validation_alias="FEATURE_WORMHOLE_ENABLED",
    )
    wormhole_subtoken_header: str = Field(
        default="x-subtoken",
        description="Incoming request/WebSocket header carrying the Wormhole subtoken",
        validation_alias="WORMHOLE_SUBTOKEN_HEADER",
    )
    wormhole_forward_header: str = Field(
        default="X-Token",
        description="Header used to forward the Wormhole subtoken to MCP servers",
        validation_alias="WORMHOLE_FORWARD_HEADER",
    )

    # Globus OAuth settings
    feature_globus_auth_enabled: bool = Field(
        default=False,
        description="Enable Globus OAuth authentication for ALCF and other Globus-scoped services",
        validation_alias=AliasChoices("FEATURE_GLOBUS_AUTH_ENABLED"),
    )
    globus_client_id: Optional[str] = Field(
        default=None,
        description="Globus OAuth client ID (register at app.globus.org/settings/developers)",
        validation_alias="GLOBUS_CLIENT_ID",
    )
    globus_client_secret: Optional[str] = Field(
        default=None,
        description="Globus OAuth client secret",
        validation_alias="GLOBUS_CLIENT_SECRET",
    )
    globus_redirect_uri: Optional[str] = Field(
        default=None,
        description="Globus OAuth redirect URI (e.g. http://localhost:8000/auth/globus/callback)",
        validation_alias="GLOBUS_REDIRECT_URI",
    )
    globus_scopes: str = Field(
        default="openid profile email",
        description="Space-separated Globus OAuth scopes to request (include service-specific scopes for ALCF etc.)",
        validation_alias="GLOBUS_SCOPES",
    )
    globus_session_secret: str = Field(
        default="",
        description="Secret key for Globus session middleware. Must be set to a strong random "
                    "value when FEATURE_GLOBUS_AUTH_ENABLED=true. Globus auth will not start "
                    "without this.",
        validation_alias="GLOBUS_SESSION_SECRET",
    )

    # OIDC / OAuth 2.0 login settings (Authorization Code + PKCE).
    #
    # This is an alternative to the trusted-header auth mode: when enabled,
    # Atlas is itself the OAuth client and terminates login, rather than
    # trusting a header set by a reverse proxy. Header auth remains the
    # default and keeps working for existing deployments.
    feature_oidc_auth_enabled: bool = Field(
        default=False,
        description="Enable OIDC login (Authorization Code + PKCE) with Atlas as a confidential OAuth client",
        validation_alias=AliasChoices("FEATURE_OIDC_AUTH_ENABLED"),
    )
    oidc_issuer: Optional[str] = Field(
        default=None,
        description="OIDC issuer URL; provider metadata is discovered at "
                    "<issuer>/.well-known/openid-configuration",
        validation_alias="OIDC_ISSUER",
    )
    oidc_client_id: Optional[str] = Field(
        default=None,
        description="OAuth client ID registered with the IdP for Atlas",
        validation_alias="OIDC_CLIENT_ID",
    )
    oidc_client_secret: Optional[str] = Field(
        default=None,
        description="OAuth client secret (client_secret_basic / client_secret_post auth methods)",
        validation_alias="OIDC_CLIENT_SECRET",
    )
    oidc_client_auth_method: str = Field(
        default="client_secret_basic",
        description="Confidential-client authentication method: client_secret_basic, "
                    "client_secret_post, or private_key_jwt (preferred where supported)",
        validation_alias="OIDC_CLIENT_AUTH_METHOD",
    )
    oidc_private_key_path: Optional[str] = Field(
        default=None,
        description="Path to the PEM private key used for private_key_jwt client authentication",
        validation_alias="OIDC_PRIVATE_KEY_PATH",
    )
    oidc_private_key_id: Optional[str] = Field(
        default=None,
        description="Key ID (kid) advertised in the private_key_jwt client assertion header",
        validation_alias="OIDC_PRIVATE_KEY_ID",
    )
    oidc_private_key_algorithm: str = Field(
        default="RS256",
        description="Signing algorithm for the private_key_jwt client assertion (RS256, ES256, PS256)",
        validation_alias="OIDC_PRIVATE_KEY_ALGORITHM",
    )
    oidc_redirect_uri: Optional[str] = Field(
        default=None,
        description="OIDC redirect URI (e.g. https://atlas.example.gov/auth/oidc/callback). "
                    "Defaults to the callback route resolved from the incoming request.",
        validation_alias="OIDC_REDIRECT_URI",
    )
    oidc_scopes: str = Field(
        default="openid profile email",
        description="Space-separated scopes requested during OIDC login",
        validation_alias="OIDC_SCOPES",
    )
    oidc_session_secret: str = Field(
        default="",
        description="Secret key signing the Atlas session cookie for OIDC login. Must be set to a "
                    "strong random value when FEATURE_OIDC_AUTH_ENABLED=true.",
        validation_alias="OIDC_SESSION_SECRET",
    )
    oidc_session_store: str = Field(
        default="auto",
        description="Where OIDC login sessions are kept: 'auto' (shared Redis when "
                    "SESSION_REPOSITORY_TYPE=redis, otherwise in-process), 'redis' (shared; "
                    "required for more than one replica) or 'memory' (one replica only).",
        validation_alias="OIDC_SESSION_STORE",
    )
    oidc_session_encryption_key: Optional[str] = Field(
        default=None,
        description="Comma-separated keys encrypting OIDC sessions in the shared store (Fernet "
                    "keys or passphrases; the first encrypts, all decrypt). Defaults to a key "
                    "derived from OIDC_SESSION_SECRET.",
        validation_alias="OIDC_SESSION_ENCRYPTION_KEY",
    )
    oidc_username_claim: str = Field(
        default="email",
        description="ID token claim used as the Atlas user identity",
        validation_alias="OIDC_USERNAME_CLAIM",
    )
    oidc_session_max_age_seconds: int = Field(
        default=28800,
        ge=60,
        description="Maximum lifetime of an Atlas OIDC login session, in seconds",
        validation_alias="OIDC_SESSION_MAX_AGE_SECONDS",
    )
    oidc_cookie_secure: Optional[bool] = Field(
        default=None,
        description="Send the Atlas session cookie with the Secure attribute. Defaults to "
                    "auto: on when OIDC_REDIRECT_URI is https, off for a loopback http "
                    "development redirect. Set explicitly to override.",
        validation_alias="OIDC_COOKIE_SECURE",
    )
    oidc_post_logout_redirect_uri: Optional[str] = Field(
        default=None,
        description="Where the IdP should send the browser after RP-initiated logout",
        validation_alias="OIDC_POST_LOGOUT_REDIRECT_URI",
    )

    # Delegated downstream authorization (RFC 8693 token exchange / Entra OBO).
    #
    # Atlas never forwards the user's inbound token to a downstream service.
    # Instead it exchanges it for a short-lived, audience-specific token.
    feature_oidc_delegation_enabled: bool = Field(
        default=False,
        description="Enable delegated downstream authorization for MCP servers and other resources",
        validation_alias=AliasChoices("FEATURE_OIDC_DELEGATION_ENABLED"),
    )
    oidc_delegation_provider: str = Field(
        default="token_exchange",
        description="Delegation mechanism: 'token_exchange' (RFC 8693) or 'entra_obo' "
                    "(Microsoft Entra ID On-Behalf-Of)",
        validation_alias="OIDC_DELEGATION_PROVIDER",
    )
    oidc_delegation_token_endpoint: Optional[str] = Field(
        default=None,
        description="Token endpoint used for delegation. Defaults to the discovered OIDC token endpoint.",
        validation_alias="OIDC_DELEGATION_TOKEN_ENDPOINT",
    )
    oidc_delegation_min_ttl_seconds: int = Field(
        default=60,
        ge=0,
        description="Refresh a cached delegated token once fewer than this many seconds remain",
        validation_alias="OIDC_DELEGATION_MIN_TTL_SECONDS",
    )

    # S3/MinIO storage settings
    use_mock_s3: bool = False  # Use in-process S3 mock (no Docker required)
    s3_endpoint: str = "http://localhost:9000"
    s3_bucket_name: str = "atlas-files"
    # Leave unset to let boto3 use its standard credential chain (env vars,
    # shared config, container credentials, EC2/EKS instance roles).
    s3_access_key: Optional[str] = None
    s3_secret_key: Optional[str] = None
    s3_region: str = "us-east-1"
    s3_timeout: int = 30
    s3_use_ssl: bool = False
    max_file_upload_size_mb: int = Field(
        default=250,
        ge=1,
        description="Maximum user-uploaded file size in MiB.",
        validation_alias=AliasChoices("MAX_FILE_UPLOAD_SIZE_MB", "MAX_FILE_SIZE_MB"),
    )

    # Feature flags
    feature_workspaces_enabled: bool = False
    feature_tools_enabled: bool = False
    feature_marketplace_enabled: bool = False
    feature_files_panel_enabled: bool = False
    feature_chat_history_enabled: bool = Field(
        False,
        description="Enable conversation history persistence (DuckDB local, PostgreSQL production)",
        validation_alias=AliasChoices("FEATURE_CHAT_HISTORY_ENABLED"),
    )
    feature_custom_prompts_enabled: bool = Field(
        False,
        description="Enable the per-user custom prompt library UI and API",
        validation_alias=AliasChoices("FEATURE_CUSTOM_PROMPTS_ENABLED"),
    )
    # Team prompt library (issue #1169): shared, versioned prompts with group
    # access control. Off by default and independent of private custom
    # prompts, so enabling custom prompts never turns on cross-user sharing.
    # Effective only together with custom prompts and chat history (see
    # ``prompt_library_effective``).
    feature_prompt_library_enabled: bool = Field(
        False,
        description="Enable the team-shared prompt library (requires custom prompts and chat history)",
        validation_alias=AliasChoices("FEATURE_PROMPT_LIBRARY_ENABLED"),
    )
    # How long a group-membership answer may be reused by the prompt library
    # (seconds). Bounds both the authorizer load and the revocation latency of
    # a group change made in the authorization service: a removed member keeps
    # group-derived *use* access for at most this long. 0 disables caching.
    # Only definite answers are cached; failures never are.
    prompt_library_membership_cache_seconds: int = Field(
        30,
        ge=0,
        le=300,
        description="Seconds a prompt-library group-membership answer is reused (0 disables)",
        validation_alias=AliasChoices("PROMPT_LIBRARY_MEMBERSHIP_CACHE_SECONDS"),
    )
    # Storage bounds for the team prompt library. 0 means unlimited.
    prompt_library_max_prompts_per_owner: int = Field(
        1000,
        ge=0,
        description="Most library entries one user may own, archived included (0: unlimited)",
        validation_alias=AliasChoices("PROMPT_LIBRARY_MAX_PROMPTS_PER_OWNER"),
    )
    prompt_library_max_versions_per_prompt: int = Field(
        1000,
        ge=0,
        description="Most published versions one library entry may have (0: unlimited)",
        validation_alias=AliasChoices("PROMPT_LIBRARY_MAX_VERSIONS_PER_PROMPT"),
    )

    # Parallel conversation runs (issue #884). A "run" is one history-mutating
    # execution of a conversation; these caps bound how many a single user may
    # have in flight and how long one may run unattended. The concurrency cap
    # counts every run that is not in a terminal state, including a run paused
    # waiting for tool approval.
    max_concurrent_runs_per_user: int = Field(
        5,
        ge=1,
        description="Maximum number of simultaneously active conversation runs per user. "
                    "Runs paused awaiting tool approval count toward this limit.",
        validation_alias=AliasChoices("MAX_CONCURRENT_RUNS_PER_USER"),
    )
    max_run_wall_clock_seconds: int = Field(
        3600,
        ge=0,
        description="Hard wall-clock limit for a single conversation run, in seconds. "
                    "A run that exceeds it is stopped and recorded as failed (not "
                    "cancelled, which means the user stopped it). 0 disables the limit.",
        validation_alias=AliasChoices("MAX_RUN_WALL_CLOCK_SECONDS"),
    )
    # Sub-conversations launched by the built-in ``atlas_launch_subagent`` tool (#925).
    # Off by default: a conversation that can start other conversations is a
    # real spend and concurrency multiplier, so a deployment opts into it.
    feature_atlas_launch_enabled: bool = Field(
        False,
        description=(
            "Expose the built-in atlas_launch_subagent tool, which lets a conversation "
            "start sub-conversations (Atlas's subagents). Requires chat history "
            "and agent mode, since a launched run is a background run."
        ),
        validation_alias=AliasChoices("FEATURE_ATLAS_LAUNCH_ENABLED"),
    )
    atlas_launch_max_depth: int = Field(
        2,
        ge=1,
        description=(
            "How deep atlas_launch_subagent may nest. A run started by the user is depth "
            "0, the sub-conversation it launches is depth 1; a launch that "
            "would exceed this depth is refused. Bounds runaway recursion."
        ),
        validation_alias=AliasChoices("ATLAS_LAUNCH_MAX_DEPTH"),
    )
    atlas_launch_max_children_per_run: int = Field(
        3,
        ge=1,
        description=(
            "How many sub-conversations one run may have in flight at once. "
            "The per-user MAX_CONCURRENT_RUNS_PER_USER cap still applies on top."
        ),
        validation_alias=AliasChoices("ATLAS_LAUNCH_MAX_CHILDREN_PER_RUN"),
    )
    # External agent-runs REST API (#1105). One master key for one trusted
    # service, which may launch and continue runs on behalf of any user. Off
    # by default, and fail-closed: enabled without a strong key, every request
    # is refused rather than served unauthenticated.
    feature_agent_runs_api_enabled: bool = Field(
        False,
        description=(
            "Expose /api/agent-runs, which lets a trusted service holding "
            "AGENT_RUNS_API_KEY launch, follow up, observe and cancel agent "
            "runs on behalf of any user. Requires chat history and agent mode."
        ),
        validation_alias=AliasChoices("FEATURE_AGENT_RUNS_API_ENABLED"),
    )
    agent_runs_api_key: Optional[str] = Field(
        default=None,
        description=(
            "Master bearer key for /api/agent-runs (at least 32 characters). "
            "Grants launching runs as any user; treat it like a root credential."
        ),
        validation_alias=AliasChoices("AGENT_RUNS_API_KEY"),
    )
    # Inbound A2A 1.0 (atlas/routes/a2a_routes.py). Off by default; also needs
    # the agent-runs API ground above. Peers come from a JSON file holding only
    # SHA-256 token hashes and each peer's fixed user, workspace and model.
    feature_a2a_enabled: bool = Field(
        False,
        description="Serve the A2A Agent Card and the /a2a JSON-RPC endpoint.",
        validation_alias=AliasChoices("FEATURE_A2A_ENABLED"),
    )
    a2a_public_url: Optional[str] = Field(
        default=None,
        description="The /a2a URL advertised in the Agent Card (HTTPS unless A2A_ALLOW_HTTP_URL).",
        validation_alias=AliasChoices("A2A_PUBLIC_URL"),
    )
    a2a_allow_http_url: bool = Field(
        False,
        description="Allow a plain-HTTP A2A_PUBLIC_URL, for an internal network only.",
        validation_alias=AliasChoices("A2A_ALLOW_HTTP_URL"),
    )
    a2a_peers_file: Optional[str] = Field(
        default=None,
        description="JSON file of A2A peers (see docs/admin/a2a.md).",
        validation_alias=AliasChoices("A2A_PEERS_FILE"),
    )
    a2a_state_file: Optional[str] = Field(
        default=None,
        description="Where A2A task grants and context aliases persist (process memory if unset).",
        validation_alias=AliasChoices("A2A_STATE_FILE"),
    )
    a2a_blocking_timeout_seconds: int = Field(
        60,
        ge=0,
        le=600,
        description="How long a blocking SendMessage waits for the run to settle.",
        validation_alias=AliasChoices("A2A_BLOCKING_TIMEOUT_SECONDS"),
    )
    a2a_stream_max_seconds: int = Field(
        600,
        ge=1,
        le=3600,
        description="How long one A2A SSE stream stays open; the run is not cancelled when it ends.",
        validation_alias=AliasChoices("A2A_STREAM_MAX_SECONDS"),
    )
    a2a_max_part_bytes: int = Field(
        65536,
        ge=1024,
        le=1048576,
        description="Largest decoded A2A file part or serialized data part accepted per part.",
        validation_alias=AliasChoices("A2A_MAX_PART_BYTES"),
    )
    a2a_stream_tokens: bool = Field(
        True,
        description=(
            "Stream a run's reply to A2A streaming clients as it is generated "
            "(artifact chunks). Off: the reply arrives once, when the run completes."
        ),
        validation_alias=AliasChoices("A2A_STREAM_TOKENS"),
    )
    a2a_push_allowed_hosts: Optional[str] = Field(
        default=None,
        description=(
            "Comma-separated hostnames that A2A push-notification callbacks may target "
            "(exact match). Push is off when unset."
        ),
        validation_alias=AliasChoices("A2A_PUSH_ALLOWED_HOSTS"),
    )
    a2a_rate_limit_per_minute: int = Field(
        120,
        ge=0,
        description="A2A requests per peer per minute (0 = unlimited); peers can override it.",
        validation_alias=AliasChoices("A2A_RATE_LIMIT_PER_MINUTE"),
    )
    a2a_launch_limit_per_minute: int = Field(
        20,
        ge=0,
        description="A2A SendMessage / SendStreamingMessage calls per peer per minute (0 = unlimited).",
        validation_alias=AliasChoices("A2A_LAUNCH_LIMIT_PER_MINUTE"),
    )
    a2a_max_streams_per_peer: int = Field(
        4,
        ge=0,
        description="Open A2A SSE streams per peer (0 = unlimited); peers can override it.",
        validation_alias=AliasChoices("A2A_MAX_STREAMS_PER_PEER"),
    )
    a2a_card_signing_key_file: Optional[str] = Field(
        default=None,
        description=(
            "Ed25519 PEM private key used to sign the A2A Agent Card (JWS, RFC 8785 "
            "canonical form). The card is unsigned when unset. See docs/admin/a2a.md."
        ),
        validation_alias=AliasChoices("A2A_CARD_SIGNING_KEY_FILE"),
    )
    tool_approval_timeout_seconds: int = Field(
        300,
        ge=0,
        description="How long a run pauses waiting for a tool approval response before "
                    "giving up. 0 waits indefinitely, which is what lets an approval "
                    "survive the user closing the browser (issue #884).",
        validation_alias=AliasChoices("TOOL_APPROVAL_TIMEOUT_SECONDS"),
    )

    @property
    def custom_prompts_effective(self) -> bool:
        """Whether the custom prompt library is actually usable.

        Custom prompts persist as per-user library entries, so the feature is
        only effective when chat history is also enabled. This single derived
        flag is the authoritative gate used by the config payload, the prompt
        CRUD routes, and the chat WebSocket path so they cannot drift apart.
        """
        return bool(
            self.feature_custom_prompts_enabled and self.feature_chat_history_enabled
        )

    @property
    def prompt_library_effective(self) -> bool:
        """Whether the team prompt library is usable (issue #1169).

        Its own flag, on top of custom prompts and chat history: the authoritative
        gate for the /api/prompts library routes, the config payload and library
        references on chat turns. The owner's pin-clear route is deliberately not
        gated on it (a pinned conversation must stay recoverable with it off).
        """
        return bool(self.feature_prompt_library_enabled and self.custom_prompts_effective)

    @property
    def compliance_level_required_effective(self) -> bool:
        """Whether chat turns must carry a concrete compliance level.

        The requirement rides on the compliance feature: with compliance levels
        disabled there is no selector to satisfy it, so it is off. This derived
        flag is the single gate shared by the config payload and the chat
        service so the UI and the server enforcement cannot drift apart.
        """
        return bool(
            self.feature_compliance_levels_enabled
            and self.feature_compliance_level_required
        )

    @property
    def workspaces_effective(self) -> bool:
        """Whether the workspace switcher is actually usable.

        Workspaces persist as per-user rows in the chat-history database, so
        like custom prompts the feature is only effective when chat history is
        also enabled. This derived flag is the authoritative gate shared by the
        config payload and the workspace CRUD routes.
        """
        return bool(
            self.feature_workspaces_enabled and self.feature_chat_history_enabled
        )
    chat_history_db_url: str = Field(
        default="duckdb:///data/chat_history.db",
        description="Database URL for chat history. Use duckdb:///path for local, postgresql://... for production",
        validation_alias="CHAT_HISTORY_DB_URL",
    )
    # Individual database connection components (alternative to CHAT_HISTORY_DB_URL).
    # When chat_history_db_url is not explicitly provided by any source (process env,
    # .env file, or init kwargs) but at least one of DB_HOST / DB_NAME / DB_USER is,
    # chat_history_db_url is assembled from these parts in a model validator below.
    db_driver: str = Field(
        default="postgresql",
        description="SQLAlchemy driver scheme used when assembling chat_history_db_url from DB_* parts",
        validation_alias="DB_DRIVER",
    )
    db_host: Optional[str] = Field(default=None, validation_alias="DB_HOST")
    db_port: Optional[int] = Field(default=None, validation_alias="DB_PORT")
    db_name: Optional[str] = Field(default=None, validation_alias="DB_NAME")
    db_user: Optional[str] = Field(default=None, validation_alias="DB_USER")
    db_password: Optional[str] = Field(default=None, validation_alias="DB_PASSWORD")
    # PostgreSQL connection pool. Every API process owns its own pool, so a
    # deployment can open up to replicas x workers x (pool_size + max_overflow)
    # connections; these settings keep that budget explicit (issue #1091).
    # Ignored for DuckDB.
    chat_history_db_pool_size: int = Field(
        default=5,
        ge=1,
        description="Connections each process keeps open in its PostgreSQL pool",
        validation_alias="CHAT_HISTORY_DB_POOL_SIZE",
    )
    chat_history_db_max_overflow: int = Field(
        default=10,
        ge=0,
        description="Extra PostgreSQL connections a process may open beyond the pool size under load",
        validation_alias="CHAT_HISTORY_DB_MAX_OVERFLOW",
    )
    chat_history_db_pool_timeout: float = Field(
        default=30.0,
        gt=0,
        description="Seconds a request waits for a free pooled connection before failing",
        validation_alias="CHAT_HISTORY_DB_POOL_TIMEOUT",
    )
    chat_history_db_pool_recycle: int = Field(
        default=1800,
        ge=-1,
        description="Seconds after which a pooled connection is replaced (-1 disables, 0 is rejected); "
                    "keep it below any proxy or load-balancer idle timeout",
        validation_alias="CHAT_HISTORY_DB_POOL_RECYCLE",
    )
    chat_history_db_pool_pre_ping: bool = Field(
        default=True,
        description="Check each pooled connection is alive before handing it out",
        validation_alias="CHAT_HISTORY_DB_POOL_PRE_PING",
    )
    chat_history_db_connect_timeout: int = Field(
        default=10,
        ge=1,
        description="Seconds to wait when opening a new PostgreSQL connection",
        validation_alias="CHAT_HISTORY_DB_CONNECT_TIMEOUT",
    )
    chat_history_db_disable_pooling: bool = Field(
        default=False,
        description="Open a fresh connection per use instead of pooling (NullPool); "
                    "for deployments that pool externally, e.g. through PgBouncer",
        validation_alias="CHAT_HISTORY_DB_DISABLE_POOLING",
    )
    # Compliance level filtering feature gate
    feature_compliance_levels_enabled: bool = Field(
        False,
        description="Enable compliance level filtering for MCP servers and data sources",
        validation_alias=AliasChoices("FEATURE_COMPLIANCE_LEVELS_ENABLED"),
    )
    # Require every chat turn to carry a concrete compliance level. Only takes
    # effect with FEATURE_COMPLIANCE_LEVELS_ENABLED; see
    # compliance_level_required_effective.
    feature_compliance_level_required: bool = Field(
        False,
        description="Require a concrete compliance level on every chat turn; "
                    "the UI drops its 'All Levels' option and the server rejects "
                    "turns with no valid level",
        validation_alias=AliasChoices("FEATURE_COMPLIANCE_LEVEL_REQUIRED"),
    )
    compliance_default_level: Optional[str] = Field(
        None,
        description="Compliance level the UI starts on when a level is required "
                    "and the user has not picked one. Must name a defined level; "
                    "otherwise the first defined level is used",
        validation_alias=AliasChoices("COMPLIANCE_DEFAULT_LEVEL"),
    )
    # Email domain whitelist feature gate
    feature_domain_whitelist_enabled: bool = Field(
        False,
        description="Enable email domain whitelist restriction (configured in domain-whitelist.json)",
        validation_alias=AliasChoices("FEATURE_DOMAIN_WHITELIST_ENABLED", "FEATURE_DOE_LAB_CHECK_ENABLED"),
    )
    # File content extraction feature gate
    feature_file_content_extraction_enabled: bool = Field(
        False,
        description="Enable automatic content extraction from uploaded files (PDFs, images)",
        validation_alias=AliasChoices("FEATURE_FILE_CONTENT_EXTRACTION_ENABLED"),
    )
    # Follow-up question suggestions feature gate
    feature_followup_suggestions_enabled: bool = Field(
        False,
        description="Enable AI-generated follow-up question suggestions after each chat response",
        validation_alias=AliasChoices("FEATURE_FOLLOWUP_SUGGESTIONS_ENABLED"),
    )
    # Retro Design System theme gallery (issue #1119). Run-time switch; the
    # catalog must also be in the frontend bundle (VITE_FEATURE_RETRO_THEMES,
    # build-time, default on). Off hides the gallery and a saved retro theme
    # falls back to its own Light/Dark base mode.
    feature_retro_themes_enabled: bool = Field(
        False,
        description="Show the 53 Retro Design System themes in Settings (Light/Dark are always available)",
        validation_alias=AliasChoices("FEATURE_RETRO_THEMES_ENABLED"),
    )
    # Presentation policy, not an authorization boundary: it limits what the
    # gallery offers and what a normal page load applies, but every bundled
    # retro stylesheet is still served. VITE_FEATURE_RETRO_THEMES=false is the
    # way to keep the styles out of a deployment entirely.
    atlas_allowed_themes: str = Field(
        "light,dark",
        description="Comma-separated, administrator-permitted theme IDs; Light/Dark are always available",
        validation_alias=AliasChoices("ATLAS_ALLOWED_THEMES"),
    )

    @property
    def allowed_theme_ids(self) -> tuple[str, ...]:
        return parse_allowed_themes(self.atlas_allowed_themes)

    # Speech-to-text and text-to-speech (issue #1251). Each capability talks
    # to its own audio service, configured independently of the chat models
    # and of each other. ``AUDIO_*_PROVIDER`` (issue #1255) picks the adapter;
    # the default ``openai_compatible`` speaks ``/audio/transcriptions`` and
    # ``/audio/speech``. Both are off by default. The resolved view, including the
    # "enabled but incompletely configured" case, is
    # ``atlas.modules.audio.audio_config``.
    feature_audio_stt_enabled: bool = Field(
        False,
        description="Enable dictation: transcribe recorded audio through AUDIO_STT_BASE_URL",
        validation_alias=AliasChoices("FEATURE_AUDIO_STT_ENABLED"),
    )
    audio_stt_show_button_by_default: bool = Field(
        True,
        description="Show the microphone button to users who have not chosen for themselves",
        validation_alias=AliasChoices("AUDIO_STT_SHOW_BUTTON_BY_DEFAULT"),
    )
    audio_stt_provider: str = Field(
        "openai_compatible",
        description=(
            "Speech-to-text adapter: openai_compatible, litellm, gemini, elevenlabs "
            "or openai_chat_audio"
        ),
        validation_alias=AliasChoices("AUDIO_STT_PROVIDER"),
    )
    audio_stt_base_url: str = Field(
        "",
        description="OpenAI-compatible base URL for transcription, e.g. http://speaches:8000/v1",
        validation_alias=AliasChoices("AUDIO_STT_BASE_URL"),
    )
    audio_stt_model: str = Field(
        "",
        description="Transcription model identifier sent to the audio server",
        validation_alias=AliasChoices("AUDIO_STT_MODEL"),
    )
    audio_stt_api_key: Optional[str] = Field(
        default=None,
        description="Optional bearer credential for the transcription endpoint",
        validation_alias=AliasChoices("AUDIO_STT_API_KEY"),
    )
    audio_stt_groups: str = Field(
        "",
        description="Comma-separated groups allowed to use dictation; empty allows every user",
        validation_alias=AliasChoices("AUDIO_STT_GROUPS"),
    )
    audio_stt_allowed_data_classifications: str = Field(
        "",
        description=(
            "Comma-separated compliance levels the transcription endpoint is approved "
            "for. Only read when compliance levels are enabled; empty then denies "
            "every classified conversation."
        ),
        validation_alias=AliasChoices("AUDIO_STT_ALLOWED_DATA_CLASSIFICATIONS"),
    )
    audio_stt_timeout_seconds: float = Field(
        60.0,
        gt=0,
        allow_inf_nan=False,
        description="Overall deadline for one transcription request",
        validation_alias=AliasChoices("AUDIO_STT_TIMEOUT_SECONDS"),
    )
    audio_stt_max_audio_bytes: int = Field(
        25 * 1024 * 1024,
        gt=0,
        description="Largest audio upload accepted for transcription",
        validation_alias=AliasChoices("AUDIO_STT_MAX_AUDIO_BYTES"),
    )
    audio_stt_max_duration_seconds: int = Field(
        300,
        gt=0,
        description="Longest recording the microphone button makes; also checked against the duration the client reports",
        validation_alias=AliasChoices("AUDIO_STT_MAX_DURATION_SECONDS"),
    )
    audio_max_concurrent_requests: int = Field(
        8,
        gt=0,
        description=(
            "Audio requests (dictation and read-aloud together) one backend process "
            "relays at a time; each holds a clip in memory. Further requests get 503."
        ),
        validation_alias=AliasChoices("AUDIO_MAX_CONCURRENT_REQUESTS"),
    )
    feature_audio_tts_enabled: bool = Field(
        False,
        description="Enable read-aloud: synthesize speech through AUDIO_TTS_BASE_URL",
        validation_alias=AliasChoices("FEATURE_AUDIO_TTS_ENABLED"),
    )
    audio_tts_show_button_by_default: bool = Field(
        True,
        description="Show the read-aloud button to users who have not chosen for themselves",
        validation_alias=AliasChoices("AUDIO_TTS_SHOW_BUTTON_BY_DEFAULT"),
    )
    audio_tts_provider: str = Field(
        "openai_compatible",
        description=(
            "Text-to-speech adapter: openai_compatible, litellm, gemini, elevenlabs "
            "or openai_chat_audio"
        ),
        validation_alias=AliasChoices("AUDIO_TTS_PROVIDER"),
    )
    audio_tts_base_url: str = Field(
        "",
        description="OpenAI-compatible base URL for speech synthesis, e.g. http://speaches:8000/v1",
        validation_alias=AliasChoices("AUDIO_TTS_BASE_URL"),
    )
    audio_tts_model: str = Field(
        "",
        description="Speech model identifier sent to the audio server",
        validation_alias=AliasChoices("AUDIO_TTS_MODEL"),
    )
    audio_tts_voice: str = Field(
        "",
        description="Voice identifier sent to the audio server",
        validation_alias=AliasChoices("AUDIO_TTS_VOICE"),
    )
    audio_tts_api_key: Optional[str] = Field(
        default=None,
        description="Optional bearer credential for the speech endpoint",
        validation_alias=AliasChoices("AUDIO_TTS_API_KEY"),
    )
    audio_tts_groups: str = Field(
        "",
        description="Comma-separated groups allowed to use read-aloud; empty allows every user",
        validation_alias=AliasChoices("AUDIO_TTS_GROUPS"),
    )
    audio_tts_allowed_data_classifications: str = Field(
        "",
        description=(
            "Comma-separated compliance levels the speech endpoint is approved for. "
            "Only read when compliance levels are enabled; empty then denies every "
            "classified conversation."
        ),
        validation_alias=AliasChoices("AUDIO_TTS_ALLOWED_DATA_CLASSIFICATIONS"),
    )
    audio_tts_response_format: str = Field(
        "mp3",
        description="Audio format requested from the speech endpoint (mp3, wav, opus, aac or flac)",
        validation_alias=AliasChoices("AUDIO_TTS_RESPONSE_FORMAT"),
    )
    audio_tts_instructions: str = Field(
        "",
        description=(
            "Optional delivery direction (tone, pace, accent) sent with every speech "
            "request where the provider supports it"
        ),
        validation_alias=AliasChoices("AUDIO_TTS_INSTRUCTIONS"),
    )
    # A string, parsed in audio_config: an empty or mistyped value must leave
    # the setting unset or switch read-aloud off, not stop Atlas starting.
    audio_tts_speed: str = Field(
        "",
        description="Optional speaking speed (0.25 to 4.0) sent where the provider supports it",
        validation_alias=AliasChoices("AUDIO_TTS_SPEED"),
    )
    audio_tts_timeout_seconds: float = Field(
        60.0,
        gt=0,
        allow_inf_nan=False,
        description="Overall deadline for one speech request",
        validation_alias=AliasChoices("AUDIO_TTS_TIMEOUT_SECONDS"),
    )
    audio_tts_max_input_chars: int = Field(
        4096,
        gt=0,
        description="Longest text accepted for one speech request",
        validation_alias=AliasChoices("AUDIO_TTS_MAX_INPUT_CHARS"),
    )
    audio_tts_max_audio_bytes: int = Field(
        25 * 1024 * 1024,
        gt=0,
        description="Largest synthesized audio response relayed to the browser",
        validation_alias=AliasChoices("AUDIO_TTS_MAX_AUDIO_BYTES"),
    )

    # Origin validation for the main chat WebSocket at /ws. A WS upgrade skips
    # the CORS preflight, so without this check any page the user visits can
    # open an authenticated socket on their behalf (cross-site WebSocket
    # hijacking). Same-origin requests and loopback are always allowed, so the
    # default needs no configuration; the allowlist below is only for
    # deployments where the proxy rewrites Host to something other than the
    # hostname the browser used.
    feature_websocket_origin_check_enabled: bool = Field(
        default=True,
        description="Reject chat WebSocket upgrades from disallowed origins. "
                    "Disable only if a proxy rewrites Host and the allowlist "
                    "cannot express the deployment's hostnames.",
        validation_alias=AliasChoices("FEATURE_WEBSOCKET_ORIGIN_CHECK_ENABLED"),
    )
    websocket_allowed_origins: str = Field(
        default="",
        description="Comma-separated extra Origin hostnames allowed for the chat WebSocket",
        validation_alias=AliasChoices("WEBSOCKET_ALLOWED_ORIGINS"),
    )

    # Capability tokens (for headless access to downloads/iframes)
    capability_token_secret: str = ""
    capability_token_ttl_seconds: int = 3600

    @field_validator("chat_history_db_pool_recycle")
    @classmethod
    def _validate_pool_recycle(cls, value: int) -> int:
        """Reject 0: SQLAlchemy would replace the connection on every checkout."""
        if value == 0:
            raise ValueError("CHAT_HISTORY_DB_POOL_RECYCLE must be -1 (disabled) or a positive number of seconds")
        return value

    @field_validator("capability_token_secret")
    @classmethod
    def validate_capability_token_secret(cls, value: str) -> str:
        return validate_capability_secret(value)

    # Backend URL configuration for MCP server file access
    # This should be the publicly accessible URL of the backend API
    # Example: "https://atlas-ui.example.com" or "http://localhost:8000"
    # If not set, relative URLs will be used (only works for local/stdio servers)
    backend_public_url: Optional[str] = Field(
        default=None,
        description="Public URL of the backend API for file downloads by remote MCP servers",
        validation_alias="BACKEND_PUBLIC_URL",
    )

    # Rate limiting (global middleware)
    rate_limit_rpm: int = Field(default=600, validation_alias="RATE_LIMIT_RPM")
    rate_limit_window_seconds: int = Field(default=60, validation_alias="RATE_LIMIT_WINDOW_SECONDS")
    rate_limit_per_path: bool = Field(default=False, validation_alias="RATE_LIMIT_PER_PATH")

    # Security headers toggles (HSTS intentionally omitted)
    security_csp_enabled: bool = Field(default=True, validation_alias="SECURITY_CSP_ENABLED")
    security_csp_value: str | None = Field(
        default="default-src 'self'; img-src 'self' data:; font-src 'self' data:; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'self'",
        validation_alias="SECURITY_CSP_VALUE",
    )
    security_xfo_enabled: bool = Field(default=True, validation_alias="SECURITY_XFO_ENABLED")
    security_xfo_value: str = Field(default="SAMEORIGIN", validation_alias="SECURITY_XFO_VALUE")
    security_nosniff_enabled: bool = Field(default=True, validation_alias="SECURITY_NOSNIFF_ENABLED")
    security_referrer_policy_enabled: bool = Field(default=True, validation_alias="SECURITY_REFERRER_POLICY_ENABLED")
    security_referrer_policy_value: str = Field(default="no-referrer", validation_alias="SECURITY_REFERRER_POLICY_VALUE")

    # Prompt / template settings
    prompt_base_path: str = "config/prompts"  # Relative or absolute path to directory containing prompt templates
    system_prompt_filename: str = "system_prompt.md"  # Filename for system prompt template
    # Directory of preconfigured persona markdown files (issue #880). Empty means
    # the conventional locations are searched: <app_config_dir>/personas
    # (config/personas by default), then the packaged atlas/config/prompts/personas.
    personas_dir: str = Field(default="", validation_alias="PERSONAS_DIR")
    tool_synthesis_prompt_filename: str = "tool_synthesis_prompt.md"  # Filename for tool synthesis prompt template
    # Agent prompts
    agent_reason_prompt_filename: str = "agent_reason_prompt.md"  # Filename for agent reason phase
    agent_observe_prompt_filename: str = "agent_observe_prompt.md"  # Filename for agent observe phase

    # Time injection (issues #823, #1275). Each user message sent to the model
    # is tagged with the time it was sent, so the latest one tells the model
    # what "now" is. When the gap since the previous user message meets the
    # threshold below, the tag also notes the elapsed time, so the model can
    # reason about long pauses. The system prompt is never touched, so it stays
    # cacheable. The SYSTEM_PROMPT_* names predate #1275 and are kept as is.
    time_injection_enabled: bool = Field(
        default=True,
        description=(
            "Tag each user message sent to the model with the date/time it was "
            "sent (and the elapsed time after a long pause). False sends no "
            "time information at all."
        ),
        validation_alias=AliasChoices("TIME_INJECTION_ENABLED"),
    )
    system_prompt_timezone: str = Field(
        default="UTC",
        description=(
            "IANA timezone name (e.g. UTC, America/Denver) used for the date/time "
            "tag on user messages. Unknown names fall back to UTC. Defaults to "
            "server UTC; no per-user timezone plumbing is required."
        ),
        validation_alias=AliasChoices("SYSTEM_PROMPT_TIMEZONE"),
    )
    system_prompt_time_refresh_minutes: int = Field(
        default=5,
        ge=0,
        description=(
            "Add an elapsed-time note to a user message's time tag when the gap "
            "since the previous user message meets or exceeds this many minutes. "
            "0 disables the note (the date/time is still injected)."
        ),
        validation_alias=AliasChoices("SYSTEM_PROMPT_TIME_REFRESH_MINUTES"),
    )

    # Config file names (can be overridden via environment variables)
    mcp_config_file: str = Field(default="mcp.json", validation_alias="MCP_CONFIG_FILE")
    rag_sources_config_file: str = Field(default="rag-sources.json", validation_alias="RAG_SOURCES_CONFIG_FILE")
    llm_config_file: str = Field(default="llmconfig.yml", validation_alias="LLM_CONFIG_FILE")
    help_config_file: str = Field(default="help.md", validation_alias="HELP_CONFIG_FILE")
    # Where the Help page gets its content (issue #1107). The mode selects
    # between the local Markdown, Markdown fetched from help_content_url, and a
    # plain link to an externally hosted documentation site:
    #   local           -- the local help.md (pre-#1107 behavior, the default)
    #   remote_markdown -- fetch help_content_url and render it in the Help page
    #   external_link   -- the Help button opens help_content_url in a new tab
    # An unusable combination (a remote mode without a usable URL) is reported
    # as a configuration error and falls back to the local content, so the
    # Help button is never left pointing nowhere. See
    # atlas/modules/help/help_config.py and docs/admin/help-config.md.
    help_display_mode: str = Field(
        default="local",
        description=(
            "How the Help page gets its content: 'local' (default, the local "
            "help.md), 'remote_markdown' (fetch HELP_CONTENT_URL and render "
            "it), or 'external_link' (open HELP_CONTENT_URL in a new tab)."
        ),
        validation_alias="HELP_DISPLAY_MODE",
    )
    help_content_url: str = Field(
        default="",
        description=(
            "URL of the externally hosted documentation. Required by the "
            "'remote_markdown' and 'external_link' display modes."
        ),
        validation_alias="HELP_CONTENT_URL",
    )
    help_allowed_hosts: str = Field(
        default="",
        description=(
            "Comma-separated extra hosts (host or host:port) that may serve "
            "Help images and same-site redirects, beyond the host of "
            "HELP_CONTENT_URL. Empty means only that host is allowed."
        ),
        validation_alias="HELP_ALLOWED_HOSTS",
    )
    help_remote_cache_ttl_seconds: int = Field(
        default=300,
        ge=0,
        description=(
            "How long a fetched Help document (and its images) is reused "
            "before the server asks the host for it again. 0 disables reuse."
        ),
        validation_alias="HELP_REMOTE_CACHE_TTL_SECONDS",
    )
    help_remote_timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        le=120.0,
        allow_inf_nan=False,
        description="Timeout in seconds for each request to the hosted documentation.",
        validation_alias="HELP_REMOTE_TIMEOUT_SECONDS",
    )
    help_remote_max_bytes: int = Field(
        default=1_048_576,
        gt=0,
        description="Maximum size in bytes of a fetched Help document.",
        validation_alias="HELP_REMOTE_MAX_BYTES",
    )
    help_remote_max_image_bytes: int = Field(
        default=5_242_880,
        gt=0,
        description="Maximum size in bytes of a fetched Help image.",
        validation_alias="HELP_REMOTE_MAX_IMAGE_BYTES",
    )
    messages_config_file: str = Field(default="messages.txt", validation_alias="MESSAGES_CONFIG_FILE")
    splash_config_file: str = Field(default="splash-config.json", validation_alias="SPLASH_CONFIG_FILE")
    splash_screen_file: str = Field(default="splash-screen.md", validation_alias="SPLASH_SCREEN_FILE")
    file_extractors_config_file: str = Field(default="file-extractors.json", validation_alias="FILE_EXTRACTORS_CONFIG_FILE")
    hooks_config_file: str = Field(default="hooks.json", validation_alias="HOOKS_CONFIG_FILE")

    # Config directory path (user customizations; falls back to atlas/config/ for defaults)
    app_config_dir: str = Field(default="config", validation_alias="APP_CONFIG_DIR")

    # Logging directory
    app_log_dir: Optional[str] = Field(default=None, validation_alias="APP_LOG_DIR")

    # Environment mode
    environment: str = Field(default="production", validation_alias="ENVIRONMENT")

    # Runtime directories
    runtime_feedback_dir: Optional[str] = Field(default=None, validation_alias="RUNTIME_FEEDBACK_DIR")

    # Opt-in fine-tune capture (off by default; also gated per-user by consent).
    # When enabled, full LLM I/O for opted-in users is recorded for fine-tuning.
    feature_finetune_capture_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("FEATURE_FINETUNE_CAPTURE_ENABLED"),
        description="System gate for opt-in fine-tune data capture.",
    )
    runtime_capture_dir: Optional[str] = Field(
        default=None, validation_alias="RUNTIME_CAPTURE_DIR"
    )
    capture_user_salt: Optional[str] = Field(
        default=None,
        validation_alias="CAPTURE_USER_SALT",
        description="Salt for pseudonymizing user identifiers in capture records.",
    )

    @model_validator(mode='after')
    def assemble_chat_history_db_url(self):
        """Build chat_history_db_url from DB_* parts when no full URL is supplied.

        An explicitly-provided chat_history_db_url always wins, regardless of which
        pydantic-settings source supplied it (process env, .env file, or init kwargs).
        We detect "explicitly provided" via self.model_fields_set, which excludes
        the field's static default. Otherwise, if at least one of
        DB_HOST / DB_NAME / DB_USER is set we treat the operator as opting in to
        component-based config and assemble a SQLAlchemy URL from the parts. User and
        password are URL-encoded so special characters (e.g. '@', ':', '/') are safe.
        """
        if "chat_history_db_url" in self.model_fields_set:
            return self
        if not (self.db_host or self.db_name or self.db_user):
            return self

        self.chat_history_db_url = build_db_url_from_parts(
            db_driver=self.db_driver,
            db_host=self.db_host,
            db_port=self.db_port,
            db_name=self.db_name,
            db_user=self.db_user,
            db_password=self.db_password,
        )
        return self

    @model_validator(mode='after')
    def warn_on_unbounded_background_runs(self):
        """Warn when nothing can ever end a run paused on tool approval.

        Each setting is individually reasonable: an indefinite approval wait is
        what lets a pause survive a closed browser, and disabling the wall-clock
        limit suits a deployment with genuinely long agent turns. Together they
        leave a detached run waiting on an approval nobody will answer with no
        expiry at all -- it holds a slot against the user's concurrency cap and
        its conversation's lock for the life of the process. Warn rather than
        reject: an operator may have chosen exactly this, and refusing to start
        would be a worse failure than saying so loudly.
        """
        if (
            self.tool_approval_timeout_seconds == 0
            and self.max_run_wall_clock_seconds == 0
        ):
            logger.warning(
                "TOOL_APPROVAL_TIMEOUT_SECONDS=0 combined with "
                "MAX_RUN_WALL_CLOCK_SECONDS=0 leaves a run paused on tool "
                "approval with no expiry: it waits forever and keeps holding a "
                "concurrency slot and its conversation's lock. Set at least one "
                "of the two to a non-zero value unless this is intentional."
            )
        return self

    @model_validator(mode='after')
    def validate_aws_alb_config(self):
        """Validate that AWS ALB ARN is properly configured when using aws-alb-jwt auth.

        Skipped when header auth is disabled: the ALB header is never read
        then, so a leftover AUTH_USER_HEADER_TYPE must not block OIDC-only
        startup.
        """
        if self.feature_header_auth_enabled and self.auth_user_header_type == "aws-alb-jwt":
            placeholder = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/your-alb-name/..."
            if not self.auth_aws_expected_alb_arn or self.auth_aws_expected_alb_arn == placeholder:
                raise ValueError(
                    "auth_aws_expected_alb_arn must be set to a valid AWS ALB ARN when auth_user_header_type is 'aws-alb-jwt'. "
                    "Current value is empty or a placeholder. Set AUTH_AWS_EXPECTED_ALB_ARN environment variable."
                )
        return self

    @model_validator(mode='after')
    def validate_skip_authorization_checks_dev_only(self):
        """Refuse to boot with authorization checks skipped outside debug mode.

        SKIP_AUTHORIZATION_CHECKS is a local-setup convenience that grants every
        authenticated caller every group (including admin). It must never be
        reachable in production, so each guardrail below is a hard startup
        failure -- not just a no-op. The bypass is also mutually exclusive with a
        configured external authorizer: it is meant for the no-endpoint local
        case only, and must never silently override a real ``AUTH_GROUP_CHECK_URL``
        service.
        """
        if self.skip_authorization_checks and not self.debug_mode:
            logging.getLogger(__name__).error(
                "SECURITY: SKIP_AUTHORIZATION_CHECKS=true but DEBUG_MODE=false. "
                "Skipping authorization is only permitted in debug mode. Refusing to start."
            )
            raise ValueError(
                "SKIP_AUTHORIZATION_CHECKS is only permitted when DEBUG_MODE=true. "
                "Set DEBUG_MODE=true for local development, or unset SKIP_AUTHORIZATION_CHECKS."
            )
        if self.skip_authorization_checks and self.environment.lower() == "production":
            logging.getLogger(__name__).error(
                "SECURITY: SKIP_AUTHORIZATION_CHECKS=true but ENVIRONMENT=production. "
                "Skipping authorization is only permitted in a development environment. "
                "Refusing to start."
            )
            raise ValueError(
                "SKIP_AUTHORIZATION_CHECKS is only permitted when ENVIRONMENT is not "
                "'production'. Set ENVIRONMENT=development for local use, or unset "
                "SKIP_AUTHORIZATION_CHECKS."
            )
        if self.skip_authorization_checks and self.auth_group_check_url:
            logging.getLogger(__name__).error(
                "SECURITY: SKIP_AUTHORIZATION_CHECKS=true but AUTH_GROUP_CHECK_URL is "
                "configured. The bypass is a local-setup shortcut for when no external "
                "authorization endpoint is configured; it must not silently override a "
                "real authorizer. Refusing to start."
            )
            raise ValueError(
                "SKIP_AUTHORIZATION_CHECKS cannot be combined with AUTH_GROUP_CHECK_URL. "
                "Unset AUTH_GROUP_CHECK_URL to use the local bypass, or unset "
                "SKIP_AUTHORIZATION_CHECKS to use the external authorizer."
            )
        if self.skip_authorization_checks:
            logging.getLogger(__name__).warning(
                "SECURITY: SKIP_AUTHORIZATION_CHECKS=true - all authorization checks are "
                "bypassed (every user is treated as a member of every group). This is a "
                "local development convenience only and must never be enabled in production."
            )
        return self

    @model_validator(mode='after')
    def warn_when_no_authorization_source_configured(self):
        """Warn when nothing can ever grant a group outside ``users``.

        With DEBUG_MODE=false, no AUTH_GROUP_CHECK_URL and no static config,
        ``is_user_in_group`` collapses to a single bit: everyone is in
        ``users`` and nobody is in anything else. Admin routes are then
        unreachable by every identity, and ``groups:`` on an MCP server hides
        that server from everyone. That used to be entirely silent.
        """
        if (
            not self.debug_mode
            and not self.auth_group_check_url
            and not self.static_group_members
        ):
            logger.warning(
                "No authorization source is configured (DEBUG_MODE=false, no "
                "AUTH_GROUP_CHECK_URL, no ADMIN_USERS/AUTH_STATIC_GROUPS). Every "
                "user is in the 'users' group and in no other group, so admin "
                "routes are unreachable and any MCP server with a 'groups' "
                "restriction is hidden from everyone. Set ADMIN_USERS=you@example.org "
                "to grant admin, or configure AUTH_GROUP_CHECK_URL."
            )
        return self

    @model_validator(mode='after')
    def warn_when_admin_users_overrides_an_authorizer(self):
        """Warn when ``ADMIN_USERS`` is live alongside an external authorizer.

        ``ADMIN_USERS`` used to be inert whenever ``AUTH_GROUP_CHECK_URL`` was
        configured, so a deployment running both may be carrying entries nobody
        has looked at in a long time -- including de-provisioned staff. Since
        issue #945 those entries grant admin, and they do so *over* the
        authorization service's answer. That is intended, but it should not
        happen silently on the restart that picks up the new version.
        """
        if self.auth_group_check_url and self.admin_user_set:
            logger.warning(
                "ADMIN_USERS is set alongside AUTH_GROUP_CHECK_URL: %d identity/ies "
                "now hold admin ('%s') regardless of what the authorization service "
                "answers. Before issue #945 these entries were inert while an "
                "authorizer was configured -- review the list and remove anyone who "
                "should no longer have break-glass admin.",
                len(self.admin_user_set),
                self.admin_group,
            )
        return self

    _static_group_members_cache: Optional[Dict[str, FrozenSet[str]]] = PrivateAttr(default=None)
    _admin_user_set_cache: Optional[FrozenSet[str]] = PrivateAttr(default=None)

    @property
    def static_group_members(self) -> Dict[str, FrozenSet[str]]:
        """Statically configured membership, normalized and cached.

        Parsed lazily and memoized: ``is_user_in_group`` consults this on every
        authorization check, and the source strings only change when settings
        are rebuilt (``config_manager.reload_configs`` constructs a new
        ``AppSettings``, which starts with an empty cache).
        """
        if self._static_group_members_cache is None:
            self._static_group_members_cache = parse_static_groups(
                self.auth_static_groups, self.admin_users, self.admin_group
            )
        return self._static_group_members_cache

    @property
    def admin_user_set(self) -> FrozenSet[str]:
        """``ADMIN_USERS`` as a normalized set, cached like the static table.

        Kept separate from :attr:`static_group_members` because the two are
        consulted under different rules: an ``AUTH_STATIC_GROUPS`` entry naming
        the admin group is ordinary static membership and yields to a
        configured external authorizer, while ``ADMIN_USERS`` is an explicit
        admin override that is honoured either way.
        """
        if self._admin_user_set_cache is None:
            self._admin_user_set_cache = parse_identity_list(self.admin_users)
        return self._admin_user_set_cache

    model_config = {
        "env_file": "../.env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
        "env_prefix": "",
    }

    def __init__(self, **values) -> None:
        """Skip the ``.env`` file entirely when ``PYTHON_DOTENV_DISABLED`` is set.

        The switch is python-dotenv's own opt-out (it already turns
        ``load_dotenv`` into a no-op); honoring it here as well means one
        variable disables every ``.env`` read, including in subprocesses that
        inherit it. The test harness sets it (issue #1149). ``_env_file`` is
        resolved to ``None`` *before* pydantic-settings builds its sources, so
        the file is never opened or parsed -- an unreadable file cannot fail
        construction -- and an explicit ``_env_file=`` is skipped too. A
        one-time warning names any existing file that was skipped. With the
        switch unset, construction is exactly pydantic-settings' default.
        """
        if dotenv_loading_disabled():
            requested = values.get("_env_file") if "_env_file" in values else self.model_config.get("env_file")
            _warn_env_file_skipped(requested)
            values["_env_file"] = None
        super().__init__(**values)
