"""REST API for the tools a user set to Always allow (issue #1310).

Read and remove only. An approval is made by answering a tool's approval card,
which is the one place the server knows which definition the user approved, so
there is deliberately no endpoint that adds one.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException

from atlas.application.chat.always_allow import get_tool_approval_store
from atlas.domain.tool_auto_approval import is_tool_name
from atlas.routes.storage_errors import get_storage_user, log_storage_failure

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/tool-approvals", tags=["tool-approvals"])

READ_FAILED_DETAIL = (
    "Your always allowed tools could not be loaded. "
    "Try again, or contact your administrator if this persists."
)
REMOVE_FAILED_DETAIL = (
    "The server did not confirm the removal, so the tool may still be allowed. "
    "Try again, or contact your administrator if this persists."
)


@router.get("")
async def list_tool_approvals(current_user: str = Depends(get_storage_user)):
    """The user's always allowed tools; ``available`` is false when this
    deployment has nowhere to keep them."""
    store = get_tool_approval_store()
    if store is None:
        return {"available": False, "tools": []}
    try:
        return {"available": True, "tools": await store.list_tools(current_user)}
    except Exception as exc:
        log_storage_failure(logger, "Tool approvals read failed", exc)
        raise HTTPException(status_code=503, detail=READ_FAILED_DETAIL) from None


async def _remove(current_user: str, tool_name: str | None) -> dict:
    store = get_tool_approval_store()
    if store is None:
        raise HTTPException(status_code=503, detail=REMOVE_FAILED_DETAIL)
    try:
        removed = await store.remove(current_user, tool_name)
    except Exception as exc:
        log_storage_failure(logger, "Tool approval removal failed", exc)
        raise HTTPException(status_code=503, detail=REMOVE_FAILED_DETAIL) from None
    return {"removed": removed}


@router.delete("")
async def remove_all_tool_approvals(current_user: str = Depends(get_storage_user)):
    """Stop always allowing every tool."""
    return await _remove(current_user, None)


# ``:path``: a tool name is whatever its server chose, a slash included.
@router.delete("/{tool_name:path}")
async def remove_tool_approval(tool_name: str, current_user: str = Depends(get_storage_user)):
    """Stop always allowing one tool. Removing an absent one succeeds."""
    if not is_tool_name(tool_name):
        raise HTTPException(status_code=422, detail="Not a tool name.")
    return await _remove(current_user, tool_name)
