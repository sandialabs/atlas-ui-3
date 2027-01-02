"""Application factory for dependency injection and wiring."""

import logging
from typing import Any, Dict, Optional

from atlas.application.chat.service import ChatService
from atlas.core.auth import is_user_in_group
from atlas.domain.rag_mcp_service import RAGMCPService
from atlas.domain.unified_rag_service import UnifiedRAGService
from atlas.infrastructure.sessions.factory import create_session_repository
from atlas.interfaces.transport import ChatConnectionProtocol
from atlas.modules.config import ConfigManager
from atlas.modules.file_storage import FileManager, S3StorageClient
from atlas.modules.file_storage.mock_s3_client import MockS3StorageClient
from atlas.modules.llm.litellm_caller import LiteLLMCaller
from atlas.modules.mcp_tools import MCPToolManager

logger = logging.getLogger(__name__)


class AppFactory:
    """Application factory that wires dependencies (simple in-memory DI)."""

    def __init__(self) -> None:
        # Configuration
        self.config_manager = ConfigManager()

        # MCP tools manager
        self.mcp_tools = MCPToolManager()
        self.mcp_tools.app_factory = self

        # Only initialize general RAG services when the RAG feature flag is enabled
        if self.config_manager.app_settings.feature_rag_enabled:
            # atlas_rag pseudo-tools/MCP-backed RAG are independently gated.
            if self.config_manager.app_settings.feature_atlas_rag_tools_enabled:
                self.rag_mcp_service = RAGMCPService(
                    mcp_manager=self.mcp_tools,
                    config_manager=self.config_manager,
                    auth_check_func=is_user_in_group,
                )
            else:
                self.rag_mcp_service = None

            # Unified RAG service for HTTP and optional MCP RAG sources (configured via rag-sources.json)
            self.unified_rag_service = UnifiedRAGService(
                config_manager=self.config_manager,
                mcp_manager=self.mcp_tools,
                auth_check_func=is_user_in_group,
                rag_mcp_service=self.rag_mcp_service,
            )
            logger.info(
                "RAG services initialized (FEATURE_RAG_ENABLED=true, FEATURE_ATLAS_RAG_TOOLS_ENABLED=%s)",
                self.config_manager.app_settings.feature_atlas_rag_tools_enabled,
            )
        else:
            self.rag_mcp_service = None
            self.unified_rag_service = None
            logger.info("RAG services disabled (FEATURE_RAG_ENABLED=false)")

        # LLM caller with unified RAG service for RAG queries (None when RAG disabled)
        self.llm_caller = LiteLLMCaller(
            self.config_manager.llm_config,
            debug_mode=self.config_manager.app_settings.debug_mode,
            rag_service=self.unified_rag_service,
        )

        # File storage & manager
        if self.config_manager.app_settings.use_mock_s3:
            logger.info("Using MockS3StorageClient (in-process, no Docker required)")
            self.file_storage = MockS3StorageClient()
        else:
            logger.info("Using S3StorageClient (MinIO/AWS S3)")
            self.file_storage = S3StorageClient()
        self.file_manager = FileManager(self.file_storage)

        # Shared session repository for all ChatService instances. The
        # implementation is selected by SESSION_REPOSITORY_TYPE (issue #760);
        # the default "memory" store is process-local, so a multi-replica
        # deployment plugs in a distributed store through that setting to
        # remove the undocumented sticky-session requirement.
        # The shared Redis pool exists only when a feature needs it; startup
        # (``start_shared_infrastructure``) verifies it before serving.
        app_settings = self.config_manager.app_settings
        self.redis = None
        self.run_lease_guard = None
        if app_settings.session_repository_type == "redis":
            from atlas.infrastructure.redis import RedisClientManager, RedisSettings

            self.redis = RedisClientManager(RedisSettings.from_app_settings(app_settings))
        self.session_repository = create_session_repository(
            app_settings.session_repository_type,
            redis=self.redis,
            session_ttl_seconds=app_settings.session_ttl_seconds,
        )
        # The execution projection shares the session pool. Binding it only
        # when Redis exists leaves a test-injected memory store in place for
        # the single-instance path.
        if self.redis is not None:
            from atlas.application.chat.runs.execution_state import (
                RedisExecutionStore,
                set_execution_store,
            )

            set_execution_store(RedisExecutionStore(self.redis))
            # Cluster-wide run admission (issue #1128): with a shared Redis
            # every replica claims runs there, so the per-conversation and
            # per-user caps hold across replicas. Without Redis the registry's
            # process-local checks are the whole story.
            from atlas.application.chat.runs.coordination import set_run_coordinator
            from atlas.infrastructure.redis.run_coordinator import RedisRunCoordinator

            redis_coordinator = RedisRunCoordinator(
                self.redis, lease_seconds=app_settings.run_lease_seconds
            )
            set_run_coordinator(redis_coordinator)

            # Idempotency reservations for the Agent Runs API (#1220): shared,
            # so one key sent to two replicas launches one run.
            from atlas.application.chat.runs.idempotency import set_idempotency_store
            from atlas.infrastructure.redis.idempotency_store import RedisIdempotencyStore

            set_idempotency_store(RedisIdempotencyStore(self.redis))

            # Leases and fencing on top of those claims (#1128): orphan sweep,
            # interrupted-run state, fence checks. Started with the shared
            # infrastructure.
            from atlas.application.chat.runs.leases import RunLeaseGuard
            from atlas.application.chat.runs.registry import get_run_registry
            from atlas.infrastructure.redis.run_leases import RedisRunLeases

            self.run_lease_guard = RunLeaseGuard(
                redis_coordinator, RedisRunLeases(redis_coordinator), get_run_registry()
            )

            # Run control (issue #1128): stop, steer and approval reach the
            # replica that owns a run. It reads the coordinator's run records
            # and keys, and its inbox is named by the coordinator's replica id.
            from atlas.application.chat.runs.control_bus import (
                RedisRunControlBus,
                set_run_control_bus,
            )

            set_run_control_bus(RedisRunControlBus(self.redis, redis_coordinator))

        self._configure_oidc_session_store(app_settings)

        # Outcomes of optional startup steps (issue #992): "ok", "failed" or
        # "disabled" per feature, reported by /api/health. A failure's detail
        # stays server-side, in ``startup_errors`` -- the health endpoint is
        # unauthenticated, so it carries the outcome only.
        self.startup_outcomes: Dict[str, str] = {}
        self.startup_errors: Dict[str, str] = {}

        # Chat history persistence (feature-flagged)
        self.conversation_repository = None
        self.user_prompt_repository = None
        self.workspace_repository = None
        self.user_settings_repository = None
        self.prompt_library_service = None
        self.tool_approval_repository = None
        self._init_persistent_storage()
        self._configure_tool_approval_store()

        logger.info("AppFactory initialized")

    def _init_persistent_storage(self) -> None:
        """Initialize the persistent database and its repositories (issues #992, #1306).

        The database comes up when any feature that stores data in it is on:
        chat history, workspaces or user settings sync. Workspace, user
        settings and tool approval repositories are always created with it; the conversation,
        user-prompt and prompt-library services only when chat history itself
        is enabled, so conversations are never persisted merely because
        workspaces are.

        A failed initialization keeps the server up without persistence: the
        repositories stay None, so nothing is read or saved, but the process
        is otherwise healthy. Outcomes land in ``startup_outcomes``
        (``chat_history`` and ``user_data``) for /api/health and the error
        detail in ``startup_errors``.
        """
        app_settings = self.config_manager.app_settings
        history_on = bool(app_settings.feature_chat_history_enabled)
        user_data_on = bool(
            app_settings.workspaces_effective or app_settings.user_settings_sync_effective
        )
        self.user_settings_repository = None
        if not app_settings.persistent_user_data_enabled:
            self.startup_outcomes["chat_history"] = "disabled"
            self.startup_outcomes["user_data"] = "disabled"
            return
        try:
            from atlas.modules.chat_history import (
                ConversationRepository,
                PoolSettings,
                PromptLibraryRepository,
                ToolApprovalRepository,
                UserPromptRepository,
                UserSettingsRepository,
                WorkspaceRepository,
                get_session_factory,
                init_database,
            )
            init_database(
                app_settings.chat_history_db_url,
                PoolSettings.from_app_settings(app_settings),
            )
            session_factory = get_session_factory()
            self.workspace_repository = WorkspaceRepository(session_factory)
            self.user_settings_repository = UserSettingsRepository(session_factory)
            self.tool_approval_repository = ToolApprovalRepository(session_factory)
            if history_on:
                self.conversation_repository = ConversationRepository(session_factory)
                self.user_prompt_repository = UserPromptRepository(session_factory)
                self._init_prompt_library(PromptLibraryRepository(session_factory))
            self.startup_outcomes["chat_history"] = "ok" if history_on else "disabled"
            self.startup_outcomes["user_data"] = "ok" if user_data_on else "disabled"
            logger.info(
                "Persistent storage initialized (chat history: %s, workspaces/settings: %s)",
                self.startup_outcomes["chat_history"],
                self.startup_outcomes["user_data"],
            )
        except Exception as e:  # noqa: BLE001
            self.conversation_repository = None
            self.user_prompt_repository = None
            self.workspace_repository = None
            self.user_settings_repository = None
            self.tool_approval_repository = None
            self.prompt_library_service = None
            self.startup_outcomes["chat_history"] = "failed" if history_on else "disabled"
            self.startup_outcomes["user_data"] = "failed" if user_data_on else "disabled"
            for key, on in (("chat_history", history_on), ("user_data", user_data_on)):
                if on:
                    self.startup_errors[key] = str(e)
            logger.error("Failed to initialize persistent storage: %s", e, exc_info=True)
            logger.error(
                "Persistent storage is ENABLED but UNAVAILABLE (chat history: %s, "
                "workspaces/settings: %s): nothing will be saved or served for the "
                'failed features, and /api/health reports status "degraded" until '
                "the database is fixed and the server restarted.",
                self.startup_outcomes["chat_history"],
                self.startup_outcomes["user_data"],
            )

    def _configure_tool_approval_store(self) -> None:
        """Choose where Always allow approvals live (issue #1310).

        The database when there is one. Without a database, memory is right
        only for a single server: with Redis configured there may be replicas
        a removal would not reach, and a database that failed to start may
        hold approvals nobody can read or remove. Both leave no store, so
        every tool asks and Always allow is not offered.
        """
        from atlas.application.chat.always_allow import (
            DatabaseToolApprovalStore,
            MemoryToolApprovalStore,
            set_tool_approval_store,
        )

        if self.tool_approval_repository is not None:
            store = DatabaseToolApprovalStore(self.tool_approval_repository)
        elif self.redis is None and not self.config_manager.app_settings.persistent_user_data_enabled:
            store = MemoryToolApprovalStore()
        else:
            store = None
            logger.warning(
                "Always allow is not offered on tool approvals: it needs the "
                "persistent database (chat history or workspaces) when Redis "
                "is configured or a database was asked for."
            )
        set_tool_approval_store(store)

    def _init_prompt_library(self, library_repository) -> None:
        """Team prompt library (issue #1169): shares the chat-history database.

        Authorization lives in the service, not the repository.
        """
        from atlas.modules.prompts.prompt_library_membership import (
            LocalMembershipCache,
            RedisMembershipCache,
        )
        from atlas.modules.prompts.prompt_library_service import PromptLibraryService

        settings_now = lambda: self.config_manager.app_settings  # noqa: E731
        self.prompt_library_service = PromptLibraryService(
            library_repository,
            # Membership answers are shared across replicas through Redis
            # when it is configured; otherwise each replica keeps a bounded
            # local table. Either way they expire after the configured TTL.
            membership_cache=(
                RedisMembershipCache(self.redis)
                if getattr(self, "redis", None) is not None
                else LocalMembershipCache()
            ),
            membership_ttl=lambda: settings_now().prompt_library_membership_cache_seconds,
            limits=lambda: {
                "prompts_per_owner": settings_now().prompt_library_max_prompts_per_owner,
                "versions_per_prompt": settings_now().prompt_library_max_versions_per_prompt,
            },
        )

    def chat_history_unavailable_reason(self) -> str:
        """Why the chat-history repositories are unset, for route error payloads.

        Both a disabled feature and a failed initialization leave the
        repositories None (issue #992), but the messages must differ: disabled
        is a deliberate deployment choice, while a failure means the feature is
        enabled yet its database is unusable. The underlying error stays
        server-side (``startup_errors``); routes return this message only.
        """
        if self.startup_outcomes.get("chat_history") == "failed":
            return "Chat history failed to initialize"
        return "Chat history is not enabled"

    def user_data_unavailable_reason(self) -> str:
        """Why the workspace / user-settings repositories are unset (issue #1306)."""
        if self.startup_outcomes.get("user_data") == "failed":
            return "Workspace and settings storage failed to initialize"
        return "Workspace and settings storage is not enabled"

    def _configure_oidc_session_store(self, app_settings) -> None:
        """Install the OIDC login session store (issue #1292).

        With a shared Redis pool, sessions (encrypted) live there so every
        replica can authenticate them; otherwise they stay in this process,
        which is only correct for a single replica. A deployment that asked
        for the shared store without Redis fails here, at startup.
        """
        from atlas.core.oidc.session_repository import (
            resolve_session_store_type,
            set_session_repository,
        )

        self.oidc_session_store_type = resolve_session_store_type(
            app_settings, redis_available=self.redis is not None
        )
        if self.oidc_session_store_type != "redis":
            set_session_repository(None)
            if app_settings.feature_oidc_auth_enabled:
                logger.info(
                    "OIDC sessions are kept in-process; run a single replica or set "
                    "SESSION_REPOSITORY_TYPE=redis to share them"
                )
            return
        if not app_settings.oidc_session_secret and not app_settings.oidc_session_encryption_key:
            # OIDC login is refused at startup without its secret, so there is
            # nothing to store; keep the in-process store.
            set_session_repository(None)
            return
        from atlas.core.oidc.session_crypto import build_cipher_from_settings
        from atlas.infrastructure.redis.oidc_session_store import RedisOIDCSessionRepository

        set_session_repository(
            RedisOIDCSessionRepository(self.redis, build_cipher_from_settings(app_settings))
        )
        logger.info("OIDC sessions are shared through Redis (encrypted)")

    async def initialize(self) -> None:
        """Initialize async resources (MCP clients, tool discovery) for headless use."""
        try:
            await self.mcp_tools.initialize_clients()
            await self.mcp_tools.discover_tools()
            await self.mcp_tools.discover_prompts()
            logger.info("AppFactory async initialization complete")
        except Exception as e:
            logger.warning("MCP initialization failed; continuing without tools: %s", e)

    async def start_shared_infrastructure(self) -> None:
        """Verify shared services before the app takes traffic. Raises on failure."""
        if self.redis is not None:
            await self.redis.start()
        self.start_run_lease_guard()

    def start_run_lease_guard(self) -> None:
        """Install and start the lease guard (fencing, orphan sweep) on the
        running loop, wherever this factory's Redis coordinator holds claims:
        the API server and a headless ``AtlasClient`` alike. Idempotent."""
        guard = getattr(self, "run_lease_guard", None)
        if guard is not None:
            from atlas.application.chat.runs.leases import set_lease_guard

            set_lease_guard(guard)
            guard.start()

    async def stop_run_lease_guard(self) -> None:
        guard = getattr(self, "run_lease_guard", None)
        if guard is not None:
            from atlas.application.chat.runs.leases import get_lease_guard, set_lease_guard

            await guard.stop()
            if get_lease_guard() is guard:
                set_lease_guard(None)

    async def stop_shared_infrastructure(self) -> None:
        """Release shared connection pools on shutdown."""
        await self.stop_run_lease_guard()
        if self.redis is not None:
            from atlas.application.chat.runs.control_bus import get_run_control_bus

            bus = get_run_control_bus()
            if bus is not None:
                await bus.stop()
            await self.redis.close()

    async def session_store_health(self, timeout: float = 1.0) -> Dict[str, Any]:
        """Health of the session store, for ``/api/health``; the ping is bounded by ``timeout``."""
        backend = self.config_manager.app_settings.session_repository_type
        report: Dict[str, Any] = {"backend": backend}
        if self.redis is not None:
            report.update(await self.redis.health(timeout=timeout))
            stats = getattr(self.session_repository, "stats", None)
            if callable(stats):
                report.update(stats())
        else:
            report["status"] = "ok"
        return report

    def create_chat_service(
        self, connection: Optional[ChatConnectionProtocol] = None
    ) -> ChatService:
        return ChatService(
            llm=self.llm_caller,
            tool_manager=self.mcp_tools,
            connection=connection,
            config_manager=self.config_manager,
            file_manager=self.file_manager,
            session_repository=self.session_repository,
            conversation_repository=self.conversation_repository,
            prompt_library_service=self._prompt_library_for_chat(),
        )

    def create_headless_chat_service(
        self, event_publisher=None
    ) -> ChatService:
        """Create a ChatService for headless/CLI use with a custom event publisher."""
        return ChatService(
            llm=self.llm_caller,
            tool_manager=self.mcp_tools,
            connection=None,
            config_manager=self.config_manager,
            file_manager=self.file_manager,
            session_repository=self.session_repository,
            event_publisher=event_publisher,
            conversation_repository=self.conversation_repository,
            prompt_library_service=self._prompt_library_for_chat(),
        )

    def _prompt_library_for_chat(self):
        """The library service for chat turns, or None when the feature is off.

        Read when each chat service is built, so the same flag that hides the
        /api/prompts routes also makes a library reference on a turn fail closed.
        """
        if not self.config_manager.app_settings.prompt_library_effective:
            return None
        return self.prompt_library_service

    # Accessors
    def get_config_manager(self) -> ConfigManager:  # noqa: D401
        return self.config_manager

    def get_llm_caller(self) -> LiteLLMCaller:  # noqa: D401
        return self.llm_caller

    def get_mcp_manager(self) -> MCPToolManager:  # noqa: D401
        return self.mcp_tools

    def get_rag_mcp_service(self) -> Optional[RAGMCPService]:  # noqa: D401
        return self.rag_mcp_service

    def get_unified_rag_service(self) -> Optional[UnifiedRAGService]:  # noqa: D401
        return self.unified_rag_service

    def get_file_storage(self) -> S3StorageClient:  # noqa: D401
        return self.file_storage

    def get_file_manager(self) -> FileManager:  # noqa: D401
        return self.file_manager


# Temporary global instance during migration away from singletons
app_factory = AppFactory()
