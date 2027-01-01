"""Keeping a turn's selected tools available, and saying so when they are not.

A per-user authenticated MCP server's tool catalogue expires, so a selection
that was valid when the user made it can have no schema when the turn starts.
The refresh here runs just before schemas are built; whatever is still
unresolved afterwards is logged and reported instead of silently dropped.
"""

import inspect
import logging
from typing import Any, Dict, List, Optional

from atlas.core.log_sanitizer import sanitize_for_logging
from atlas.modules.mcp_tools.atlas_server import is_atlas_tool, normalize_tool_name

logger = logging.getLogger(__name__)

# Longer lists are cut, so one unreachable server with dozens of tools does not
# fill the transcript.
_MAX_NAMED_TOOLS = 5


async def refresh_selected_tools(
    tool_manager: Any, selected_tools: List[str], user_email: Optional[str]
) -> None:
    """Refresh missing or expired per-user catalogues behind the selection.

    Never raises: a failed discovery costs the turn those tools, not the turn.
    """
    refresh = getattr(tool_manager, "refresh_user_tools_for_selection", None)
    # Tool managers are duck-typed and need not support per-user discovery.
    if not selected_tools or not user_email or not inspect.iscoroutinefunction(refresh):
        return
    try:
        await refresh(user_email, selected_tools)
    except Exception as exc:
        logger.warning(
            "Per-user tool discovery failed before schema resolution: %s: %s",
            type(exc).__name__,
            sanitize_for_logging(str(exc)),
        )


def find_unavailable_tools(
    selected_tools: List[str], tools_schema: List[Dict[str, Any]]
) -> List[str]:
    """Selected MCP tools that have no schema, in selection order.

    Built-in ``atlas`` tools are left out: they have no server that could be
    down, only deployment flags, which the orchestrator already handles.
    """
    resolved = {(schema.get("function") or {}).get("name") for schema in tools_schema}
    return [
        name
        for name in dict.fromkeys(selected_tools)
        if name not in resolved and not is_atlas_tool(normalize_tool_name(name))
    ]


def unavailable_tools_message(unavailable: List[str]) -> str:
    """The user-facing notice.

    It repeats only names the caller sent and gives the same advice whatever
    the cause. Saying which server matched, or that a tool exists but belongs
    to someone else's catalogue, would disclose servers the user may not use.
    """
    named = ", ".join(unavailable[:_MAX_NAMED_TOOLS])
    extra = len(unavailable) - _MAX_NAMED_TOOLS
    if extra > 0:
        named += f", and {extra} more"
    return (
        f"Some selected tools are unavailable and were not given to the model: {named}. "
        "Their server may be unreachable or need you to sign in again. Check its "
        "connection in the Tools panel, then retry."
    )


def log_unavailable_tools(tool_manager: Any, unavailable: List[str]) -> None:
    """Record the dropped tools, and their configured servers, for operators."""
    resolve = getattr(tool_manager, "configured_server_for_tool", None)
    servers = []
    if callable(resolve):
        servers = sorted({str(resolve(name) or "unknown") for name in unavailable})
    logger.warning(
        "%d selected tool(s) unavailable after schema resolution (servers=%s, tools=%s)",
        len(unavailable),
        sanitize_for_logging(", ".join(servers) or "unknown"),
        sanitize_for_logging(", ".join(unavailable)),
    )


async def report_unavailable_tools(
    tool_manager: Any,
    selected_tools: List[str],
    tools_schema: List[Dict[str, Any]],
    event_publisher: Any = None,
) -> None:
    """Log and publish the selected tools that did not resolve, if any."""
    unavailable = find_unavailable_tools(selected_tools, tools_schema)
    if not unavailable:
        return
    log_unavailable_tools(tool_manager, unavailable)
    if event_publisher is None:
        return
    try:
        await event_publisher.publish_warning(message=unavailable_tools_message(unavailable))
    except Exception:
        # The notice is best-effort; the turn itself can still run.
        logger.warning("Could not publish the unavailable-tools warning", exc_info=True)
