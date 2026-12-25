"""REST API routes for conversation history management."""

import logging
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from atlas.core.log_sanitizer import get_current_user
from atlas.domain import conversation_classification as conv_class

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/conversations", tags=["conversations"])


class DeleteMultipleRequest(BaseModel):
    ids: List[str]


class AddTagRequest(BaseModel):
    name: str


class UpdateTitleRequest(BaseModel):
    title: str


class UpdateStateRequest(BaseModel):
    """Owner-set conversation state (issue #1328); omitted fields are unchanged."""

    pinned: Optional[bool] = None
    archived: Optional[bool] = None


def _get_repo():
    """Get the conversation repository from the app factory."""
    from atlas.infrastructure.app_factory import app_factory
    repo = getattr(app_factory, "conversation_repository", None)
    if repo is None:
        return None
    return repo


def _chat_history_error() -> str:
    """User-facing error when the repository is unset (issue #992).

    Distinguishes a disabled feature from one that is enabled but failed to
    initialize; the underlying error stays server-side.
    """
    from atlas.infrastructure.app_factory import app_factory
    return app_factory.chat_history_unavailable_reason()


@router.get("")
async def list_conversations(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    tag: Optional[str] = Query(default=None),
    archived: Optional[bool] = Query(default=None),
    current_user: str = Depends(get_current_user),
):
    """List conversations for the authenticated user, newest first.

    ``archived=false`` leaves archived conversations out, ``archived=true``
    lists only them; omitted, both are listed as before (issue #1328).

    The listing is a page of the user's history, not the whole history:
    ``offset``/``limit`` select the window and the response says how much
    of it is left, so a client can walk back through older conversations
    (issue #1085) instead of fetching everything at once.

    ``total`` counts the same set the page comes from -- the caller's own
    conversations, narrowed to ``tag`` when one is given -- so the
    visibility rules that scope the first page scope every page after it.
    """
    repo = _get_repo()
    if repo is None:
        return {
            "conversations": [],
            "has_more": False,
            "total": 0,
            "error": _chat_history_error(),
        }

    conversations = repo.list_conversations(
        user_email=current_user,
        limit=limit,
        offset=offset,
        tag_name=tag,
        archived=archived,
    )
    total = repo.count_conversations(user_email=current_user, tag_name=tag, archived=archived)
    return {
        "conversations": conversations,
        "has_more": offset + len(conversations) < total,
        "total": total,
    }


@router.get("/search")
async def search_conversations(
    q: str = Query(..., min_length=1),
    limit: int = Query(default=20, ge=1, le=100),
    current_user: str = Depends(get_current_user),
):
    """Search conversations by content or title."""
    repo = _get_repo()
    if repo is None:
        return {"conversations": [], "error": _chat_history_error()}

    conversations = repo.search_conversations(
        user_email=current_user,
        query=q,
        limit=limit,
    )
    return {"conversations": conversations}


@router.get("/export")
async def export_all_conversations(
    current_user: str = Depends(get_current_user),
):
    """Export all conversations with full messages for the authenticated user.

    Returns a JSON document containing all conversations and their messages,
    suitable for download/backup.
    """
    repo = _get_repo()
    if repo is None:
        return {"error": _chat_history_error()}

    conversations = repo.export_all_conversations(current_user)
    export_data = {
        "export_date": datetime.now(timezone.utc).isoformat(),
        "user_email": current_user,
        "conversation_count": len(conversations),
        "conversations": conversations,
    }
    return JSONResponse(
        content=export_data,
        headers={
            "Content-Disposition": "attachment; filename=conversations-export.json",
        },
    )


@router.get("/{conversation_id}")
async def get_conversation(
    conversation_id: str,
    compliance_level: Optional[str] = Query(default=None),
    current_user: str = Depends(get_current_user),
):
    """Get a full conversation with all messages.

    ``compliance_level`` is the caller's active level. When it is supplied, a
    conversation recorded under another classification is refused with 409
    and only its classification is returned, never its content (issue #1042).
    The conversation belongs to the caller either way; the binding check that
    keeps its history away from models and tools runs on restore and on every
    chat turn, server-side.
    """
    repo = _get_repo()
    if repo is None:
        return {"error": _chat_history_error()}

    # A conversation with a run in flight (issue #884) is ahead of its stored
    # record: the run's session holds the prompt that started the turn and
    # every tool row so far, and nothing reaches the repository until the turn
    # ends. Prefer that live view; fall back to the store otherwise, so a
    # conversation the sidebar shows as "Running" never reads as missing.
    live = await _in_flight_conversation(conversation_id, current_user)
    conversation = live if live and live.get("messages") else None
    if conversation is None:
        # The stored record, or -- for a run whose session exists but has
        # not appended its prompt yet -- the (still empty) live one, which is
        # a real conversation and must not read as missing.
        conversation = repo.get_conversation(conversation_id, current_user) or live
    if conversation is not None and live and live.get("run_elsewhere") and conversation is not live:
        # The run is live on another replica (issue #1219): the stored record
        # is the last saved turn, and the client must not treat it as final.
        conversation = {
            **conversation,
            "run_elsewhere": True,
            "run_id": live.get("run_id"),
            "run_status": live.get("run_status"),
        }
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if compliance_level is not None:
        refusal = _classification_refusal(conversation, compliance_level, current_user)
        if refusal:
            return JSONResponse(
                status_code=409,
                content={
                    "detail": refusal,
                    "error_type": conv_class.ERROR_CODE,
                    "id": conversation.get("id"),
                    "data_classification": conversation.get("data_classification"),
                    "data_classification_state": conv_class.binding_from_record(conversation)["state"],
                },
            )
    from atlas.application.chat.runs.execution_state import attach_execution

    attached = await attach_execution(conversation, current_user)
    return attached if attached is not None else conversation


@router.get("/{conversation_id}/usage")
async def get_conversation_usage(
    conversation_id: str,
    compliance_level: Optional[str] = Query(default=None),
    current_user: str = Depends(get_current_user),
):
    """Historical model and usage of one conversation (issue #1328).

    Per message: provider, model, input/output/cached/reasoning tokens, LLM
    call count, latency, time to first token, finish reason, status and the
    per-call breakdown; per conversation: totals, state and files. A value
    that was never recorded is ``null`` -- unknown, not zero. The stored
    record only (a turn still running is not in it yet). Refused like the
    conversation itself when ``compliance_level`` does not permit it.
    """
    repo = _get_repo()
    if repo is None:
        return {"error": _chat_history_error()}
    if compliance_level is not None:
        conversation = repo.get_conversation(conversation_id, current_user)
        if conversation is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        refusal = _classification_refusal(conversation, compliance_level, current_user)
        if refusal:
            return JSONResponse(
                status_code=409,
                content={
                    "detail": refusal,
                    "error_type": conv_class.ERROR_CODE,
                    "id": conversation.get("id"),
                    "data_classification": conversation.get("data_classification"),
                    "data_classification_state": conv_class.binding_from_record(conversation)["state"],
                },
            )
    usage = repo.get_conversation_usage(conversation_id, current_user)
    if usage is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return usage


@router.patch("/{conversation_id}/state")
async def update_state(
    conversation_id: str,
    body: UpdateStateRequest,
    current_user: str = Depends(get_current_user),
):
    """Pin/unpin or archive/unarchive one of the user's conversations (issue #1328)."""
    repo = _get_repo()
    if repo is None:
        return {"error": _chat_history_error()}
    if body.pinned is None and body.archived is None:
        raise HTTPException(status_code=400, detail="Nothing to update: give pinned and/or archived")
    state = repo.set_conversation_state(
        conversation_id, current_user, pinned=body.pinned, archived=body.archived
    )
    if state is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return state


def _classification_refusal(conversation, compliance_level: str, user_email: str):
    """Why the conversation may not be opened at ``compliance_level``, or None."""
    from atlas.core.compliance import get_compliance_manager
    from atlas.infrastructure.app_factory import app_factory

    settings = app_factory.get_config_manager().app_settings
    enabled = getattr(settings, "feature_compliance_levels_enabled", False) is True
    mgr = get_compliance_manager()
    active = None
    if enabled and compliance_level:
        active = mgr.validate_compliance_level(compliance_level, context="conversation fetch")
        if not active:
            return "The selected compliance level is not defined on this deployment."
    binding = conv_class.binding_from_record(conversation)
    refusal = conv_class.resume_refusal(
        binding, active, compliance_enabled=enabled, compliance_mgr=mgr
    )
    if refusal:
        conv_class.audit_refusal(
            "fetch", conversation.get("id"), user_email, binding, active
        )
    return refusal


async def _in_flight_conversation(conversation_id: str, user_email: str):
    from atlas.application.chat.runs import get_run_registry
    from atlas.application.chat.runs.in_flight import in_flight_conversation
    from atlas.infrastructure.app_factory import app_factory

    session_repository = getattr(app_factory, "session_repository", None)
    return await in_flight_conversation(
        session_repository, get_run_registry(), conversation_id, user_email
    )


@router.delete("/{conversation_id}")
async def delete_conversation(
    conversation_id: str,
    current_user: str = Depends(get_current_user),
):
    """Delete a single conversation."""
    repo = _get_repo()
    if repo is None:
        return {"error": _chat_history_error()}

    deleted = repo.delete_conversation(conversation_id, current_user)
    if deleted:
        from atlas.application.chat.runs.execution_state import forget_conversations

        await forget_conversations(current_user, [conversation_id])
    return {"deleted": deleted}


@router.post("/delete")
async def delete_multiple_conversations(
    body: DeleteMultipleRequest,
    current_user: str = Depends(get_current_user),
):
    """Delete multiple conversations."""
    repo = _get_repo()
    if repo is None:
        return {"error": _chat_history_error()}

    count = repo.delete_conversations(body.ids, current_user)
    from atlas.application.chat.runs.execution_state import forget_conversations

    # Only the caller's projections are touched, so naming an id the caller
    # does not own deletes nothing of anyone else's.
    await forget_conversations(current_user, list(body.ids))
    return {"deleted_count": count}


@router.delete("")
async def delete_all_conversations(
    current_user: str = Depends(get_current_user),
):
    """Delete all conversations for the authenticated user."""
    repo = _get_repo()
    if repo is None:
        return {"error": _chat_history_error()}

    count = repo.delete_all_conversations(current_user)
    from atlas.application.chat.runs.execution_state import forget_conversations

    await forget_conversations(current_user)
    return {"deleted_count": count}


@router.post("/{conversation_id}/tags")
async def add_tag(
    conversation_id: str,
    body: AddTagRequest,
    current_user: str = Depends(get_current_user),
):
    """Add a tag to a conversation."""
    repo = _get_repo()
    if repo is None:
        return {"error": _chat_history_error()}

    tag_id = repo.add_tag(conversation_id, body.name, current_user)
    if tag_id is None:
        return {"error": "Conversation not found"}
    return {"tag_id": tag_id, "name": body.name}


@router.delete("/{conversation_id}/tags/{tag_id}")
async def remove_tag(
    conversation_id: str,
    tag_id: str,
    current_user: str = Depends(get_current_user),
):
    """Remove a tag from a conversation."""
    repo = _get_repo()
    if repo is None:
        return {"error": _chat_history_error()}

    removed = repo.remove_tag(conversation_id, tag_id, current_user)
    return {"removed": removed}


@router.patch("/{conversation_id}/title")
async def update_title(
    conversation_id: str,
    body: UpdateTitleRequest,
    current_user: str = Depends(get_current_user),
):
    """Update the title of a conversation."""
    repo = _get_repo()
    if repo is None:
        return {"error": _chat_history_error()}

    updated = repo.update_title(conversation_id, body.title, current_user)
    return {"updated": updated}


@router.get("/tags/list")
async def list_tags(
    current_user: str = Depends(get_current_user),
):
    """List all tags for the authenticated user."""
    repo = _get_repo()
    if repo is None:
        return {"tags": [], "error": _chat_history_error()}

    tags = repo.list_tags(current_user)
    return {"tags": tags}
