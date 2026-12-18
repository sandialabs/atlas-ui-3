"""Built-in memory facade used by the model-facing tools and the REST API.

Two kinds of caller, one rule set:

* The model (``actor="model"``) can search, read, write, edit, append and
  invalidate. It never sees disabled memories and cannot delete anything:
  retiring a memory with a reason is its only form of removal.
* The user (``actor="user"``, from the Memory tab) can also see disabled
  memories, switch them on and off, edit every field directly, and delete.

Both are held to the same policy (one-sentence summary, at least two topics,
valid expiry) and both are confined to the partition they were handed.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List, Optional

from .memory_partition import MemoryPartition
from .memory_policy import (
    MemoryPolicyError,
    normalize_topic_list,
    parse_expiry,
    parse_when,
    require_min_topics,
    utcnow,
    validate_body,
    validate_confidence,
    validate_reason,
    validate_summary,
)
from .memory_repository import DEFAULT_MAX_PER_PARTITION, MemoryRepository
from .memory_topics import MemoryTopicStore


def _optional_id(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise MemoryPolicyError("memory ids are strings; use the id returned by search or read")
    return value.strip()


class MemoryService:
    def __init__(self, session_factory, max_per_partition: int = DEFAULT_MAX_PER_PARTITION):
        self.memories = MemoryRepository(session_factory, max_per_partition=max_per_partition)
        self.topics = MemoryTopicStore(session_factory)

    # -- topics (shared by model and user) ------------------------------------

    def list_topics(self, partition: MemoryPartition, query: Optional[str] = None) -> List[dict]:
        return self.topics.list_topics(partition, query)

    def create_topic(self, partition, name, description, justification) -> dict:
        return self.topics.create_topic(partition, name, description, justification)

    def suggest_topics(self, partition, text, limit: int = 5) -> List[dict]:
        return self.topics.suggest_topics(partition, text, limit)

    def delete_topic(self, partition, name) -> bool:
        return self.topics.delete_topic(partition, name)

    # -- model-facing ---------------------------------------------------------

    def search(self, partition, query=None, topics=None, *, include_expired=False,
               include_invalidated=False, scope="summary", limit=20, for_model=True) -> dict:
        return self.memories.search(
            partition,
            query,
            topics,
            include_expired=include_expired,
            include_invalidated=include_invalidated,
            include_disabled=not for_model,
            scope=scope,
            limit=limit,
        )

    def read(self, partition, memory_id, *, include_history=False, for_model=True) -> dict:
        return self.memories.read(
            partition, _optional_id(memory_id) or "", for_model=for_model,
            include_history=include_history,
        )

    def write(self, partition, *, summary, body, topics, expires_at=None, confidence=None,
              actor="model", source_conversation_id=None) -> dict:
        now = utcnow()
        names = normalize_topic_list(topics)
        require_min_topics(names)
        return self.memories.write(
            partition,
            summary=validate_summary(summary),
            body=validate_body(body),
            topics=names,
            expires_at=parse_expiry(expires_at, now),
            confidence=validate_confidence(confidence),
            actor=actor,
            source_conversation_id=source_conversation_id,
        )

    def edit(self, partition, memory_id, *, old=None, new=None, replace_all=False,
             summary=None, expires_at=None, add_topics=None, remove_topics=None,
             note=None) -> dict:
        """The model's edit: exact-string body replacement plus metadata changes."""
        memory_id = _optional_id(memory_id) or ""
        current = self.memories.read(partition, memory_id, for_model=True)
        body = None
        changed = []
        if old is not None or new is not None:
            if old is None or new is None:
                raise MemoryPolicyError("old and new must be given together for a body edit")
            if not old:
                raise MemoryPolicyError("old must not be empty")
            count = current["body"].count(old)
            if count == 0:
                raise MemoryPolicyError(
                    "old text not found in body; read the memory and copy it exactly"
                )
            if count > 1 and not replace_all:
                raise MemoryPolicyError(
                    f"old text appears {count} times; make it unique or pass replace_all=true"
                )
            replaced = current["body"].replace(old, new) if replace_all else current["body"].replace(old, new, 1)
            body = validate_body(replaced)
            changed.append("body")
        new_summary = validate_summary(summary) if summary is not None else None
        if new_summary is not None:
            changed.append("summary")
        set_expiry = expires_at is not None
        expiry = parse_expiry(expires_at, utcnow()) if set_expiry else None
        if set_expiry:
            changed.append("expires_at")
        topics = None
        add = normalize_topic_list(add_topics)
        remove = set(normalize_topic_list(remove_topics))
        if add or remove:
            kept = [t for t in current["topics"] if t not in remove or t in add]
            topics = kept + sorted(t for t in add if t not in kept)
            changed.append("topics")
        if not changed:
            raise MemoryPolicyError(
                "nothing to change: give old/new, summary, expires_at, add_topics or remove_topics"
            )
        return self.memories.update(
            partition, memory_id,
            change_kind="edit:" + "+".join(changed), actor="model", for_model=True,
            summary=new_summary, body=body, topics=topics, expires_at=expiry,
            set_expiry=set_expiry, note=note, expected_revision=current["revision"],
        )

    def append(self, partition, memory_id, *, text, extend_expiry_to=None) -> dict:
        """Add to the body. Can only lengthen a memory's life, never shorten it."""
        memory_id = _optional_id(memory_id) or ""
        current = self.memories.read(partition, memory_id, for_model=True)
        addition = str(text or "").strip("\n")
        if not addition.strip():
            raise MemoryPolicyError("text to append must not be empty")
        body = validate_body(current["body"].rstrip("\n") + "\n\n" + addition)
        set_expiry = False
        expiry = None
        if extend_expiry_to is not None and current.get("expires_at") is not None:
            requested = parse_expiry(extend_expiry_to, utcnow())
            existing = parse_when(current["expires_at"], utcnow())
            if requested is None or requested > existing:
                expiry = requested
                set_expiry = True
        return self.memories.update(
            partition, memory_id, change_kind="append", actor="model", for_model=True,
            body=body, expires_at=expiry, set_expiry=set_expiry,
            expected_revision=current["revision"],
        )

    def invalidate(self, partition, memory_id, *, reason, superseded_by=None,
                   actor="model") -> dict:
        return self.memories.invalidate(
            partition,
            _optional_id(memory_id) or "",
            reason=validate_reason(reason),
            superseded_by=_optional_id(superseded_by),
            actor=actor,
            for_model=actor == "model",
        )

    # -- user-facing ----------------------------------------------------------

    def user_update(self, partition, memory_id, fields: Dict[str, Any],
                    expected_revision: Optional[int] = None) -> dict:
        """A direct edit from the Memory tab: any of summary, body, topics, expiry, confidence."""
        changed = []
        summary = body = topics = confidence = None
        set_expiry = False
        expiry = None
        if fields.get("summary") is not None:
            summary = validate_summary(fields["summary"])
            changed.append("summary")
        if fields.get("body") is not None:
            body = validate_body(fields["body"])
            changed.append("body")
        if fields.get("topics") is not None:
            topics = normalize_topic_list(fields["topics"])
            require_min_topics(topics)
            changed.append("topics")
        if "expires_at" in fields:
            set_expiry = True
            expiry = parse_expiry(fields["expires_at"], utcnow())
            changed.append("expires_at")
        if fields.get("confidence") is not None:
            confidence = validate_confidence(fields["confidence"])
            changed.append("confidence")
        if not changed:
            raise MemoryPolicyError("nothing to change")
        return self.memories.update(
            partition, _optional_id(memory_id) or "",
            change_kind="edit:" + "+".join(changed), actor="user", for_model=False,
            summary=summary, body=body, topics=topics, expires_at=expiry,
            set_expiry=set_expiry, confidence=confidence,
            expected_revision=expected_revision,
        )

    def set_disabled(self, partition, memory_id, disabled: bool) -> dict:
        return self.memories.set_disabled(partition, _optional_id(memory_id) or "", disabled)

    def delete(self, partition, memory_id) -> bool:
        return self.memories.delete(partition, _optional_id(memory_id) or "")

    def delete_all(self, partition) -> int:
        return self.memories.delete_partition(partition)

    def export(self, partition) -> List[dict]:
        return self.memories.export(partition)

    def iter_export(self, partition) -> Iterator[dict]:
        """Like ``export`` but in bounded batches, for streaming responses."""
        return self.memories.iter_export(partition)
