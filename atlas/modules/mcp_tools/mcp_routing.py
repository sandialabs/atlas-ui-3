"""Elicitation / log routing for MCPToolManager.

Holds the per-request routing context classes and the RoutingMixin that
creates per-server log/elicitation handlers.

Elicitation reaches the handler two ways, depending on the protocol era the
connection negotiated:

- MCP 2026-07-28 (SEP-2322 multi round-trip requests): the server answers
  ``tools/call`` with an ``InputRequiredResult`` and the FastMCP client runs
  the handler from inside the ``call_tool`` await, then retries the call with
  the answers. The handler therefore runs in the calling task's context, so
  the routing entry comes from a contextvar set by ``_use_elicitation_context``.
- Handshake-era servers (2025-11-25 and older): the server sends an
  ``elicitation/create`` request over the back-channel. That request is
  served from the session's receive loop, which is a different task, so
  routing falls back to the dictionary keyed by (server_name, tool_call_id).
"""
import asyncio
import contextvars
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional, Set

from atlas.core.log_sanitizer import sanitize_for_logging
from atlas.core.user_identity import normalize_user_email
from atlas.domain.messages.models import ToolCall

logger = logging.getLogger(__name__)

# Type alias for log callback function
LogCallback = Callable[[str, str, str, Dict[str, Any]], Awaitable[None]]

class _ElicitationRoutingContext:
    def __init__(
        self,
        server_name: str,
        tool_call: ToolCall,
        update_cb: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        user_email: str = "",
    ):
        self.server_name = server_name
        self.tool_call = tool_call
        self.update_cb = update_cb
        # Carried so the elicitation request can be bound to its owner, which
        # is what lets the response handler reject another user's answer.
        self.user_email = user_email
        # Questions of this call shown to the user and not yet settled.
        self.open_questions = 0
        # The tool call's deadline; paused while a question waits on the user.
        self.call_deadline: Optional["CallDeadline"] = None


class CallDeadline:
    """A tool call's deadline that stops running while the user is answering.

    ``MCP_CALL_TIMEOUT`` bounds how long a server may take, not how long a
    person may take to answer it: every question has its own wait (the
    approval timeout). While at least one question of the call is open the
    deadline is suspended, and it resumes with whatever time was left when
    the last one is settled.
    """

    def __init__(self, timeout: Any) -> None:
        self._timeout = timeout  # an entered ``asyncio.timeout`` context
        self._waiting = 0
        self._remaining: Optional[float] = None

    def pause(self) -> None:
        self._waiting += 1
        if self._waiting != 1:
            return
        when = self._timeout.when()
        if when is None:
            return
        loop = asyncio.get_running_loop()
        try:
            self._timeout.reschedule(None)
        except RuntimeError:
            return  # already expired or left
        self._remaining = max(0.0, when - loop.time())

    def resume(self) -> None:
        self._waiting = max(0, self._waiting - 1)
        if self._waiting or self._remaining is None:
            return
        remaining, self._remaining = self._remaining, None
        try:
            self._timeout.reschedule(asyncio.get_running_loop().time() + remaining)
        except RuntimeError:
            pass  # the call already ended


@asynccontextmanager
async def call_deadline(seconds: float) -> AsyncIterator[CallDeadline]:
    """Bound a tool call by ``seconds``, minus time spent waiting on the user.

    The deadline is attached to the elicitation routing entry of the call
    running in this task, which is what the elicitation handler sees in
    either protocol era.
    """
    async with asyncio.timeout(seconds) as timeout:
        deadline = CallDeadline(timeout)
        routing = _ACTIVE_ELICITATION_ROUTING.get()
        previous = routing.call_deadline if routing is not None else None
        if routing is not None:
            routing.call_deadline = deadline
        try:
            yield deadline
        finally:
            if routing is not None:
                routing.call_deadline = previous

# Context-local override used to route MCP logs to the *current* request/session.
# This prevents cross-user log leakage when MCPToolManager is shared across connections.
_ACTIVE_LOG_CALLBACK: contextvars.ContextVar[Optional[LogCallback]] = contextvars.ContextVar(
    "mcp_active_log_callback",
    default=None,
)

# Routing entry of the tool call running in the current task. Authoritative on
# modern (2026-07-28) connections only; see the module docstring.
_ACTIVE_ELICITATION_ROUTING: contextvars.ContextVar[
    Optional[_ElicitationRoutingContext]
] = contextvars.ContextVar("mcp_active_elicitation_routing", default=None)

# URL-mode elicitation sends the user to an external page. Only web URLs are
# ever shown; anything else (javascript:, data:, file:, custom schemes) is
# declined before it reaches the browser.
_URL_ELICITATION_SCHEMES = frozenset({"http", "https"})

# The server decides how many questions one round trip carries, and the
# client asks them all at once. Past these limits a question is cancelled
# instead of queued, so a misbehaving server cannot bury the user's dialog.
MAX_OPEN_ELICITATIONS_PER_CALL = 10
MAX_OPEN_ELICITATIONS_PER_USER = 25


def _session_protocol_era(context: Any) -> str:
    """Which routing rules apply to the session an elicitation arrived on.

    Returns ``"modern"`` for a 2026-07-28 (back-channel-free) session,
    ``"handshake"`` for a version the SDK lists as handshake-era, and
    ``"unknown"`` for anything else. Both lists come from the installed SDK,
    so a version it adds is classified as soon as it can be negotiated; a
    version outside them (missing, renamed, or a test double) is refused
    rather than given the weaker handshake-era selector.
    """
    from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSIONS

    session = getattr(context, "session", None)
    version = getattr(session, "protocol_version", None)
    if not isinstance(version, str):
        return "unknown"
    if version in MODERN_PROTOCOL_VERSIONS:
        return "modern"
    if version in HANDSHAKE_PROTOCOL_VERSIONS:
        return "handshake"
    return "unknown"


def _is_modern_session(context: Any) -> bool:
    """True when the handler was invoked on a 2026-07-28 (back-channel-free) session."""
    return _session_protocol_era(context) == "modern"


def _owner_of(routing: Any) -> str:
    return normalize_user_email(getattr(routing, "user_email", None) or "")


class _RoutingSlot:
    """Every live tool call registered under one (server_name, tool_call_id) key.

    Tool call ids come from the model provider and are not unique across
    users. A key two live calls share is poisoned until every holder has left:
    a handshake-era request naming it cannot say which call it belongs to, and
    one arriving late for a call that already ended must not reach the other.
    ``poisoned_owners`` records the users that held it twice themselves, so a
    connection bound to one user is only refused for its own collisions.
    """

    def __init__(self) -> None:
        self.entries: List[_ElicitationRoutingContext] = []
        self.poisoned = False
        self.poisoned_owners: Set[str] = set()

    def add(self, routing: _ElicitationRoutingContext) -> None:
        owner = _owner_of(routing)
        if self.entries:
            self.poisoned = True
            if any(_owner_of(existing) == owner for existing in self.entries):
                self.poisoned_owners.add(owner)
        self.entries.append(routing)

    def remove(self, routing: _ElicitationRoutingContext) -> None:
        self.entries = [entry for entry in self.entries if entry is not routing]

    def published(self) -> Any:
        """The value the flat routing table shows for this key."""
        if self.poisoned or len(self.entries) != 1:
            return AMBIGUOUS_ROUTING
        return self.entries[0]

    def for_owner(self, owner: str) -> Any:
        """This key as seen from a connection bound to ``owner``."""
        mine = [entry for entry in self.entries if _owner_of(entry) == owner]
        if not mine:
            return None
        if owner in self.poisoned_owners or len(mine) != 1:
            return AMBIGUOUS_ROUTING
        return mine[0]


def _safe_elicitation_url(url: Any) -> Optional[str]:
    """Return ``url`` when it is an absolute http(s) URL, otherwise None."""
    from urllib.parse import urlsplit

    if not isinstance(url, str) or not url.strip():
        return None
    candidate = url.strip()
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None
    if parts.scheme.lower() not in _URL_ELICITATION_SCHEMES or not parts.netloc:
        return None
    return candidate


def _form_content(data: Any, response_schema: Any) -> Dict[str, Any]:
    """Shape a form answer into the JSON object the elicitation result carries.

    A bare value answers a single-field (scalar) request and is wrapped under
    ``value``. Optional fields the user left blank are omitted: elicitation
    schemas have no null type, and the FastMCP client validates the accepted
    content against the requested schema, so a blank optional enum or number
    would otherwise fail the whole tool call.
    """
    required: set = set()
    if isinstance(response_schema, dict):
        required = set(response_schema.get("required") or [])
    if not isinstance(data, dict):
        if data == "" and "value" not in required:
            return {}
        return {"value": data}
    return {
        key: value
        for key, value in data.items()
        if key in required or (value is not None and value != "")
    }


# Sentinel for ambiguous routing (replaces magic string)
class _AmbiguousRouting:
    """Sentinel indicating multiple routing entries matched without meta disambiguation."""
    _instance = None
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance
    def __repr__(self):
        return "AMBIGUOUS_ROUTING"

AMBIGUOUS_ROUTING = _AmbiguousRouting()

# Mapping from MCP log levels to Python logging levels
MCP_TO_PYTHON_LOG_LEVEL = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "notice": logging.INFO,
    "warning": logging.WARNING,
    "warn": logging.WARNING,
    "error": logging.ERROR,
    "alert": logging.CRITICAL,
    "critical": logging.CRITICAL,
    "emergency": logging.CRITICAL,
}


class RoutingMixin:
    """Log/elicitation handler creation and routing resolution."""

    def _create_log_handler(self, server_name: str):
        """Create a log handler for an MCP server.

        This handler forwards MCP server logs to the backend logger and optionally to the UI.
        Logs are filtered based on the configured LOG_LEVEL.

        Args:
            server_name: Name of the MCP server

        Returns:
            An async function that handles LogMessage objects from fastmcp
        """
        async def log_handler(message) -> None:
            """Handle log messages from MCP server."""
            try:
                # Import here to avoid circular dependency

                # Handle both LogMessage objects and dict-like structures
                if hasattr(message, 'level'):
                    log_level_str = message.level.lower()
                    log_data = message.data if hasattr(message, 'data') else {}
                else:
                    # Fallback for dict-like messages
                    log_level_str = message.get('level', 'info').lower()
                    log_data = message.get('data', {})

                msg = log_data.get('msg', '') if isinstance(log_data, dict) else str(log_data)
                extra = log_data.get('extra', {}) if isinstance(log_data, dict) else {}

                # Convert MCP log level to Python logging level
                python_log_level = MCP_TO_PYTHON_LOG_LEVEL.get(log_level_str, logging.INFO)

                # Filter based on configured minimum log level
                if python_log_level < self._min_log_level:
                    return

                # Backend log noise reduction: tool servers can be very chatty at INFO.
                # Keep their INFO messages available at LOG_LEVEL=DEBUG, but avoid flooding
                # app logs at LOG_LEVEL=INFO. Warnings/errors still surface at INFO.
                backend_log_level = python_log_level if python_log_level >= logging.WARNING else logging.DEBUG

                # Log to backend logger with server context
                logger.log(
                    backend_log_level,
                    f"[MCP:{sanitize_for_logging(server_name)}] {sanitize_for_logging(msg)}",
                    extra={"mcp_server": server_name, "mcp_extra": extra}
                )

                # Forward to the active (request-scoped) callback when present,
                # otherwise fall back to the default callback.
                callback = _ACTIVE_LOG_CALLBACK.get() or self._default_log_callback
                if callback is not None:
                    await callback(server_name, log_level_str, msg, extra)

            except Exception as e:
                logger.warning(f"Error handling log from MCP server {server_name}: {e}")

        return log_handler

    def set_log_callback(self, callback: Optional[LogCallback]) -> None:
        """Set or update the log callback for forwarding MCP server logs to UI.

        Args:
            callback: Async function that receives (server_name, level, message, extra_data)
        """
        self._default_log_callback = callback

    @asynccontextmanager
    async def _use_log_callback(self, callback: Optional[LogCallback]) -> AsyncIterator[None]:
        """Temporarily set a request-scoped log callback.

        This is used to bind MCP server logs to the current tool execution so they
        are forwarded only to the correct user's WebSocket connection.
        """
        token = _ACTIVE_LOG_CALLBACK.set(callback)
        try:
            yield
        finally:
            _ACTIVE_LOG_CALLBACK.reset(token)

    @asynccontextmanager
    async def _use_elicitation_context(
        self,
        server_name: str,
        tool_call: ToolCall,
        update_cb: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        user_email: str = "",
    ) -> AsyncIterator[None]:
        """
        Set up elicitation routing for a tool call.

        Registers the entry twice: in the dictionary keyed by
        (server_name, tool_call.id), which handshake-era back-channel requests
        resolve against, and in a contextvar, which multi round-trip
        (2026-07-28) elicitations inherit from the calling task.
        """
        routing = _ElicitationRoutingContext(server_name, tool_call, update_cb, user_email)
        routing_key = (server_name, tool_call.id)
        slots = self._elicitation_routing_slots()
        slot = slots.setdefault(routing_key, _RoutingSlot())
        slot.add(routing)
        if slot.poisoned and len(slot.entries) == 2:
            logger.warning(
                "Two live tool calls share id '%s' on server '%s'; a request naming it "
                "is only delivered on a connection bound to one of their users",
                sanitize_for_logging(tool_call.id),
                sanitize_for_logging(server_name),
            )
        self._elicitation_routing[routing_key] = slot.published()
        token = _ACTIVE_ELICITATION_ROUTING.set(routing)
        try:
            yield
        finally:
            _ACTIVE_ELICITATION_ROUTING.reset(token)
            slot.remove(routing)
            if not slot.entries:
                slots.pop(routing_key, None)
                self._elicitation_routing.pop(routing_key, None)
            else:
                self._elicitation_routing[routing_key] = slot.published()

    def _elicitation_routing_slots(self) -> Dict[tuple, _RoutingSlot]:
        """Live routing slots by (server_name, tool_call_id); see ``_RoutingSlot``."""
        return self.__dict__.setdefault("_elicitation_routing_slot_map", {})

    def _client_input_kwargs(
        self, server_name: str, owner_email: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Client() arguments that let a server ask the user for input.

        The elicitation handler answers both foreground requests and prompts
        raised by a background task, so the tasks extension is built around
        the same handler. ``owner_email`` is the user a per-user connection
        was opened for; its handler never delivers to anyone else.
        """
        from atlas.modules.mcp_tools.mcp_task_extension import AtlasTasksClientExtension

        handler = self._create_elicitation_handler(server_name, owner_email=owner_email)
        return {
            "elicitation_handler": handler,
            "extensions": [AtlasTasksClientExtension(handler)],
        }

    def _create_elicitation_handler(self, server_name: str, owner_email: Optional[str] = None):
        """
        Create an elicitation handler for a specific MCP server.

        Returns a handler function that captures the server_name,
        allowing dictionary-based routing that works across async tasks.
        ``owner_email`` binds the handler of a per-user connection to that
        user: a request arriving on it is only ever delivered to a tool call
        of the same user, whatever call the server names.
        """
        async def handler(message, response_type, params, _context):
            """Per-server elicitation handler with captured server_name."""
            from fastmcp.client.elicitation import ElicitResult
            from mcp_types import ElicitRequestFormParams, ElicitRequestURLParams

            try:
                routing = self._resolve_routing(
                    self._elicitation_routing, server_name, _context, owner_email=owner_email,
                )
            except Exception:
                # Routing reads server-supplied metadata and SDK symbols; a
                # failure there must cancel the question, not fail the call.
                logger.warning(
                    "Elicitation for server '%s' refused: routing failed",
                    sanitize_for_logging(server_name), exc_info=True,
                )
                return ElicitResult(action="cancel", content=None)
            if (
                owner_email
                and routing is not None
                and routing is not AMBIGUOUS_ROUTING
                and normalize_user_email(getattr(routing, "user_email", None) or "")
                != normalize_user_email(owner_email)
            ):
                logger.warning(
                    "Elicitation for server '%s' refused: the request arrived on one "
                    "user's connection but resolves to another user's tool call",
                    sanitize_for_logging(server_name),
                )
                return ElicitResult(action="cancel", content=None)

            if routing is AMBIGUOUS_ROUTING:
                return ElicitResult(action="cancel", content=None)

            if routing is None:
                logger.warning(
                    f"Elicitation request for server '{server_name}' but no routing context - "
                    f"elicitation cancelled. Message: {message[:50]}..."
                )
                return ElicitResult(action="cancel", content=None)
            if routing.update_cb is None:
                logger.warning(
                    f"Elicitation request for server '{server_name}', tool '{routing.tool_call.name}' "
                    f"but update_cb is None - elicitation cancelled. Message: {message[:50]}..."
                )
                return ElicitResult(action="cancel", content=None)

            response_schema: Dict[str, Any] = {}
            request_url: Optional[str] = None
            is_url_mode = isinstance(params, ElicitRequestURLParams)
            if is_url_mode:
                request_url = _safe_elicitation_url(params.url)
                if request_url is None:
                    logger.warning(
                        "URL elicitation from server '%s' declined: not an absolute http(s) URL",
                        sanitize_for_logging(server_name),
                    )
                    return ElicitResult(action="decline", content=None)
            elif isinstance(params, ElicitRequestFormParams):
                response_schema = params.requested_schema or {}

            if await self._elicitation_limit_reached(server_name, routing):
                return ElicitResult(action="cancel", content=None)

            elicitation_id = None
            elicitation_manager = None
            # True while the client holds a question nothing has settled yet.
            announced = False
            routing.open_questions += 1

            async def _publish_settled() -> None:
                try:
                    await routing.update_cb({
                        "type": "elicitation_settled",
                        "elicitation_id": elicitation_id,
                        "tool_call_id": routing.tool_call.id,
                        "tool_name": routing.tool_call.name,
                    })
                except Exception:
                    logger.debug("elicitation_settled update callback failed", exc_info=True)

            try:
                import uuid

                from atlas.application.chat.approval_manager import resolve_approval_timeout
                from atlas.application.chat.elicitation_manager import get_elicitation_manager

                elicitation_id = str(uuid.uuid4())
                elicitation_manager = get_elicitation_manager()

                request = elicitation_manager.create_elicitation_request(
                    elicitation_id=elicitation_id,
                    tool_call_id=routing.tool_call.id,
                    tool_name=routing.tool_call.name,
                    message=message,
                    response_schema=response_schema,
                    user_email=getattr(routing, "user_email", "") or "",
                )

                logger.debug(f"Sending elicitation_request to frontend for server '{server_name}'")
                event: Dict[str, Any] = {
                    "type": "elicitation_request",
                    "elicitation_id": elicitation_id,
                    "tool_call_id": routing.tool_call.id,
                    "tool_name": routing.tool_call.name,
                    "message": message,
                    "response_schema": response_schema,
                    "mode": "url" if is_url_mode else "form",
                }
                if is_url_mode:
                    event["url"] = request_url
                announced = True
                await routing.update_cb(event)

                deadline = getattr(routing, "call_deadline", None)
                if not isinstance(deadline, CallDeadline):
                    deadline = None
                if deadline is not None:
                    deadline.pause()
                try:
                    response = await request.wait_for_response(timeout=resolve_approval_timeout())
                finally:
                    if deadline is not None:
                        deadline.resume()
                # Answered: no late or duplicate response may be accepted.
                elicitation_manager.cleanup_request(elicitation_id)

                action = response.get("action", "cancel")
                data = response.get("data")

                # Tell the run state and every open client that this question
                # is settled. The tool call itself is still running, and a
                # sibling question raised in the same round may still be open.
                announced = False
                await _publish_settled()

                if action != "accept":
                    # Anything that is not a recognised refusal is a cancel.
                    return ElicitResult(
                        action="decline" if action == "decline" else "cancel",
                        content=None,
                    )

                # URL mode carries no form data: accepting only records consent
                # to open the page. Never forward a payload for it.
                if is_url_mode:
                    return ElicitResult(action="accept", content=None)

                # An empty schema asks for confirmation only and must be answered
                # with an empty object. Some UIs send placeholder payloads like
                # {'none': ''}; don't forward them.
                if response_type is None:
                    return ElicitResult(action="accept", content={})

                if data is None:
                    return ElicitResult(action="accept", content=None)

                return ElicitResult(
                    action="accept",
                    content=_form_content(data, response_schema),
                )

            except asyncio.TimeoutError:
                logger.warning(f"Elicitation timeout for server '{server_name}'")
                # A settle frame is what clears the pause. Without it the run
                # stays waiting_for_input and the card is replayed on reopen.
                if elicitation_id is not None and routing.update_cb is not None:
                    announced = False
                    try:
                        await routing.update_cb({
                            "type": "tool_error",
                            "elicitation_id": elicitation_id,
                            "tool_call_id": routing.tool_call.id,
                            "tool_name": routing.tool_call.name,
                            "error": "Elicitation timed out",
                            "status": "expired",
                        })
                    except Exception:
                        logger.warning(
                            "Could not publish elicitation timeout for server '%s'",
                            server_name, exc_info=True,
                        )
                return ElicitResult(action="cancel", content=None)
            except Exception as e:
                logger.error(f"Error handling elicitation for server '{server_name}': {e}", exc_info=True)
                return ElicitResult(action="cancel", content=None)
            finally:
                routing.open_questions -= 1
                # Whatever happened (including a failed send of the request
                # itself), the manager must not keep the request.
                if elicitation_manager is not None and elicitation_id is not None:
                    elicitation_manager.cleanup_request(elicitation_id)
                # The wait ended without an answer or a timeout: the enclosing
                # tool call was cancelled or timed out, or the handler failed.
                # The request is gone from the manager, so the question must
                # leave the client's queue and the run state too, or it sits
                # in front of every later prompt.
                if announced:
                    await _publish_settled()

        return handler

    async def _elicitation_limit_reached(self, server_name: str, routing: Any) -> bool:
        """True when one more question would exceed the open-question limits.

        The refused question is reported on the tool's log, so the user sees
        why the tool did not get an answer.
        """
        from atlas.application.chat.elicitation_manager import get_elicitation_manager

        owner = _owner_of(routing)
        pending = get_elicitation_manager().get_all_pending_requests()
        open_for_user = sum(
            1
            for request in (pending.values() if isinstance(pending, dict) else ())
            if normalize_user_email(getattr(request, "user_email", "") or "") == owner
        )
        open_for_call = getattr(routing, "open_questions", 0)
        if not isinstance(open_for_call, int):
            open_for_call = 0
        if (
            open_for_call < MAX_OPEN_ELICITATIONS_PER_CALL
            and open_for_user < MAX_OPEN_ELICITATIONS_PER_USER
        ):
            return False

        logger.warning(
            "Elicitation from server '%s' cancelled: too many open questions "
            "(%d for the tool call, %d for the user)",
            sanitize_for_logging(server_name), open_for_call, open_for_user,
        )
        try:
            from atlas.application.chat.utilities.event_notifier import notify_tool_log

            await notify_tool_log(
                server_name=server_name,
                tool_name=routing.tool_call.name,
                tool_call_id=routing.tool_call.id,
                level="warning",
                message=(
                    "The server asked more questions than can be shown at once; "
                    "the extra questions were cancelled."
                ),
                extra={},
                update_callback=routing.update_cb,
            )
        except Exception:
            logger.debug("Could not report the elicitation limit", exc_info=True)
        return True

    def _resolve_routing(
        self,
        routing_dict: Dict,
        server_name: str,
        context: Any,
        owner_email: Optional[str] = None,
    ) -> Any:
        """Resolve the routing entry for an elicitation request.

        ``owner_email`` is the user a per-user connection was opened for;
        such a connection only ever sees that user's live calls, so another
        user's call can neither receive its prompts nor make them ambiguous.

        On a 2026-07-28 session the handler runs inside the tool call that
        asked, so the entry is the one bound to the current task. It is used
        only while that call is still live, and nothing the server sent can
        redirect the prompt to another call; a request that has no live entry
        is refused. Another call sharing the provider's id does not matter
        here: the task, not the id, identifies the caller.

        On a handshake-era session the request arrives over the back-channel,
        in the receive loop's task, where the contextvar says nothing about
        which call asked and the protocol carries no reference to the
        originating ``tools/call``. Routing is therefore only attempted when
        the answer is unambiguous:

        - exactly one call is live on this server: that call raised it;
        - several are live and the request meta names one of them by
          ``tool_call_id``: that one (the id is the one Atlas sent with the
          call, echoed back by the server). On a connection shared by all
          users the id is honoured only while every live call on the server
          belongs to the same user: the connection has no identity of its
          own, and a server-supplied id must never carry one user's prompt
          into another user's dialog.

        Everything else is refused: a meta id that matches no live call is
        never redirected to whichever call happens to be alone, several live
        calls with no usable id are ambiguous, and so is any key two live
        calls share. A session whose protocol version is not one the SDK
        knows is refused outright. Returns None or AMBIGUOUS_ROUTING when
        refused.
        """
        owner = normalize_user_email(owner_email) if owner_email else None
        slots = self._elicitation_routing_slots()
        era = _session_protocol_era(context)

        if era == "unknown":
            logger.warning(
                "Elicitation for server '%s' refused: unrecognised protocol version",
                sanitize_for_logging(server_name),
            )
            return None

        if era == "modern":
            active = _ACTIVE_ELICITATION_ROUTING.get()
            if active is None or active.server_name != server_name:
                return None
            key = (server_name, active.tool_call.id)
            slot = slots.get(key)
            live = (
                any(entry is active for entry in slot.entries)
                if slot is not None
                else routing_dict.get(key) is active
            )
            return active if live else None

        tcid = None
        meta = getattr(context, "meta", None) if context else None
        if isinstance(meta, dict):
            tcid = meta.get("tool_call_id")
        elif meta is not None:
            tcid = (getattr(meta, "model_extra", None) or {}).get("tool_call_id")
        # The id is whatever the server sent. Atlas only ever sends strings,
        # so anything else names no call of ours (and may not even be
        # hashable): refuse rather than guess.
        if tcid is not None and not isinstance(tcid, str):
            logger.warning(
                "Elicitation for server '%s' refused: tool_call_id is not a string",
                sanitize_for_logging(server_name),
            )
            return None

        # The live calls this connection may address, by tool call id.
        visible: Dict[Any, Any] = {}
        for (srv, call_id), value in routing_dict.items():
            if srv != server_name:
                continue
            slot = slots.get((srv, call_id))
            if owner is not None:
                if slot is not None:
                    value = slot.for_owner(owner)
                elif value is not AMBIGUOUS_ROUTING and _owner_of(value) != owner:
                    value = None
                if value is None:
                    continue
            visible[call_id] = value

        # A per-user connection only sees its owner's calls, so a request
        # naming one of them is decided by that call's slot alone: the
        # owner's id collision elsewhere does not make it ambiguous.
        if owner is not None and tcid is not None:
            routing = visible.get(tcid)
            if routing is AMBIGUOUS_ROUTING:
                logger.warning(
                    "Elicitation for server '%s' refused: live tool calls share an id",
                    sanitize_for_logging(server_name),
                )
                return AMBIGUOUS_ROUTING
            if routing is None:
                logger.warning(
                    "Elicitation for server '%s' names a tool call that is not live; refused",
                    sanitize_for_logging(server_name),
                )
            return routing

        if any(v is AMBIGUOUS_ROUTING for v in visible.values()):
            logger.warning(
                "Elicitation for server '%s' refused: live tool calls share an id",
                sanitize_for_logging(server_name),
            )
            return AMBIGUOUS_ROUTING

        if tcid is not None:
            routing = visible.get(tcid)
            if routing is None:
                logger.warning(
                    "Elicitation for server '%s' names a tool call that is not live; refused",
                    sanitize_for_logging(server_name),
                )
                return None
            if owner is None and len({_owner_of(v) for v in visible.values()}) > 1:
                logger.warning(
                    "Elicitation for server '%s' refused: several users have live calls "
                    "on a shared handshake-era connection",
                    sanitize_for_logging(server_name),
                )
                return AMBIGUOUS_ROUTING
            return routing

        if len(visible) == 1:
            return next(iter(visible.values()))
        if len(visible) > 1:
            logger.warning(
                "Ambiguous routing for server '%s' with %d entries",
                sanitize_for_logging(server_name), len(visible),
            )
            return AMBIGUOUS_ROUTING
        return None
