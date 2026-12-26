"""Repository for the tools a user set to Always allow (issue #1310).

One row per user and tool. Every query is scoped to the normalized user, and
a removal deletes the row, so an approval that is gone leaves nothing a stale
device or another replica could bring back.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from atlas.core.user_identity import require_user_email
from atlas.domain.tool_auto_approval import MAX_ALWAYS_ALLOWED_TOOLS, AlwaysAllowListFull

from .models import ToolApprovalRecord
from .prompt_library_storage import is_transient_conflict
from .workspace_repository import _iso_utc

logger = logging.getLogger(__name__)

# One retry is enough: a conflict means another writer just stored the row, so
# the second attempt finds it.
_SAVE_ATTEMPTS = 2


class ToolApprovalRepository:
    """Reads and writes one user's Always allow approvals."""

    def __init__(self, session_factory: sessionmaker):
        self._session_factory = session_factory

    def _get_session(self) -> Session:
        return self._session_factory()

    def get_fingerprint(self, user_email: str, tool_name: str) -> Optional[str]:
        """The definition the user approved for ``tool_name``, or None."""
        user_email = require_user_email(user_email)
        with self._get_session() as session:
            return session.execute(
                select(ToolApprovalRecord.fingerprint).where(
                    ToolApprovalRecord.user_email == user_email,
                    ToolApprovalRecord.tool_name == tool_name,
                )
            ).scalar_one_or_none()

    def list_tools(self, user_email: str) -> List[Dict[str, Any]]:
        """The user's approvals, sorted by tool name."""
        user_email = require_user_email(user_email)
        with self._get_session() as session:
            rows = session.execute(
                select(ToolApprovalRecord.tool_name, ToolApprovalRecord.approved_at).where(
                    ToolApprovalRecord.user_email == user_email
                )
            ).all()
        return [
            {"tool_name": name, "approved_at": _iso_utc(approved_at)}
            for name, approved_at in sorted(rows, key=lambda row: row[0])
        ]

    def save(self, user_email: str, tool_name: str, fingerprint: str) -> None:
        """Approve ``tool_name`` as ``fingerprint`` describes it, replacing any
        earlier approval of the same tool.

        Raises ``AlwaysAllowListFull`` when a new tool would pass the cap. The
        count is per request, so simultaneous adds can exceed it by a few.
        """
        user_email = require_user_email(user_email)
        for attempt in range(_SAVE_ATTEMPTS):
            try:
                self._save_once(user_email, tool_name, fingerprint)
                return
            except SQLAlchemyError as exc:
                conflict = isinstance(exc, IntegrityError) or is_transient_conflict(exc)
                if not conflict or attempt == _SAVE_ATTEMPTS - 1:
                    raise

    def _save_once(self, user_email: str, tool_name: str, fingerprint: str) -> None:
        now = datetime.now(timezone.utc)
        with self._get_session() as session, session.begin():
            # RETURNING, not rowcount: DuckDB's driver reports rowcount -1.
            replaced = session.execute(
                update(ToolApprovalRecord)
                .where(
                    ToolApprovalRecord.user_email == user_email,
                    ToolApprovalRecord.tool_name == tool_name,
                )
                .values(fingerprint=fingerprint, approved_at=now)
                .returning(ToolApprovalRecord.tool_name)
                .execution_options(synchronize_session=False)
            ).fetchall()
            if replaced:
                return
            held = session.execute(
                select(func.count())
                .select_from(ToolApprovalRecord)
                .where(ToolApprovalRecord.user_email == user_email)
            ).scalar_one()
            if held >= MAX_ALWAYS_ALLOWED_TOOLS:
                raise AlwaysAllowListFull()
            session.add(
                ToolApprovalRecord(
                    user_email=user_email,
                    tool_name=tool_name,
                    fingerprint=fingerprint,
                    approved_at=now,
                )
            )

    def remove(self, user_email: str, tool_name: Optional[str] = None) -> int:
        """Delete one approval, or all of the user's when ``tool_name`` is None.

        Returns how many were removed; removing an absent one is not an error.
        """
        user_email = require_user_email(user_email)
        statement = delete(ToolApprovalRecord).where(ToolApprovalRecord.user_email == user_email)
        if tool_name is not None:
            statement = statement.where(ToolApprovalRecord.tool_name == tool_name)
        with self._get_session() as session, session.begin():
            removed = session.execute(
                statement.returning(ToolApprovalRecord.tool_name).execution_options(
                    synchronize_session=False
                )
            ).fetchall()
        return len(removed)
