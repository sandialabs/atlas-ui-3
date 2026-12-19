"""Chat service - core business logic for chat operations."""

import asyncio
import logging
from copy import deepcopy
from enum import Enum
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Optional,
)
from uuid import UUID, uuid4

from atlas.application.chat import prompt_library_turn as library_turn
from atlas.core.log_sanitizer import sanitize_for_logging
from atlas.core.telemetry import hash_short, start_span
from atlas.core.user_identity import current_user_oid, normalize_user_email
from atlas.domain import conversation_classification as conv_class
from atlas.domain.conversation_lineage import (
    LAUNCH_RUN_METADATA_KEY,
    launch_run_id_from_metadata,
    parent_conversation_id_from_metadata,
)
from atlas.domain.conversation_origin import (
    ORIGIN_METADATA_KEY,
    origin_for_run_source,
    origin_from_metadata,
)
from atlas.domain.errors import (
    AuthorizationError,
    ConversationMetadataUnreadableError,
    DomainError,
    SessionConflictError,
    SessionNotFoundError,
    SessionStoreUnavailableError,
    ValidationError,
)
from atlas.domain.messages.conversation_files import conversation_file_refs
from atlas.domain.messages.message_usage import (
    TURN_CANCELLED,
    TURN_COMPLETED,
    TURN_FAILED,
    attach_turn_usage,
)
from atlas.domain.messages.models import MessageType, ToolResult
from atlas.domain.sessions.models import SAVE_FLOOR_CONTEXT_KEY, Session
from atlas.hooks import HookEvent, get_hook_manager
from atlas.interfaces.events import EventPublisher
from atlas.interfaces.llm import LLMProtocol
from atlas.interfaces.sessions import SessionRepository
from atlas.interfaces.tools import ToolManagerProtocol
from atlas.interfaces.transport import ChatConnectionProtocol
from atlas.modules.config import ConfigManager
from atlas.modules.config.models import lookup_model_config
from atlas.modules.llm.usage_tracking import UsageSink
from atlas.modules.prompts.prompt_provider import PromptProvider

from .agent import AgentLoopFactory
from .modes.agent import AgentModeRunner
from .modes.plain import PlainModeRunner
from .modes.rag import RagModeRunner
from .modes.tools import ToolsModeRunner
from .policies.tool_authorization import ToolAuthorizationService
from .preprocessors.message_builder import build_session_context

# Import utilities
from .utilities import error_handler, file_processor
from .utilities.conversation_loader import load_messages_into_history
from .utilities.interrupted_turn import MODEL_FAILURE_ERRORS, close_open_turn

logger = logging.getLogger(__name__)


class DownloadError(str, Enum):
    """Why a download reply failed, as a stable machine-readable code.

    The websocket handler tries several candidate sessions for one file and has
    to pick the most useful failure to show. Ranking on the human-readable
    ``error`` text would make that choice depend on display copy: reword a
    string and every candidate ties, silently reinstating the misleading error
    of issue #953. The code is what callers compare; the text stays free to
    change.
    """

    BAD_REQUEST = "bad_request"
    NO_SESSION = "no_session"
    NOT_FOUND = "not_found"
    STORAGE = "storage"

# Distinguishes "the client did not send this field" from "the client sent
# null"; the two mean different things for the conversation's workspace binding.
# Public so the transport layer can forward the distinction rather than
# collapsing an omitted field into an explicit null before it gets here.
UNSET = object()

# Upper bound on a client-supplied workspace id persisted in conversation metadata.
_MAX_WORKSPACE_ID_LEN = 128

# Session-context key mirroring the incognito save floor (issue #1091).
_SAVE_FLOOR_KEY = SAVE_FLOOR_CONTEXT_KEY


def _record_persist_failure(exc: BaseException) -> None:
    """Count a failed conversation save; a connectivity error marks the DB down (#1129).

    Constraint violations and other statement errors are counted but do not
    mark the database unavailable: they would raise false outage alerts.
    """
    try:
        from atlas.core.coordination_metrics import coordination_metrics
        from atlas.infrastructure.dependency_probes import is_db_connectivity_error

        metrics = coordination_metrics()
        metrics.incr("atlas_conversation_persist_failures_total", error=type(exc).__name__)
        if is_db_connectivity_error(exc):
            from atlas.infrastructure.dependency_probes import database_dependency_name
            from atlas.modules.chat_history import get_engine

            metrics.dependency_failed(database_dependency_name(get_engine()), exc, op="conversation_save")
    except Exception:  # pragma: no cover - bookkeeping must never escape the save handler
        logger.debug("recording a persistence failure failed", exc_info=True)


def _has_save_floor(session: Session) -> bool:
    """Whether the session's history begins with turns never saved (incognito)."""
    floor = session.context.get(_SAVE_FLOOR_KEY)
    value = floor.get("floor") if isinstance(floor, dict) else None
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


# Type hint for the update callback
UpdateCallback = Callable[[Dict[str, Any]], Awaitable[None]]


class ChatService:
    """
    Core chat service that orchestrates chat operations.
    Transport-agnostic, testable business logic.
    """

    def __init__(
        self,
        llm: LLMProtocol,
        tool_manager: Optional[ToolManagerProtocol] = None,
        connection: Optional[ChatConnectionProtocol] = None,
        config_manager: Optional[ConfigManager] = None,
        file_manager: Optional[Any] = None,
        agent_loop_factory: Optional[AgentLoopFactory] = None,
        event_publisher: Optional[EventPublisher] = None,
        session_repository: Optional[SessionRepository] = None,
        conversation_repository: Optional[Any] = None,
        prompt_library_service: Optional[Any] = None,
    ):
        """
        Initialize chat service with dependencies.

        Args:
            llm: LLM protocol implementation
            tool_manager: Optional tool manager
            connection: Optional connection for sending updates
            config_manager: Configuration manager
            file_manager: File manager for S3 operations
            agent_loop_factory: Factory for creating agent loops (optional)
            event_publisher: Event publisher for UI updates (optional, will create default)
            session_repository: Session storage repository (optional, will create default)
        """
        self.llm = llm
        self.tool_manager = tool_manager
        self.connection = connection
        self.config_manager = config_manager
        self.prompt_provider: Optional[PromptProvider] = (
            PromptProvider(self.config_manager) if self.config_manager else None
        )
        self.file_manager = file_manager

        # Initialize or use provided event publisher
        if event_publisher is not None:
            self.event_publisher = event_publisher
        else:
            # Create default WebSocket publisher
            from atlas.infrastructure.events.websocket_publisher import WebSocketEventPublisher
            self.event_publisher = WebSocketEventPublisher(connection=self.connection)

        # Initialize or use provided session repository
        if session_repository is not None:
            self.session_repository = session_repository
        else:
            # Create default in-memory repository
            from atlas.infrastructure.sessions.in_memory_repository import InMemorySessionRepository
            self.session_repository = InMemorySessionRepository()

        # The WebSocket connection this service serves, stamped on the sessions
        # it creates so a resumed session's old connection can tell it no
        # longer owns it (issue #1091). None for headless/CLI services.
        self.connection_id: Optional[str] = None

        # Chat history persistence (None when feature disabled)
        self.conversation_repository = conversation_repository
        # Team prompt library (issue #1169); None when the feature is off,
        # which makes any library reference on a turn fail closed.
        self.prompt_library_service = prompt_library_service
        if self.conversation_repository is not None and not callable(
            getattr(self.conversation_repository, "get_conversation_owner", None)
        ):
            # Without get_conversation_owner the per-turn ownership check
            # cannot be evaluated; the runtime path now fails closed but
            # surfacing the misconfiguration here makes it findable in logs
            # before the first chat hits the rejection.
            logger.warning(
                "conversation_repository does not implement get_conversation_owner; "
                "client-supplied conversation_ids will be rejected at runtime"
            )

        # Track incognito sessions
        self._incognito_sessions: set = set()

        # Track, per session, the number of leading messages that were
        # accumulated while the session was incognito. These pre-opt-in
        # messages must never be persisted, even after the user later
        # switches the save mode to 'local'/'server'. The floor is frozen
        # once the user opts in so subsequent turns persist normally.
        self._incognito_save_floor: dict = {}
        self._save_floor_locked: set = set()

        # Tool authorization is read off the service by the launch tool's
        # ``resolve_child_tools`` (see runs/launcher.py) to re-check a
        # workspace's saved tools against the caller's current access before
        # starting a sub-conversation, so it is not unused even though no
        # method here references it directly.
        self.tool_authorization = ToolAuthorizationService(
            tool_manager=self.tool_manager, config_manager=self.config_manager
        )

        # Initialize mode runners
        self.plain_mode = PlainModeRunner(
            llm=self.llm,
            event_publisher=self.event_publisher,
        )
        self.rag_mode = RagModeRunner(
            llm=self.llm,
            event_publisher=self.event_publisher,
        )
        self.tools_mode = ToolsModeRunner(
            llm=self.llm,
            tool_manager=self.tool_manager,
            event_publisher=self.event_publisher,
            prompt_provider=self.prompt_provider,
            artifact_processor=self._update_session_from_tool_results,
            config_manager=self.config_manager,
        )



        # Agent loop factory - create if not provided
        if agent_loop_factory is not None:
            self.agent_loop_factory = agent_loop_factory
        else:
            self.agent_loop_factory = AgentLoopFactory(
                llm=self.llm,
                tool_manager=self.tool_manager,
                prompt_provider=self.prompt_provider,
                connection=self.connection,
                config_manager=self.config_manager,
            )

        # Get default strategy from config. Only the native agentic loop is
        # supported; the config value is honored for backward compatibility but
        # the factory resolves all values to the agentic loop.
        self.default_agent_strategy = "agentic"
        try:
            if self.config_manager:
                config_strategy = self.config_manager.app_settings.agent_loop_strategy
                if config_strategy:
                    self.default_agent_strategy = config_strategy.lower()
        except Exception:
            # Ignore config errors - fall back to default strategy
            pass

        # Initialize agent mode runner (after agent_loop_factory is set)
        self.agent_mode = AgentModeRunner(
            agent_loop_factory=self.agent_loop_factory,
            event_publisher=self.event_publisher,
            artifact_processor=self._update_session_from_tool_results,
            default_strategy=self.default_agent_strategy,
        )

        # Initialize orchestrator
        self.orchestrator = None  # Will be initialized lazily to avoid circular dependency

        # Opt-in fine-tune capture service (lazy; only built when first needed)
        self._capture_service = None

    def _get_capture_service(self):
        """Lazily build the fine-tune capture service when a config is present."""
        if self._capture_service is None and self.config_manager is not None:
            from atlas.application.chat.capture import CaptureService
            self._capture_service = CaptureService(self.config_manager)
        return self._capture_service

    def _get_orchestrator(self):
        """Lazy initialization of orchestrator."""
        if self.orchestrator is None:
            from .orchestrator import ChatOrchestrator
            self.orchestrator = ChatOrchestrator(
                llm=self.llm,
                event_publisher=self.event_publisher,
                session_repository=self.session_repository,
                tool_manager=self.tool_manager,
                prompt_provider=self.prompt_provider,
                file_manager=self.file_manager,
                artifact_processor=self._update_session_from_tool_results,
                plain_mode=self.plain_mode,
                rag_mode=self.rag_mode,
                tools_mode=self.tools_mode,
                agent_mode=self.agent_mode,
                config_manager=self.config_manager,
            )
        return self.orchestrator

    async def create_session(
        self,
        session_id: UUID,
        user_email: Optional[str] = None
    ) -> Session:
        """Create a new chat session."""
        session = Session(
            id=session_id,
            user_email=user_email,
            connection_owner=getattr(self, "connection_id", None),
        )

        # SessionStart hook (GH #713): opt-in, zero overhead when no hooks.json.
        # Fires on every session creation including restore; a hook can reject
        # the session (deny) or attach metadata to session.context (modify).
        #
        # This runs *before* session_repository.create(). Persisting first would
        # make deny a one-message speed bump: the row would already exist, so the
        # caller's next message would find it via session_repository.get() and be
        # answered normally. Nothing is written until the hook allows the session.
        mgr = get_hook_manager()
        if mgr is not None and mgr.has_hooks(HookEvent.SESSION_START):
            outcome = await mgr.run_event(
                HookEvent.SESSION_START,
                {"session_id": str(session_id)},
                session_context={"session_id": str(session_id), "user_email": user_email},
            )
            if outcome.verdict == "deny":
                logger.warning(
                    "Session %s for user %s blocked by SessionStart hook",
                    sanitize_for_logging(str(session_id)),
                    sanitize_for_logging(user_email),
                )
                raise DomainError(f"Session creation blocked by hook: {outcome.reason}")
            if outcome.modified and isinstance(outcome.payload, dict):
                session.context.update(outcome.payload)

        await self.session_repository.create(session)

        logger.info(f"Created session {sanitize_for_logging(str(session_id))} for user {sanitize_for_logging(user_email)}")
        return session

    def _enforce_required_compliance_level(self, compliance_level_raw: Any) -> None:
        """Refuse a turn with no defined compliance level in required-level mode.

        The UI has no "All Levels" option in this mode, but a stale bundle, the
        CLI or a hand-crafted client can still omit the level or send one the
        deployment does not define. With no definitions loaded, validation is
        permissive and would accept any invented name, so that fails closed.
        """
        settings = getattr(getattr(self, "config_manager", None), "app_settings", None)
        if getattr(settings, "compliance_level_required_effective", False) is not True:
            return
        from atlas.core.compliance import get_compliance_manager
        compliance_mgr = get_compliance_manager()
        if not compliance_mgr.levels:
            logger.warning(
                "A compliance level is required but no compliance level "
                "definitions are loaded; refusing the chat turn"
            )
            raise ValidationError(
                "A compliance level is required, but this deployment has "
                "no compliance levels configured. Contact an administrator."
            )
        level = (
            compliance_mgr.validate_compliance_level(
                compliance_level_raw, context="chat request"
            )
            if isinstance(compliance_level_raw, str) and compliance_level_raw
            else None
        )
        if not level:
            raise ValidationError(
                "A compliance level is required. Select a compliance level "
                "and send the message again."
            )

    def _compliance_enabled(self) -> bool:
        settings = getattr(getattr(self, "config_manager", None), "app_settings", None)
        return getattr(settings, "feature_compliance_levels_enabled", False) is True

    def _resolve_active_classification(self, compliance_level_raw: Any) -> Optional[str]:
        """The turn's active classification, resolved once for every gate.

        None when the feature is off or no level was sent. A supplied level the
        deployment does not define is refused rather than read as no level, so
        a misspelling cannot quietly turn every check off. With no definitions
        loaded, validation is permissive and returns the name as given
        (required-level mode refuses that case earlier).
        """
        if not self._compliance_enabled():
            return None
        if not isinstance(compliance_level_raw, str) or not compliance_level_raw:
            return None
        from atlas.core.compliance import get_compliance_manager

        level = get_compliance_manager().validate_compliance_level(
            compliance_level_raw, context="chat request"
        )
        if not level:
            raise ValidationError(
                "The selected compliance level is not defined on this deployment. "
                "Select a defined compliance level and send the message again."
            )
        return level

    def _enforce_data_classifications(
        self,
        active_level: Optional[str],
        model: str,
        selected_tools: Optional[List[str]],
        selected_data_sources: Optional[List[str]],
    ) -> None:
        """Refuse a turn that would send data to a component not approved for it.

        The active classification is the client-selected level, validated
        against the definitions. Every component the turn names must list it
        in its allowed data classifications (issue #1032); the check runs
        here, not only in the UI, so a stale or hand-crafted client cannot
        route classified data to an unapproved model, tool server or source.
        """
        if not active_level:
            return
        from atlas.core.compliance import get_compliance_manager

        from .policies.classification_policy import find_classification_violations

        compliance_mgr = get_compliance_manager()
        try:
            violations = find_classification_violations(
                compliance_mgr,
                active_level,
                model=model,
                config_manager=self.config_manager,
                tool_manager=self.tool_manager,
                selected_tools=selected_tools,
                selected_data_sources=selected_data_sources,
            )
        except Exception as exc:
            # Fail closed: a broken lookup must not let a classified turn run
            # against components that were never checked.
            logger.warning(
                "Could not check data classifications for the turn (%s); refusing it",
                type(exc).__name__,
            )
            raise ValidationError(
                "This message could not be checked against the selected compliance "
                "level, so it was not sent. Try again or contact an administrator."
            ) from None
        if violations:
            logger.info(
                "Refused a chat turn: %d component(s) not approved for the active "
                "classification",
                len(violations),
            )
            # The user reads this level name, so show its configured friendly
            # label (issue #1117); the check itself stays on canonical names.
            level_label = compliance_mgr.get_display_name(active_level) or active_level
            raise ValidationError(
                f"Not approved for {level_label} data: {', '.join(violations)}. "
                "Switch the model or deselect the tools and data sources named, "
                "or choose a compliance level they are approved for, then send "
                "the message again."
            )

    async def check_turn_admission(
        self,
        *,
        model: str,
        selected_tools: Optional[List[str]],
        selected_data_sources: Optional[List[str]],
        compliance_level: Any,
        user_email: Optional[str],
    ) -> Optional[str]:
        """The classification gates every turn opens with.

        ``handle_chat_message`` runs them first; callers that admit a run
        before its turn starts -- the agent-runs REST API (#1105) -- call them
        directly, so a level the deployment does not define, or a
        model/tool/source not approved for it, is refused at admission rather
        than discovered when the turn fails. Returns the active classification
        level; raises ``ValidationError``.
        """
        self._enforce_required_compliance_level(compliance_level)
        active = self._resolve_active_classification(compliance_level)
        self._enforce_data_classifications(
            active, model, selected_tools, selected_data_sources
        )
        await self._enforce_corpus_classifications(
            active, user_email, selected_data_sources
        )
        return active

    async def _enforce_corpus_classifications(
        self,
        active_level: Optional[str],
        user_email: Optional[str],
        selected_data_sources: Optional[List[str]],
    ) -> None:
        """Refuse selected corpora not approved for the active classification.

        The per-server check in _enforce_data_classifications cannot see a
        corpus that declares narrower classifications than its server; the
        RAG backend's discovery can, so the selection is checked against it.
        """
        if not active_level or not selected_data_sources:
            return
        from atlas.infrastructure.app_factory import app_factory

        from .policies.classification_policy import find_unapproved_corpora

        try:
            unapproved, unverified = await find_unapproved_corpora(
                active_level,
                user_email,
                selected_data_sources,
                unified_rag=app_factory.get_unified_rag_service(),
                rag_mcp=app_factory.get_rag_mcp_service(),
                config_manager=self.config_manager,
            )
        except Exception as exc:
            logger.warning(
                "Could not check data source classifications for the turn (%s); refusing it",
                type(exc).__name__,
            )
            raise ValidationError(
                "The selected data sources could not be checked against the selected "
                "compliance level, so the message was not sent. Try again or contact "
                "an administrator."
            ) from None
        if not unapproved and not unverified:
            return
        logger.info(
            "Refused a chat turn: %d data source(s) not approved and %d unverifiable "
            "for the active classification",
            len(unapproved),
            len(unverified),
        )
        from atlas.core.compliance import get_compliance_manager

        # User-facing level names use the configured friendly label (issue
        # #1117); the checks above stay on canonical names. A broken lookup
        # falls back to the raw level rather than masking the refusal.
        try:
            level_label = (
                get_compliance_manager().get_display_name(active_level) or active_level
            )
        except Exception:
            level_label = active_level
        parts = []
        if unapproved:
            parts.append(f"Not approved for {level_label} data: data source {', '.join(unapproved)}.")
        if unverified:
            # The backend did not answer, or offers the user nothing on that
            # server (for example a group restriction): approval cannot be
            # confirmed either way, so neither is claimed.
            parts.append(
                f"Could not confirm that data source {', '.join(unverified)} is approved "
                f"for {level_label} data (its RAG backend did not answer, or you do not "
                "have access to it)."
            )
        raise ValidationError(
            " ".join(parts) + " Deselect them or pick ones approved for this compliance "
            "level, then send the message again."
        )

    async def handle_chat_message(
        self,
        session_id: UUID,
        content: str,
        model: str,
        selected_tools: Optional[List[str]] = None,
        selected_prompts: Optional[List[str]] = None,
        selected_data_sources: Optional[List[str]] = None,
        only_rag: bool = False,
        user_email: Optional[str] = None,
        agent_mode: bool = False,
        temperature: float = 0.7,
        update_callback: Optional[UpdateCallback] = None,
        steering: Optional[Any] = None,
        parent_conversation_id: Optional[str] = None,
        launch_origin: Optional[str] = None,
        launch_run_id: Optional[str] = None,
        **kwargs
    ) -> Dict[str, Any]:
        """
        Handle incoming chat message - thin façade delegating to orchestrator.

        Returns:
            Response dictionary to send to client
        """
        # Log non-sensitive metadata at INFO level for production monitoring
        logger.info(
            f"handle_chat_message called - session_id: {session_id}, "
            f"model: {model}, content_length: {len(content)}, "
            f"selected_tools: {selected_tools}, selected_prompts: {selected_prompts}, selected_data_sources: {selected_data_sources}, "
            f"only_rag: {only_rag}, "
            f"user_email: {sanitize_for_logging(user_email)}, agent_mode: {agent_mode}"
        )

        # User auto-approve is a property of the turn, not of whichever
        # browser happens to be open when a tool is called. A strict bool:
        # anything other than True stays off. Popped so it is not forwarded
        # as an unexpected orchestrator argument.
        auto_approve_tools = kwargs.pop("auto_approve_tools", False) is True

        # Log sensitive content only at DEBUG level for development/testing
        if logger.isEnabledFor(logging.DEBUG):
            content_preview = content[:100] + "..." if len(content) > 100 else content
            sanitized_kwargs = error_handler.sanitize_kwargs_for_logging(kwargs)
            logger.debug(
                f"handle_chat_message content preview: '{sanitize_for_logging(content_preview)}', "
                f"kwargs: {sanitized_kwargs}"
            )

        # Checked before the session is touched, so a refused turn leaves no
        # trace (no conversation rebinding or history hydration).
        active_classification = await self.check_turn_admission(
            model=model,
            selected_tools=selected_tools,
            selected_data_sources=selected_data_sources,
            compliance_level=kwargs.get("compliance_level"),
            user_email=user_email,
        )

        # Get or create session
        session = await self.session_repository.get(session_id)
        if not session:
            session = await self.create_session(session_id, user_email)

        # Check incognito mode
        _incognito_sentinel = object()
        incognito = kwargs.pop("incognito", _incognito_sentinel)
        if incognito is True:
            self._incognito_sessions.add(session_id)
        elif incognito is False:
            self._incognito_sessions.discard(session_id)

        # Snapshot the save policy for this turn. On the cancellation path the
        # canceller does not await the cancelled task before calling
        # end_session(), which clears _incognito_sessions / the save floor -- so
        # by the time _commit_turn runs, re-reading that state could report a
        # torn-down incognito session as savable. Deciding here, before the turn
        # runs, makes the policy immune to that race (issue #755).
        turn_is_incognito = session_id in self._incognito_sessions
        turn_save_floor = self._incognito_save_floor.get(session_id, 0)
        # Carried on the session so it reaches the tool execution context,
        # where atlas_launch_subagent needs it: a sub-conversation persists its own
        # transcript, which an incognito turn must not start (#925).
        session.context["incognito"] = turn_is_incognito
        # The copy a call with no run (a direct service call, the CLI) reads.
        # A websocket turn is a run, and the tool gate reads the switch from
        # the run's record, which a toggle updates while the turn executes.
        session.context["auto_approve_tools"] = auto_approve_tools

        # Rewind / edit-and-resubmit is the one turn that legitimately ends with
        # fewer messages than are stored: it drops the edited prompt and
        # everything after it, so the repository's no-shrink guard has to let it
        # through. Permission is *earned*, not asserted: these two markers are
        # cleared here and set later by the code that actually did the work, so
        # a rewind index that removed nothing (out of range, non-integer, or a
        # partial session) leaves the guard armed. See _turn_allows_shrink.
        session.context.pop("rewind_removed", None)
        session.context.pop("hydration_failed", None)

        # Default to session_id so MCP tool calls share a persistent session (see MCPSessionManager).
        conversation_id = kwargs.pop("conversation_id", None)
        if isinstance(conversation_id, str):
            conversation_id = conversation_id.strip()
        else:
            conversation_id = None
        if conversation_id:
            self.validate_conversation_id_owner(conversation_id, user_email)
            previous_conversation_id = session.context.get("conversation_id")
            session.context["conversation_id"] = conversation_id
            # An empty history re-attempts the load even when the session is
            # already bound to this conversation. Two cases reach here that
            # way: a brand-new conversation, where the store returns nothing
            # and the lookup costs one miss on the first turn only; and a
            # session whose earlier hydration failed on an unreadable store,
            # which would otherwise be locked out of hydration for the rest of
            # its life while its history slowly grew back toward the stored
            # count -- at which point the no-shrink guard stops refusing and
            # the partial thread replaces the real one.
            # A manual compaction (issue #877) reloads too: the stored record
            # is the full transcript, while this connection's copy may trail a
            # background run that finished in its own session. Not when the
            # session carries an incognito save floor: there the live history
            # holds turns the store never saw, and it is what gets compacted.
            if (
                previous_conversation_id != conversation_id
                or not session.history.messages
                or (kwargs.get("compact_only") and not _has_save_floor(session))
                # An earlier load failed and left the team-prompt pin unknown
                # (issue #1169): retry until the store settles it.
                or session.context.get(library_turn.PIN_UNKNOWN_CONTEXT_KEY)
            ):
                # This session is not already carrying the conversation the turn
                # names. Load it from the store before running the turn.
                #
                # Without this, persistence depends on the client: a WebSocket
                # gets a fresh session_id per connection, so after a reconnect
                # the server holds an empty history while the browser keeps
                # sending the old conversation_id (its React state outlives the
                # socket). The turn would then run with no context *and*
                # ``_save_conversation`` would write that two-message history
                # over the stored record -- ``save_conversation`` replaces the
                # whole message set, so a 50-turn conversation became 2.
                await self._hydrate_session_from_store(
                    session,
                    conversation_id,
                    user_email,
                    is_incognito=turn_is_incognito,
                    previous_conversation_id=previous_conversation_id,
                )
                # Never compact a history the store could not confirm: the
                # checkpoint would be saved over the full record.
                if kwargs.get("compact_only") and session.context.get("hydration_failed"):
                    raise ValidationError(
                        "The conversation could not be loaded, so it was not compacted. Try again shortly."
                    )
        elif "conversation_id" not in session.context:
            session.context["conversation_id"] = str(session_id)

        # A launched sub-conversation records the conversation that started it
        # (issue #1081). This is server-side only: the launch path passes it,
        # never a client frame, and ``_save_conversation`` writes it into the
        # child's metadata so the sidebar can still draw the tree after the run
        # registry expires or the backend restarts.
        #
        # Applied *after* hydration, which clears the key at its start so a
        # conversation switch cannot inherit the previous parent. A brand-new
        # child id is unknown to the store, so hydration returns early with the
        # key cleared and this restores the launch-supplied link. A follow-up
        # rehydrates an existing child and has already restored the stored
        # parent; the argument must not overwrite what the record owns.
        if parent_conversation_id and not session.context.get("parent_conversation_id"):
            session.context["parent_conversation_id"] = str(parent_conversation_id)

        # How the conversation was launched (issue #1187). Server-side only,
        # like the parent link, and applied the same way: hydration clears the
        # key when the session moves to another conversation and restores it
        # from a stored record, so a browser turn on an API conversation still
        # carries the origin while it runs. The launch argument only fills it
        # for a conversation the store does not have yet; the repository keeps
        # a stored conversation's origin whatever a later save says.
        launch_origin = origin_for_run_source(launch_origin)
        if launch_origin and not session.context.get(ORIGIN_METADATA_KEY):
            session.context[ORIGIN_METADATA_KEY] = launch_origin

        # The run that launched this conversation (issue #1222), recorded on
        # the first save so a later turn on another replica, or after the run
        # records are gone, can still find the conversation by the run id the
        # launch handed back. Applied like the parent link: a stored record's
        # value wins, so a follow-up never replaces it.
        if launch_run_id and not session.context.get(LAUNCH_RUN_METADATA_KEY):
            session.context[LAUNCH_RUN_METADATA_KEY] = str(launch_run_id)

        # The active workspace (issue #829): the frontend sends the workspace
        # id whose selections are loaded for this turn so the conversation can
        # be re-bound to its workspace when it is reopened from history. The
        # id is client-supplied and purely advisory -- it is only persisted in
        # the conversation metadata, never used for authorization -- so a null
        # or stale value is harmless. Stored every turn so switching away from
        # a workspace (or starting a turn without one) records the change.
        # An omitted field is *not* an explicit null: clients that never send it
        # (the CLI, a cached bundle, a script) must not strip an existing
        # binding on their next turn, so only assign when a value was supplied.
        workspace_id = kwargs.pop("workspace_id", UNSET)
        if workspace_id is not UNSET:
            if workspace_id is None:
                # An explicit null is the client unbinding the conversation.
                session.context["workspace_id"] = None
            elif (
                isinstance(workspace_id, str)
                and workspace_id.strip()
                and len(workspace_id.strip()) <= _MAX_WORKSPACE_ID_LEN
            ):
                session.context["workspace_id"] = workspace_id.strip()
            else:
                # Malformed: a non-string, a blank string, or one past the length
                # bound. Leave any existing binding alone rather than persisting a
                # cleared one that later well-formed turns could not recover.
                logger.warning(
                    "Ignoring malformed workspace_id on a chat turn for session %s",
                    sanitize_for_logging(str(session_id)),
                )

        # The history this session carries -- hydrated from the store, restored
        # from the sidebar, or accumulated by earlier turns -- belongs to a
        # conversation with a recorded classification (issue #1042). Refuse the
        # turn before anything is sent if the active level does not match it.
        self._enforce_conversation_classification(
            session, active_classification, user_email
        )

        # Team prompt library (issue #1169): a shared entry is resolved here,
        # server-side, from a reference -- never from client text -- after a
        # fresh authorization check, and the exact version is pinned to the
        # conversation. A refusal raises before the turn runs or is saved.
        try:
            library_text = await library_turn.resolve_library_prompt_for_turn(
                context=session.context,
                user_email=user_email,
                request=kwargs.pop("library_prompt", UNSET),
                # A persona counts as another prompt for direct callers too (the
                # WebSocket also rejects the combination on the raw frame).
                other_prompt_selected=(
                    isinstance(kwargs.get("custom_system_prompt"), str)
                    and bool(kwargs["custom_system_prompt"].strip())
                ) or kwargs.get("persona_id") not in (None, ""),
                library=getattr(self, "prompt_library_service", None),
                message_index=len(session.history.messages),
                omitted=UNSET,
                load_metadata=self._conversation_metadata_loader(session, user_email),
                store_pin=self._conversation_pin_writer(session, user_email, turn_is_incognito),
                # The pin revision the client last saw (optional): a pin change
                # decided on an older one is refused, not applied blindly.
                observed_revision=kwargs.pop("library_prompt_revision", None),
            )
        finally:
            # A pin change this turn committed is reported now, before the
            # model runs: the end-of-turn save is minutes away for an agent
            # run and never comes for a turn that fails, and until the client
            # hears the new revision its next change would look stale.
            pin_frame = library_turn.pin_state_frame(session.context)
        if pin_frame is not None and update_callback:
            try:
                await update_callback(pin_frame)
            except Exception:  # pragma: no cover - a closed socket must not fail the turn
                logger.debug("Could not send the prompt pin state frame", exc_info=True)
        if library_text is not None:
            kwargs["custom_system_prompt"] = library_text

        # Compliance for this turn. The active conversation classification --
        # the client-selected level, validated against the definitions -- is
        # the authority (issue #1032):
        #
        #   session.context["compliance_level"]
        #       The active classification. It scopes MCP server discovery
        #       (mcp_execution), tool execution (tool_executor), agent context
        #       and query-time RAG enforcement. Every component the turn names
        #       was already checked against it in
        #       _enforce_data_classifications.
        #
        #   session.context["model_data_classifications"]
        #       The selected model's declared classifications, kept for
        #       hooks and diagnostics. A model's metadata is a capability, not
        #       the source of the session classification.
        #
        # Both are set every turn so a request that changes model or filter
        # clears any stale value.
        kwargs.pop("compliance_level", None)  # resolved above as active_classification
        _config_manager = getattr(self, "config_manager", None)
        compliance_enabled = self._compliance_enabled()
        model_classifications = None
        if compliance_enabled:
            from atlas.core.compliance import declared_classifications
            try:
                model_classifications = declared_classifications(
                    lookup_model_config(_config_manager.llm_config, model)
                )
            except Exception as exc:
                # Diagnostic only: the classification check already ran. The
                # warning names only the exception type -- never the model
                # identifier, which compliance warning paths keep out of logs.
                logger.warning(
                    "Could not resolve the selected model's data classifications (%s).",
                    type(exc).__name__,
                )
        session.context["compliance_level"] = active_classification
        session.context["model_data_classifications"] = model_classifications

        # Opt-in fine-tune capture: when both the system flag and this user's
        # consent are on, activate a capture context for the turn so the LLM
        # caller can record full I/O. ``capture_correction`` (set by the rollback
        # flow) marks this turn as a (rejected, chosen) correction pair.
        # ``capture_consent_implied`` (set by the CLI, where the operator who
        # enabled the system flag is the consenting party) treats the system flag
        # alone as sufficient, bypassing the per-user consent record.
        capture_correction = kwargs.pop("capture_correction", None)
        capture_consent_implied = bool(kwargs.pop("capture_consent_implied", False))
        capture_ctx = None
        capture_service = None
        try:
            capture_service = self._get_capture_service()
            if capture_service and capture_service.is_enabled_for(
                user_email, require_consent=not capture_consent_implied
            ):
                capture_ctx = capture_service.build_context(
                    user_email=user_email,
                    conversation_id=session.context.get(
                        "conversation_id", str(session_id)
                    ),
                    model=model,
                    temperature=temperature,
                    correction=capture_correction
                    if isinstance(capture_correction, dict)
                    else None,
                    consent_source="system_flag"
                    if capture_consent_implied
                    else "user_optin",
                )
        except Exception as exc:  # pragma: no cover - capture must never break chat
            logger.debug("Capture setup skipped: %s", exc)
            capture_ctx = None

        turn_id = str(uuid4())
        turn_attrs = {
            "turn_id": turn_id,
            "session_id": str(session_id),
            "user_hash": hash_short(user_email),
            "prompt_hash": hash_short(content),
            "prompt_chars": len(content) if content else 0,
            "prompt_tokens": (len(content) // 4) if content else 0,
            "model": model,
            "agent_mode": bool(agent_mode),
            "only_rag": bool(only_rag),
            "selected_tools_count": len(selected_tools) if selected_tools else 0,
            "selected_prompts_count": len(selected_prompts) if selected_prompts else 0,
            "selected_data_sources_count": (
                len(selected_data_sources) if selected_data_sources else 0
            ),
        }

        # Query-time RAG enforcement runs on the active classification. With
        # none selected (the "All Levels" choice, only offered when a level is
        # not required) enforce is False, and the model's classifications act
        # as a floor instead: a source that declares classifications must
        # share one with the model. FEATURE_COMPLIANCE_LEVEL_REQUIRED removes
        # the no-level choice entirely.
        compliance_token = None
        floor_token = None
        if compliance_enabled:
            from atlas.core.compliance import (
                set_active_compliance_context,
                set_model_classification_floor,
            )
            compliance_token = set_active_compliance_context(
                active_classification,
                enforce=bool(active_classification),
            )
            if not active_classification and model_classifications is not None:
                floor_token = set_model_classification_floor(model_classifications)

        # The turn's LLM calls are recorded here so the per-call usage can be
        # written onto the saved assistant message however the turn ends
        # (issue #1328). Ids taken now tell this turn's messages apart.
        turn_usage = UsageSink()
        pre_turn_ids = {m.id for m in session.history.messages}
        try:
            with start_span("chat.turn", turn_attrs):
                # Delegate to orchestrator. When capture is active, run the turn
                # inside the capture context so the LLM caller records full I/O,
                # then flush the accumulated record to storage afterwards.
                orchestrator = self._get_orchestrator()
                if capture_ctx is not None:
                    from atlas.application.chat.capture import capture_turn
                    with capture_turn(capture_ctx):
                        result = await orchestrator.execute(
                            session_id=session_id,
                            content=content,
                            model=model,
                            user_email=user_email,
                            selected_tools=selected_tools,
                            selected_prompts=selected_prompts,
                            selected_data_sources=selected_data_sources,
                            only_rag=only_rag,
                            agent_mode=agent_mode,
                            temperature=temperature,
                            update_callback=update_callback,
                            steering=steering,
                            session=session,
                            usage_sink=turn_usage,
                            **kwargs
                        )
                    try:
                        capture_service.finish_turn(capture_ctx)
                    except Exception as exc:  # pragma: no cover - defensive
                        logger.debug("Capture flush skipped: %s", exc)
                else:
                    result = await orchestrator.execute(
                        session_id=session_id,
                        content=content,
                        model=model,
                        user_email=user_email,
                        selected_tools=selected_tools,
                        selected_prompts=selected_prompts,
                        selected_data_sources=selected_data_sources,
                        only_rag=only_rag,
                        agent_mode=agent_mode,
                        temperature=temperature,
                        update_callback=update_callback,
                        steering=steering,
                        session=session,
                        usage_sink=turn_usage,
                        **kwargs
                    )
            attach_turn_usage(session.history.messages, pre_turn_ids, turn_usage, TURN_COMPLETED)
            await self._commit_turn(
                session, session_id, user_email, model, update_callback,
                is_incognito=turn_is_incognito, save_floor=turn_save_floor,
                allow_shrink=self._turn_allows_shrink(session),
            )
            return result
        except asyncio.CancelledError:
            # Stop button, client disconnect (#760), or reset_session all land
            # here as a plain task cancel. CancelledError is a BaseException, so
            # without this handler the persistence block above is skipped
            # entirely and the whole interrupted turn -- user message, agent
            # narration, every completed tool call -- is lost on reload
            # (issue #755). Commit what completed, then let the cancel through.
            logger.info("Chat turn cancelled; committing completed work before unwinding")
            try:
                # Agent mode closes its own turn; plain / RAG / tools runners
                # append their assistant message only on success, so without
                # this the saved history would end on the user message and the
                # next request would be user -> user.
                close_open_turn(session.history)
                attach_turn_usage(session.history.messages, pre_turn_ids, turn_usage, TURN_CANCELLED)
                await self._commit_turn(
                    session, session_id, user_email, model, update_callback,
                    is_incognito=turn_is_incognito, save_floor=turn_save_floor,
                    allow_shrink=self._turn_allows_shrink(session),
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:  # pragma: no cover - defensive
                logger.error("Failed to commit cancelled turn: %s", e, exc_info=True)
            raise
        except MODEL_FAILURE_ERRORS:
            # The model call failed mid-turn (rate limit, timeout, provider
            # error). Like a cancel, commit what completed -- the prompt and
            # every finished tool call -- before the error reaches the
            # transport (issue #1014). A tracked run's session is discarded
            # when the run ends, so without this a background run that failed
            # left nothing behind: its conversation vanished from history
            # together with the "Failed" marker that says what happened. Only
            # model failures are committed: every admission check ran before
            # this ``try``, and a refusal raised there must never be saved.
            #
            # A failed edit-and-resubmit is the exception: its rewind already
            # cut the later turns from the session, and committing would delete
            # them from the store with nothing to replace them. Leave the
            # stored conversation as it was before the edit.
            if self._turn_allows_shrink(session):
                logger.info("Edited turn failed in the model call; keeping the stored conversation as it was")
                raise
            logger.info("Chat turn failed in the model call; committing completed work")
            try:
                close_open_turn(session.history, failed=True)
                attach_turn_usage(session.history.messages, pre_turn_ids, turn_usage, TURN_FAILED)
                await self._commit_turn(
                    session, session_id, user_email, model, update_callback,
                    is_incognito=turn_is_incognito, save_floor=turn_save_floor,
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:  # pragma: no cover - defensive
                logger.error("Failed to commit failed turn: %s", e, exc_info=True)
            raise
        except DomainError:
            # Let domain-level errors (e.g., LLM / rate limit / validation) bubble up
            # so transport layers (WebSocket/HTTP) can handle them consistently.
            raise
        except Exception as e:
            # Fallback for unexpected errors in HTTP-style callers
            return error_handler.handle_chat_message_error(e, "chat message handling")
        finally:
            if compliance_token is not None:
                from atlas.core.compliance import reset_active_compliance_context
                reset_active_compliance_context(compliance_token)
            if floor_token is not None:
                from atlas.core.compliance import reset_model_classification_floor
                reset_model_classification_floor(floor_token)

    async def _commit_turn(
        self,
        session: Session,
        session_id: UUID,
        user_email: Optional[str],
        model: str,
        update_callback: Optional[UpdateCallback],
        is_incognito: bool,
        save_floor: int,
        allow_shrink: bool = False,
    ) -> None:
        """Persist the turn just executed and notify the client.

        Shared by the normal completion path and the cancellation path
        (issue #755) so a stopped or disconnected turn is saved exactly the way
        a completed one is.

        ``is_incognito`` / ``save_floor`` are snapshots taken before the turn
        ran rather than live lookups: a cancelled turn's cleanup can resume
        after ``end_session()`` has already discarded this session's incognito
        state, and a live lookup would then read a torn-down incognito session
        as savable.

        ``allow_shrink`` says this turn is permitted to leave the conversation
        shorter than it was (rewind / edit-and-resubmit); every other turn is
        held to the repository's no-shrink guard.
        """
        from atlas.application.chat.runs.leases import current_run_is_fenced

        if current_run_is_fenced():
            # The run lost its cluster-wide claim (#1128): another replica took
            # it over, or the lease lapsed with nobody confirming either way
            # (a coordination outage, a flush, an evicted record). The
            # conversation may have a newer turn saved since, and a save
            # replaces the stored message set, so this partial turn is not
            # written. Its finished tool calls stay in the execution projection.
            from atlas.application.chat.runs.leases import current_run_fence_reason

            # The reason is what this replica observed. It cannot tell a lapse
            # from a takeover by another replica (Redis refuses both alike).
            logger.warning(
                "Not saving the turn of a run that lost its claim (%s)",
                current_run_fence_reason() or "reason not recorded",
            )
            return
        # Messages accumulated while the session was incognito must never
        # be persisted, even after the user later opts in to saving. Track
        # the high-water mark of the leading incognito messages and freeze
        # it once the user opts in so later turns persist normally.
        if is_incognito:
            if session_id not in self._save_floor_locked:
                self._incognito_save_floor[session_id] = len(session.history.messages)
        else:
            self._save_floor_locked.add(session_id)
        # Mirrored onto the session so a connection that resumes it -- on any
        # replica -- keeps the incognito prefix out of the saved conversation
        # (see restore_connection_state).
        #
        # Built from this turn's own snapshot as a fallback: a cancelled turn
        # can commit after end_session() discarded this service's floor, and
        # reading the torn-down state there would mirror a floor of 0 and
        # publish the incognito prefix.
        if is_incognito and session_id not in self._save_floor_locked:
            floor_value = len(session.history.messages)
        else:
            floor_value = max(save_floor, self._incognito_save_floor.get(session_id, 0))
        session.context[_SAVE_FLOOR_KEY] = {
            "floor": floor_value,
            "locked": (not is_incognito) or session_id in self._save_floor_locked,
        }

        # Persist conversation (if not incognito and feature enabled)
        if (
            self.conversation_repository is not None
            and not is_incognito
            and user_email
        ):
            try:
                saved = await self._save_conversation(
                    session,
                    user_email,
                    model,
                    start_index=save_floor,
                    allow_shrink=allow_shrink,
                )
                # Notify frontend only when persistence actually succeeded.
                # When save_conversation returns None (the TOCTOU window
                # between ownership validation and the upsert), surface
                # an error frame instead of falsely confirming the save.
                conv_id = session.context.get("conversation_id", str(session_id))
                if update_callback:
                    if saved:
                        await update_callback({
                            "type": "conversation_saved",
                            "conversation_id": conv_id,
                            # The pin and revision the save committed (issue
                            # #1169), read back from the saved record -- never
                            # this session's view, which a concurrent change
                            # can have made stale.
                            **library_turn.persisted_pin_fields(session.context),
                        })
                    else:
                        await update_callback({
                            "type": "error",
                            "message": "Conversation could not be saved",
                            "error_type": "conversation_save_rejected",
                            "conversation_id": conv_id,
                        })
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("Failed to persist conversation: %s", e, exc_info=True)
                _record_persist_failure(e)

        # Publish the session snapshot so a reconnect to any replica resumes
        # it. After the conversation save: the database is the record, the
        # session store only a cache of the live state.
        await self.persist_session(session)

    async def report_context_usage(
        self,
        session_id: UUID,
        model: str,
        user_email: Optional[str],
        auto_compact: Any = None,
        conversation_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Estimate the next request of the conversation on this connection.

        Issue #877: lets the meter show a value as soon as a conversation is
        opened, before its next turn. Read-only: it reports the session's own
        history against a model the user is authorized for, and only when the
        session is carrying the conversation the client names.
        """
        session = await self.session_repository.get(session_id)
        if session is None or not session.history.messages:
            return None
        if conversation_id and session.context.get("conversation_id") != conversation_id:
            return None
        # This service and its publisher belong to the requesting connection,
        # so the estimate is answered on that socket only.
        return await self._get_orchestrator().report_context_usage(
            session, model, user_email, auto_compact,
        )

    async def persist_session(self, session: Session, adopt: bool = False) -> bool:
        """Write ``session`` to the session store; never raises.

        ``adopt`` marks a session this connection is taking over (a resumed
        session): a shared store then serves this object to later lookups in
        this process. Stores without that notion just update it.

        The process-local store makes this a no-op in effect. A shared store
        can refuse the write because another connection resumed the session
        and wrote a newer copy (``SessionConflictError``), or be unreachable
        (``SessionStoreUnavailableError``). Neither loses the turn: the
        conversation is already in the database. Both are logged by the store
        and counted in ``/api/health``; this returns False so callers can tell.
        """
        try:
            adopt_fn = getattr(self.session_repository, "adopt", None) if adopt else None
            if callable(adopt_fn):
                await adopt_fn(session)
            else:
                await self.session_repository.update(session)
            return True
        except asyncio.CancelledError:
            raise
        except (SessionConflictError, SessionStoreUnavailableError, SessionNotFoundError) as e:
            logger.warning(
                "Session %s snapshot not stored: %s",
                sanitize_for_logging(str(session.id)),
                type(e).__name__,
            )
            return False
        except Exception as e:
            # A finished turn must not fail because its snapshot could not be
            # written; the failure stays visible in the log.
            logger.error(
                "Session %s snapshot not stored: unexpected %s",
                sanitize_for_logging(str(getattr(session, "id", ""))),
                type(e).__name__,
                exc_info=True,
            )
            return False

    def restore_connection_state(self, session: Session) -> None:
        """Rebuild this service's per-connection state from a resumed session.

        A resumed session's history and context came from the store; the
        incognito flag and the incognito save floor live on this service and
        must come back with it, or the next save could write messages the user
        sent while incognito.
        """
        if session.context.get("incognito") is True:
            self._incognito_sessions.add(session.id)
        # With chat history on, the database -- not the snapshot -- is the
        # record of what the conversation holds. The snapshot can be older
        # than it: the previous connection may still have been committing an
        # interrupted turn when this one took over, and its session write then
        # lost the version race. Drop the snapshot's messages so the next turn
        # rehydrates from the store (an empty history always does) instead of
        # building on, and saving over, a stale thread.
        if (
            self.conversation_repository is not None
            and session.context.get("incognito") is not True
            and session.history.messages
        ):
            session.history.messages.clear()
        floor = session.context.get(_SAVE_FLOOR_KEY)
        if isinstance(floor, dict):
            value = floor.get("floor")
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                # The floor counts leading messages of *this* history. A store
                # that omitted the incognito messages hands back a shorter
                # (often empty) history, so the floor shrinks with it: there
                # is nothing left below it to protect, and an unclamped floor
                # would keep the user's next saved turns out of the record.
                value = min(value, len(session.history.messages))
                if value > 0:
                    self._incognito_save_floor[session.id] = value
            if floor.get("locked") is True:
                self._save_floor_locked.add(session.id)

    def rebind_to_new_conversation(self, session: Session) -> str:
        """Point ``session`` at a brand-new conversation and return its id.

        Used when a session resumed after a reconnect may still name a
        conversation the user has already left (issue #1217): the next chat
        must not run in, or be saved over, that conversation. Everything the
        old conversation owned goes with it: its messages (the stored record is
        the source for anyone naming it), restore marker, lineage, launch
        origin, classification binding, workspace binding and incognito state
        and save floor. Each turn states its own incognito mode, so a new chat
        starts from neither the old conversation's flag nor its workspace.

        An off-record session needs no special case: the shared store never
        holds its messages (see ``encode_session``), so a resumed one arrives
        with an empty history already.
        """
        new_id = str(uuid4())
        session.context["conversation_id"] = new_id
        for key in ("_restored", "parent_conversation_id", ORIGIN_METADATA_KEY,
                    SAVE_FLOOR_CONTEXT_KEY, conv_class.SESSION_BINDING_KEY,
                    "workspace_id", "incognito"):
            session.context.pop(key, None)
        # A new conversation must never inherit the previous prompt pin.
        library_turn.clear_pin(session.context)
        self._incognito_save_floor.pop(session.id, None)
        self._save_floor_locked.discard(session.id)
        session.history.messages.clear()
        return new_id

    def validate_conversation_id_owner(
        self,
        conversation_id: str,
        user_email: Optional[str],
    ) -> None:
        """Reject client-supplied conversation IDs owned by another user.

        Public so the transport can run it *before* admitting a tracked run
        (issue #958): the service-level check below fires only once the turn
        is already executing, which is too late to keep run admission honest.

        Fails closed when a conversation repository is configured but does
        not expose ``get_conversation_owner``: a repo that cannot answer
        ownership questions cannot be trusted to enforce cross-user
        isolation, so we refuse the client-supplied id rather than letting
        it through. A conversation that is not stored yet (owner ``None``)
        is allowed: a minted id has no record to check, and an id another
        user's run is executing under is the separate in-flight case
        (PR #956).
        """
        if not user_email:
            logger.warning(
                "Rejected chat for conversation %s: missing authenticated user",
                sanitize_for_logging(conversation_id),
            )
            raise AuthorizationError(
                "Conversation not found or access denied",
                code="CONVERSATION_ACCESS_DENIED",
            )

        if self.conversation_repository is None:
            # No persistence layer configured at all. Without it there is
            # nothing to leak through and nothing to validate against.
            return

        owner_lookup = getattr(
            self.conversation_repository, "get_conversation_owner", None
        )
        if not callable(owner_lookup):
            logger.warning(
                "Rejected chat for conversation %s: repository lacks "
                "get_conversation_owner; refusing client-supplied id rather "
                "than allowing cross-user routing",
                sanitize_for_logging(conversation_id),
            )
            raise AuthorizationError(
                "Conversation not found or access denied",
                code="CONVERSATION_ACCESS_DENIED",
            )

        owner = owner_lookup(conversation_id)
        if owner is not None and normalize_user_email(owner) != normalize_user_email(
            user_email
        ):
            logger.warning(
                "Rejected chat for conversation %s: not owned by user %s",
                sanitize_for_logging(conversation_id),
                sanitize_for_logging(user_email),
            )
            raise AuthorizationError(
                "Conversation not found or access denied",
                code="CONVERSATION_ACCESS_DENIED",
            )

    async def handle_restore_conversation(
        self,
        session_id: UUID,
        conversation_id: str,
        messages: List[Dict[str, Any]],
        user_email: Optional[str] = None,
        compliance_level: Any = UNSET,
    ) -> Dict[str, Any]:
        """Restore a saved conversation into the current session.

        ``compliance_level`` is the client's active level. When supplied, a
        conversation recorded under another classification is refused here,
        before the session is touched (issue #1042); either way the session
        is bound to the conversation's recorded classification, so the next
        turn is checked against it no matter what the client sends.

        Resets the session, loads previous messages into history,
        and maps the session to the original conversation_id so
        subsequent saves update the same conversation. When a
        conversation_repository is configured, the canonical message list
        comes from the DB (not the client payload) so a tampered client
        cannot replay forged history into the LLM context and have it
        re-persisted.
        """
        if isinstance(conversation_id, str):
            conversation_id = conversation_id.strip()
        else:
            conversation_id = ""

        # Mirror handle_chat_message: refuse client-supplied conversation_ids
        # without an authenticated user, so the restore path cannot be used to
        # bypass the cross-user check the chat path enforces. Returns an
        # error frame (rather than raising) so the WebSocket receive loop
        # does not need a separate try/except — keeps the transport-layer
        # contract consistent with the not-found case below.
        if not user_email or not conversation_id:
            logger.warning(
                "Rejected restore for conversation %s: missing authenticated user "
                "or empty conversation_id",
                sanitize_for_logging(conversation_id),
            )
            return {
                "type": "error",
                "error": "Conversation not found",
                "message": "Conversation not found or access denied",
                "error_type": "authorization",
            }

        # Validate conversation ownership before restoring. When a
        # repository is configured, prefer its message list as the canonical
        # source — the client-supplied ``messages`` arg is treated as
        # display-only fallback and is NOT persisted back.
        canonical_messages = messages
        stored_workspace_id = None
        stored_metadata = None
        metadata_unreadable = False
        binding = None
        if getattr(self, "conversation_repository", None) is not None:
            # A conversation with a run in flight is ahead of its stored
            # record, and may not have one at all yet: a tracked run's
            # transcript only reaches the repository when its turn ends
            # (issue #884). Its own session is the authority until then.
            live = await self._in_flight_conversation(conversation_id, user_email)
            conv = live if live and live.get("messages") else None
            if conv is None:
                # Stored record, or the still-empty live one for a run whose
                # session has not appended its prompt yet: real, not missing.
                conv = self.conversation_repository.get_conversation(conversation_id, user_email) or live
            if conv is None:
                logger.warning(
                    "Rejected restore for conversation %s: not found for user %s",
                    sanitize_for_logging(conversation_id),
                    sanitize_for_logging(user_email),
                )
                return {
                    "type": "error",
                    "error": "Conversation not found",
                    "message": "Conversation not found",
                }
            db_messages = conv.get("messages")
            if isinstance(db_messages, list):
                canonical_messages = db_messages
            conv_metadata = conv.get("metadata")
            if isinstance(conv_metadata, dict):
                stored_workspace_id = conv_metadata.get("workspace_id")
                stored_metadata = conv_metadata
            metadata_unreadable = bool(conv.get("metadata_unreadable"))
            binding = conv_class.binding_from_record(conv)

        if compliance_level is not UNSET:
            try:
                active_level = self._resolve_active_classification(compliance_level)
            except ValidationError as e:
                return self._classification_error_frame(conversation_id, e.message)
            if binding is None:
                # No server store: the client holds this history and is its
                # only source, so it is bound to the level it is reopened at.
                binding = conv_class.binding_for_new_conversation(
                    active_level, compliance_enabled=self._compliance_enabled()
                )
            refusal = conv_class.resume_refusal(
                binding,
                active_level,
                compliance_enabled=self._compliance_enabled(),
                compliance_mgr=self._compliance_manager(),
            )
            if refusal:
                conv_class.audit_refusal(
                    "restore", conversation_id, user_email, binding, active_level
                )
                return self._classification_error_frame(conversation_id, refusal)
        elif binding is None:
            # Client-held history restored without a level: its provenance is
            # unknown, so it is treated like a legacy record (fails closed
            # while compliance levels are enforced).
            binding = conv_class.make_binding(conv_class.STATE_LEGACY)

        # Reset the session
        await self.end_session(session_id)
        session = await self.create_session(session_id, user_email)

        # Store the conversation_id mapping and mark as restored
        session.context["conversation_id"] = conversation_id
        session.context["_restored"] = True
        # Carry the stored workspace binding into the fresh session (issue #829)
        # so a client that never sends `workspace_id` (the CLI, a script, an
        # older bundle) re-persists the binding on its next turn instead of
        # clearing it. Assigned unconditionally for the same reason as the
        # rehydrate path: an unbound conversation must read as unbound, never
        # inherit whatever the session was carrying.
        session.context["workspace_id"] = stored_workspace_id
        session.context[conv_class.SESSION_BINDING_KEY] = binding
        # The exact library version the conversation ran with (issue #1169).
        # Unreadable stored metadata leaves it unknown -- never "no pin".
        if metadata_unreadable:
            library_turn.mark_pin_unknown(session.context)
        else:
            library_turn.load_pin_from_metadata(session.context, stored_metadata)

        # Load previous messages into session history for LLM context. Shared
        # with the rehydrate-on-reconnect path so both produce identical
        # history; see utilities/conversation_loader.py.
        loaded = load_messages_into_history(
            session.history, canonical_messages, conversation_id
        )
        if not await self.persist_session(session):
            # The session store refused the write (outage or a newer copy from
            # another connection). Say so: a success frame would let the client
            # send chat into a session that does not hold this conversation.
            return self._navigation_not_stored_frame()

        logger.info(
            "Restored conversation %s into session %s for user %s (%d messages)",
            sanitize_for_logging(conversation_id),
            sanitize_for_logging(str(session_id)),
            sanitize_for_logging(user_email),
            loaded,
        )

        return {
            "type": "conversation_restored",
            "conversation_id": conversation_id,
            "message_count": loaded,
            "data_classification": conv_class.normalize_binding(binding)["level"],
            "data_classification_state": conv_class.normalize_binding(binding)["state"],
        }

    @staticmethod
    def _classification_error_frame(conversation_id: str, message: str) -> Dict[str, Any]:
        return {
            "type": "error",
            "message": message,
            "error_type": conv_class.ERROR_CODE,
            "conversation_id": conversation_id,
        }

    @staticmethod
    def _compliance_manager():
        from atlas.core.compliance import get_compliance_manager

        return get_compliance_manager()

    def _enforce_conversation_classification(
        self,
        session: Session,
        active_level: Optional[str],
        user_email: Optional[str],
    ) -> None:
        """Refuse a turn whose session history is bound to another classification.

        A session with no binding and no history is a new conversation: it is
        bound to this turn's level. History without a binding has unknown
        provenance and is treated as legacy (fail closed).
        """
        binding = session.context.get(conv_class.SESSION_BINDING_KEY)
        if binding is None:
            binding = (
                conv_class.make_binding(conv_class.STATE_LEGACY)
                if session.history.messages
                else conv_class.binding_for_new_conversation(
                    active_level, compliance_enabled=self._compliance_enabled()
                )
            )
        refusal = conv_class.resume_refusal(
            binding,
            active_level,
            compliance_enabled=self._compliance_enabled(),
            compliance_mgr=self._compliance_manager(),
        )
        if refusal:
            conv_class.audit_refusal(
                "turn",
                session.context.get("conversation_id"),
                user_email,
                binding,
                active_level,
            )
            raise ValidationError(refusal, code=conv_class.ERROR_CODE)
        session.context[conv_class.SESSION_BINDING_KEY] = conv_class.normalize_binding(binding)

    async def steering_classification_refusal(
        self, session_id: UUID, compliance_level: Any
    ) -> Optional[str]:
        """Why a steering message may not join the running turn, or None.

        A steer skips handle_chat_message: it is injected into a loop already
        running at its own level. A client that has switched levels since must
        not have its new message processed under the old one (issue #1042).
        The steer is checked against the running session's conversation
        binding with the same rule as a turn, so it cannot carry a message
        across a classification the turn gate would refuse.
        """
        try:
            active_level = self._resolve_active_classification(compliance_level)
        except ValidationError as e:
            return e.message
        session = await self.session_repository.get(session_id)
        if session is None:
            return (
                "The running turn could not be found to confirm its compliance "
                "level. Wait for it to finish or stop it, then send the message again."
            )
        binding = session.context.get(conv_class.SESSION_BINDING_KEY)
        if binding is None:
            # The turn has not reached its gate yet: nothing to compare with.
            return (
                "The running turn has not started yet. Wait a moment, then send "
                "the message again."
            )
        refusal = conv_class.resume_refusal(
            binding,
            active_level,
            compliance_enabled=self._compliance_enabled(),
            compliance_mgr=self._compliance_manager(),
        )
        if refusal:
            conv_class.audit_refusal(
                "steer",
                session.context.get("conversation_id"),
                session.user_email,
                binding,
                active_level,
            )
        return refusal

    async def _in_flight_conversation(
        self, conversation_id: str, user_email: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        """Live transcript of an unsaved conversation with an active run."""
        from atlas.application.chat.runs import get_run_registry
        from atlas.application.chat.runs.in_flight import in_flight_conversation

        try:
            return await in_flight_conversation(
                self.session_repository, get_run_registry(), conversation_id, user_email
            )
        except Exception as e:  # pragma: no cover - defensive
            logger.debug("In-flight conversation lookup failed: %s", e)
            return None

    async def handle_reset_session(
        self,
        session_id: UUID,
        user_email: Optional[str] = None,
        preserve_conversation_resources: bool = False,
    ) -> Dict[str, Any]:
        """Handle session reset request from frontend.

        Generates a new conversation_id so the next conversation
        does not overwrite the previous one (session_id stays the
        same for the lifetime of the WebSocket connection).

        ``preserve_conversation_resources`` keeps the old conversation's MCP
        sessions alive across the reset. The transport sets it when a run
        (issue #884) still owns that conversation: starting a new chat is
        navigation, and it must not strip the tool clients from an agent that
        is still working in the conversation the user just navigated away from.
        """
        # Capture the old conversation_id before tearing down the session
        # so we can release any MCP sessions/clients scoped to it.
        old_session = await self.session_repository.get(session_id)
        old_conv_id = old_session.context.get("conversation_id") if old_session else None

        # End the current session
        await self.end_session(session_id)

        # Release MCP sessions and per-conversation clients for the old
        # conversation. Without this, each reset orphans the
        # (user, server, old_conv_id) entries in MCPSessionManager and
        # MCPToolManager._user_clients (cache keys are per-conversation).
        if old_conv_id and preserve_conversation_resources:
            logger.info(
                "Keeping MCP sessions for conversation %s across reset; a run still owns it",
                sanitize_for_logging(str(old_conv_id)),
            )
        elif old_conv_id:
            release_sessions = getattr(self.tool_manager, "release_sessions", None)
            if release_sessions is not None:
                try:
                    await release_sessions(old_conv_id, user_email=user_email)
                except Exception as e:
                    logger.debug("Error releasing MCP sessions on reset: %s", e)

        # Create a new session with a fresh conversation_id
        session = await self.create_session(session_id, user_email)
        new_conv_id = str(uuid4())
        session.context["conversation_id"] = new_conv_id
        if not await self.persist_session(session):
            return self._navigation_not_stored_frame()

        logger.info(f"Reset session {sanitize_for_logging(str(session_id))} for user {sanitize_for_logging(user_email)}")

        return {
            "type": "session_reset",
            "session_id": str(session_id),
            "message": "New session created"
        }

    @staticmethod
    def _navigation_not_stored_frame() -> Dict[str, Any]:
        return {
            "type": "error",
            "message": "The session could not be saved. Try again in a moment.",
            "error_type": "domain",
        }

    async def handle_attach_file(
        self,
        session_id: UUID,
        s3_key: str,
        user_email: Optional[str] = None,
        update_callback: Optional[UpdateCallback] = None
    ) -> Dict[str, Any]:
        """Attach a file from library to the current session."""
        session = await self.session_repository.get(session_id)
        if not session:
            session = await self.create_session(session_id, user_email)

        # Verify the file exists and belongs to the user
        if not self.file_manager or not user_email:
            return {
                "type": "file_attach",
                "s3_key": s3_key,
                "success": False,
                "error": "File manager not available or no user email"
            }

        try:
            # Get file metadata
            file_result = await self.file_manager.s3_client.get_file(user_email, s3_key)
            if not file_result:
                return {
                    "type": "file_attach",
                    "s3_key": s3_key,
                    "success": False,
                    "error": "File not found"
                }

            filename = file_result.get("filename")
            if not filename:
                return {
                    "type": "file_attach",
                    "s3_key": s3_key,
                    "success": False,
                    "error": "Invalid file metadata"
                }

            # Add file reference directly to session context (file already exists in S3)
            session.context.setdefault("files", {})[filename] = {
                "key": s3_key,
                "content_type": file_result.get("content_type"),
                "size": file_result.get("size"),
                "source": "user",
                "last_modified": file_result.get("last_modified"),
            }

            sanitized_s3_key = s3_key.replace('\r', '').replace('\n', '')
            logger.info(f"Attached file ({sanitized_s3_key}) to session {session_id}")
            await self.persist_session(session)

            # Emit files_update to notify UI
            if update_callback:
                await file_processor.emit_files_update_from_context(
                    session_context=session.context,
                    file_manager=self.file_manager,
                    update_callback=update_callback
                )

            return {
                "type": "file_attach",
                "s3_key": s3_key,
                "filename": filename,
                "success": True,
                "message": f"File {filename} attached to session"
            }

        except Exception as e:
            safe_key = s3_key.replace('\n', '').replace('\r', '')
            safe_err = str(e).replace('\n', '').replace('\r', '')
            logger.error(f"Failed to attach file {safe_key} to session {session_id}: {safe_err}")
            return {
                "type": "file_attach",
                "s3_key": s3_key,
                "success": False,
                "error": str(e)
            }

    def _resolve_session_file(
        self, session: Session, filename: str, s3_key: Optional[str] = None
    ) -> tuple[Optional[str], Optional[Dict[str, Any]]]:
        """Find the session file entry a download request names.

        The chat UI renders a download control for the name a tool advertised
        -- an artifact ``name``, a ``meta_data.output_files`` entry -- while
        storage sanitizes names on the way in and keys the session map by the
        sanitized form. An exact lookup therefore misses, leaving the file
        downloadable from the library (which fetches by S3 key) while chat
        silently has nothing to offer. ``resolve_session_file`` reconciles the
        two; the canvas resolves display names through the same function, so
        the two views of the session cannot drift apart.

        A caller that knows the file's storage key says so, and the key
        answers directly -- a name is only ever a label, and two entries can
        wear labels that reduce to the same thing, so a control that has the
        key should never have its bytes chosen by name matching. The key must
        still belong to an entry of *this* session, which is what keeps it a
        disambiguator rather than a way to reach arbitrary storage.
        """
        files = session.context.get("files", {}) or {}
        if isinstance(s3_key, str) and s3_key:
            for name, meta in files.items():
                if isinstance(meta, dict) and meta.get("key") == s3_key:
                    return name, meta
            return None, None
        return file_processor.resolve_session_file(
            files,
            filename,
            self.file_manager.sanitize_filename if self.file_manager else None,
        )

    async def handle_download_file(
        self,
        session_id: UUID,
        filename: str,
        user_email: Optional[str],
        s3_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Download a session file, by its storage key when the caller has one."""
        # ``filename`` arrives straight from a client JSON frame, so it can be
        # any JSON value. Reject anything that is not a non-empty string here,
        # where it still becomes an ordinary error reply, rather than letting a
        # dict lookup or the sanitizer raise out of the websocket handler.
        if not isinstance(filename, str) or not filename:
            return {
                "type": MessageType.FILE_DOWNLOAD.value,
                "filename": filename if isinstance(filename, str) else "",
                "error": "A filename is required",
                "error_code": DownloadError.BAD_REQUEST.value,
            }
        session = await self.session_repository.get(session_id)
        if not session or not self.file_manager or not user_email:
            return {
                "type": MessageType.FILE_DOWNLOAD.value,
                "filename": filename,
                "error": "Session or file manager not available",
                "error_code": DownloadError.NO_SESSION.value,
            }
        stored_name, ref = self._resolve_session_file(session, filename, s3_key)
        if not ref:
            return {
                "type": MessageType.FILE_DOWNLOAD.value,
                "filename": filename,
                "error": "File not found in session",
                "error_code": DownloadError.NOT_FOUND.value,
            }
        try:
            content_b64 = await self.file_manager.get_file_content(
                user_email=user_email,
                filename=stored_name,
                s3_key=ref.get("key")
            )
            if not content_b64:
                return {
                    "type": MessageType.FILE_DOWNLOAD.value,
                    "filename": filename,
                    "error": "Unable to retrieve file content",
                    "error_code": DownloadError.STORAGE.value,
                }
            return {
                "type": MessageType.FILE_DOWNLOAD.value,
                "filename": filename,
                "content_base64": content_b64
            }
        except Exception as e:
            # The exception text routinely names the bucket, object key,
            # endpoint host and principal. It belongs in the server log, not in
            # a frame sent to the browser.
            logger.error(
                "Download failed for %s: %s",
                sanitize_for_logging(filename),
                sanitize_for_logging(str(e)),
            )
            return {
                "type": MessageType.FILE_DOWNLOAD.value,
                "filename": filename,
                "error": "Unable to retrieve file content",
                "error_code": DownloadError.STORAGE.value,
            }

    async def _update_session_from_tool_results(
        self,
        session: Session,
        tool_results: List[ToolResult],
        update_callback: Optional[UpdateCallback]
    ) -> None:
        """Persist tool artifacts, update session context, and notify UI for canvas."""
        if not tool_results:
            return

        if not self.file_manager:
            logger.info("No file_manager configured; skipping artifact ingestion")
            return

        # Build a working session context including user email
        session_context: Dict[str, Any] = build_session_context(session)

        try:
            for result in tool_results:
                # Ingest v2 artifacts and emit files_update + canvas_files (with display hints)
                session_context = await file_processor.process_tool_artifacts(
                    session_context=session_context,
                    tool_result=result,
                    file_manager=self.file_manager,
                    update_callback=update_callback
                )

            # Persist updated context back to the session
            session.context.update({k: v for k, v in session_context.items() if k != "session_id"})
        except Exception as e:
            logger.error(f"Failed to update session from tool results: {e}", exc_info=True)

    @staticmethod
    def _turn_allows_shrink(session: Session) -> bool:
        """Whether this turn may leave the stored conversation shorter.

        Only one thing earns it: a rewind / edit-and-resubmit that actually
        removed messages, which the orchestrator records on the session after
        ``truncate_at_user_index`` returns rows. Deriving the permission from
        the work done rather than from the client-supplied
        ``rewind_to_user_index`` field matters -- an out-of-range or malformed
        index is ignored downstream and truncates nothing, and granting the
        permission anyway would hand a shrink exemption to a turn that never
        earned it.

        A failed rehydration revokes it outright. The session's history is then
        partial or empty, so a truncation measured against it says nothing
        about the stored conversation, and the no-shrink guard is the only
        thing standing between that turn and the stored record.
        """
        if session.context.get("hydration_failed"):
            return False
        return bool(session.context.get("rewind_removed"))

    def _conversation_metadata_loader(self, session: Session, user_email: Optional[str]):
        """Reads the bound conversation's stored metadata, or None without a store.

        Lets a turn see a pin cleared elsewhere (issue #1169). The read is
        owner-filtered and skips the messages.
        """
        repository = self.conversation_repository
        conversation_id = session.context.get("conversation_id")
        if repository is None or not user_email or not isinstance(conversation_id, str):
            return None

        read_metadata = getattr(repository, "get_conversation_metadata", None)
        if not callable(read_metadata) and not callable(getattr(repository, "get_conversation", None)):
            # A store that only saves (no reads) has no stored pin to follow.
            return None

        def read_via_record():
            # Repositories without the light read: take it from the record.
            record = repository.get_conversation(conversation_id, user_email)
            if record is None:
                return None
            if record.get("metadata_unreadable"):
                raise ConversationMetadataUnreadableError()
            metadata = record.get("metadata")
            return metadata if isinstance(metadata, dict) else {}

        def read():
            try:
                if callable(read_metadata):
                    return read_metadata(conversation_id, user_email)
                return read_via_record()
            except ConversationMetadataUnreadableError:
                # Legacy compatibility (issue #1169): unreadable metadata says
                # nothing about a pin, but the pin marker does. A conversation
                # that was never pinned has no pin to lose, so the pin layer
                # stands aside and the turn proceeds exactly as it did before
                # the library existed (the other gates -- data classification,
                # saves -- still read the damaged record as they always have).
                # A conversation that has or had a pin stays fail closed.
                was_pinned = getattr(repository, "conversation_was_pinned", None)
                if callable(was_pinned) and was_pinned(conversation_id, user_email) is False:
                    return {}
                raise
            except Exception:
                # The read itself failed (a transient storage error). Before
                # the library a turn never read this, so refusing would break
                # conversations that have nothing to do with it. The marker
                # (a separate, small read) still says whether a pin can exist:
                # never pinned -> nothing to lose, the turn runs as before;
                # pinned, or the marker cannot be read either -> fail closed.
                was_pinned = getattr(repository, "conversation_was_pinned", None)
                if callable(was_pinned):
                    try:
                        never_pinned = was_pinned(conversation_id, user_email) is False
                    except Exception:
                        never_pinned = False
                    if never_pinned:
                        logger.warning(
                            "Conversation metadata read failed; its pin marker shows no pin, so the turn proceeds"
                        )
                        return {}
                raise

        async def load():
            return await asyncio.to_thread(read)

        return load

    def _conversation_pin_writer(self, session: Session, user_email: Optional[str], is_incognito: bool):
        """Compare-and-sets the bound conversation's stored pin (issue #1169).

        None when the turn is not persisted (no store, incognito) or the
        repository has no pin writes: the change then lives in the session.
        """
        repository = self.conversation_repository
        conversation_id = session.context.get("conversation_id")
        change = getattr(repository, "change_prompt_pin", None)
        if is_incognito or not callable(change) or not user_email or not isinstance(conversation_id, str):
            return None

        async def store(expected_revision, pin, history_entry):
            return await asyncio.to_thread(
                change, conversation_id, user_email, expected_revision, pin, history_entry
            )

        return store

    async def _hydrate_session_from_store(
        self,
        session: Session,
        conversation_id: str,
        user_email: Optional[str],
        is_incognito: bool,
        previous_conversation_id: Optional[str] = None,
    ) -> int:
        """Load a stored conversation into ``session`` before its turn runs.

        Makes the server the authority on what a conversation contains, rather
        than whichever fragment the client happens to be holding. Returns the
        number of messages loaded (0 when there is nothing to load).

        Called only when the session's bound conversation changed, so a
        successful load *replaces* the history rather than extending it; a
        conversation the store does not have leaves the live history alone.

        Skipped for incognito turns: those are never persisted, so there is no
        stored record they could be continuing, and pulling server-side history
        into a session the user asked not to save would be a surprise.

        A failure here is logged and swallowed. The alternative -- failing the
        turn -- would make an unreadable store a total outage, and the
        no-shrink guard in ``ConversationRepository.save_conversation`` already
        prevents an un-hydrated turn from overwriting the stored record.
        """
        if is_incognito or self.conversation_repository is None or not user_email:
            # Nothing is loaded, but the session is still leaving the
            # conversation whose launch origin it carried (issue #1187). Left
            # in place, a later saving turn would create a new conversation
            # marked as launched by the API.
            session.context.pop(ORIGIN_METADATA_KEY, None)
            # Nor does the previous conversation's team-prompt pin travel.
            if previous_conversation_id != conversation_id:
                library_turn.clear_pin(session.context)
            session.context.pop(LAUNCH_RUN_METADATA_KEY, None)
            return 0

        # The caller only gets here when the session's bound conversation
        # changed, so whatever binding the session was carrying belongs to the
        # *previous* conversation. Drop it up front, before any early return:
        # an unknown conversation id (a new conversation, or a client-side
        # local_* id) used to leave the old value in place for
        # _save_conversation to stamp onto the new conversation. The stored
        # binding, when there is one, is assigned once the record is in hand.
        previous_workspace_id = session.context.get("workspace_id", UNSET)
        session.context["workspace_id"] = None
        # Same rule for lineage: the binding belongs to the conversation the
        # session was carrying, and a different conversation (or a brand-new id)
        # must not inherit its parent.
        previous_parent_id = session.context.get("parent_conversation_id", UNSET)
        session.context["parent_conversation_id"] = None
        # And for how the conversation was launched (issue #1187).
        previous_origin = session.context.get(ORIGIN_METADATA_KEY, UNSET)
        session.context[ORIGIN_METADATA_KEY] = None
        # And for the pinned team-library prompt version (issue #1169).
        previous_pin = library_turn.save_pin_state(session.context)
        library_turn.clear_pin(session.context)
        previous_launch_run = session.context.get(LAUNCH_RUN_METADATA_KEY, UNSET)
        session.context[LAUNCH_RUN_METADATA_KEY] = None

        try:
            # Off the event loop: get_conversation issues several synchronous
            # queries and JSON-decodes every message's metadata, and this runs
            # before the model call for every reconnecting client at once after
            # a restart.
            conv = await asyncio.to_thread(
                self.conversation_repository.get_conversation,
                conversation_id,
                user_email,
            )
        except Exception as e:
            # Remember the failure for this turn. The session may hold a
            # partial history (or none at all), so nothing this turn does may
            # be allowed to shorten the stored conversation -- not even a
            # rewind, whose truncation would be measured against the wrong
            # thread. See _turn_allows_shrink.
            session.context["hydration_failed"] = True
            # With compliance levels enforced, the conversation's recorded
            # classification is unknown until the store answers, so the turn
            # is refused rather than bound to whatever level it arrived with
            # (issue #1042). The history goes too: it is the previous
            # conversation's, already persisted, and an empty session is what
            # makes the next turn retry the load.
            if self._compliance_enabled():
                session.history.messages.clear()
                session.context[conv_class.SESSION_BINDING_KEY] = conv_class.make_binding(
                    conv_class.STATE_INVALID, reason="unloaded"
                )
            # A transient read failure says nothing about the conversation's
            # workspace, so put back whatever the session was carrying rather
            # than persisting the null cleared above over a good binding.
            if previous_workspace_id is UNSET:
                session.context.pop("workspace_id", None)
            else:
                session.context["workspace_id"] = previous_workspace_id
            # Restore the old lineage only when the failed load was for the
            # same conversation the session was already carrying. Restoring it
            # after a failed switch would stamp conversation X's parent onto Y
            # on the next save, permanently.
            if (
                previous_parent_id is not UNSET
                and previous_conversation_id == conversation_id
            ):
                session.context["parent_conversation_id"] = previous_parent_id
            else:
                session.context.pop("parent_conversation_id", None)
            if (
                previous_origin is not UNSET
                and previous_conversation_id == conversation_id
            ):
                session.context[ORIGIN_METADATA_KEY] = previous_origin
            else:
                session.context.pop(ORIGIN_METADATA_KEY, None)
            # The pin likewise: the session's own state when it was already
            # carrying this conversation (the turn re-reads the record before
            # running it on a pin). For a conversation it was not carrying, the
            # pin is *unknown* -- never "none": treating it as absent would
            # silently run the default prompt in a pinned conversation, with or
            # without compliance enforcement. The turn is refused until the
            # record can be read (prompt_library_turn).
            if previous_conversation_id == conversation_id:
                session.context.update(previous_pin)
            else:
                library_turn.mark_pin_unknown(session.context)
            if (
                previous_launch_run is not UNSET
                and previous_conversation_id == conversation_id
            ):
                session.context[LAUNCH_RUN_METADATA_KEY] = previous_launch_run
            else:
                session.context.pop(LAUNCH_RUN_METADATA_KEY, None)
            logger.error(
                "Could not load conversation %s for rehydration: %s",
                sanitize_for_logging(conversation_id),
                e,
                exc_info=True,
            )
            return 0

        if not conv:
            # A conversation_id the store has never seen: the client is naming a
            # new conversation, which is the normal first-turn case. An empty
            # session takes its classification from this turn; a non-empty one
            # keeps the binding of the history it still holds.
            if not session.history.messages:
                session.context.pop(conv_class.SESSION_BINDING_KEY, None)
            return 0

        # Read the binding as soon as the record is in hand, before the message
        # guards below: a stored conversation with an empty or malformed message
        # list still has a workspace, and returning past this point with the
        # binding cleared would write that null back over the stored id.
        conv_metadata = conv.get("metadata")
        session.context["workspace_id"] = (
            conv_metadata.get("workspace_id")
            if isinstance(conv_metadata, dict)
            else None
        )
        # The child's durable lineage travels with its stored metadata. A
        # follow-up turn rehydrates the same conversation id, so it must read
        # the parent back or the next save would erase the relationship.
        session.context["parent_conversation_id"] = (
            parent_conversation_id_from_metadata(conv_metadata)
        )
        # Likewise the recorded launch origin, so the live view of a turn on
        # an API conversation reports the same origin as its stored record.
        session.context[ORIGIN_METADATA_KEY] = origin_from_metadata(conv_metadata)
        # The pinned library version travels with the stored record (#1169).
        # A record whose metadata could not be decoded leaves the pin unknown:
        # the turn re-reads it and is refused while it stays unreadable.
        if conv.get("metadata_unreadable"):
            library_turn.mark_pin_unknown(session.context)
        else:
            library_turn.load_pin_from_metadata(session.context, conv_metadata)
        session.context[LAUNCH_RUN_METADATA_KEY] = launch_run_id_from_metadata(conv_metadata)
        # The stored classification replaces whatever the session carried, and
        # binds even an empty record: it is the conversation's, not the turn's.
        # The history the session holds belongs to the previous conversation,
        # so it goes too -- even when this record has nothing to load --
        # otherwise the old history would run under the new record's binding.
        session.history.messages.clear()
        session.context[conv_class.SESSION_BINDING_KEY] = (
            conv_class.binding_from_record(conv)
        )

        messages = conv.get("messages")
        if not isinstance(messages, list) or not messages:
            return 0

        # Anything already in this session's history belongs to the
        # conversation it was carrying before -- the caller only reaches here
        # when the bound conversation changed. Appending would splice two
        # conversations together and then save the result under this id, so
        # replace rather than extend.
        #
        # Nothing is dropped that is not already stored: the only path that
        # gets here with a non-empty history is a client switching
        # conversations mid-session, and that session's previous turns were
        # persisted under their own id as they ran. A conversation the store
        # does not have (an unsaved id, or a client-side ``local_*`` id)
        # returned above without touching the live history.
        session.history.messages.clear()

        loaded = load_messages_into_history(
            session.history, messages, conversation_id
        )
        if loaded:
            # Mark it restored for the same reason the sidebar restore path
            # does: the title belongs to the conversation's original first
            # prompt, and regenerating it from this turn's prompt would rename
            # the conversation on every reconnect.
            session.context["_restored"] = True
            logger.info(
                "Rehydrated conversation %s into session %s for user %s "
                "(%d messages); the client did not restore it",
                sanitize_for_logging(conversation_id),
                sanitize_for_logging(str(session.id)),
                sanitize_for_logging(user_email),
                loaded,
            )
        return loaded

    async def _save_conversation(
        self,
        session: Session,
        user_email: str,
        model: str,
        start_index: int = 0,
        allow_shrink: bool = False,
    ) -> bool:
        """Persist a session's conversation history to the database.

        ``start_index`` excludes leading messages that were accumulated while
        the session was incognito; only messages from that index onward are
        persisted. This prevents pre-opt-in incognito turns from being saved
        when the user later switches to a saving mode.

        ``allow_shrink`` forwards the caller's assertion that this turn may
        legitimately leave the conversation shorter than the stored copy
        (rewind / edit-and-resubmit).

        Returns True on successful upsert, False when the repository
        rejected the write — another user owns the conversation_id (the
        validator's TOCTOU window), or the write would have shrunk the
        conversation without ``allow_shrink``. Callers must not announce
        ``conversation_saved`` when this returns False, otherwise the
        client believes a turn was persisted that was not.
        """
        if not session or not session.history.messages:
            return False

        savable_messages = session.history.messages[start_index:]
        if not savable_messages:
            return False

        messages = []
        for msg in savable_messages:
            msg_dict = msg.to_dict()
            # Preserve message_type from metadata if available
            msg_dict["message_type"] = msg.metadata.get("message_type", "chat")
            messages.append(msg_dict)

        # Use stored conversation_id if set, otherwise use session_id
        conv_id = session.context.get("conversation_id", str(session.id))

        # An incognito interlude splits the thread. ``start_index`` means the
        # messages before it are unsavable, so this write is a *slice* of the
        # session, not the conversation the session is bound to -- and that
        # conversation has stored messages the slice does not contain (that is
        # what ``_restored`` records: the history came from the store). Writing
        # the slice over it would destroy the rest, and the no-shrink guard
        # would otherwise refuse every remaining turn of the session with no
        # way out. Give the resumed segment its own conversation instead. The
        # client adopts the new id from the ``conversation_saved`` frame.
        if start_index > 0 and session.context.get("_restored"):
            conv_id = str(uuid4())
            session.context["conversation_id"] = conv_id
            # ... which the user started, whatever launched the conversation
            # it branched from (issue #1187).
            session.context.pop(ORIGIN_METADATA_KEY, None)
            session.context.pop(LAUNCH_RUN_METADATA_KEY, None)
            # The segment is a new conversation, so it gets a title from its
            # own first prompt rather than inheriting the original's.
            session.context.pop("_restored", None)
            logger.info(
                "Conversation resumed after an incognito interlude; the "
                "savable segment is stored as new conversation %s rather than "
                "replacing the conversation it branched from",
                sanitize_for_logging(conv_id),
            )

        # Only generate title for new conversations (not restored ones)
        title = None
        if not session.context.get("_restored"):
            for msg in savable_messages:
                if msg.role.value == "user" and msg.content:
                    title = msg.content[:200]
                    break

        metadata = {
            "agent_mode": bool(session.context.get("agent_mode")),
            "workspace_id": session.context.get("workspace_id"),
        }
        # Server-managed pin of the team-library version in use (issue #1169).
        metadata.update(library_turn.pin_metadata(session.context))
        # A launched sub-conversation's durable parent link (issue #1081).
        # Only the launch path sets this context key; a normal conversation has
        # none, and an unrelated conversation rehydrated into this session
        # clears it in ``_hydrate_session_from_store``.
        parent_conversation_id = session.context.get("parent_conversation_id")
        if parent_conversation_id:
            metadata["parent_conversation_id"] = str(parent_conversation_id)
        # Launched by the Agent Runs REST API (issue #1187). Written on the
        # first save; the repository carries it through every later one.
        launch_origin = origin_for_run_source(session.context.get(ORIGIN_METADATA_KEY))
        if launch_origin:
            metadata[ORIGIN_METADATA_KEY] = launch_origin
        # The run that launched a sub-conversation (issue #1222).
        launch_run_id = session.context.get(LAUNCH_RUN_METADATA_KEY)
        if isinstance(launch_run_id, str) and launch_run_id:
            metadata[LAUNCH_RUN_METADATA_KEY] = launch_run_id
        # Server-managed classification record (issue #1042), from the binding
        # the turn gate checked -- never from a client field. Legacy history
        # is written without one; the repository refuses any change.
        classification = conv_class.metadata_value(
            session.context.get(conv_class.SESSION_BINDING_KEY)
        )
        if classification is not ...:
            metadata[conv_class.CLASSIFICATION_METADATA_KEY] = classification

        # Conversation-level metadata in its own columns (issue #1328): the
        # files the conversation used and the user's directory object id.
        extra: Dict[str, Any] = {}
        files = conversation_file_refs(session, savable_messages, start_index)
        if files:
            extra["files"] = files
        user_oid = current_user_oid()
        if user_oid:
            extra["user_oid"] = user_oid

        # Snapshot the write arguments on the event loop. The worker
        # owns only the database operation, not the live session.
        save_task = asyncio.create_task(asyncio.to_thread(
            self.conversation_repository.save_conversation,
            conversation_id=conv_id,
            user_email=normalize_user_email(user_email),
            title=title,
            model=model,
            messages=deepcopy(messages),
            metadata=deepcopy(metadata),
            allow_shrink=allow_shrink,
            **extra,
        ))
        cancelled = False
        while True:
            try:
                record = await asyncio.shield(save_task)
                break
            except asyncio.CancelledError:
                if save_task.cancelled():
                    raise
                # A worker cannot be interrupted by cancelling its waiter.
                # Drain it before cancelled-turn cleanup can retry the save.
                cancelled = True
            except Exception as exc:
                if cancelled:
                    _record_persist_failure(exc)
                    raise asyncio.CancelledError from exc
                raise
        if record is not None:
            # The committed pin state (issue #1169): the save carried the
            # stored pin through, which may differ from this session's view.
            library_turn.adopt_persisted_pin(session.context, getattr(record, "metadata_json", None))
        if cancelled:
            raise asyncio.CancelledError
        if record is None:
            logger.warning(
                "Conversation %s save rejected by repository (owned by another "
                "user, the write would have shrunk it, or it would have changed "
                "the recorded data classification -- see the repository log for "
                "which); not emitting conversation_saved",
                sanitize_for_logging(conv_id),
            )
            return False
        return True

    async def get_session(self, session_id: UUID) -> Optional[Session]:
        """Get session by ID."""
        return await self.session_repository.get(session_id)

    async def end_session(self, session_id: UUID) -> None:
        """End a session."""
        try:
            session = await self.session_repository.get(session_id)
        except SessionStoreUnavailableError:
            session = None
        if session is None:
            self._incognito_sessions.discard(session_id)
            self._incognito_save_floor.pop(session_id, None)
            self._save_floor_locked.discard(session_id)
            return
        session.active = False
        if not await self.persist_session(session):
            # The ended session could not be written (store down, or another
            # connection owns it now); drop the local working copy anyway so
            # an outage cannot pin every disconnected session in memory.
            discard = getattr(self.session_repository, "discard_local", None)
            if callable(discard):
                discard(session_id)
        self._incognito_sessions.discard(session_id)
        self._incognito_save_floor.pop(session_id, None)
        self._save_floor_locked.discard(session_id)
        logger.info(f"Ended session {sanitize_for_logging(str(session_id))}")

        # SessionEnd hook (GH #713): observability/lifecycle. Cannot block (a
        # session already ended); deny is treated as continue with a log so a
        # misconfigured audit hook cannot wedge the teardown path.
        mgr = get_hook_manager()
        if mgr is not None and mgr.has_hooks(HookEvent.SESSION_END):
            try:
                await mgr.run_event(
                    HookEvent.SESSION_END,
                    {"session_id": str(session_id), "user_email": session.user_email},
                    session_context={
                        "session_id": str(session_id),
                        "user_email": session.user_email,
                        "compliance_level": session.context.get("compliance_level"),
                    },
                )
            except Exception as e:
                logger.warning("SessionEnd hook failed for %s: %s", session_id, e)
