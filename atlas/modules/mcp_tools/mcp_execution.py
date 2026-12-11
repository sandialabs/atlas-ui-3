"""Tool/prompt execution for MCPToolManager.

Client selection (per-user auth vs per-conversation HTTP vs shared STDIO),
adaptive task-mode polling, and the high-level execute_tool entry point that
wires routing/log contexts and normalizes results. config_manager is
referenced via the client module to preserve test patch targets.
"""
import asyncio
import json
import logging
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

from atlas.core.log_sanitizer import sanitize_for_logging
from atlas.core.metrics_logger import log_metric
from atlas.core.oidc.session_repository import OIDCSessionStoreUnavailable
from atlas.core.user_identity import normalize_user_email
from atlas.domain.chat.citation_register import (
    CITATION_REGISTER_KEY,
    CitationRegister,
)
from atlas.domain.errors import AuthorizationError
from atlas.domain.messages.models import ToolCall, ToolResult
from atlas.hooks import HookEvent, get_hook_manager
from atlas.modules.mcp_tools.atlas_server import (
    CANVAS_TOOL_NAME,
    DISCOVER_LAUNCH_OPTIONS_TOOL_NAME,
    DISCOVER_TOOL_NAME,
    FOLLOW_UP_TOOL_NAME,
    GET_RUNS_TOOL_NAME,
    LAUNCH_TOOL_NAME,
    RESULT_TOOL_NAME,
    SEARCH_TOOL_NAME,
    is_deprecated_tool_alias,
    is_memory_tool,
    launch_tool_enabled,
    normalize_tool_name,
    search_kwargs_for,
    search_tools_enabled,
)
from atlas.modules.mcp_tools.atlas_server import (
    SLEEP_TOOL_NAME as ATLAS_SLEEP_TOOL_NAME,
)
from atlas.modules.mcp_tools.mcp_authorization import (
    McpAuthorizationDecision,
    McpDenialKind,
    McpOperation,
    authorize_mcp_server,
)
from atlas.modules.mcp_tools.mcp_discovery import (
    _ATLAS_RAG_QUERY_TOOL,
    _build_tool_index,
)
from atlas.modules.mcp_tools.mcp_errors import (
    _is_session_terminated_error,
    _is_task_forbidden_error,
    _is_task_forbidden_result,
    _is_unauthorized_error,
)
from atlas.modules.mcp_tools.sleep_tool import (
    execute_sleep_tool,
    get_max_sleep_seconds,
    get_max_turn_sleep_seconds,
    sleep_tool_enabled,
)
from atlas.modules.mcp_tools.token_storage import AuthenticationRequiredException
from atlas.modules.rag.client import RAG_MODE_RAW, RAG_MODES

logger = logging.getLogger(__name__)

# Cap on citations echoed into a RAG tool result. The list exists so the model
# can name its sources, not so it can re-read the corpus; a backend returning
# hundreds of hits must not be able to inflate the tool payload without bound.
_MAX_TOOL_REFERENCES = 20


def _raw_evidence_marker(doc: Any, index: int) -> str:
    """The marker ``AtlasRAGClient._format_raw_evidence`` gave this document.

    It writes ``[document_ref] heading`` at the start of a line, falling back to
    a 1-based index when the backend supplied no ``document_ref`` (the v0.8.0
    schema does not). Both are **response-local**, which is exactly why they
    cannot be left in place beside the register's conversation-stable numbers.
    """
    ref = getattr(doc, "document_ref", None)
    return f"[{ref if ref is not None else index}] "


def _register_documents(
    register: Optional[CitationRegister],
    data_source: Optional[str],
    documents: Any,
    batched: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str, str]]]:
    """Number a response's documents, and say how to renumber its passages.

    Returns the compact reference list to echo to the model -- it can only cite
    a number it has been shown -- and the ``(heading, old_marker, new_marker)``
    triples needed to rewrite the raw evidence block, which carries the
    backend's own numbering.
    """
    references: List[Dict[str, Any]] = []
    renumbering: List[Tuple[str, str, str]] = []
    if register is None:
        return references, renumbering

    for index, doc in enumerate(documents, start=1):
        title = getattr(doc, "title", None)
        source = getattr(doc, "source", None)
        # A batched query returns several corpora in one response, so the group
        # name is only the *server*. Scoping every document to the group's first
        # source would attribute the later corpora to the wrong one, and would
        # merge same-named files across them into a single number. The
        # document's own ``source`` is the only per-document corpus label
        # available, so prefer it when the response actually spans a batch.
        scope = (source if batched and isinstance(source, str) and source else data_source)
        number = register.register(scope, {
            "document_ref": getattr(doc, "document_ref", None),
            "filename": title or source,
            "citation": getattr(doc, "citation", None),
            "url": getattr(doc, "url", None),
            "snippets": [
                getattr(section, "text", None)
                for section in (getattr(doc, "sections", None) or [])
            ],
        })
        if number is None:
            continue
        entry = register.entry(number) or {}
        reference = {"n": number}
        for field in ("filename", "url", "citation"):
            if entry.get(field):
                reference[field] = entry[field]
        references.append(reference)
        renumbering.append(
            (title or source or "document", _raw_evidence_marker(doc, index), f"[{number}] ")
        )
    return references, renumbering


def _tool_references(
    response: Any,
    register: Optional[CitationRegister] = None,
    data_source: Optional[str] = None,
    batched: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str, str]]]:
    """Compact, numbered citation list for a RAG tool result.

    ``ToolResult.content`` is all the agent loop forwards, so document identity
    that lives only on ``RAGResponse.metadata`` -- which is where a synthesized
    answer's citations live -- would otherwise never reach the model or the
    references UI.

    With a ``register``, each document also gets its turn-stable ``n`` (issue
    #874), so the model is shown the number it is expected to cite and the same
    document keeps that number across every search in the turn. Without one --
    a direct call, or a test -- the identity list is still returned, unnumbered,
    exactly as before.
    """
    metadata = getattr(response, "metadata", None)
    documents = getattr(metadata, "documents_found", None) or []
    documents = documents[:_MAX_TOOL_REFERENCES]

    if register is not None:
        return _register_documents(register, data_source, documents, batched)

    references: List[Dict[str, Any]] = []
    for doc in documents:
        entry = {
            key: value
            for key, value in (
                ("document_ref", getattr(doc, "document_ref", None)),
                ("filename", getattr(doc, "title", None) or getattr(doc, "source", None)),
                ("citation", getattr(doc, "citation", None)),
                ("url", getattr(doc, "url", None)),
            )
            if value
        }
        if entry:
            references.append(entry)
    return references, []


def _number_passages(
    content: Any,
    references: List[Dict[str, Any]],
    renumbering: Optional[List[Tuple[str, str, str]]] = None,
) -> Any:
    """Give a tool result one numbering scheme instead of two.

    ``raw`` mode -- the default for a tool-shaped search -- comes back from
    ``AtlasRAGClient._format_raw_evidence`` with the backend's own ``[N]``
    markers already embedded. Those are response-local: the second search of a
    turn restarts at ``[1]``. Prefixing the register's stable numbers without
    touching them leaves one tool result asserting both ``[4] document.pdf`` and
    ``[1] document.pdf``, and a model that picks the wrong one cites a source it
    never read. So the passage markers are rewritten to the register's numbers,
    anchored on the whole ``[old] heading`` line the formatter emits rather than
    on a bare ``[N]``, so a bracketed number inside passage prose is left alone.

    Returns ``content`` untouched when there is nothing to number.
    """
    if not references or not isinstance(content, str):
        return content

    for heading, old_marker, new_marker in renumbering or []:
        if old_marker == new_marker:
            continue
        # Line-anchored and heading-qualified: the formatter writes the marker
        # and heading together at the start of a line, so this cannot match a
        # citation the passage text merely mentions.
        content = re.sub(
            rf"(?m)^{re.escape(old_marker)}(?={re.escape(heading)})",
            new_marker,
            content,
        )

    lines = []
    for reference in references:
        number = reference.get("n")
        label = reference.get("filename") or reference.get("citation") or reference.get("url")
        if number is None or not label:
            continue
        lines.append(f"[{number}] {label}")
    if not lines:
        return content
    return (
        "Cite these sources inline as [n] immediately after the claim each supports:\n"
        + "\n".join(lines)
        + "\n\n"
        + content
    )


def _client():
    """Lazily import the client module to avoid a module-level import cycle.

    The patched globals (``config_manager`` / ``Client`` /
    ``StreamableHttpTransport``) live on the client module; resolving them at
    call time keeps ``@patch('atlas.modules.mcp_tools.client.<name>')`` working
    regardless of which module the calling method now lives in.
    """
    from atlas.modules.mcp_tools import client
    return client


async def _ensure_current_run_may_act() -> None:
    """Fencing (#1128) right before each request to the server: client and
    session setup await, and the run's lease may lapse meanwhile."""
    from atlas.application.chat.runs.leases import ensure_current_run_may_act

    await ensure_current_run_may_act()


class ExecutionMixin:
    """Tool/prompt execution, task-mode polling, and result assembly."""

    def _supports_tasks(self, server_name: str, client: Any) -> bool:
        """Check if a server supports background tasks (cached)."""
        if server_name in self._server_task_support:
            return self._server_task_support[server_name]

        supports = False
        try:
            init_result = getattr(client, 'initialize_result', None)
            if init_result and hasattr(init_result, 'capabilities'):
                caps = init_result.capabilities
                supports = getattr(caps, 'tasks', None) is not None
        except Exception as e:
            logger.debug("Could not determine task support for server '%s': %s", server_name, e)

        self._server_task_support[server_name] = supports
        return supports

    def _is_user_present(self, context: Optional[Dict[str, Any]]) -> Optional[str]:
        """Return the trusted user email from execution context, if any."""
        if isinstance(context, dict):
            return context.get("user_email") or None
        return None

    async def _authorize_mcp_operation(
        self,
        server_name: str,
        operation: McpOperation,
        *,
        user_email: Optional[str],
        compliance_level: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> McpAuthorizationDecision:
        """Run the central MCP policy for one server capability.

        Every MCP entry point (tool, prompt, resource) calls this instead of
        growing its own ACL. ``compliance_level`` must come from the trusted
        request context, never from tool or prompt arguments.
        """
        models = None
        if model_name:
            try:
                models = _client().config_manager.llm_config
            except Exception:
                # A missing/unreadable model catalogue is not permission to
                # skip the check; authorize_mcp_server denies an unverifiable
                # model selection.
                models = None

        return await authorize_mcp_server(
            server_name,
            operation=operation,
            servers_config=getattr(self, "servers_config", {}) or {},
            user_email=user_email,
            compliance_level=compliance_level,
            model_name=model_name,
            models=models,
        )

    async def _authorized_client(
        self,
        server_name: str,
        operation: McpOperation,
        *,
        user_email: Optional[str],
        conversation_id: Optional[str],
        compliance_level: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> Any:
        """Authorize an attributed MCP operation and return its client.

        Prompts and resources share this sequence so their gate cannot drift:
        a credential-bearing server without an identity raises the reconnect
        error, the central policy decides access, and only then is a client
        selected/opened.
        """
        if self._requires_user_auth(server_name) and not user_email:
            # Preserve the reconnect flow: a credential-bearing server invoked
            # without an identity is an authentication problem, not a generic
            # authorization denial, and the UI needs its OAuth start URL.
            await self._client_for_operation(
                server_name,
                user_email=user_email,
                conversation_id=conversation_id,
            )

        decision = await self._authorize_mcp_operation(
            server_name,
            operation,
            user_email=user_email,
            compliance_level=compliance_level,
            model_name=model_name,
        )
        if not decision.allowed:
            logger.warning(
                "Denied MCP %s on server '%s' for user '%s': %s",
                operation.value,
                sanitize_for_logging(server_name),
                sanitize_for_logging(decision.user_email or "<anonymous>"),
                sanitize_for_logging(decision.reason),
            )
            raise AuthorizationError(
                decision.reason,
                code=f"MCP_{operation.value.upper()}_DENIED",
            )

        return await self._client_for_operation(
            server_name,
            user_email=user_email,
            conversation_id=conversation_id,
        )

    async def _client_for_operation(
        self,
        server_name: str,
        *,
        user_email: Optional[str],
        conversation_id: Optional[str],
    ) -> Any:
        """Select the FastMCP client for a prompt/resource/tool operation.

        Per-user auth servers must use the user's own credential; a server that
        requires one but has no identity fails with the reconnect signal rather
        than falling back to a shared/admin client. Other HTTP servers get the
        per-user/per-conversation client for session isolation, and STDIO
        servers use the shared client.
        """
        if self._requires_user_auth(server_name):
            if not user_email:
                server_config = self.servers_config.get(server_name, {})
                auth_type = server_config.get("auth_type", "oauth")
                raise AuthenticationRequiredException(
                    server_name=server_name,
                    auth_type=auth_type,
                    message=(
                        f"Server '{server_name}' requires authentication "
                        "but no user context."
                    ),
                    oauth_start_url=(
                        f"/api/mcp/auth/{server_name}/oauth/start"
                        if auth_type == "oauth" else None
                    ),
                )
            client = await self._get_user_client(
                server_name, user_email, conversation_id
            )
            if client is None:
                server_config = self.servers_config.get(server_name, {})
                auth_type = server_config.get("auth_type", "oauth")
                raise AuthenticationRequiredException(
                    server_name=server_name,
                    auth_type=auth_type,
                    message=f"Server '{server_name}' requires authentication.",
                    oauth_start_url=(
                        f"/api/mcp/auth/{server_name}/oauth/start"
                        if auth_type == "oauth" else None
                    ),
                )
            return client

        if self._is_http_server(server_name) and user_email:
            return await self._get_or_create_user_http_client(
                server_name, user_email, conversation_id
            )

        if server_name not in self.clients:
            raise ValueError(f"No client available for server: {server_name}")
        return self.clients[server_name]

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: Dict[str, Any],
        *,
        progress_handler: Optional[Any] = None,
        elicitation_handler: Optional[Any] = None,
        user_email: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
        conversation_id: Optional[str] = None,
        update_cb: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    ) -> Any:
        """Call a specific tool on an MCP server.

        When ``conversation_id`` is provided, a persistent session is used (and
        reused across calls within that conversation).  Servers that advertise
        task support will be called in adaptive-polling mode: wait up to
        ``MCP_TASK_TIMEOUT`` synchronously, then switch to polling with UI
        progress notifications via ``update_cb``.

        Without ``conversation_id``, a single-use session is opened and closed
        per call (no task-mode support).

        Per-user authenticated servers get one self-healing retry: when the
        provider answers 401 (the stored credential was rotated or revoked
        server-side), the cached clients for (user, server) are evicted, a
        forced token refresh is attempted, and the call is retried once. If
        the retry is refused again, ``AuthenticationRequiredException`` is
        raised so callers surface a reconnect prompt instead of a raw
        transport error.

        Args:
            server_name: Name of the MCP server
            tool_name: Name of the tool to call
            arguments: Tool arguments
            progress_handler: Optional progress callback handler
            elicitation_handler: Optional elicitation callback handler. Prefer the built-in
                elicitation routing (registered at client creation time) for shared clients.
            user_email: User's email for per-user authentication (required for oauth/jwt servers)
            meta: Optional metadata dict forwarded to the MCP server (e.g. tool_call_id)
            conversation_id: If set, use a persistent session for this conversation
            update_cb: Async callback for emitting task lifecycle events to the UI
        """
        try:
            return await self._call_tool_once(
                server_name,
                tool_name,
                arguments,
                progress_handler=progress_handler,
                elicitation_handler=elicitation_handler,
                user_email=user_email,
                meta=meta,
                conversation_id=conversation_id,
                update_cb=update_cb,
            )
        except Exception as exc:
            if not (
                _is_unauthorized_error(exc)
                and user_email
                and self._requires_user_auth(server_name)
            ):
                raise

            logger.warning(
                "MCP server '%s' rejected the stored credential with 401 for tool "
                "'%s'; rebuilding the client and retrying once",
                sanitize_for_logging(server_name),
                sanitize_for_logging(tool_name),
            )
            await self._recover_user_client_after_unauthorized(
                user_email, server_name, conversation_id
            )
            try:
                return await self._call_tool_once(
                    server_name,
                    tool_name,
                    arguments,
                    progress_handler=progress_handler,
                    elicitation_handler=elicitation_handler,
                    user_email=user_email,
                    meta=meta,
                    conversation_id=conversation_id,
                    update_cb=update_cb,
                )
            except (AuthenticationRequiredException,) as retry_auth:
                # The retry could not even build an authenticated client (the
                # forced refresh refused and the stored token is expired).
                # Give it the same 401-specific reconnect message as a refused
                # retry instead of the generic no-token signal.
                raise self._unauthorized_recovery_error(
                    server_name, retry_auth
                ) from retry_auth
            except Exception as retry_exc:
                if _is_unauthorized_error(retry_exc):
                    raise self._unauthorized_recovery_error(
                        server_name, retry_exc
                    ) from retry_exc
                raise

    def _unauthorized_recovery_error(
        self, server_name: str, retry_exc: BaseException
    ) -> AuthenticationRequiredException:
        """Build the model-facing error after an exhausted 401 recovery.

        OAuth servers get the refresh-and-retry wording and the (URL-encoded)
        reconnect start URL; bearer/api_key/jwt servers have no refresh flow,
        so the message asks for a fresh credential instead of claiming one was
        attempted and offers no OAuth URL.
        """
        auth_type = self.servers_config.get(server_name, {}).get("auth_type", "oauth")
        if auth_type == "oauth":
            message = (
                f"Server '{server_name}' rejected the stored credential "
                "(401 Unauthorized) even after a token refresh and retry. "
                "The server must be reconnected/re-authorized before this "
                "tool can be used."
            )
            oauth_start_url = (
                f"/api/mcp/auth/{quote(server_name, safe='')}/oauth/start"
            )
        else:
            message = (
                f"Server '{server_name}' rejected the stored credential "
                "(401 Unauthorized) even after a retry. A refreshed credential "
                "must be provided for this server before this tool can be used."
            )
            oauth_start_url = None
        return AuthenticationRequiredException(
            server_name=server_name,
            auth_type=auth_type,
            message=message,
            oauth_start_url=oauth_start_url,
        )

    async def _recover_user_client_after_unauthorized(
        self, user_email: str, server_name: str, conversation_id: Optional[str]
    ) -> None:
        """Self-heal a 401 from a per-user-auth MCP server.

        Three targeted steps, in order:

        1. Release this conversation's session -- the provider just rejected
           the credential it was opened with, so the retry must not reuse it.
        2. Evict *idle* cached clients for (user, server). Entries possibly in
           use on other conversations stay cached; the fingerprint check
           rebuilds them on their next acquisition, so a streaming call
           elsewhere is never torn down mid-flight.
        3. Attempt a forced OAuth refresh, contacting the provider even when
           the stored token still looks valid by the clock (it has been
           retired server-side regardless of ``expires_at``). The failing
           token's fingerprint is passed along so concurrent 401s share one
           rotation instead of each forcing another (a second rotation would
           retire the credential the first caller retries with). For
           ``delegated`` servers the equivalent is a re-mint whose store is a
           compare-and-swap against the failing token's fingerprint, so two
           concurrent 401s cannot have the second mint overwrite the
           credential the first caller retries with.

        If the forced refresh produces no new credential the retry re-presents
        the stored token; when that token is expired the rebuild path will
        contact the provider once more with the (already refused) refresh
        token, refuse again, and surface the reconnect prompt -- one extra
        refused call, never a further rotation.
        """
        from atlas.modules.mcp_tools.token_storage import get_token_storage, token_fingerprint

        cache_key = (normalize_user_email(user_email), server_name, conversation_id)
        self._ensure_user_client_cache_state()
        failing_fingerprint = self._user_client_token_fingerprints.get(cache_key)
        if failing_fingerprint is None:
            failing_fingerprint = token_fingerprint(
                get_token_storage().get_token(user_email, server_name)
            )

        if conversation_id and self._user_client_active_calls.get(cache_key, 0) == 0:
            try:
                await self._session_manager.release(
                    conversation_id, server_name, user_email=user_email
                )
            except Exception:
                logger.debug(
                    "Could not release dead session for server '%s' after 401",
                    sanitize_for_logging(server_name),
                    exc_info=True,
                )

        try:
            await self._invalidate_user_clients_for_rotation(user_email, server_name)
        except Exception:
            logger.debug(
                "Could not evict cached clients for server '%s' after 401",
                sanitize_for_logging(server_name),
                exc_info=True,
            )

        config = self.servers_config.get(server_name, {})
        if config.get("auth_type") == "delegated":
            current_token = get_token_storage().get_token(user_email, server_name)
            if (
                failing_fingerprint is not None
                and token_fingerprint(current_token) != failing_fingerprint
            ):
                refreshed = get_token_storage().get_valid_token(user_email, server_name)
            else:
                refreshed = await self._mint_delegated_token(
                    user_email, server_name, config,
                    expected_previous_fingerprint=failing_fingerprint,
                )
        else:
            refreshed = await self._refresh_oauth_token(
                user_email, server_name, config,
                force=True, expected_previous_fingerprint=failing_fingerprint,
            )
        if refreshed is None:
            logger.info(
                "Token refresh after 401 from MCP server '%s' produced no new "
                "credential; the retry will re-present the stored token and the "
                "user may need to re-authorize",
                sanitize_for_logging(server_name),
            )

    async def _call_tool_once(
        self,
        server_name: str,
        tool_name: str,
        arguments: Dict[str, Any],
        *,
        progress_handler: Optional[Any] = None,
        elicitation_handler: Optional[Any] = None,
        user_email: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
        conversation_id: Optional[str] = None,
        update_cb: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    ) -> Any:
        cache_key = (
            user_email.strip().lower() if user_email else "",
            server_name,
            conversation_id,
        )
        self._begin_user_client_call(cache_key)
        try:
            return await self._call_tool_once_impl(
                server_name,
                tool_name,
                arguments,
                progress_handler=progress_handler,
                elicitation_handler=elicitation_handler,
                user_email=user_email,
                meta=meta,
                conversation_id=conversation_id,
                update_cb=update_cb,
            )
        finally:
            self._end_user_client_call(cache_key)

    async def _call_tool_once_impl(
        self,
        server_name: str,
        tool_name: str,
        arguments: Dict[str, Any],
        *,
        progress_handler: Optional[Any] = None,
        elicitation_handler: Optional[Any] = None,
        user_email: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
        conversation_id: Optional[str] = None,
        update_cb: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    ) -> Any:
        """One client-selection + tool-call attempt, without 401 recovery."""
        # Client routing is shared with prompt/resource access so the three
        # capability paths cannot drift on the per-user auth boundary.
        client = await self._client_for_operation(
            server_name,
            user_email=user_email,
            conversation_id=conversation_id,
        )

        call_timeout = _client().config_manager.app_settings.mcp_call_timeout
        try:
            # Set elicitation callback before opening the client context.
            # FastMCP negotiates supported capabilities during session init.
            if elicitation_handler is not None:
                client.set_elicitation_callback(elicitation_handler)

            kwargs = {}
            if progress_handler is not None:
                kwargs["progress_handler"] = progress_handler
            if meta is not None:
                kwargs["meta"] = meta

            task_timeout = self._task_timeout

            if conversation_id:
                # Use persistent session
                session = await self._session_manager.acquire(
                    conversation_id, server_name, client, user_email=user_email
                )
                active_client = session.client
            else:
                # Fallback: no conversation context, use per-call session
                # Can't use task mode without a persistent session
                async with client:
                    await _ensure_current_run_may_act()  # connecting awaited
                    result = await asyncio.wait_for(
                        client.call_tool(tool_name, arguments, **kwargs),
                        timeout=call_timeout,
                    )
                    logger.info(f"Successfully called {sanitize_for_logging(tool_name)} on {sanitize_for_logging(server_name)}")
                    return result

            # With persistent session, try adaptive task mode — unless this
            # specific tool was already observed to refuse task mode
            # (fastmcp tasks.mode="forbidden").
            use_tasks = (
                self._supports_tasks(server_name, active_client)
                and (server_name, tool_name) not in self._tool_task_forbidden
            )

            tool_task = None
            if use_tasks:
                try:
                    await _ensure_current_run_may_act()  # session acquire awaited
                    tool_task = await active_client.call_tool(tool_name, arguments, task=True, **kwargs)
                except Exception as task_exc:
                    if _is_task_forbidden_error(task_exc):
                        logger.info(
                            "Tool %s on %s does not support task-augmented execution; "
                            "falling back to synchronous call and caching the decision.",
                            sanitize_for_logging(tool_name),
                            sanitize_for_logging(server_name),
                        )
                        self._tool_task_forbidden.add((server_name, tool_name))
                        use_tasks = False
                    else:
                        raise

            if use_tasks:
                if tool_task.returned_immediately:
                    result = await tool_task.result()
                    # fastmcp's graceful-degradation path does not raise when
                    # the server refuses task mode mid-request: the McpError
                    # is wrapped as a ToolError on the server, the low-level
                    # handler converts it to CallToolResult(isError=True),
                    # and _call_tool_as_task returns it as an immediate
                    # result. Detect that here and fall back to sync.
                    if _is_task_forbidden_result(result):
                        logger.info(
                            "Tool %s on %s returned task-forbidden as an "
                            "immediate error result; falling back to "
                            "synchronous call and caching the decision.",
                            sanitize_for_logging(tool_name),
                            sanitize_for_logging(server_name),
                        )
                        self._tool_task_forbidden.add((server_name, tool_name))
                        use_tasks = False
                else:
                    try:
                        await asyncio.wait_for(
                            tool_task.wait(),
                            timeout=task_timeout,
                        )
                        result = await tool_task.result()
                    except asyncio.TimeoutError:
                        # Exceeded threshold -- notify UI and keep waiting
                        if update_cb:
                            await update_cb({
                                "type": "tool_task_started",
                                "tool_call_id": meta.get("tool_call_id") if meta else None,
                                "tool_name": tool_name,
                                "server_name": server_name,
                            })

                        if update_cb:
                            async def _task_progress(status):
                                try:
                                    await update_cb({
                                        "type": "tool_task_progress",
                                        "tool_call_id": meta.get("tool_call_id") if meta else None,
                                        "status": getattr(status, 'state', 'running'),
                                        "progress": getattr(status, 'progress', None),
                                        "total": getattr(status, 'total', None),
                                        "message": getattr(status, 'message', None),
                                    })
                                except Exception:
                                    logger.debug("Task progress callback failed", exc_info=True)
                            tool_task.on_status_change(_task_progress)

                        try:
                            remaining = max(call_timeout - task_timeout, 1)
                            await tool_task.wait(timeout=remaining)
                            result = await tool_task.result()
                        except asyncio.CancelledError:
                            await tool_task.cancel()
                            raise
                        finally:
                            if update_cb:
                                try:
                                    await update_cb({
                                        "type": "tool_task_completed",
                                        "tool_call_id": meta.get("tool_call_id") if meta else None,
                                    })
                                except Exception as e:
                                    logger.debug("tool_task_completed update callback failed: %s", e)
                    except asyncio.CancelledError:
                        await tool_task.cancel()
                        raise

            if not use_tasks:
                await _ensure_current_run_may_act()
                result = await asyncio.wait_for(
                    active_client.call_tool(tool_name, arguments, **kwargs),
                    timeout=call_timeout,
                )

            logger.info(f"Successfully called {sanitize_for_logging(tool_name)} on {sanitize_for_logging(server_name)}")
            return result
        except asyncio.TimeoutError:
            error_msg = f"Tool call '{tool_name}' on server '{server_name}' timed out after {call_timeout}s"
            logger.error(error_msg)
            self._record_server_failure(server_name, error_msg)
            raise TimeoutError(error_msg)
        except Exception as e:
            logger.error(f"Error calling {tool_name} on {server_name}: {e}")
            raise

    async def get_prompt(
        self,
        server_name: str,
        prompt_name: str,
        arguments: Dict[str, Any] = None,
        *,
        user_email: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
        conversation_id: Optional[str] = None,
        compliance_level: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> Any:
        """Get a specific prompt from an MCP server.

        The request is authorized through the central MCP policy before any
        client is opened: the server must be configured/enabled, the user must
        satisfy its group ACL, the active classification must be declared by
        the server, and -- when ``model_name`` is supplied -- the user must be
        allowed to use that model. Prompt text is injected into model context,
        so an unauthorized server must never be able to supply it.

        Client selection mirrors ``call_tool``: servers that declare an
        ``auth_type`` of oauth/jwt/bearer/api_key/delegated route through
        ``_get_user_client`` so the request is sent under the user's stored
        token. Other HTTP servers fall through to the per-conversation plain
        HTTP client.
        """
        client = await self._authorized_client(
            server_name,
            McpOperation.PROMPT,
            user_email=user_email,
            conversation_id=conversation_id,
            compliance_level=compliance_level,
            model_name=model_name,
        )
        try:
            async with client:
                kwargs = {}
                if meta is not None:
                    kwargs["meta"] = meta
                if arguments:
                    result = await client.get_prompt(prompt_name, arguments, **kwargs)
                else:
                    result = await client.get_prompt(prompt_name, **kwargs)
                logger.info(f"Successfully retrieved prompt {prompt_name} from {server_name}")
                return result
        except Exception as e:
            logger.error(f"Error getting prompt {prompt_name} from {server_name}: {e}")
            raise

    async def list_resources(
        self,
        server_name: str,
        *,
        user_email: Optional[str] = None,
        conversation_id: Optional[str] = None,
        compliance_level: Optional[str] = None,
    ) -> Any:
        """List an MCP server's resources under the central policy.

        Resources can carry the same data as prompts and tools, so listing
        their metadata is authorized identically rather than being treated as
        harmless inventory.
        """
        client = await self._authorized_client(
            server_name,
            McpOperation.RESOURCE,
            user_email=user_email,
            conversation_id=conversation_id,
            compliance_level=compliance_level,
        )
        async with client:
            return await client.list_resources()

    async def read_resource(
        self,
        server_name: str,
        uri: Any,
        *,
        user_email: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
        conversation_id: Optional[str] = None,
        compliance_level: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> Any:
        """Read one MCP resource under the central policy.

        The gate runs before the client is opened, so an unauthorized caller
        cannot cause the server to read or return the resource at all.
        """
        client = await self._authorized_client(
            server_name,
            McpOperation.RESOURCE,
            user_email=user_email,
            conversation_id=conversation_id,
            compliance_level=compliance_level,
            model_name=model_name,
        )
        kwargs = {}
        if meta is not None:
            kwargs["meta"] = meta
        async with client:
            return await client.read_resource(uri, **kwargs)

    async def execute_tool(
        self,
        tool_call: ToolCall,
        context: Optional[Dict[str, Any]] = None
    ) -> ToolResult:
        """Execute a tool call."""
        logger.debug("ToolManager.execute_tool: tool=%s", tool_call.name)
        # Pre-#855 built-in names still arrive from saved conversations, stored
        # tool selections and non-UI clients; resolve them to the consolidated
        # ``atlas`` tools before dispatch.
        resolved_name = normalize_tool_name(tool_call.name)
        if is_deprecated_tool_alias(tool_call.name):
            # Still runs (#1141): agents, saved prompts and API clients written
            # against the old subagent tool names must not break. Logged so an
            # operator can see who still depends on a name before it is retired.
            logger.info(
                "Deprecated tool name %s called; running it as %s",
                sanitize_for_logging(tool_call.name),
                resolved_name,
            )
        # Handle canvas pseudo-tool
        if is_memory_tool(resolved_name):
            # Built-in memory. Every gate (deployment flag, the user's "Use
            # memory" switch, incognito, compliance level) is re-checked from
            # the trusted context inside, whatever route brought the name here.
            from atlas.modules.memory.memory_tool_executor import execute_memory_tool

            return await execute_memory_tool(
                tool_call, resolved_name, context, _client().config_manager.app_settings
            )
        if resolved_name == CANVAS_TOOL_NAME:
            # Canvas tool just returns the content - it's handled by frontend
            content = tool_call.arguments.get("content", "")
            return ToolResult(
                tool_call_id=tool_call.id,
                content=f"Canvas content displayed: {content[:100]}..." if len(content) > 100 else f"Canvas content displayed: {content}",
                success=True
            )
        if resolved_name in (SEARCH_TOOL_NAME, DISCOVER_TOOL_NAME):
            # Gate at execution, not only in the schema: omitting a disabled
            # tool from the schema stops the model being offered it, but a
            # replayed conversation or a non-UI client can still name it. The
            # sleep tool is gated the same way, one line below.
            app_settings = _client().config_manager.app_settings
            if not search_tools_enabled(app_settings):
                error_msg = (
                    f"Tool '{SEARCH_TOOL_NAME}' is disabled "
                    "(RAG or the built-in ATLAS RAG tools are turned off)"
                )
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=error_msg,
                    success=False,
                    error=error_msg,
                )
            return await self._execute_atlas_rag_tool(tool_call, context)
        if resolved_name in (GET_RUNS_TOOL_NAME, RESULT_TOOL_NAME):
            from atlas.application.chat.runs.launcher import execute_observation_tool

            app_settings = _client().config_manager.app_settings
            if not launch_tool_enabled(app_settings):
                error_msg = (
                    "Sub-conversation observation is disabled "
                    "(sub-conversations, chat history or agent mode are turned off)"
                )
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=error_msg,
                    success=False,
                    error=error_msg,
                )
            return await execute_observation_tool(tool_call, context, resolved_name)
        if resolved_name == DISCOVER_LAUNCH_OPTIONS_TOOL_NAME:
            from atlas.application.chat.runs.launcher import execute_launch_discovery_tool

            app_settings = _client().config_manager.app_settings
            if not launch_tool_enabled(app_settings):
                error_msg = (
                    f"Tool '{DISCOVER_LAUNCH_OPTIONS_TOOL_NAME}' is disabled "
                    "(sub-conversations, chat history or agent mode are turned off)"
                )
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=error_msg,
                    success=False,
                    error=error_msg,
                )
            return await execute_launch_discovery_tool(tool_call, context)
        if resolved_name == LAUNCH_TOOL_NAME:
            # Gated at execution as well as in the schema, like the other
            # built-ins: a saved conversation or a non-UI client can still name
            # a tool the deployment has since switched off.
            from atlas.application.chat.runs.launcher import execute_launch_tool

            app_settings = _client().config_manager.app_settings
            if not launch_tool_enabled(app_settings):
                error_msg = (
                    f"Tool '{LAUNCH_TOOL_NAME}' is disabled "
                    "(sub-conversations, chat history or agent mode are turned off)"
                )
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=error_msg,
                    success=False,
                    error=error_msg,
                )
            return await execute_launch_tool(tool_call, context)
        if resolved_name == FOLLOW_UP_TOOL_NAME:
            # Gated like atlas_launch_subagent: a follow-up starts a run, so it needs
            # exactly the ground a launch does.
            from atlas.application.chat.runs.follow_up import execute_follow_up_tool

            app_settings = _client().config_manager.app_settings
            if not launch_tool_enabled(app_settings):
                error_msg = (
                    f"Tool '{FOLLOW_UP_TOOL_NAME}' is disabled "
                    "(sub-conversations, chat history or agent mode are turned off)"
                )
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=error_msg,
                    success=False,
                    error=error_msg,
                )
            return await execute_follow_up_tool(tool_call, context)
        if resolved_name == ATLAS_SLEEP_TOOL_NAME:
            app_settings = _client().config_manager.app_settings
            if not sleep_tool_enabled(app_settings):
                error_msg = f"Tool '{ATLAS_SLEEP_TOOL_NAME}' is disabled (AGENT_SLEEP_MAX_SECONDS=0)"
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=error_msg,
                    success=False,
                    error=error_msg,
                )
            return await execute_sleep_tool(
                tool_call,
                get_max_sleep_seconds(app_settings),
                context,
                max_turn_seconds=get_max_turn_sleep_seconds(app_settings),
            )

        # Use the tool index to get server and tool name (avoids parsing issues with dashes/underscores)
        if not hasattr(self, "_tool_index") or not getattr(self, "_tool_index"):
            self._tool_index = _build_tool_index(self.available_tools)

        # Look up the tool in our index
        tool_entry = self._tool_index.get(tool_call.name)
        if not tool_entry:
            return ToolResult(
                tool_call_id=tool_call.id,
                content=f"Tool not found: {tool_call.name}",
                success=False,
                error=f"Tool not found: {tool_call.name}"
            )

        server_name = tool_entry['server']
        actual_tool_name = tool_entry['tool'].name if tool_entry['tool'] else tool_call.name

        # Fail-closed authorization at the single execution choke point. This
        # closes the agent-mode ACL bypass (where selected_tools reach the loop
        # without request-time filtering) and blocks hallucinated or prompt-
        # injected tool names from executing against group-restricted servers.
        # The same central policy also covers prompt/resource access, so the
        # order and the failure mode cannot drift between MCP capabilities.
        user_email = self._is_user_present(context)
        active_level = context.get("compliance_level") if isinstance(context, dict) else None
        decision = await self._authorize_mcp_operation(
            server_name,
            McpOperation.TOOL,
            user_email=user_email,
            compliance_level=active_level,
        )
        if not decision.allowed:
            if decision.denial is McpDenialKind.CLASSIFICATION:
                # The user reads this level name, so show the configured
                # friendly label (issue #1117); authorization itself compared
                # canonical names and is untouched. A broken lookup must not
                # turn the denial into an exception: fall back to the raw
                # level like the fail-closed check above does.
                try:
                    from atlas.core.compliance import get_compliance_manager

                    level_label = (
                        get_compliance_manager().get_display_name(active_level)
                        or active_level
                    )
                except Exception:
                    level_label = active_level
                error_msg = (
                    f"Tool '{tool_call.name}' is not approved for {level_label} data"
                )
            else:
                error_msg = f"Tool '{tool_call.name}' is not authorized for this user"
            logger.warning(
                "Denied execution of tool '%s' on server '%s' for user '%s': %s",
                sanitize_for_logging(tool_call.name),
                sanitize_for_logging(server_name),
                sanitize_for_logging(user_email or "<anonymous>"),
                sanitize_for_logging(decision.reason),
            )
            return ToolResult(
                tool_call_id=tool_call.id,
                content=error_msg,
                success=False,
                error=error_msg,
            )

        try:
            update_cb = None
            conversation_id = None
            if isinstance(context, dict):
                update_cb = context.get("update_callback")
                conversation_id = context.get("conversation_id")

            if update_cb is None:
                logger.warning(
                    f"Executing tool '{tool_call.name}' without update_callback - "
                    f"elicitation will not work. Context type: {type(context)}"
                )
            else:
                logger.debug(f"Executing tool '{tool_call.name}' with update_callback present")

            async def _tool_log_callback(
                log_server_name: str,
                level: str,
                message: str,
                extra: Dict[str, Any],
            ) -> None:
                if update_cb is None:
                    return
                try:
                    # Deferred import to avoid cycles
                    from atlas.application.chat.utilities.event_notifier import notify_tool_log
                    await notify_tool_log(
                        server_name=log_server_name,
                        tool_name=tool_call.name,
                        tool_call_id=tool_call.id,
                        level=level,
                        message=sanitize_for_logging(message),
                        extra=extra,
                        update_callback=update_cb,
                    )
                except Exception:
                    logger.debug("Tool log forwarding failed", exc_info=True)

            # Build a progress handler that forwards to UI if provided via context
            async def _progress_handler(progress: float, total: Optional[float], message: Optional[str]) -> None:
                try:
                    if update_cb is not None:
                        # Deferred import to avoid cycles
                        from atlas.application.chat.utilities.event_notifier import notify_tool_progress
                        await notify_tool_progress(
                            tool_call_id=tool_call.id,
                            tool_name=tool_call.name,
                            progress=progress,
                            total=total,
                            message=message,
                            update_callback=update_cb,
                        )
                except Exception:
                    logger.debug("Progress handler forwarding failed", exc_info=True)

            # Fencing (#1128), at the dispatch boundary: authorization above
            # awaited, and the run's lease may have lapsed meanwhile. Raises
            # CancelledError for a run this replica no longer owns.
            from atlas.application.chat.runs.leases import ensure_current_run_may_act

            await ensure_current_run_may_act()
            if update_cb is not None:
                async with self._use_log_callback(_tool_log_callback):
                    async with self._use_elicitation_context(server_name, tool_call, update_cb, user_email or ""):
                        raw_result = await self.call_tool(
                            server_name,
                            actual_tool_name,
                            tool_call.arguments,
                            progress_handler=_progress_handler,
                            user_email=user_email,
                            meta={"tool_call_id": tool_call.id},
                            conversation_id=conversation_id,
                            update_cb=update_cb,
                        )
            else:
                async with self._use_elicitation_context(server_name, tool_call, update_cb, user_email or ""):
                    raw_result = await self.call_tool(
                        server_name,
                        actual_tool_name,
                        tool_call.arguments,
                        progress_handler=_progress_handler,
                        user_email=user_email,
                        meta={"tool_call_id": tool_call.id},
                        conversation_id=conversation_id,
                        update_cb=update_cb,
                    )
            normalized_content = self._normalize_mcp_tool_result(raw_result)
            content_str = json.dumps(normalized_content, ensure_ascii=False, default=str)

            artifacts, display_config, meta_data = self._extract_v2_components(raw_result, tool_call.name)

            log_metric("tool_call", user_email, tool_name=actual_tool_name)

            return ToolResult(
                tool_call_id=tool_call.id,
                content=content_str,
                success=True,
                artifacts=artifacts,
                display_config=display_config,
                meta_data=meta_data
            )
        except AuthenticationRequiredException as auth_err:
            # Raised when the user holds no credential at all, and after the
            # 401 refresh-and-retry is exhausted (call_tool). Forward it so
            # tool_executor emits the auth_required UI event and a friendly
            # result instead of embedding a raw transport error/URL.
            logger.info(
                "Tool '%s' on server '%s' requires (re-)authorization: %s",
                sanitize_for_logging(tool_call.name),
                sanitize_for_logging(server_name),
                sanitize_for_logging(auth_err.message),
            )
            log_metric("tool_error", user_email, tool_name=actual_tool_name)
            raise
        except OIDCSessionStoreUnavailable:
            # The shared sign-in store is down: a temporary condition, not a
            # missing or revoked credential, so no auth_required prompt.
            logger.warning(
                "Tool '%s' on server '%s' deferred: the sign-in store is unavailable",
                sanitize_for_logging(tool_call.name),
                sanitize_for_logging(server_name),
            )
            log_metric("tool_error", user_email, tool_name=actual_tool_name)
            message = (
                f"Server '{server_name}' is temporarily unavailable: sign-in could not"
                " be checked. Please retry."
            )
            return ToolResult(
                tool_call_id=tool_call.id,
                content=message,
                success=False,
                error=message,
            )
        except Exception as e:
            logger.error(f"Error executing tool {tool_call.name}: {e}")

            # If the server terminated its session, evict the cached session so
            # the next call transparently opens a fresh one instead of reusing
            # the dead session and failing again.
            if _is_session_terminated_error(e) and conversation_id:
                logger.warning(
                    "Session terminated for server=%s conversation=%s — evicting dead session",
                    server_name,
                    conversation_id,
                )
                try:
                    await self._session_manager.release(
                        conversation_id, server_name, user_email=user_email
                    )
                except Exception as release_exc:
                    logger.warning(
                        "Failed to release dead session for server=%s conversation=%s: %s",
                        server_name,
                        conversation_id,
                        release_exc,
                    )

            log_metric("tool_error", user_email, tool_name=actual_tool_name)

            return ToolResult(
                tool_call_id=tool_call.id,
                content=f"Error executing tool: {str(e)}",
                success=False,
                error=str(e)
            )

    async def execute_tool_calls(
        self,
        tool_calls: List[ToolCall],
        context: Optional[Dict[str, Any]] = None
    ) -> List[ToolResult]:
        """Execute multiple tool calls.

        ``AuthenticationRequiredException`` (raised after an exhausted 401
        retry) is converted to a failed ``ToolResult`` here so the documented
        ``List[ToolResult]`` contract holds for batch callers; the single-call
        ``execute_tool`` path still raises so tool_executor can emit the
        auth_required UI event.
        """
        results = []
        for tool_call in tool_calls:
            try:
                result = await self.execute_tool(tool_call, context)
            except AuthenticationRequiredException as auth_err:
                result = ToolResult(
                    tool_call_id=tool_call.id,
                    content=f"Authentication required: {auth_err.message}",
                    success=False,
                    error=auth_err.message,
                    meta_data={
                        "auth_required": True,
                        "server_name": auth_err.server_name,
                        "auth_type": auth_err.auth_type,
                        "oauth_start_url": auth_err.oauth_start_url,
                    },
                )
            results.append(result)
        return results

    async def _execute_atlas_rag_tool(
        self,
        tool_call: ToolCall,
        context: Optional[Dict[str, Any]] = None,
    ) -> ToolResult:
        """Execute Atlas RAG pseudo-tools exposed to agent mode."""
        from atlas.infrastructure.app_factory import app_factory

        args = tool_call.arguments if isinstance(tool_call.arguments, dict) else {}
        # Never trust a model-supplied identity. The authenticated user must come
        # from the server-side execution context only; strip any _atlas_user the
        # model may have set so it cannot reach an authorization decision, and
        # fail closed if the trusted context has no user.
        args.pop("_atlas_user", None)
        user_email = None
        # ``None`` means "no selection was made for this turn"; ``[]`` means "an
        # explicit selection of nothing" (e.g. a UserPromptSubmit hook narrowed the
        # sources away). Collapsing the two would let a narrow-to-nothing decision
        # fall through to the every-authorized-source default below.
        selected_data_sources: Optional[List[str]] = None
        compliance_level = None
        citation_register: Optional[CitationRegister] = None
        if isinstance(context, dict):
            user_email = context.get("user_email")
            _ctx_sources = context.get("selected_data_sources")
            selected_data_sources = list(_ctx_sources) if isinstance(_ctx_sources, list) else None
            compliance_level = context.get("compliance_level")
            # Mutable, one per turn (issue #874), forwarded by tool_executor the
            # same way as the sleep tool's budget. Absent for a direct call or a
            # test, in which case references come back unnumbered.
            _register = context.get(CITATION_REGISTER_KEY)
            if isinstance(_register, CitationRegister):
                citation_register = _register

        if not user_email:
            return ToolResult(
                tool_call_id=tool_call.id,
                content="Atlas RAG tool requires an authenticated user context.",
                success=False,
                error="Missing user context",
            )

        try:
            unified_rag = app_factory.get_unified_rag_service()
            rag_mcp = app_factory.get_rag_mcp_service()

            # The authorization allow-list is the user's discoverable set, which
            # is bounded by TWO server-side boundaries, both keyed on the
            # authenticated ``user_email`` and neither settable by the model:
            #   1. group membership, and
            #   2. the compliance level, when the compliance feature is enabled.
            # ``compliance_level`` comes from the trusted execution context (the
            # user's active level, validated in the service layer), NOT from tool
            # arguments -- so the model cannot widen its reach or mix sources
            # across compliance levels. Discovery applies the compliance filter,
            # and the query gate below only permits sources in this set, so a
            # model- or client-supplied ``data_sources`` list cannot cross it.
            # HTTP sources come from ``unified_rag`` and MCP sources from
            # ``rag_mcp``; each must be queried through the matching service, so
            # track each source's origin.
            http_servers: List[Dict[str, Any]] = []
            mcp_servers: List[Dict[str, Any]] = []
            if unified_rag:
                http_servers = await unified_rag.discover_data_sources(
                    user_email, user_compliance_level=compliance_level
                )
            if rag_mcp:
                mcp_servers = await rag_mcp.discover_servers(
                    user_email, user_compliance_level=compliance_level
                )

            def _flatten(servers: List[Dict[str, Any]]) -> List[str]:
                out: List[str] = []
                for server in servers:
                    server_name = server.get("server", "")
                    for source in server.get("sources", []):
                        source_id = source.get("id", "")
                        if server_name and source_id:
                            out.append(f"{server_name}:{source_id}")
                return out

            http_sources = _flatten(http_servers)
            mcp_sources = _flatten(mcp_servers)
            source_origin: Dict[str, str] = {}
            for s in http_sources:
                source_origin.setdefault(s, "http")
            for s in mcp_sources:
                source_origin.setdefault(s, "mcp")

            rag_servers = http_servers + mcp_servers
            # Preserve discovery order while de-duping
            deduped_sources = list(dict.fromkeys(http_sources + mcp_sources))

            if normalize_tool_name(tool_call.name) == DISCOVER_TOOL_NAME:
                payload = {
                    "results": {
                        "sources": deduped_sources,
                        "rag_servers": rag_servers,
                    }
                }
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=json.dumps(payload, ensure_ascii=False),
                    success=True,
                )

            query = args.get("query")
            if not isinstance(query, str) or not query.strip():
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=f"{SEARCH_TOOL_NAME} requires a non-empty 'query' string.",
                    success=False,
                    error="Missing query",
                )

            # ``atlas_search`` takes exactly one argument (#855): the sources it
            # reads are the user's UI selection, never model input. Legacy
            # ``atlas_rag_query`` calls keep their richer arguments.
            is_consolidated_search = tool_call.name != _ATLAS_RAG_QUERY_TOOL

            # Tool-shaped RAG asks for evidence by default: the model called a
            # tool and should reason over what comes back, not hand the user a
            # backend-written answer. Only v2 sources honour this -- v1 always
            # synthesizes -- and an unrecognized value falls back to "raw"
            # rather than failing the call, since ``mode`` is model-supplied.
            requested_mode = None if is_consolidated_search else args.get("mode")
            mode = requested_mode if requested_mode in RAG_MODES else RAG_MODE_RAW

            # ``max_results`` and ``depth`` tune retrieval only -- how many
            # passages come back and how hard the backend looks for them. They
            # cannot name or widen a source, so unlike ``data_sources`` they are
            # safe to take from the model. ``search_kwargs_for`` coerces and
            # clamps both, so a nonsense value degrades to the source default
            # instead of reaching the backend. v1 sources have no
            # ``search_kwargs`` on the wire and ignore them.
            search_kwargs = search_kwargs_for(
                depth=args.get("depth"),
                max_results=args.get("max_results"),
            )

            requested_sources = None if is_consolidated_search else args.get("data_sources")
            if isinstance(requested_sources, list):
                sources = [s for s in requested_sources if isinstance(s, str) and ":" in s]
            else:
                sources = []
            if not sources:
                if selected_data_sources is None:
                    # No selection at all for this turn: default to everything the
                    # user is authorized for.
                    sources = deduped_sources
                else:
                    # An explicit selection is a ceiling, not a hint. An empty list
                    # means "no sources" -- widening it back to every authorized
                    # source would undo a hook that narrowed the turn to nothing.
                    sources = [s for s in selected_data_sources if isinstance(s, str) and ":" in s]

            # Authorization gate: only query sources in the user's discovered
            # (group/compliance-authorized) set. ``data_sources`` may be filled
            # by the model or a crafted client, and ``selected_data_sources``
            # arrives from the request context, so neither can be trusted to
            # name a source the user is actually allowed to read. ``query_rag``
            # itself only checks that a source is *configured*, not that this
            # user is authorized for it, so without this intersection a caller
            # could bypass the UI-filtered list by naming a configured source
            # directly. ``deduped_sources`` is the authoritative allow-list.
            authorized = set(deduped_sources)
            ignored_sources = sorted(s for s in sources if s not in authorized)
            if ignored_sources:
                logger.warning(
                    "atlas search: ignoring %d requested source(s) outside the "
                    "user's authorized set for user %s",
                    len(ignored_sources),
                    sanitize_for_logging(user_email),
                )
            sources = [s for s in sources if s in authorized]

            if not sources:
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content="No authorized RAG data sources are available for this query.",
                    success=False,
                    error="No authorized RAG data sources",
                )

            messages = [{"role": "user", "content": query}]

            # Group by server AND by origin so each source is queried through the
            # service that can actually resolve it: HTTP sources via unified_rag,
            # MCP sources via rag_mcp.synthesize. Without this split, MCP sources
            # (which live in rag_mcp_config, not rag_sources_config) pass the auth
            # gate but fail unified_rag.query_rag with "RAG source not found".
            def _group_sources(srcs: List[str]) -> Tuple[Dict[str, List[str]], Dict[str, List[str]]]:
                http_groups: Dict[str, List[str]] = {}
                mcp_groups: Dict[str, List[str]] = {}
                for source in srcs:
                    server_name = source.split(":", 1)[0]
                    if source_origin.get(source) == "mcp":
                        mcp_groups.setdefault(server_name, []).append(source)
                    else:
                        http_groups.setdefault(server_name, []).append(source)
                return http_groups, mcp_groups

            async def _query_http(group: List[str]) -> Dict[str, Any]:
                if not unified_rag:
                    raise RuntimeError("Unified RAG service is not configured")
                if len(group) == 1:
                    resp = await unified_rag.query_rag(
                        user_email,
                        group[0],
                        messages,
                        query=query,
                        mode=mode,
                        search_kwargs=search_kwargs,
                        _skip_hooks=True,
                    )
                else:
                    resp = await unified_rag.query_rag_batch(
                        user_email,
                        group,
                        messages,
                        query=query,
                        mode=mode,
                        search_kwargs=search_kwargs,
                        _skip_hooks=True,
                    )
                # A single-source group is scoped to that source. A batch spans
                # several corpora on one server, so each document is scoped to
                # its own ``source`` instead -- see _register_documents.
                references, renumbering = _tool_references(
                    resp,
                    citation_register,
                    group[0] if group else None,
                    batched=len(group) > 1,
                )
                payload: Dict[str, Any] = {
                    "data_sources": group,
                    "content": _number_passages(resp.content, references, renumbering),
                    "is_completion": bool(resp.is_completion),
                }
                if references:
                    payload["references"] = references
                return payload

            async def _query_mcp(group: List[str]) -> Dict[str, Any]:
                if not rag_mcp:
                    raise RuntimeError("RAG MCP service is not configured")
                mcp_response = await rag_mcp.synthesize(
                    username=user_email, query=query, sources=group
                )
                results = mcp_response.get("results", {}) if isinstance(mcp_response, dict) else {}
                # MCP-backed sources returned no document identity at all until
                # #874, which made every answer drawn from them uncitable.
                # ``synthesize`` collects each server's ``results.citations``
                # (see rag_mcp_service), whose shape is server-defined -- the
                # bundled corporate_cars server returns ``resourceId``/``snippet``
                # and nothing resembling a filename. So the label is taken from
                # whichever field the server did fill, rather than assuming the
                # ``DocumentMetadata`` names that only HTTP sources speak.
                references: List[Dict[str, Any]] = []
                if citation_register is not None:
                    for cit in (results.get("citations") or [])[:_MAX_TOOL_REFERENCES]:
                        if not isinstance(cit, dict):
                            continue
                        label = next(
                            (
                                cit[field]
                                for field in ("title", "filename", "name", "label", "source", "resourceId")
                                if cit.get(field) and isinstance(cit[field], str)
                            ),
                            None,
                        )
                        number = citation_register.register(
                            # ``synthesize`` stamps each citation with the server
                            # it came from; fall back to the group when it did not.
                            cit.get("server") or (group[0] if group else None),
                            {
                                "document_ref": cit.get("document_ref"),
                                "filename": label,
                                "citation": cit.get("citation"),
                                "url": cit.get("url"),
                                "snippets": [cit["snippet"]] if isinstance(cit.get("snippet"), str) else [],
                            },
                        )
                        if number is None:
                            continue
                        # Echo the *registered* entry, not the raw citation: the
                        # label was resolved across several possible fields above
                        # and re-reading ``filename`` off the server's dict would
                        # usually find nothing.
                        entry = citation_register.entry(number) or {}
                        reference = {"n": number}
                        for field in ("filename", "url", "citation"):
                            if entry.get(field):
                                reference[field] = entry[field]
                        references.append(reference)
                payload: Dict[str, Any] = {
                    "data_sources": group,
                    "content": _number_passages(results.get("answer", ""), references),
                    "is_completion": False,
                }
                if references:
                    payload["references"] = references
                return payload

            # RagCall hook (GH #713): fires once for the whole agentic atlas_rag_query
            # call (covering both HTTP and MCP sources). HTTP sources skip the
            # per-source hooks inside unified_rag (_skip_hooks=True) to avoid
            # double-firing. A hook may rewrite the query or narrow sources; it
            # can never widen (only entries from the authorized set survive).
            rag_mgr = get_hook_manager()
            _rag_blocked: Optional[str] = None
            if rag_mgr is not None and rag_mgr.has_hooks(HookEvent.RAG_CALL):
                rag_call = await rag_mgr.run_event(
                    HookEvent.RAG_CALL,
                    {"query": query, "qualified_data_sources": list(sources), "username": user_email},
                    session_context={
                        "user_email": user_email,
                        "compliance_level": compliance_level,
                        "session_id": context.get("session_id") if isinstance(context, dict) else None,
                    },
                    matcher_value=",".join(sources),
                )
                if rag_call.verdict == "deny":
                    _rag_blocked = rag_call.reason or "RAG query blocked by policy hook"
                elif rag_call.modified:
                    new_q = rag_call.payload.get("query")
                    if isinstance(new_q, str) and new_q and new_q != query:
                        query = new_q
                        messages = [{"role": "user", "content": query}]
                    new_sources = rag_call.payload.get("qualified_data_sources")
                    if isinstance(new_sources, list):
                        allowed = set(sources)
                        narrowed = [s for s in new_sources if s in allowed]
                        if not narrowed:
                            _rag_blocked = rag_call.payload.get("reason") or "RAG query narrowed to no sources by hook"
                        else:
                            sources = narrowed

            if _rag_blocked is not None:
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=f"RAG query blocked by policy hook: {_rag_blocked}",
                    success=False,
                    error=_rag_blocked,
                )

            # Build the query coroutines only once the RagCall hook has settled the
            # source set. Constructing them earlier means the deny and narrow paths
            # discard un-awaited coroutines (a RuntimeWarning on every retrieval)
            # and force the grouping block to be duplicated for the narrowed set.
            # Run per-server queries concurrently; isolate failures so one backend
            # error does not discard every other source's answer.
            http_groups, mcp_groups = _group_sources(sources)
            group_lists = list(http_groups.values()) + list(mcp_groups.values())
            coros = [_query_http(g) for g in http_groups.values()]
            coros += [_query_mcp(g) for g in mcp_groups.values()]

            settled = await asyncio.gather(*coros, return_exceptions=True)

            answers: List[Dict[str, Any]] = []
            errors: List[Dict[str, Any]] = []
            for group_sources, outcome in zip(group_lists, settled):
                if isinstance(outcome, Exception):
                    logger.error(
                        "atlas_rag_query: source group %s failed: %s",
                        sanitize_for_logging(", ".join(group_sources)),
                        outcome,
                        exc_info=True,
                    )
                    errors.append({"data_sources": group_sources, "error": str(outcome)})
                else:
                    answers.append(outcome)

            # RagResponse hook (GH #713): redact/replace the combined answer before
            # it is returned to the model. The agentic path reduces per-source
            # RAGResponse objects to {data_sources, content} dicts (metadata is
            # dropped), so the hook operates on the combined content. Observability
            # default fail-open; deny yields an empty combined answer.
            if rag_mgr is not None and rag_mgr.has_hooks(HookEvent.RAG_RESPONSE):
                combined_answer = "\n\n".join(
                    a["content"] for a in answers if a.get("content")
                )
                rag_resp = await rag_mgr.run_event(
                    HookEvent.RAG_RESPONSE,
                    {
                        "query": query,
                        "qualified_data_sources": list(sources),
                        "username": user_email,
                        "content": combined_answer,
                        "answers": answers,
                    },
                    session_context={
                        "user_email": user_email,
                        "compliance_level": compliance_level,
                        "session_id": context.get("session_id") if isinstance(context, dict) else None,
                    },
                    matcher_value=",".join(sources),
                )
                if rag_resp.verdict == "deny":
                    answers = []
                elif rag_resp.modified:
                    new_combined = rag_resp.payload.get("content")
                    if isinstance(new_combined, str):
                        # Replace the combined answer by collapsing to a single answer entry.
                        answers = [{"data_sources": sources, "content": new_combined, "is_completion": False}] if new_combined else []

            results_payload: Dict[str, Any] = {
                "query": query,
                "answers": answers,
                "combined_answer": "\n\n".join(
                    answer["content"] for answer in answers if answer.get("content")
                ),
            }
            # Surface partial coverage so the model does not summarize a silently
            # narrowed corpus as complete.
            if ignored_sources:
                results_payload["ignored_sources"] = ignored_sources
            if errors:
                results_payload["errors"] = errors

            payload = {"results": results_payload}
            succeeded = bool(answers)
            return ToolResult(
                tool_call_id=tool_call.id,
                content=json.dumps(payload, ensure_ascii=False),
                success=succeeded,
                error=None if succeeded else "All RAG source queries failed",
            )
        except Exception as e:
            logger.error("Error executing %s: %s", tool_call.name, e, exc_info=True)
            return ToolResult(
                tool_call_id=tool_call.id,
                content=f"Error executing tool: {str(e)}",
                success=False,
                error=str(e),
            )
