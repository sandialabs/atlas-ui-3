"""Conversation and message metadata persistence (issue #1328).

Mixed into :class:`ConversationRepository`. Everything here is scoped to the
owning user exactly like the rest of the repository: a conversation id that
belongs to someone else reads as "not found", and nothing is ever written to
another user's rows.

What lives where:

* usage columns of ``conversation_messages`` are derived from each message's
  ``metadata.llm_usage`` on every save (the metadata stays the full record,
  the columns are the queryable copy);
* conversation totals are recomputed from those columns on every save;
* feedback columns are written only by :meth:`record_message_feedback` and
  carried across saves by message id, because a save replaces the rows;
* ``pinned_at`` / ``archived_at`` are written only by
  :meth:`set_conversation_state`;
* ``conversation_files`` rows are added by saves and removed only with the
  conversation.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy.orm import Session

from atlas.core.user_identity import normalize_user_email
from atlas.domain.messages.message_usage import (
    conversation_totals,
    usage_columns,
    usage_from_columns,
)

from .models import ConversationFileRecord, ConversationRecord, MessageRecord

logger = logging.getLogger(__name__)

FEEDBACK_COMMENT_MAX_CHARS = 5000
_FEEDBACK_COLUMNS = ("feedback_rating", "feedback_comment", "feedback_at")


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def conversation_state_fields(conv: ConversationRecord) -> Dict[str, Any]:
    """Pinned/archived state as listing and detail views publish it."""
    return {
        "pinned": conv.pinned_at is not None,
        "pinned_at": _iso(conv.pinned_at),
        "archived": conv.archived_at is not None,
        "archived_at": _iso(conv.archived_at),
    }


def conversation_usage_fields(conv: ConversationRecord) -> Dict[str, Any]:
    """Conversation usage totals; None values mean unknown, not zero."""
    return {
        "usage": {
            "input_tokens": conv.total_input_tokens,
            "output_tokens": conv.total_output_tokens,
            "cached_tokens": conv.total_cached_tokens,
            "reasoning_tokens": conv.total_reasoning_tokens,
            "llm_calls": conv.llm_call_count,
        }
    }


def message_metadata_fields(msg: MessageRecord) -> Dict[str, Any]:
    """The column-backed usage and feedback of one stored message."""
    fields: Dict[str, Any] = {"usage": usage_from_columns(msg)}
    if msg.feedback_rating is not None or msg.feedback_comment:
        fields["feedback"] = {
            "rating": msg.feedback_rating,
            "comment": msg.feedback_comment or "",
            "submitted_at": _iso(msg.feedback_at),
        }
    else:
        fields["feedback"] = None
    return fields


def file_fields(row: ConversationFileRecord) -> Dict[str, Any]:
    return {
        "filename": row.filename,
        "file_key": row.file_key,
        "content_type": row.content_type,
        "size_bytes": row.size_bytes,
        "source": row.source,
        "message_id": row.message_id,
        "owner": row.user_email,
        "created_at": _iso(row.created_at),
    }


class ConversationMetadataStore:
    """Metadata operations shared by the conversation repository."""

    _session_factory: Any

    # -- used by save_conversation ---------------------------------------
    @staticmethod
    def _stored_feedback(session: Session, conversation_id: str) -> Dict[str, Dict[str, Any]]:
        """Feedback on the stored rows, by message id, before a save replaces them."""
        rows = session.query(
            MessageRecord.id, MessageRecord.feedback_rating,
            MessageRecord.feedback_comment, MessageRecord.feedback_at,
        ).filter(
            MessageRecord.conversation_id == conversation_id,
            (MessageRecord.feedback_rating.isnot(None)) | (MessageRecord.feedback_comment.isnot(None)),
        ).all()
        return {
            row[0]: dict(zip(_FEEDBACK_COLUMNS, row[1:]))
            for row in rows
        }

    @staticmethod
    def _apply_totals(conv: ConversationRecord, column_rows: Iterable[Dict[str, Any]]) -> None:
        for name, value in conversation_totals(column_rows).items():
            setattr(conv, name, value)

    @staticmethod
    def _message_columns(msg: Dict[str, Any]) -> Dict[str, Any]:
        return usage_columns(msg.get("metadata"))

    @staticmethod
    def _record_files(
        session: Session,
        conversation_id: str,
        user_email: str,
        files: Optional[List[Dict[str, Any]]],
    ) -> None:
        """Associate files with the conversation; an existing association is kept."""
        if not files:
            return
        known = {
            row[0]
            for row in session.query(ConversationFileRecord.file_key).filter(
                ConversationFileRecord.conversation_id == conversation_id
            ).all()
        }
        for ref in files:
            if not isinstance(ref, dict):
                continue
            key = ref.get("file_key")
            filename = ref.get("filename")
            if not isinstance(key, str) or not key or not isinstance(filename, str) or not filename:
                continue
            if key in known:
                continue
            known.add(key)
            session.add(ConversationFileRecord(
                id=str(uuid.uuid4()),
                conversation_id=conversation_id,
                message_id=ref.get("message_id"),
                user_email=user_email,
                filename=filename[:500],
                file_key=key[:1024],
                content_type=ref.get("content_type"),
                size_bytes=ref.get("size_bytes"),
                source=ref.get("source"),
            ))

    @staticmethod
    def _files_for(session: Session, conversation_id: str) -> List[Dict[str, Any]]:
        rows = session.query(ConversationFileRecord).filter(
            ConversationFileRecord.conversation_id == conversation_id
        ).order_by(ConversationFileRecord.created_at, ConversationFileRecord.filename).all()
        return [file_fields(row) for row in rows]

    # -- owner operations -------------------------------------------------
    def _owned_row(
        self, session: Session, conversation_id: str, user_email: str, lock: bool = False
    ) -> Optional[ConversationRecord]:
        """The user's conversation row; ``lock`` takes the row lock saves take.

        A save replaces every message row from a snapshot of their feedback,
        holding the conversation row ``FOR UPDATE`` (PostgreSQL). A feedback
        or state write takes the same lock, so it lands either before the
        snapshot or after the replace -- never in between, where the save
        would silently write the old value back. DuckDB has no row locks;
        there a concurrent writer fails its commit instead.
        """
        query = session.query(ConversationRecord).filter(
            ConversationRecord.id == conversation_id,
            ConversationRecord.user_email == user_email,
        )
        if lock:
            bind = session.get_bind()
            if bind is not None and bind.dialect.name == "postgresql":
                query = query.with_for_update()
        return query.first()

    def set_conversation_state(
        self,
        conversation_id: str,
        user_email: str,
        pinned: Optional[bool] = None,
        archived: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        """Pin/unpin and archive/unarchive; returns the new state, None if not found.

        ``updated_at`` is not touched: organizing a conversation is not
        activity in it, and the listing order must not change.
        """
        user_email = normalize_user_email(user_email)
        with self._session_factory() as session:
            conv = self._owned_row(session, conversation_id, user_email, lock=True)
            if conv is None:
                return None
            now = datetime.now(timezone.utc)
            # Naming updated_at in the SET clause keeps the model's onupdate
            # hook from bumping it.
            values: Dict[str, Any] = {"updated_at": ConversationRecord.updated_at}
            if pinned is not None:
                values["pinned_at"] = (conv.pinned_at or now) if pinned else None
            if archived is not None:
                values["archived_at"] = (conv.archived_at or now) if archived else None
            session.query(ConversationRecord).filter(
                ConversationRecord.id == conversation_id,
                ConversationRecord.user_email == user_email,
            ).update(values, synchronize_session=False)
            session.commit()
            session.refresh(conv)
            return {"id": conv.id, **conversation_state_fields(conv)}

    def record_message_feedback(
        self,
        conversation_id: str,
        message_id: str,
        user_email: str,
        rating: int,
        comment: str = "",
    ) -> bool:
        """Store the owner's rating and comment on one of their messages."""
        user_email = normalize_user_email(user_email)
        with self._session_factory() as session:
            if self._owned_row(session, conversation_id, user_email, lock=True) is None:
                return False
            msg = session.query(MessageRecord).filter(
                MessageRecord.conversation_id == conversation_id,
                MessageRecord.id == message_id,
            ).first()
            if msg is None:
                return False
            msg.feedback_rating = rating
            msg.feedback_comment = (comment or "").strip()[:FEEDBACK_COMMENT_MAX_CHARS] or None
            msg.feedback_at = datetime.now(timezone.utc)
            session.commit()
            return True

    def get_conversation_usage(self, conversation_id: str, user_email: str) -> Optional[Dict[str, Any]]:
        """Per-message model and usage of one of the user's conversations.

        Reads only the column-backed record plus each message's full
        ``llm_usage`` (its per-call breakdown) -- never message content.
        """
        import json

        from atlas.domain.messages.message_usage import LLM_USAGE_METADATA_KEY

        user_email = normalize_user_email(user_email)
        with self._session_factory() as session:
            conv = self._owned_row(session, conversation_id, user_email)
            if conv is None:
                return None
            rows = session.query(MessageRecord).filter(
                MessageRecord.conversation_id == conversation_id,
            ).order_by(MessageRecord.sequence_number).all()
            messages = []
            for row in rows:
                fields = message_metadata_fields(row)
                if fields["usage"] is None and fields["feedback"] is None:
                    continue
                detail = None
                if row.metadata_json:
                    try:
                        meta = json.loads(row.metadata_json)
                    except (TypeError, ValueError):
                        meta = None
                    if isinstance(meta, dict) and isinstance(meta.get(LLM_USAGE_METADATA_KEY), dict):
                        detail = meta[LLM_USAGE_METADATA_KEY]
                messages.append({
                    "id": row.id,
                    "role": row.role,
                    "sequence_number": row.sequence_number,
                    "timestamp": _iso(row.timestamp),
                    **fields,
                    "llm_usage": detail,
                })
            return {
                "id": conv.id,
                "model": conv.model,
                "user_oid": conv.user_oid,
                **conversation_usage_fields(conv),
                **conversation_state_fields(conv),
                "messages": messages,
                "files": self._files_for(session, conversation_id),
            }
