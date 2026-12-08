"""SQLAlchemy models for built-in memory.

Every table carries the partition keys ``user_email`` and ``classification``
(denormalized onto child rows too), so no query ever has to join to learn which
partition a row belongs to, and every query can filter on both. No database
foreign keys, for DuckDB compatibility; the memory repository enforces
referential integrity and the partition invariant.
"""

from sqlalchemy import Column, DateTime, Index, Integer, String, Text, UniqueConstraint

from .models import Base, _now_utc, _uuid_default


class MemoryTopicRecord(Base):
    """A curated topic, private to one (user, classification) partition."""

    __tablename__ = "memory_topics"

    id = Column(String(36), primary_key=True, default=_uuid_default)
    user_email = Column(String(255), nullable=False)
    classification = Column(String(100), nullable=False)
    name = Column(String(64), nullable=False)
    description = Column(String(400), nullable=False)
    justification = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), default=_now_utc, nullable=False)

    __table_args__ = (
        UniqueConstraint("user_email", "classification", "name", name="uq_memory_topic_partition_name"),
    )


class MemoryRecord(Base):
    """One fact: a one-sentence summary plus a Markdown body."""

    __tablename__ = "memories"

    id = Column(String(36), primary_key=True, default=_uuid_default)
    user_email = Column(String(255), nullable=False)
    classification = Column(String(100), nullable=False)
    summary = Column(String(300), nullable=False)
    body = Column(Text, nullable=False)
    confidence = Column(String(20), nullable=False, default="stated")
    created_at = Column(DateTime(timezone=True), default=_now_utc, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_now_utc, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    invalidated_at = Column(DateTime(timezone=True), nullable=True)
    invalidation_reason = Column(Text, nullable=True)
    superseded_by_id = Column(String(36), nullable=True)
    # Set by the user in the Memory tab: hidden from every model-facing path
    # until re-enabled. Reversible, unlike invalidation.
    disabled_at = Column(DateTime(timezone=True), nullable=True)
    revision = Column(Integer, nullable=False, default=1)
    source_conversation_id = Column(String(36), nullable=True)

    __table_args__ = (
        Index("ix_memories_partition_updated", "user_email", "classification", "updated_at"),
    )


class MemoryTopicMemberRecord(Base):
    """A memory filed under a topic (same partition on both sides)."""

    __tablename__ = "memory_topic_members"

    memory_id = Column(String(36), primary_key=True)
    topic_id = Column(String(36), primary_key=True)
    user_email = Column(String(255), nullable=False)
    classification = Column(String(100), nullable=False)

    __table_args__ = (
        Index("ix_memory_topic_members_partition_topic", "user_email", "classification", "topic_id"),
    )


class MemoryRevisionRecord(Base):
    """A snapshot of a memory after every change, for history and audit."""

    __tablename__ = "memory_revisions"

    id = Column(String(36), primary_key=True, default=_uuid_default)
    memory_id = Column(String(36), nullable=False, index=True)
    user_email = Column(String(255), nullable=False)
    classification = Column(String(100), nullable=False)
    revision = Column(Integer, nullable=False)
    change_kind = Column(String(120), nullable=False)
    actor = Column(String(10), nullable=False)
    note = Column(Text, nullable=True)
    summary = Column(String(300), nullable=False)
    body = Column(Text, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    topics_json = Column(Text, nullable=True)
    changed_at = Column(DateTime(timezone=True), default=_now_utc, nullable=False)

    __table_args__ = (
        UniqueConstraint("memory_id", "revision", name="uq_memory_revision_number"),
    )
