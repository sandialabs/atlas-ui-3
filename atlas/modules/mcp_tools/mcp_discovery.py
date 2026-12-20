"""Tool/prompt discovery and inventory queries for MCPToolManager.

Per-server discovery plus the read-only
inventory accessors that translate discovered tools/prompts into OpenAI-style
schemas and the lazily-built tool index. config_manager is referenced via the
client module to preserve test patch targets.
"""
import asyncio
import logging
from typing import Any, Dict, List, Optional

from fastmcp import Client
from pydantic import ValidationError

from atlas.core.log_sanitizer import sanitize_for_logging
from atlas.core.metrics_logger import log_metric
from atlas.core.oidc.mcp_delegation import is_delegated_server

from .atlas_server import (
    ATLAS_SERVER_NAME,
    ATLAS_TOOL_NAMES,
    LEGACY_SERVER_NAMES,
    atlas_tool_schemas,
    is_atlas_tool,
    launch_tool_enabled,
    normalize_tool_name,
    search_tools_enabled,
)
from .mcp_connect_timeout import connected_client
from .mcp_errors import _is_unauthorized_error
from .sleep_tool import sleep_tool_enabled

logger = logging.getLogger(__name__)

# Passed as ``user_email`` by the internal callers that resolve a tool the
# request has already been authorized to run (execution, telemetry), where
# there is no user to scope against and omitting one must not be read as
# "unknown". An actual ``None`` means the user could not be established, and
# every user_scoped catalogue is withheld -- the same way ``build_mcp_data``
# fails closed, since both feed the model's context.
#
# Deliberately not a string: ``user_email`` is header-derived, and a sentinel
# sharing its value space would let any path that can influence that string
# turn off every scoping check. This is compared by identity.
class _Unscoped:
    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "UNSCOPED"


UNSCOPED = _Unscoped()

_ATLAS_RAG_DISCOVER_TOOL = "atlas_rag_discover_data_sources"
_ATLAS_RAG_QUERY_TOOL = "atlas_rag_query"
# NOTE: these schemas are deliberately model-facing only. User identity and the
# compliance level are NOT model inputs — they must never appear here. The
# authenticated user is taken from the server-side execution context, and the
# authorization allow-list is always the user's full group-authorized set
# (discovery is run with no client-supplied compliance level), so a model
# cannot spoof identity or widen its own access via tool arguments.
_ATLAS_RAG_TOOL_SCHEMAS = {
    _ATLAS_RAG_DISCOVER_TOOL: {
        "type": "function",
        "function": {
            "name": _ATLAS_RAG_DISCOVER_TOOL,
            "description": (
                "Discover RAG data sources available to the current user. "
                "Returns server-qualified source IDs in the format server:source_id. "
                "Takes no arguments; the authenticated user is supplied by ATLAS."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    _ATLAS_RAG_QUERY_TOOL: {
        "type": "function",
        "function": {
            "name": _ATLAS_RAG_QUERY_TOOL,
            "description": (
                "Query selected RAG data sources and return retrieved/synthesized results. "
                "If data_sources is omitted, uses the currently selected UI RAG sources, "
                "falling back to all sources the user can access if none are selected. "
                "Sources outside the user's authorized set are ignored."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "User query to run against RAG."},
                    "data_sources": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional server-qualified sources (server:source_id).",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["raw", "synthesized"],
                        "description": (
                            "Optional. 'raw' (default) returns retrieved passages to "
                            "reason over; 'synthesized' returns an answer written by "
                            "the RAG backend. Sources on the v1 API always synthesize."
                        ),
                    },
                },
                "required": ["query"],
            },
        },
    },
}


def _client():
    """Lazily import the client module to avoid a module-level import cycle.

    The patched globals (``config_manager`` / ``Client`` /
    ``StreamableHttpTransport``) live on the client module; resolving them at
    call time keeps ``@patch('atlas.modules.mcp_tools.client.<name>')`` working
    regardless of which module the calling method now lives in.
    """
    from atlas.modules.mcp_tools import client
    return client



def _atlas_tool_flags() -> tuple:
    """(sleep_enabled, search_enabled, launch_enabled) for the built-in ``atlas`` server.

    Read defensively: discovery runs in contexts (tests, CLI) where the config
    manager may not be wired up, and a missing setting must not take the whole
    schema build down with it.
    """
    try:
        settings = _client().config_manager.app_settings
    except Exception:
        logger.warning("Could not read app settings; omitting gated atlas tools")
        return False, False, False
    try:
        sleep_enabled = sleep_tool_enabled(settings)
    except Exception:
        sleep_enabled = False
    search_enabled = search_tools_enabled(settings)
    launch_enabled = launch_tool_enabled(settings)
    return sleep_enabled, search_enabled, launch_enabled


def _build_tool_index(available_tools) -> Dict[str, Dict[str, Any]]:
    """Full tool name -> {server, tool} for every discovered and built-in tool.

    The built-in ``atlas`` tools have no MCP tool object behind them, so they
    map to ``tool: None`` and are dispatched by name at execution time.
    """
    index: Dict[str, Dict[str, Any]] = {
        name: {'server': ATLAS_SERVER_NAME, 'tool': None} for name in ATLAS_TOOL_NAMES
    }
    for server_name, server_data in (available_tools or {}).items():
        if server_name == ATLAS_SERVER_NAME or server_name in LEGACY_SERVER_NAMES:
            continue
        for tool in server_data.get('tools', []) or []:
            index[f"{server_name}_{tool.name}"] = {'server': server_name, 'tool': tool}
    return index


def _input_schema_problem(schema: Any) -> Optional[str]:
    """Why this inputSchema cannot describe an object of arguments, or None.

    Only the top level is checked, and a key that is absent or null is not
    judged: this catches a schema that cannot be an object schema, not every
    schema a provider might reject.
    """
    if not schema or not isinstance(schema, dict):
        # The SDK's Tool model only ever carries a dict here.
        return None
    declared, properties, required = (schema.get(key) for key in ("type", "properties", "required"))
    if declared not in (None, "object") and not (isinstance(declared, list) and "object" in declared):
        shown = repr(declared)
        return f"inputSchema type is {shown if len(shown) <= 80 else shown[:77] + '...'}, not 'object'"
    if properties is not None and not isinstance(properties, dict):
        return "inputSchema properties is not an object"
    if required is not None and not (
        isinstance(required, list) and all(isinstance(name, str) for name in required)
    ):
        return "inputSchema required is not a list of names"
    return None


class ToolListingRefused(Exception):
    """The MCP SDK refused a server's tools/list result.

    Raised only by list_server_tools, so a validation error from the handshake
    (a schema-invalid initialize result, for example) is never read as a
    refused tool listing.
    """

    def __init__(self, validation_error: ValidationError):
        super().__init__(str(validation_error))
        self.validation_error = validation_error


async def list_server_tools(client: Any) -> List[Any]:
    """client.list_tools(), raising ToolListingRefused when the SDK refuses the list.

    MCP Python SDK 2.x checks every inbound result against the protocol
    schema. Only a validation error raised by this call means the tool list
    itself was refused; the handshake runs before it and keeps its own errors.
    """
    try:
        return await client.list_tools()
    except ValidationError as exc:
        raise ToolListingRefused(exc) from exc


def rejected_tool_listing(exc: BaseException) -> Optional[Dict[int, List[str]]]:
    """The tools that made the MCP SDK refuse a tools/list result, by position.

    MCP Python SDK 2.x checks every inbound result against the protocol schema
    and raises for the whole listing when one tool is invalid, for example an
    inputSchema whose type is not "object". The server's valid tools are lost
    with it (modelcontextprotocol/python-sdk#4149), so usable_tools never sees
    the listing. Maps each refused tool's position (counted from 0) to the
    fields the SDK named, such as "inputSchema.type". Returns None for any
    other error, including a listing refused for a reason no tool is named in.

    Only a ToolListingRefused from list_server_tools is read. The match is on
    the shape of each error location, ("tools", <position>, <field>...), not
    on the pydantic model title, which is not a stable SDK contract.
    """
    if not isinstance(exc, ToolListingRefused):
        return None
    refused: Dict[int, List[str]] = {}
    for error in exc.validation_error.errors():
        loc = error.get("loc") or ()
        if len(loc) >= 2 and loc[0] == "tools" and isinstance(loc[1], int):
            field = ".".join(str(part) for part in loc[2:]) or "the tool itself"
            fields = refused.setdefault(loc[1], [])
            if field not in fields:
                fields.append(field)
    return dict(sorted(refused.items())) or None


def describe_rejected_tool_listing(refused: Dict[int, List[str]]) -> str:
    """One line for logs and server status: why the server has no tools."""
    shown = "; ".join(
        f"{position} ({', '.join(fields)})" for position, fields in refused.items()
    )
    return sanitize_for_logging(
        "the MCP SDK refused the server's whole tool list because of these tools, "
        f"by position in the list counted from 0: {shown}. Some SDK versions stop at "
        "the first invalid tool, so more may follow. None of this server's "
        "tools are available until those fields are fixed on the server and it is "
        "refreshed (modelcontextprotocol/python-sdk#4149)"
    )


def tool_listing_rejection_reason(server_name: str, exc: BaseException) -> Optional[str]:
    """Why list_server_tools raised, when the MCP SDK refused the listing itself.

    Returns None for any other error, so the caller keeps its own diagnosis.
    For a refused listing it returns one line for the caller to log: the
    refused tools from describe_rejected_tool_listing, or, when the error names
    no tool position (a listing shape this code does not map, for example
    after an SDK change), a line saying so. An unmapped refusal also writes the
    mcp_tool_listing_unmapped_validation_error metric. Callers run once per
    discovery attempt, so the metric counts refused attempts (per user, on the
    per-user path), not servers.
    """
    if not isinstance(exc, ToolListingRefused):
        return None
    refused = rejected_tool_listing(exc)
    if refused is not None:
        return describe_rejected_tool_listing(refused)
    error_count = exc.validation_error.error_count()
    log_metric(
        "mcp_tool_listing_unmapped_validation_error",
        server=server_name,
        error_count=error_count,
    )
    return sanitize_for_logging(
        "the MCP SDK refused the server's tool list with a validation error that "
        f"names no tool position ({error_count} error(s)): {exc.validation_error}"
    )


def usable_tools(server_name: str, tools) -> List[Any]:
    """The tools of a server whose inputSchema can be sent as function parameters.

    A provider that validates function schemas rejects the whole request
    when one function's parameters are not an object schema, so a single such
    tool fails every turn that selects it, along with the tools selected
    beside it (issue #727).
    """
    usable = []
    for tool in tools or []:
        # MCP SDK v2 names the field input_schema. The camelCase spelling only
        # resolves through FastMCP's deprecated bridge, and with the bridge off
        # (or removed) a getattr default would pass every tool unchecked.
        problem = _input_schema_problem(getattr(tool, "input_schema", None))
        if problem is None:
            usable.append(tool)
            continue
        logger.warning(
            "Skipping tool '%s' from MCP server '%s': %s. The tool is left out of the "
            "inventory until the server advertises a usable schema for it.",
            sanitize_for_logging(str(getattr(tool, "name", ""))),
            sanitize_for_logging(server_name),
            sanitize_for_logging(problem),
        )
    return usable


def _log_deferred_delegated_discovery(server_name, server_config, kind, error) -> bool:
    """Explain an expected authorization failure on the process-level client."""
    if not is_delegated_server(server_config) or not _is_unauthorized_error(error):
        return False
    logger.warning(
        "%s discovery deferred for delegated MCP server '%s': HTTP 401 Unauthorized. "
        "The process-level discovery client has no user session for delegated "
        "authentication (OBO). Atlas will retry tool discovery with delegated "
        "credentials on the user's next request after login; startup discovery "
        "does not need to succeed. If tools remain unavailable, check the "
        "OBO/delegation configuration.",
        kind.capitalize(),
        sanitize_for_logging(server_name),
    )
    return True


class DiscoveryMixin:
    """Tool/prompt discovery and inventory query helpers."""

    async def _discover_tools_for_server(self, server_name: str, client: Client) -> Dict[str, Any]:
        """Discover tools for a single server. Returns server tools data."""
        safe_server_name = sanitize_for_logging(server_name)
        server_config = self.servers_config.get(server_name, {})
        safe_config = sanitize_for_logging(str(server_config))
        discovery_timeout = _client().config_manager.app_settings.mcp_discovery_timeout
        logger.debug("Tool discovery: starting for server '%s'", safe_server_name)
        logger.debug("Server config (sanitized): %s", safe_config)
        try:
            logger.debug("Opening client connection for %s", safe_server_name)
            async with connected_client(client, discovery_timeout):
                logger.debug("Client connected for %s; listing tools", safe_server_name)
                tools = await asyncio.wait_for(list_server_tools(client), timeout=discovery_timeout)
                tools = usable_tools(server_name, tools)
                logger.debug("Got %d tools from %s: %s", len(tools), safe_server_name, [tool.name for tool in tools])

                # Log detailed tool information
                for i, tool in enumerate(tools):
                    logger.debug(
                        "  Tool %d: name='%s', description='%s'",
                        i + 1,
                        tool.name,
                        getattr(tool, 'description', 'No description'),
                    )

                server_data = {
                    'tools': tools,
                    'config': self.servers_config[server_name]
                }
                logger.debug("Stored %d tools for %s", len(tools), safe_server_name)
                return server_data
        except Exception as e:
            error_type = type(e).__name__
            error_msg = sanitize_for_logging(str(e))
            if _log_deferred_delegated_discovery(server_name, server_config, "tools", e):
                self._record_server_failure(server_name, f"{error_type}: {error_msg}")
                return {'tools': [], 'config': server_config}
            logger.error(f"TOOL DISCOVERY FAILED for '{safe_server_name}': {error_type}: {error_msg}")

            # Targeted debugging for tool discovery errors
            error_lower = str(e).lower()
            reason = tool_listing_rejection_reason(server_name, e)
            if reason is not None:
                logger.error(f"DEBUG: Invalid tool listing from '{safe_server_name}': {reason}")
                self._record_server_failure(server_name, f"{error_type}: {reason}")
                logger.debug(f"Full tool discovery traceback for {safe_server_name}:", exc_info=True)
                return {'tools': [], 'config': server_config}
            if "connection" in error_lower or "refused" in error_lower:
                logger.error(f"DEBUG: Connection lost during tool discovery for '{safe_server_name}'")
                logger.error("    → Server may have crashed or disconnected")
                logger.error("    → Check server logs for startup errors")
                # Check if this is an HTTPS/SSL issue
                if "ssl" in error_lower or "certificate" in error_lower or "https" in error_lower:
                    logger.error("    → SSL/HTTPS error detected")
                    logger.error("    → On Windows, ensure SSL certificates are properly configured")
                    logger.error("    → Try setting REQUESTS_CA_BUNDLE or SSL_CERT_FILE environment variables")
            elif "timeout connecting" in error_lower:
                logger.error(f"DEBUG: Timeout connecting to '{safe_server_name}' for tool discovery")
                logger.error("    → Server did not complete the MCP handshake within MCP_DISCOVERY_TIMEOUT")
                logger.error("    → For a stdio server, check that its command starts and stays running")
            elif "timeout" in error_lower:
                logger.error(f"DEBUG: Timeout during tool discovery for '{safe_server_name}'")
                logger.error("    → Server is slow to respond to list_tools() request")
                logger.error("    → Server may be overloaded or hanging")
            elif "json" in error_lower or "decode" in error_lower:
                logger.error(f"DEBUG: Protocol error during tool discovery for '{safe_server_name}'")
                logger.error("    → Server returned invalid MCP response")
                logger.error("    → Check if server implements MCP protocol correctly")
            elif "ssl" in error_lower or "certificate" in error_lower:
                logger.error(f"DEBUG: SSL/Certificate error during tool discovery for '{safe_server_name}'")
                logger.error(f"    → URL: {server_config.get('url', 'N/A')}")
                logger.error("    → SSL certificate verification failed")
                logger.error("    → On Windows, this may require installing/updating CA certificates")
                logger.error("    → Check if the server URL uses HTTPS with a self-signed or untrusted certificate")
            else:
                logger.error(f"DEBUG: Generic tool discovery error for '{safe_server_name}'")
                logger.error(f"    → Client type: {type(client).__name__}")
                logger.error(f"    → Server URL: {server_config.get('url', 'N/A')}")
                logger.error(f"    → Transport type: {server_config.get('transport', server_config.get('type', 'N/A'))}")

            # Record failure for status/reconnect purposes
            self._record_server_failure(server_name, f"{error_type}: {error_msg}")

            logger.debug(f"Full tool discovery traceback for {safe_server_name}:", exc_info=True)

            server_data = {
                'tools': [],
                'config': server_config,
            }
            logger.debug(
                "Set empty tools list for failed server '%s' (config_present=%s)",
                safe_server_name,
                server_config is not None,
            )
            return server_data

    async def discover_tools(self):
        """Discover tools from all MCP servers in parallel."""
        logger.info("Starting MCP tool discovery for %d connected servers", len(self.clients))
        logger.debug("Tool discovery servers: %s", list(self.clients.keys()))
        self.available_tools = {}
        # Every per-user catalogue was discovered against the previous config
        # (and some were promoted into available_tools, which is being reset
        # here), so they are all stale. They are re-discovered lazily on the
        # owning user's next request.
        clear_user_cache = getattr(self, "clear_user_tool_cache", None)
        if clear_user_cache is not None:
            clear_user_cache()

        # Create tasks for parallel tool discovery
        tasks = [
            self._discover_tools_for_server(server_name, client)
            for server_name, client in self.clients.items()
        ]
        server_names = list(self.clients.keys())

        # Run all tool discovery tasks in parallel
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Process results and store server tools data
        for server_name, result in zip(server_names, results):
            # Skip clients whose config was removed during reload
            if server_name not in self.servers_config:
                logger.warning(
                    f"Skipping tool discovery result for '{server_name}' because it is no longer in servers_config"
                )
                continue

            if isinstance(result, Exception):
                logger.error(f"Exception during tool discovery for {server_name}: {result}", exc_info=True)
                self._record_server_failure(server_name, f"Exception during tool discovery: {result}")
                self.available_tools[server_name] = {
                    'tools': [],
                    'config': self.servers_config.get(server_name),
                }
            else:
                self.available_tools[server_name] = result
                # Do NOT call _clear_server_failure here.
                # _discover_tools_for_server already calls
                # _record_server_failure on error and returns an empty
                # tools list; clearing here would erase that failure.

        total_tools = sum(len(server_data.get('tools', [])) for server_data in self.available_tools.values())
        logger.info(
            "MCP tool discovery complete: %d tools across %d servers",
            total_tools,
            len(self.available_tools),
        )
        for server_name, server_data in self.available_tools.items():
            tool_names = [tool.name for tool in server_data.get('tools', [])]
            logger.debug("Tool discovery summary: %s: %d tools %s", server_name, len(tool_names), tool_names)

        # Build tool index for quick lookups
        self._tool_index = _build_tool_index(self.available_tools)

    async def _discover_prompts_for_server(self, server_name: str, client: Client) -> Dict[str, Any]:
        """Discover prompts for a single server. Returns server prompts data."""
        safe_server_name = sanitize_for_logging(server_name)
        server_config = self.servers_config.get(server_name, {})
        discovery_timeout = _client().config_manager.app_settings.mcp_discovery_timeout
        logger.debug(f"Attempting to discover prompts from {safe_server_name}")
        try:
            logger.debug(f"Opening client connection for {safe_server_name}")
            async with connected_client(client, discovery_timeout):
                logger.debug(f"Client connected for {safe_server_name}, listing prompts...")
                try:
                    prompts = await asyncio.wait_for(client.list_prompts(), timeout=discovery_timeout)
                    logger.debug(
                        f"Got {len(prompts)} prompts from {safe_server_name}: {[prompt.name for prompt in prompts]}"
                    )
                    server_data = {
                        'prompts': prompts,
                        'config': server_config,
                    }
                    logger.info(f"Discovered {len(prompts)} prompts from {safe_server_name}")
                    logger.debug(f"Successfully stored prompts for {safe_server_name}")
                    return server_data
                except Exception as e:
                    if _log_deferred_delegated_discovery(server_name, server_config, "prompts", e):
                        return {'prompts': [], 'config': server_config}
                    # Server might not support prompts or list_prompts() failed  store empty list
                    logger.debug(
                        f"Server {safe_server_name} does not support prompts or list_prompts() failed: {e}"
                    )
                    return {
                        'prompts': [],
                        'config': server_config,
                    }
        except Exception as e:
            error_type = type(e).__name__
            error_msg = sanitize_for_logging(str(e))
            if _log_deferred_delegated_discovery(server_name, server_config, "prompts", e):
                self._record_server_failure(server_name, f"{error_type}: {error_msg}")
                return {'prompts': [], 'config': server_config}
            logger.error(f"PROMPT DISCOVERY FAILED for '{safe_server_name}': {error_type}: {error_msg}")

            # Targeted debugging for prompt discovery errors
            error_lower = str(e).lower()
            if "connection" in error_lower or "refused" in error_lower:
                logger.error(f"DEBUG: Connection lost during prompt discovery for '{safe_server_name}'")
                logger.error("    → Server may have crashed or disconnected")
                # Check if this is an HTTPS/SSL issue
                if "ssl" in error_lower or "certificate" in error_lower or "https" in error_lower:
                    logger.error("    → SSL/HTTPS error detected")
                    logger.error("    → On Windows, ensure SSL certificates are properly configured")
            elif "timeout connecting" in error_lower:
                logger.error(f"DEBUG: Timeout connecting to '{safe_server_name}' for prompt discovery")
                logger.error("    → Server did not complete the MCP handshake within MCP_DISCOVERY_TIMEOUT")
            elif "timeout" in error_lower:
                logger.error(f"DEBUG: Timeout during prompt discovery for '{safe_server_name}'")
                logger.error("    → Server is slow to respond to list_prompts() request")
            elif "json" in error_lower or "decode" in error_lower:
                logger.error(f"DEBUG: Protocol error during prompt discovery for '{safe_server_name}'")
                logger.error("    → Server returned invalid MCP response for prompts")
            elif "ssl" in error_lower or "certificate" in error_lower:
                logger.error(f"DEBUG: SSL/Certificate error during prompt discovery for '{safe_server_name}'")
                logger.error(f"    → URL: {server_config.get('url', 'N/A')}")
                logger.error("    → SSL certificate verification failed")
                logger.error("    → On Windows, this may require installing/updating CA certificates")
            else:
                logger.error(f"DEBUG: Generic prompt discovery error for '{safe_server_name}'")

            # Record failure for status/reconnect purposes
            self._record_server_failure(server_name, f"{error_type}: {error_msg}")

            logger.debug(f"Full prompt discovery traceback for {safe_server_name}:", exc_info=True)
            logger.debug(f"Set empty prompts list for failed server {safe_server_name}")
            return {
                'prompts': [],
                'config': server_config,
            }

    async def discover_prompts(self):
        """Discover prompts from all MCP servers in parallel."""
        logger.info("Starting MCP prompt discovery for %d connected servers", len(self.clients))
        logger.debug("Prompt discovery servers: %s", list(self.clients.keys()))
        self.available_prompts = {}

        # Create tasks for parallel prompt discovery
        tasks = [
            self._discover_prompts_for_server(server_name, client)
            for server_name, client in self.clients.items()
        ]
        server_names = list(self.clients.keys())

        # Run all prompt discovery tasks in parallel
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Process results and store server prompts data
        for server_name, result in zip(server_names, results):
            # Skip clients whose config was removed during reload
            if server_name not in self.servers_config:
                logger.warning(
                    f"Skipping prompt discovery result for '{server_name}' because it is no longer in servers_config"
                )
                continue

            if isinstance(result, Exception):
                logger.error(f"Exception during prompt discovery for {server_name}: {result}", exc_info=True)
                self._record_server_failure(server_name, f"Exception during prompt discovery: {result}")
                self.available_prompts[server_name] = {
                    'prompts': [],
                    'config': self.servers_config.get(server_name),
                }
            else:
                # Do NOT call _clear_server_failure here.
                # _discover_prompts_for_server already calls
                # _record_server_failure on error and returns an empty
                # prompts list; clearing here would erase that failure.
                self.available_prompts[server_name] = result

        total_prompts = sum(len(server_data.get('prompts', [])) for server_data in self.available_prompts.values())
        logger.info(
            "MCP prompt discovery complete: %d prompts across %d servers",
            total_prompts,
            len(self.available_prompts),
        )
        for server_name, server_data in self.available_prompts.items():
            prompt_names = [prompt.name for prompt in server_data.get('prompts', [])]
            logger.debug("Prompt discovery summary: %s: %d prompts %s", server_name, len(prompt_names), prompt_names)

    def get_server_groups(self, server_name: str) -> List[str]:
        """Get required groups for a server."""
        if server_name in self.servers_config:
            return self.servers_config[server_name].get("groups", [])
        return []

    def get_available_servers(self) -> List[str]:
        """Get list of configured servers."""
        return list(self.servers_config.keys())

    def get_tools_for_servers(self, server_names: List[str]) -> Dict[str, Any]:
        """Get tools and their schemas for selected servers."""
        tools_schema = []
        server_tool_mapping = {}

        sleep_enabled, search_enabled, launch_enabled = _atlas_tool_flags()
        emitted_atlas = set()
        for server_name in server_names:
            # The built-in ``atlas`` server (and the pseudo-servers it replaced)
            if server_name == ATLAS_SERVER_NAME or server_name in LEGACY_SERVER_NAMES:
                for schema in atlas_tool_schemas(
                    list(ATLAS_TOOL_NAMES),
                    sleep_enabled=sleep_enabled,
                    search_enabled=search_enabled,
                    launch_enabled=launch_enabled,
                ):
                    full_name = schema["function"]["name"]
                    if full_name in emitted_atlas:
                        continue
                    emitted_atlas.add(full_name)
                    tools_schema.append(schema)
                    server_tool_mapping[full_name] = {
                        'server': ATLAS_SERVER_NAME,
                        'tool_name': full_name.removeprefix(f"{ATLAS_SERVER_NAME}_"),
                    }
            elif server_name in self.available_tools:
                server_tools = self.available_tools[server_name]['tools']
                for tool in server_tools:
                    # Convert MCP tool format to OpenAI function calling format
                    tool_schema = {
                        "type": "function",
                        "function": {
                            "name": f"{server_name}_{tool.name}",
                            "description": tool.description or '',
                            "parameters": tool.input_schema or {}
                        }
                    }
                    # log the server -> function name
                    # logger.info(f"Adding tool {tool.name} for server {server_name} ")
                    tools_schema.append(tool_schema)
                    server_tool_mapping[f"{server_name}_{tool.name}"] = {
                        'server': server_name,
                        'tool_name': tool.name
                    }

        return {
            'tools': tools_schema,
            'mapping': server_tool_mapping
        }

    def get_available_prompts_for_servers(self, server_names: List[str]) -> Dict[str, Any]:
        """Get available prompts for selected servers."""
        available_prompts = {}

        for server_name in server_names:
            if server_name in self.available_prompts:
                server_prompts = self.available_prompts[server_name]['prompts']
                for prompt in server_prompts:
                    prompt_key = f"{server_name}_{prompt.name}"
                    available_prompts[prompt_key] = {
                        'server': server_name,
                        'name': prompt.name,
                        'description': prompt.description or '',
                        'arguments': prompt.arguments or {}
                    }

        return available_prompts

    async def get_authorized_servers(self, user_email: str, auth_check_func) -> List[str]:
        """Get list of servers the user is authorized to use.

        Goes through the central MCP policy so the servers offered to the UI are
        filtered by the same group/identity rules that later guard tool, prompt,
        and resource access.
        """
        from .mcp_authorization import McpOperation, authorize_mcp_server

        authorized_servers = []
        for server_name in self.servers_config:
            decision = await authorize_mcp_server(
                server_name,
                operation=McpOperation.TOOL,
                servers_config=self.servers_config,
                user_email=user_email,
                group_check=auth_check_func,
            )
            if decision.allowed:
                authorized_servers.append(server_name)
        return authorized_servers

    def get_available_tools(self) -> List[str]:
        """Get list of available tool names.

        **Not user-scoped, deliberately.** It returns fully-qualified *names*
        only -- no descriptions, no input schemas -- and it enumerates the
        promoted ``user_scoped`` entries along with everything else, because
        the shared inventory is what routing is built from. A caller that puts
        this list anywhere a user can see it needs to filter it through
        ``_may_read_catalogue`` first; ``get_tools_schema`` and
        ``build_mcp_data`` are the user-facing paths and already do.
        """
        available_tools = []
        available_tools.extend(ATLAS_TOOL_NAMES)
        for server_name, server_data in self.available_tools.items():
            if server_name == ATLAS_SERVER_NAME or server_name in LEGACY_SERVER_NAMES:
                continue
            for tool in server_data.get('tools', []):
                available_tools.append(f"{server_name}_{tool.name}")
        return available_tools

    def _own_tool_object(
        self,
        server_name: Optional[str],
        user_email: Optional[str],
        tool_name: Optional[str],
    ):
        """This user's own object for the tool, when the server is user-scoped."""
        if user_email is None or user_email is UNSCOPED or not server_name or tool_name is None:
            return None
        entry = self.available_tools.get(server_name) or {}
        if not entry.get("user_scoped"):
            return None
        own = getattr(self, "get_user_tools_for_server", None)
        if own is None:
            return None
        for tool in own(user_email, server_name) or []:
            if getattr(tool, "name", None) == tool_name:
                return tool
        return None

    def _may_read_catalogue(
        self,
        server_name: Optional[str],
        user_email: Optional[str],
        tool_name: Optional[str] = None,
    ) -> bool:
        """Whether ``user_email`` may read this server's tool metadata.

        Only ``user_scoped`` catalogues are restricted -- one user's view of a
        server that refused to describe itself anonymously. Everything an
        anonymous sweep found is, by the server's own choice, public.

        The answer comes from the user's own *live* per-user catalogue, not
        from membership in ``discovered_for``: the shared entry holds the union
        of every owner's tools so they can be routed, and an owner who can
        route a name is not thereby entitled to read another owner's schema for
        it. Reading the live entry also makes this expire on the same TTL every
        other read path enforces, rather than outliving it.
        """
        if not server_name:
            return True
        entry = self.available_tools.get(server_name) or {}
        if not entry.get("user_scoped"):
            return True
        if user_email is UNSCOPED:
            # An internal caller acting on an already-authorized tool.
            return True
        if user_email is None:
            # Unknown user: a user_scoped catalogue is not theirs to read.
            return False
        own = getattr(self, "get_user_tools_for_server", None)
        if own is None:
            return False
        mine = own(user_email, server_name) or []
        if tool_name is None:
            return bool(mine)
        return any(getattr(t, "name", None) == tool_name for t in mine)

    def get_server_for_tool(self, tool_name: str) -> Optional[str]:
        """Return the owning MCP server name for a fully-qualified tool name.

        Reuses the `_tool_index` built lazily in `get_tools_schema`. Returns
        None when the tool hasn't been discovered yet or doesn't exist — so
        telemetry callers can emit ``tool_source=None`` rather than a
        fabricated prefix. Server names can contain underscores (e.g.
        ``pptx_generator``), so splitting on ``_`` is unsafe.
        """
        if is_atlas_tool(tool_name):
            return ATLAS_SERVER_NAME
        index = getattr(self, "_tool_index", None)
        if not index:
            try:
                self.get_tools_schema([])  # warm cache if not built
            except Exception:
                return None
            index = getattr(self, "_tool_index", None) or {}
            if not index:
                # Populate the index directly from available_tools without
                # going through get_tools_schema (which requires tool_names).
                index = _build_tool_index(self.available_tools)
                self._tool_index = index
        entry = index.get(tool_name) if index else None
        return entry.get("server") if entry else None

    def get_tools_schema(
        self, tool_names: List[str], user_email: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Get schemas for specified tools.

        ``user_email`` scopes the result to what that user is entitled to read.
        A server that gates ``tools/list`` behind authorization hid its tool
        names, descriptions and input schemas from anonymous callers on
        purpose; those catalogues are published into the shared inventory
        marked ``user_scoped`` so they can be routed at all, and passing the
        requesting user here keeps another user's catalogue out of the schema
        handed to the model. ``UNSCOPED`` preserves the user-agnostic
        behaviour for internal callers that resolve a tool the request has
        already been authorized to run; an omitted or ``None`` user is an
        *unknown* one and withholds every ``user_scoped`` catalogue.


        Previous implementation attempted to derive the server name by stripping the last
        underscore-delimited segment from the fully-qualified tool name. This broke when
        the original (per-server) tool names themselves contained underscores (e.g.
        server 'ui-demo' with tool 'create_form_demo' produced full name
        'ui-demo_create_form_demo'; naive splitting yielded a *server* of
        'ui-demo_create_form' which does not exist, causing the schema lookup to fail and
        returning an empty set. This method now directly matches fully-qualified tool
        names against the discovered inventory instead of guessing via string surgery.
        """
        if not tool_names:
            return []

        # Build (or reuse) an index of full tool name -> (server_name, tool_obj)
        # so we can do O(1) lookups without fragile string parsing.
        if not hasattr(self, "_tool_index") or not getattr(self, "_tool_index"):
            index = _build_tool_index(self.available_tools)
            self._tool_index = index
        else:
            index = self._tool_index

        matched = []
        missing = []
        withheld = []
        sleep_enabled, search_enabled, launch_enabled = _atlas_tool_flags()
        seen_atlas = set()
        for requested in tool_names:
            normalized = normalize_tool_name(requested)
            if is_atlas_tool(normalized):
                if normalized in seen_atlas:
                    continue
                seen_atlas.add(normalized)
                matched.extend(atlas_tool_schemas(
                    [normalized],
                    sleep_enabled=sleep_enabled,
                    search_enabled=search_enabled,
                    launch_enabled=launch_enabled,
                ))
                continue
            entry = index.get(requested)
            if not entry:
                missing.append(requested)
                continue
            tool_obj = entry.get('tool')
            server_of = entry.get('server')
            tool_name_only = getattr(tool_obj, 'name', None)
            if not self._may_read_catalogue(server_of, user_email, tool_name_only):
                # Not "missing" in the "no such tool" sense: it exists, but its
                # metadata is not this caller's to read, and saying so to the
                # *caller* would itself disclose it. It is still counted as
                # unresolved so the turn does not silently run as though the
                # user had never selected it -- the commonest cause is an
                # expired per-user catalogue, which reads identically here to
                # another user's.
                withheld.append(requested)
                continue
            # The index keeps one object per name, which for a user_scoped
            # server may be a co-owner's. Two owners can expose a same-named
            # tool with different descriptions and schemas, so resolve the
            # object from the requester's own catalogue.
            tool = self._own_tool_object(server_of, user_email, tool_name_only) or tool_obj
            matched.append({
                "type": "function",
                "function": {
                    "name": requested,
                    "description": getattr(tool, 'description', '') or '',
                    "parameters": getattr(tool, 'input_schema', {}) or {}
                }
            })

        if missing:
            logger.debug("get_tools_schema: no schema for %d tool(s)", len(missing))
        if withheld:
            # info, not debug: a selected tool vanishing from the schema is a
            # user-visible behaviour change and the operator needs to be able
            # to tell it from a model that simply chose not to call the tool.
            logger.info(
                "get_tools_schema: withheld %d tool(s) whose per-user catalogue "
                "is not readable by the requester (expired, or another user's)",
                len(withheld),
            )

        return matched
