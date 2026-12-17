"""Topic operations for built-in memory: list, create (with the near-duplicate
guard), suggest and delete. Everything is scoped to one partition.

Topics are cheap to reuse and costly to fragment, so the friction sits on the
fragmenting side: a new topic whose name or description is close to an
existing one is refused unless the justification names each similar topic.
"""

from __future__ import annotations

import difflib
import re
from typing import Dict, List, Optional

from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from atlas.modules.chat_history.memory_models import (
    MemoryRecord,
    MemoryTopicMemberRecord,
    MemoryTopicRecord,
)

from .memory_partition import MemoryPartition
from .memory_policy import (
    NEAR_DUPLICATE_RATIO,
    STOPWORDS,
    MemoryPolicyError,
    iso,
    require_min_topics,
    stem,
    utcnow,
    validate_justification,
    validate_topic_description,
    validate_topic_name,
)


def _in_partition(model, partition: MemoryPartition):
    return (
        model.user_email == partition.user_email,
        model.classification == partition.classification,
    )


def topic_rows(session: Session, partition: MemoryPartition) -> List[MemoryTopicRecord]:
    return (
        session.query(MemoryTopicRecord)
        .filter(*_in_partition(MemoryTopicRecord, partition))
        .order_by(MemoryTopicRecord.name)
        .all()
    )


def resolve_topics(
    session: Session, partition: MemoryPartition, names: List[str]
) -> List[MemoryTopicRecord]:
    """Topic rows for ``names`` in this partition; refuses unknown names."""
    require_min_topics(names)
    by_name = {t.name: t for t in topic_rows(session, partition)}
    missing = [n for n in names if n not in by_name]
    if missing:
        hints = []
        for name in missing:
            close = difflib.get_close_matches(name, list(by_name), n=3, cutoff=0.5)
            hints.append(f"'{name}'" + (f" (did you mean {', '.join(close)}?)" if close else ""))
        raise MemoryPolicyError(
            "unknown topic(s): " + ", ".join(hints) + ". Topics are a curated list: call "
            "atlas_memory_list_topics, or atlas_memory_create_topic with a name, description "
            "and justification."
        )
    rows = [by_name[n] for n in names]
    lock_topics(session, partition, [t.id for t in rows])
    return rows


def lock_topics(session: Session, partition: MemoryPartition, topic_ids: List[str]) -> None:
    """Hold row locks on topics a write is about to file memories under.

    A no-op UPDATE: it waits for, and then conflicts with, a concurrent
    ``delete_topic`` (which deletes the row before checking it is unused), so
    a topic cannot vanish between being resolved and gaining memberships.
    """
    ids = sorted(set(topic_ids))
    locked = session.execute(
        update(MemoryTopicRecord)
        .where(*_in_partition(MemoryTopicRecord, partition), MemoryTopicRecord.id.in_(ids))
        .values(description=MemoryTopicRecord.description)
        .returning(MemoryTopicRecord.id)
    ).fetchall()
    if len(locked) != len(ids):
        raise MemoryPolicyError("a topic was deleted meanwhile; list topics and retry")


def topic_names_by_memory(
    session: Session, partition: MemoryPartition, memory_ids: List[str]
) -> Dict[str, List[str]]:
    """memory id -> sorted topic names, for memories of this partition only."""
    out: Dict[str, List[str]] = {mid: [] for mid in memory_ids}
    if not memory_ids:
        return out
    rows = (
        session.query(MemoryTopicMemberRecord.memory_id, MemoryTopicRecord.name)
        .join(MemoryTopicRecord, MemoryTopicRecord.id == MemoryTopicMemberRecord.topic_id)
        .filter(
            *_in_partition(MemoryTopicMemberRecord, partition),
            *_in_partition(MemoryTopicRecord, partition),
            MemoryTopicMemberRecord.memory_id.in_(memory_ids),
        )
        .all()
    )
    for memory_id, name in rows:
        out.setdefault(memory_id, []).append(name)
    for names in out.values():
        names.sort()
    return out


# Words of free text (descriptions, suggestion queries) in any script; letters
# and digits only, so "ops_notes" still splits like "ops-notes".
_DESC_WORD_RE = re.compile(r"[^\W_]+")


def _desc_tokens(text: str) -> set:
    return {t for t in _DESC_WORD_RE.findall((text or "").lower()) if t not in STOPWORDS}


def similar_topics(
    session: Session, partition: MemoryPartition, name: str, description: str = ""
) -> List[dict]:
    """Existing topics close to ``name`` by spelling, shared word or description."""
    name_tokens = set(name.split("-"))
    desc_tokens = _desc_tokens(description)
    hits = []
    for row in topic_rows(session, partition):
        ratio = difflib.SequenceMatcher(None, name, row.name).ratio()
        shared = name_tokens & set(row.name.split("-"))
        other_desc = _desc_tokens(row.description)
        overlap = len(desc_tokens & other_desc) / max(1, len(desc_tokens | other_desc))
        if ratio >= NEAR_DUPLICATE_RATIO or shared or overlap >= 0.5:
            hits.append({
                "name": row.name,
                "description": row.description,
                "name_similarity": round(ratio, 2),
                "shared_words": sorted(shared),
                "description_overlap": round(overlap, 2),
            })
    hits.sort(key=lambda h: (-h["name_similarity"], -h["description_overlap"], h["name"]))
    return hits


class MemoryTopicStore:
    """Topic CRUD for one partition at a time."""

    def __init__(self, session_factory):
        self._session_factory = session_factory

    def list_topics(self, partition: MemoryPartition, query: Optional[str] = None) -> List[dict]:
        now = utcnow()
        with self._session_factory() as session:
            topics = topic_rows(session, partition)
            counts = dict(
                session.query(MemoryTopicMemberRecord.topic_id, func.count())
                .join(MemoryRecord, MemoryRecord.id == MemoryTopicMemberRecord.memory_id)
                .filter(
                    *_in_partition(MemoryTopicMemberRecord, partition),
                    *_in_partition(MemoryRecord, partition),
                    MemoryRecord.invalidated_at.is_(None),
                    MemoryRecord.disabled_at.is_(None),
                    (MemoryRecord.expires_at.is_(None)) | (MemoryRecord.expires_at > now),
                )
                .group_by(MemoryTopicMemberRecord.topic_id)
                .all()
            )
            total = dict(
                session.query(MemoryTopicMemberRecord.topic_id, func.count())
                .filter(*_in_partition(MemoryTopicMemberRecord, partition))
                .group_by(MemoryTopicMemberRecord.topic_id)
                .all()
            )
        needle = (query or "").strip().lower()
        out = []
        for topic in topics:
            if needle and needle not in topic.name and needle not in topic.description.lower():
                continue
            out.append({
                "name": topic.name,
                "description": topic.description,
                "created_at": iso(topic.created_at),
                "active_count": int(counts.get(topic.id, 0)),
                "memory_count": int(total.get(topic.id, 0)),
            })
        return out

    def create_topic(
        self, partition: MemoryPartition, name: str, description: str, justification: str
    ) -> dict:
        slug = validate_topic_name(name)
        desc = validate_topic_description(description)
        just = validate_justification(justification)
        now = utcnow()
        with self._session_factory() as session:
            existing = (
                session.query(MemoryTopicRecord.id)
                .filter(*_in_partition(MemoryTopicRecord, partition), MemoryTopicRecord.name == slug)
                .first()
            )
            if existing:
                raise MemoryPolicyError(
                    f"topic '{slug}' already exists; use it instead of creating a duplicate"
                )
            near = similar_topics(session, partition, slug, desc)
            # A near-duplicate counts as named only as a whole slug.
            unaddressed = [
                h for h in near
                if not re.search(
                    r"(?<![a-z0-9-])" + re.escape(h["name"]) + r"(?![a-z0-9-])", just.lower()
                )
            ]
            if unaddressed:
                listing = "; ".join(f"'{h['name']}' ({h['description']})" for h in unaddressed)
                raise MemoryPolicyError(
                    f"topic '{slug}' looks close to existing topic(s): {listing}. Either use one "
                    "of them, or resubmit with a justification that names each of these topics "
                    "and states what would belong here but not there."
                )
            session.add(MemoryTopicRecord(
                user_email=partition.user_email,
                classification=partition.classification,
                name=slug,
                description=desc,
                justification=just,
                created_at=now,
            ))
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise MemoryPolicyError(
                    f"topic '{slug}' already exists; use it instead of creating a duplicate"
                ) from exc
        return {
            "name": slug,
            "description": desc,
            "created_at": iso(now),
            "compared_against": [h["name"] for h in near],
        }

    def suggest_topics(self, partition: MemoryPartition, text: str, limit: int = 5) -> List[dict]:
        """Existing topics whose name or description share words with ``text``."""
        seen: Dict[str, str] = {}
        for tok in _DESC_WORD_RE.findall((text or "").lower()):
            if tok not in STOPWORDS and len(tok) > 1:
                seen.setdefault(stem(tok), tok)
        if not seen:
            return []
        out = []
        for topic in self.list_topics(partition):
            topic_tokens = {stem(t) for t in topic["name"].split("-")}
            topic_tokens |= {stem(t) for t in _desc_tokens(topic["description"])}
            shared = seen.keys() & topic_tokens
            if not shared:
                continue
            out.append({
                "name": topic["name"],
                "description": topic["description"],
                "score": round(len(shared) / len(seen), 3),
                "why": "shares words: " + ", ".join(sorted(seen[s] for s in shared)[:3]),
                "active_count": topic["active_count"],
            })
        out.sort(key=lambda s: (-s["score"], s["name"]))
        return out[: max(1, min(int(limit or 5), 20))]

    def delete_topic(self, partition: MemoryPartition, name: str) -> bool:
        """Delete an unused topic. Refused while any memory is filed under it."""
        slug = str(name or "").strip().lower()
        with self._session_factory() as session:
            topic = (
                session.query(MemoryTopicRecord)
                .filter(*_in_partition(MemoryTopicRecord, partition), MemoryTopicRecord.name == slug)
                .first()
            )
            if topic is None:
                return False
            # Delete first, then check: the delete holds the row lock that a
            # concurrent write's lock_topics() waits on, so the check below
            # sees any memberships that write committed.
            session.query(MemoryTopicRecord).filter(
                *_in_partition(MemoryTopicRecord, partition), MemoryTopicRecord.id == topic.id
            ).delete(synchronize_session=False)
            in_use = (
                session.query(MemoryTopicMemberRecord.memory_id)
                .filter(
                    *_in_partition(MemoryTopicMemberRecord, partition),
                    MemoryTopicMemberRecord.topic_id == topic.id,
                )
                .first()
            )
            if in_use:
                session.rollback()
                raise MemoryPolicyError(
                    f"topic '{slug}' still has memories; move or delete them first"
                )
            session.commit()
        return True


__all__ = [
    "MemoryTopicStore",
    "require_min_topics",
    "resolve_topics",
    "similar_topics",
    "topic_names_by_memory",
    "topic_rows",
]
