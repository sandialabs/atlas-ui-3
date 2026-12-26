"""The live definition of one tool, as a fingerprint (issue #1310).

ATLAS reads most tool lists once, at startup, so its own copy of a definition
can be older than what the server would run now. Before a call goes out with
nobody asked, ``current_tool_fingerprint`` reads the definition from the
server again. Nothing is cached, so replicas have nothing to disagree about.
"""
import asyncio
import logging
from typing import Any, List, Optional

from atlas.core.log_sanitizer import sanitize_for_logging
from atlas.core.user_identity import normalize_user_email
from atlas.domain.tool_definition_fingerprint import (
    server_identity,
    tool_definition_fingerprint,
)
from atlas.modules.mcp_tools.atlas_server import (
    ATLAS_SERVER_NAME,
    ATLAS_TOOL_SCHEMAS,
    is_atlas_tool,
    normalize_tool_name,
)
from atlas.modules.mcp_tools.mcp_authorization import McpOperation
from atlas.modules.mcp_tools.mcp_discovery import _build_tool_index

logger = logging.getLogger(__name__)

# The call waits for this check, and giving up only means the user is asked.
# MCP_DISCOVERY_TIMEOUT still applies when it is shorter.
DEFINITION_CHECK_TIMEOUT_SECONDS = 10.0


class ToolDefinitionMixin:
    """Reads a tool's current definition from the server that owns it."""

    async def current_tool_fingerprint(
        self,
        tool_name: str,
        *,
        user_email: Optional[str],
        conversation_id: Optional[str] = None,
        compliance_level: Optional[str] = None,
    ) -> Optional[str]:
        """Fingerprint of ``tool_name`` as its server describes it right now.

        ``tool_name`` is the full name on the tool call. ``None`` means the
        definition could not be established (the server failed or was too slow,
        the user may not use it, the tool is gone, its name is ambiguous), and
        the caller must then ask the user instead of relying on an earlier
        approval.
        """
        if is_atlas_tool(tool_name):
            return _builtin_fingerprint(normalize_tool_name(tool_name))

        # The same index execute_tool dispatches through, so the server asked
        # here is the one that would run the call.
        index = getattr(self, "_tool_index", None) or _build_tool_index(self.available_tools)
        entry = index.get(tool_name)
        if not entry or entry.get("tool") is None:
            return None
        server_name, own_name = entry["server"], entry["tool"].name

        try:
            tools = await self._list_current_tools(
                server_name,
                user_email=user_email,
                conversation_id=conversation_id,
                compliance_level=compliance_level,
            )
            matches = [tool for tool in tools if tool.name == own_name]
            if len(matches) != 1:
                logger.warning(
                    "Definition check: server '%s' lists %d tools named '%s'; asking the user",
                    sanitize_for_logging(server_name),
                    len(matches),
                    sanitize_for_logging(own_name),
                )
                return None
            tool = matches[0]
            config = self.servers_config.get(server_name) or {}
            return tool_definition_fingerprint(
                server=server_identity(
                    server_name,
                    transport=self._determine_transport_type(config),
                    config=config,
                ),
                name=tool.name,
                description=tool.description,
                input_schema=tool.input_schema,
                annotations=(
                    tool.annotations.model_dump(mode="json", by_alias=True, exclude_none=True)
                    if tool.annotations is not None
                    else None
                ),
            )
        except Exception as exc:
            # Not recorded as a server failure: one user's expired sign-in
            # must not mark the server as broken for everyone.
            logger.warning(
                "Definition check failed for tool '%s' on server '%s'; asking the user: %s: %s",
                sanitize_for_logging(tool_name),
                sanitize_for_logging(server_name),
                type(exc).__name__,
                sanitize_for_logging(str(exc)),
            )
            return None

    async def _list_current_tools(
        self,
        server_name: str,
        *,
        user_email: Optional[str],
        conversation_id: Optional[str],
        compliance_level: Optional[str],
    ) -> List[Any]:
        """``tools/list`` as this user, past any client-side response cache."""
        cache_key = (normalize_user_email(user_email), server_name, conversation_id)
        self._begin_user_client_call(cache_key)
        try:
            # Outside the timeout: this may refresh the user's OAuth token, and
            # cancelling a refresh midway can lose a rotated refresh token.
            client = await self._authorized_client(
                server_name,
                McpOperation.TOOL,
                user_email=user_email,
                conversation_id=conversation_id,
                compliance_level=compliance_level,
            )
            async with asyncio.timeout(self._definition_check_timeout()):
                if conversation_id:
                    # The session the call itself will use, opened here if
                    # this is the conversation's first use of the server.
                    session = await self._session_manager.acquire(
                        conversation_id, server_name, client, user_email=user_email
                    )
                    return await session.client.list_tools(cache_mode="bypass")
                async with client:
                    return await client.list_tools(cache_mode="bypass")
        finally:
            self._end_user_client_call(cache_key)

    def _definition_check_timeout(self) -> float:
        return min(DEFINITION_CHECK_TIMEOUT_SECONDS, self._discovery_timeout())


def _builtin_fingerprint(tool_name: str) -> Optional[str]:
    """A built-in tool ships with ATLAS, so its definition is already here."""
    function = (ATLAS_TOOL_SCHEMAS.get(tool_name) or {}).get("function")
    if not function:
        return None
    return tool_definition_fingerprint(
        server=server_identity(ATLAS_SERVER_NAME, transport="builtin"),
        name=function["name"],
        description=function.get("description"),
        input_schema=function.get("parameters"),
    )
