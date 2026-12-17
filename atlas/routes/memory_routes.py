"""REST API for the Memory tab: built-in memory, managed by its owner.

Every endpoint works on exactly one partition: the authenticated user at the
compliance level named by the ``classification`` query parameter. The server
canonicalizes and validates that level; with compliance levels enforced it is
required (memory is off without a level), and with them disabled it is ignored
and the user's single bucket is used. Nothing here ever merges partitions in a
response -- there is no "all levels" listing, search or export.

Users can do more than the model: see and switch disabled memories, edit every
field directly, and delete. Memory text is never logged.
"""

from __future__ import annotations

import json
import logging
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from atlas.core.log_sanitizer import get_current_user
from atlas.modules.memory.memory_partition import (
    MemoryPartition,
    MemoryUnavailable,
    resolve_partition,
)
from atlas.modules.memory.memory_policy import MemoryPolicyError, utcnow
from atlas.modules.memory.memory_repository import MemoryConflict, MemoryNotFound

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/memory", tags=["memory"])

_CLASSIFICATION = Query(
    default=None,
    max_length=100,
    description="Compliance level whose memories to use (required when levels are enforced).",
)


class CreateMemoryRequest(BaseModel):
    summary: str = Field(..., max_length=1000)
    body: str = Field(..., max_length=70_000)
    topics: List[str] = Field(default_factory=list, max_length=20)
    expires_at: Optional[str] = Field(default=None, max_length=64)
    confidence: Optional[str] = Field(default=None, max_length=20)


class UpdateMemoryRequest(BaseModel):
    summary: Optional[str] = Field(default=None, max_length=1000)
    body: Optional[str] = Field(default=None, max_length=70_000)
    topics: Optional[List[str]] = Field(default=None, max_length=20)
    expires_at: Optional[str] = Field(default=None, max_length=64)
    confidence: Optional[str] = Field(default=None, max_length=20)
    # Required: an edit applies only to the revision the editor last read, so
    # a stale tab can never silently overwrite a newer change.
    expected_revision: int = Field(..., ge=1)


class InvalidateRequest(BaseModel):
    reason: str = Field(..., max_length=2000)


class CreateTopicRequest(BaseModel):
    name: str = Field(..., max_length=100)
    description: str = Field(..., max_length=1000)
    justification: str = Field(..., max_length=2000)


def _factory():
    from atlas.infrastructure.app_factory import app_factory

    return app_factory


def _settings():
    return _factory().get_config_manager().app_settings


def _service():
    settings = _settings()
    if not settings.memory_effective:
        raise HTTPException(status_code=404, detail="Feature not enabled")
    service = getattr(_factory(), "memory_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail=_factory().chat_history_unavailable_reason())
    return service


def _partition(user: str, classification: Optional[str]) -> MemoryPartition:
    try:
        return resolve_partition(user, classification, _settings())
    except MemoryUnavailable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _call(fn, *args, **kwargs) -> Any:
    try:
        return fn(*args, **kwargs)
    except MemoryNotFound as exc:
        raise HTTPException(status_code=404, detail="Memory not found") from exc
    except MemoryConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except MemoryPolicyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _scope(partition: MemoryPartition) -> dict:
    return {"classification": partition.describe()}


# -- partition-wide ------------------------------------------------------------


@router.get("/status")
def memory_status(
    classification: Optional[str] = _CLASSIFICATION,
    current_user: str = Depends(get_current_user),
):
    service = _service()
    partition = _partition(current_user, classification)
    return {
        **_scope(partition),
        "count": service.memories.count(partition),
        "max": service.memories.max_per_partition,
        "read_only": bool(getattr(_settings(), "memory_read_only", False)),
    }


@router.get("/export")
def export_memories(
    classification: Optional[str] = _CLASSIFICATION,
    current_user: str = Depends(get_current_user),
):
    """One partition's memories and topics as a JSON download, labelled with its level.

    Streamed: a partition may hold thousands of memories of up to 64 KB each,
    so memories are read and written out in bounded batches rather than built
    into one response in memory. If the database fails part-way, the body is
    cut off and is not valid JSON, so a partial file cannot pass for a whole one.
    """
    service = _service()
    partition = _partition(current_user, classification)
    head = {
        "export_date": utcnow().isoformat(),
        **_scope(partition),
        "topics": service.list_topics(partition),
    }

    def body():
        yield json.dumps(head, ensure_ascii=False)[:-1] + ', "memories": ['
        try:
            for index, memory in enumerate(service.iter_export(partition)):
                yield ("," if index else "") + json.dumps(memory, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001 - headers are sent; end the body unfinished
            logger.error("Memory export failed part-way (%s)", type(exc).__name__)
            return
        yield "]}"

    label = "".join(c if c.isalnum() else "-" for c in partition.describe()).strip("-").lower()
    return StreamingResponse(
        body(),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="memories-{label or "export"}.json"'},
    )


@router.delete("")
def delete_all_memories(
    confirm: str = Query(..., description="Must be 'delete-all'"),
    classification: Optional[str] = _CLASSIFICATION,
    current_user: str = Depends(get_current_user),
):
    """Delete every memory of this partition (topics are kept)."""
    if confirm != "delete-all":
        raise HTTPException(status_code=400, detail="Pass confirm=delete-all to delete every memory")
    service = _service()
    partition = _partition(current_user, classification)
    deleted = service.delete_all(partition)
    logger.info("Memory partition cleared (%d memories)", deleted)
    return {**_scope(partition), "deleted": deleted}


# -- topics --------------------------------------------------------------------


@router.get("/topics")
def list_topics(
    classification: Optional[str] = _CLASSIFICATION,
    current_user: str = Depends(get_current_user),
):
    service = _service()
    partition = _partition(current_user, classification)
    return {**_scope(partition), "topics": service.list_topics(partition)}


@router.post("/topics")
def create_topic(
    body: CreateTopicRequest,
    classification: Optional[str] = _CLASSIFICATION,
    current_user: str = Depends(get_current_user),
):
    service = _service()
    partition = _partition(current_user, classification)
    topic = _call(service.create_topic, partition, body.name, body.description, body.justification)
    return {**_scope(partition), "topic": topic}


@router.delete("/topics/{name}")
def delete_topic(
    name: str,
    classification: Optional[str] = _CLASSIFICATION,
    current_user: str = Depends(get_current_user),
):
    service = _service()
    partition = _partition(current_user, classification)
    if not _call(service.delete_topic, partition, name):
        raise HTTPException(status_code=404, detail="Topic not found")
    return {**_scope(partition), "deleted": True}


# -- memories ------------------------------------------------------------------


@router.get("")
def list_memories(
    classification: Optional[str] = _CLASSIFICATION,
    q: Optional[str] = Query(default=None, max_length=500),
    topic: Optional[List[str]] = Query(default=None),
    include_invalidated: bool = True,
    include_expired: bool = True,
    scope: str = Query(default="full", pattern="^(summary|full)$"),
    limit: int = Query(default=100, ge=1, le=200),
    current_user: str = Depends(get_current_user),
):
    """The Memory tab's list and search; disabled memories are included and flagged."""
    service = _service()
    partition = _partition(current_user, classification)
    result = _call(
        service.search,
        partition,
        q,
        topic,
        include_expired=include_expired,
        include_invalidated=include_invalidated,
        scope=scope,
        limit=limit,
        for_model=False,
    )
    return {**_scope(partition), **result}


@router.post("")
def create_memory(
    body: CreateMemoryRequest,
    classification: Optional[str] = _CLASSIFICATION,
    current_user: str = Depends(get_current_user),
):
    service = _service()
    partition = _partition(current_user, classification)
    memory = _call(
        service.write,
        partition,
        summary=body.summary,
        body=body.body,
        topics=body.topics,
        expires_at=body.expires_at,
        confidence=body.confidence,
        actor="user",
    )
    return {**_scope(partition), "memory": memory}


@router.get("/{memory_id}")
def read_memory(
    memory_id: str,
    classification: Optional[str] = _CLASSIFICATION,
    current_user: str = Depends(get_current_user),
):
    service = _service()
    partition = _partition(current_user, classification)
    memory = _call(service.read, partition, memory_id, include_history=True, for_model=False)
    return {**_scope(partition), "memory": memory}


@router.patch("/{memory_id}")
def update_memory(
    memory_id: str,
    body: UpdateMemoryRequest,
    classification: Optional[str] = _CLASSIFICATION,
    current_user: str = Depends(get_current_user),
):
    service = _service()
    partition = _partition(current_user, classification)
    fields = body.model_dump(exclude_unset=True)
    expected = fields.pop("expected_revision")
    memory = _call(service.user_update, partition, memory_id, fields, expected)
    return {**_scope(partition), "memory": memory}


@router.post("/{memory_id}/disable")
def disable_memory(
    memory_id: str,
    classification: Optional[str] = _CLASSIFICATION,
    current_user: str = Depends(get_current_user),
):
    service = _service()
    partition = _partition(current_user, classification)
    memory = _call(service.set_disabled, partition, memory_id, True)
    return {**_scope(partition), "memory": memory}


@router.post("/{memory_id}/enable")
def enable_memory(
    memory_id: str,
    classification: Optional[str] = _CLASSIFICATION,
    current_user: str = Depends(get_current_user),
):
    service = _service()
    partition = _partition(current_user, classification)
    memory = _call(service.set_disabled, partition, memory_id, False)
    return {**_scope(partition), "memory": memory}


@router.post("/{memory_id}/invalidate")
def invalidate_memory(
    memory_id: str,
    body: InvalidateRequest,
    classification: Optional[str] = _CLASSIFICATION,
    current_user: str = Depends(get_current_user),
):
    service = _service()
    partition = _partition(current_user, classification)
    memory = _call(service.invalidate, partition, memory_id, reason=body.reason, actor="user")
    return {**_scope(partition), "memory": memory}


@router.delete("/{memory_id}")
def delete_memory(
    memory_id: str,
    classification: Optional[str] = _CLASSIFICATION,
    current_user: str = Depends(get_current_user),
):
    service = _service()
    partition = _partition(current_user, classification)
    if not service.delete(partition, memory_id):
        raise HTTPException(status_code=404, detail="Memory not found")
    return {**_scope(partition), "deleted": True}
