"""SQLAlchemy models for chat history persistence.

Uses String(36) UUIDs and Text for JSON to maximize DuckDB compatibility.
No database-level foreign key constraints since DuckDB does not support
CASCADE or UPDATE on FK-constrained tables. Referential integrity is
enforced in the repository layer.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy models."""
    pass


def _uuid_default():
    return str(uuid.uuid4())


def _now_utc():
    return datetime.now(timezone.utc)


class ConversationRecord(Base):
    """A saved conversation (session snapshot)."""

    __tablename__ = "conversations"

    id = Column(String(36), primary_key=True, default=_uuid_default)
    user_email = Column(String(255), nullable=False, index=True)
    title = Column(String(500), nullable=True)
    model = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), default=_now_utc, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_now_utc, onupdate=_now_utc, nullable=False)
    message_count = Column(Integer, default=0, nullable=False)
    metadata_json = Column(Text, nullable=True)
    # Issue #1328 (migration 007). Every column is nullable and has no
    # default: a conversation saved before it existed reads as "unknown".
    # The user's stable directory object id (Entra ``oid``), when known.
    user_oid = Column(String(64), nullable=True)
    # Set by the owner; never touched by a chat save.
    pinned_at = Column(DateTime(timezone=True), nullable=True)
    archived_at = Column(DateTime(timezone=True), nullable=True)
    # Totals over the messages' usage columns, rewritten on every save. None
    # means no message of the conversation reported the value.
    total_input_tokens = Column(Integer, nullable=True)
    total_output_tokens = Column(Integer, nullable=True)
    total_cached_tokens = Column(Integer, nullable=True)
    total_reasoning_tokens = Column(Integer, nullable=True)
    llm_call_count = Column(Integer, nullable=True)

    __table_args__ = (
        Index("ix_conversations_user_updated", "user_email", "updated_at"),
    )


class MessageRecord(Base):
    """A single message within a conversation."""

    __tablename__ = "conversation_messages"

    id = Column(String(36), primary_key=True, default=_uuid_default)
    conversation_id = Column(String(36), nullable=False, index=True)
    role = Column(String(20), nullable=False)
    content = Column(Text, nullable=True)
    message_type = Column(String(50), nullable=True)
    timestamp = Column(DateTime(timezone=True), default=_now_utc, nullable=False)
    sequence_number = Column(Integer, nullable=False, default=0)
    metadata_json = Column(Text, nullable=True)
    # Issue #1328 (migration 007): the frequently queried part of the
    # message's ``metadata.llm_usage`` (see domain/messages/message_usage.py),
    # summed over every LLM call of the turn. None = not reported / unknown.
    llm_provider = Column(String(100), nullable=True)
    llm_model = Column(String(255), nullable=True)
    input_tokens = Column(Integer, nullable=True)
    output_tokens = Column(Integer, nullable=True)
    cached_tokens = Column(Integer, nullable=True)
    reasoning_tokens = Column(Integer, nullable=True)
    llm_call_count = Column(Integer, nullable=True)
    latency_ms = Column(Integer, nullable=True)
    time_to_first_token_ms = Column(Integer, nullable=True)
    finish_reason = Column(String(50), nullable=True)
    response_status = Column(String(20), nullable=True)
    # The owner's rating (-1, 0, 1) and comment, from POST /api/feedback with
    # a message reference. Carried across saves by message id.
    feedback_rating = Column(Integer, nullable=True)
    feedback_comment = Column(Text, nullable=True)
    feedback_at = Column(DateTime(timezone=True), nullable=True)


class ConversationFileRecord(Base):
    """A file a conversation used: uploaded by the user or made by a tool (#1328).

    One row per (conversation, storage key). ``message_id`` is the user prompt
    of the turn that first saved the file. ``user_email`` is the owner -- the
    conversation's owner, whose storage holds the file. Rows are added by
    saves and removed only with the conversation.
    """

    __tablename__ = "conversation_files"

    id = Column(String(36), primary_key=True, default=_uuid_default)
    conversation_id = Column(String(36), nullable=False, index=True)
    message_id = Column(String(36), nullable=True)
    user_email = Column(String(255), nullable=False)
    filename = Column(String(500), nullable=False)
    file_key = Column(String(1024), nullable=False)
    content_type = Column(String(255), nullable=True)
    size_bytes = Column(BigInteger, nullable=True)
    source = Column(String(10), nullable=True)
    created_at = Column(DateTime(timezone=True), default=_now_utc, nullable=False)

    __table_args__ = (
        UniqueConstraint("conversation_id", "file_key", name="uq_conversation_file_key"),
    )


class ConversationTagLink(Base):
    """Junction table for conversation-tag many-to-many relationship."""

    __tablename__ = "conversation_tags"

    conversation_id = Column(String(36), primary_key=True)
    tag_id = Column(String(36), primary_key=True)


class TagRecord(Base):
    """A user-defined tag for organizing conversations."""

    __tablename__ = "tags"

    id = Column(String(36), primary_key=True, default=_uuid_default)
    name = Column(String(100), nullable=False)
    user_email = Column(String(255), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), default=_now_utc, nullable=False)

    __table_args__ = (
        UniqueConstraint("name", "user_email", name="uq_tag_name_user"),
    )


class UserPromptRecord(Base):
    """A user-authored custom system prompt (prompt library entry).

    Each row is one reusable prompt belonging to a single user. When selected
    as the active prompt for a chat, its ``content`` replaces the default
    system prompt for that turn (see issue #153).
    """

    __tablename__ = "user_prompts"

    id = Column(String(36), primary_key=True, default=_uuid_default)
    user_email = Column(String(255), nullable=False, index=True)
    title = Column(String(200), nullable=False)
    content = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), default=_now_utc, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_now_utc, onupdate=_now_utc, nullable=False)

    __table_args__ = (
        Index("ix_user_prompts_user_updated", "user_email", "updated_at"),
    )


class UserWorkspaceRecord(Base):
    """A user-defined workspace: a named bundle of chat context selections.

    A workspace snapshots the prompt, RAG data sources, and MCP tool selections
    that belong together for one context (e.g. "Work", "Home", "Project A") so
    the user can switch between them in one click. The selections themselves
    live in ``config_json`` rather than in columns because their shape is owned
    by the frontend selection model and grows over time; the repository
    normalizes the payload on the way in so a malformed blob can never reach
    the UI.
    """

    __tablename__ = "user_workspaces"

    id = Column(String(36), primary_key=True, default=_uuid_default)
    user_email = Column(String(255), nullable=False, index=True)
    name = Column(String(200), nullable=False)
    description = Column(String(500), nullable=True)
    config_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime(timezone=True), default=_now_utc, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_now_utc, onupdate=_now_utc, nullable=False)

    __table_args__ = (
        Index("ix_user_workspaces_user_updated", "user_email", "updated_at"),
    )


class UserSettingsRecord(Base):
    """Per-user working-context preferences, one row per user.

    ``settings_json`` holds a closed, server-normalized document (active
    workspace, selections, model, agent mode). ``version`` is the optimistic
    concurrency token: every write bumps it and conditions on the version the
    client last read, so concurrent writers on different replicas cannot
    silently overwrite each other.
    """

    __tablename__ = "user_settings"

    user_email = Column(String(255), primary_key=True)
    settings_json = Column(Text, nullable=False, default="{}")
    version = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime(timezone=True), default=_now_utc, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_now_utc, onupdate=_now_utc, nullable=False)


# ---------------------------------------------------------------------------
# Team-shared prompt library (issue #1169)
#
# A registry entry is private to its owner until it is shared. Sharing is a set
# of grants: a group grant gives the members of an Atlas group (checked with
# ``atlas.core.auth.is_user_in_group``) permission to view and use published
# versions; a user grant names one identity and may also give edit or manage
# rights. Published versions are immutable rows -- the repository never issues
# an UPDATE against ``prompt_library_versions`` -- so a conversation that
# pinned a version id can always be shown the exact text it ran with.
# ---------------------------------------------------------------------------


class PromptLibraryPromptRecord(Base):
    """A prompt-library entry: metadata plus the owner's editable draft."""

    __tablename__ = "prompt_library_prompts"

    id = Column(String(36), primary_key=True, default=_uuid_default)
    owner_email = Column(String(255), nullable=False, index=True)
    title = Column(String(200), nullable=False)
    description = Column(String(1000), nullable=True)
    draft_content = Column(Text, nullable=False)
    # Optimistic-concurrency counters. ``draft_revision`` advances on every
    # draft change: saving and publishing name the revision the editor last
    # saw, so nobody publishes text they did not review. ``sharing_revision``
    # advances on every grant change, so a sharing update computed from a
    # stale view cannot restore a grant someone else just revoked.
    draft_revision = Column(Integer, nullable=False, default=1)
    sharing_revision = Column(Integer, nullable=False, default=0)
    # Denormalized pointer to the newest published version; the versions table
    # stays authoritative (unique on prompt_id + version_number).
    latest_version_id = Column(String(36), nullable=True)
    latest_version_number = Column(Integer, nullable=False, default=0)
    forked_from_prompt_id = Column(String(36), nullable=True)
    forked_from_version_id = Column(String(36), nullable=True)
    # Soft delete: an archived prompt is hidden and unusable for new turns,
    # but its versions stay readable for the conversations that pinned them.
    archived_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=_now_utc, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_now_utc, onupdate=_now_utc, nullable=False)

    __table_args__ = (
        Index("ix_prompt_library_prompts_owner_updated", "owner_email", "updated_at"),
    )


class PromptLibraryVersionRecord(Base):
    """One immutable published version of a prompt-library entry."""

    __tablename__ = "prompt_library_versions"

    id = Column(String(36), primary_key=True, default=_uuid_default)
    prompt_id = Column(String(36), nullable=False, index=True)
    version_number = Column(Integer, nullable=False)
    title = Column(String(200), nullable=False)
    content = Column(Text, nullable=False)
    change_description = Column(String(1000), nullable=True)
    author_email = Column(String(255), nullable=False)
    created_at = Column(DateTime(timezone=True), default=_now_utc, nullable=False)

    __table_args__ = (
        # Two concurrent publishes (two replicas, two tabs) race for the same
        # number; the loser's insert fails here and it retries with the next.
        UniqueConstraint("prompt_id", "version_number", name="uq_prompt_library_version_number"),
    )


class PromptLibraryGrantRecord(Base):
    """A sharing grant on a prompt-library entry.

    ``grantee_type`` is ``group`` (an Atlas group name exactly as configured
    -- external authorizers may be case-sensitive -- permission always ``use``) or ``user`` (a normalized identity, permission ``use``, ``edit`` or
    ``manage``). The owner is never a grant.
    """

    __tablename__ = "prompt_library_grants"

    id = Column(String(36), primary_key=True, default=_uuid_default)
    prompt_id = Column(String(36), nullable=False, index=True)
    grantee_type = Column(String(10), nullable=False)
    grantee = Column(String(255), nullable=False)
    permission = Column(String(10), nullable=False)
    created_by = Column(String(255), nullable=False)
    created_at = Column(DateTime(timezone=True), default=_now_utc, nullable=False)

    __table_args__ = (
        Index("ix_prompt_library_grants_grantee", "grantee_type", "grantee"),
        # One grant per grantee: concurrent sharing updates cannot leave two
        # rows (and two permissions) for the same group or user.
        UniqueConstraint("prompt_id", "grantee_type", "grantee", name="uq_prompt_library_grant"),
    )


class PromptLibraryAuditRecord(Base):
    """A durable governance event for a prompt-library entry.

    ``details_json`` carries non-sensitive change details only (field names,
    group names, version numbers) -- never prompt text.
    """

    __tablename__ = "prompt_library_audit_events"

    id = Column(String(36), primary_key=True, default=_uuid_default)
    prompt_id = Column(String(36), nullable=False, index=True)
    version_id = Column(String(36), nullable=True)
    event_type = Column(String(50), nullable=False)
    actor_email = Column(String(255), nullable=False)
    details_json = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=_now_utc, nullable=False)
    # Repeated events of one kind by one actor on one prompt within a time
    # window (today: ``use_denied``) are one row: ``dedup_key`` names the
    # window (unique), ``occurrences`` counts them and ``last_occurred_at`` is
    # the latest. Other events have no key and are one row each (migration 005).
    occurrences = Column(Integer, nullable=False, default=1, server_default="1")
    last_occurred_at = Column(DateTime(timezone=True), nullable=True)
    dedup_key = Column(String(160), nullable=True)

    __table_args__ = (
        Index("ix_prompt_library_audit_prompt_created", "prompt_id", "created_at"),
        Index("ix_prompt_library_audit_prompt_type_created", "prompt_id", "event_type", "created_at"),
        Index("uq_prompt_library_audit_dedup", "dedup_key", unique=True),
    )


class ConversationPromptPinMarker(Base):
    """A conversation that has, or had, a team-prompt pin (issue #1169).

    Written in the same transaction as the pin, and never removed while the
    conversation exists. It is consulted only when the conversation's
    metadata cannot be read: then a missing marker proves the conversation
    was never pinned (it behaves exactly as before the library existed),
    while a marker keeps it fail closed until the owner recovers it.
    """

    __tablename__ = "conversation_prompt_pin_markers"

    conversation_id = Column(String(36), primary_key=True)
    user_email = Column(String(255), nullable=False)
    first_pinned_at = Column(DateTime(timezone=True), default=_now_utc, nullable=False)
