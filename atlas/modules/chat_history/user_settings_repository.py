"""Repository for per-user working-context settings (issue #1306).

One row per user holds a small, closed JSON document (active workspace,
selected tools/prompts/data sources, RAG toggle, active prompt, selected
model, agent mode, security-level filter, theme preferences) so a user's
working context follows them across browsers and devices.

Writes use optimistic concurrency, enforced by the database rather than by
in-process locks so they are safe across replicas: the first write is a
primary-key INSERT (a concurrent insert loses with ``IntegrityError``), every
later write is ``UPDATE ... WHERE user_email = ? AND version = ?`` and a
zero returned rows mean someone else wrote first. Both surface as
``SettingsVersionConflict`` carrying the current state.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from atlas.core.theme_policy import KNOWN_THEME_IDS
from atlas.core.user_identity import require_user_email

from .models import UserSettingsRecord
from .prompt_library_storage import is_transient_conflict
from .workspace_repository import (
    MAX_SELECTION_KEY_LEN,
    StorageCommitUncertain,
    _iso_utc,
    _normalize_key_list,
)

logger = logging.getLogger(__name__)

MAX_WORKSPACE_ID_LEN = 64

_LIST_KEYS = ("selected_tools", "selected_prompts", "selected_data_sources")
_BOOL_KEYS = ("rag_enabled", "agent_mode_enabled", "auto_approve_tools", "use_memory")
# key -> max length for optional string values
_STRING_KEYS = {
    "active_workspace_id": MAX_WORKSPACE_ID_LEN,
    "active_prompt_key": MAX_SELECTION_KEY_LEN,
    "selected_model": MAX_SELECTION_KEY_LEN,
    # The security-level filter roams with the selections it governs: a
    # browser applying its own remembered level would prune restored
    # selections and save the pruned set over the account's.
    "compliance_level_filter": MAX_SELECTION_KEY_LEN,
}

# key -> the values it may take. Absent or invalid values are dropped, never
# stored; these keys have no "cleared" state.
_ENUM_KEYS = {
    # Where conversations are kept: a preference the user chooses, so it
    # follows them like their selections.
    "save_mode": ("none", "local", "server"),
    "theme": KNOWN_THEME_IDS,
    # Match themeCustomization.js. Each option is independently mergeable;
    # its default is also an explicit choice (reset), not a missing value.
    "theme_accent": ("theme", "blue", "emerald", "amber", "violet", "rose"),
    "theme_density": ("comfortable", "compact"),
    "theme_width": ("full", "narrow"),
    "theme_font": ("theme", "sans", "serif", "mono", "readable"),
}

ALLOWED_KEYS = (
    frozenset(_LIST_KEYS) | frozenset(_BOOL_KEYS) | frozenset(_STRING_KEYS) | frozenset(_ENUM_KEYS)
)


class SettingsVersionConflict(Exception):
    """The settings changed since the caller read them."""

    def __init__(self, current_state: Dict[str, Any]):
        super().__init__("User settings were changed concurrently")
        self.current_state = current_state


_INVALID = object()


def _normalize_optional_string(value: Any, max_len: int) -> Any:
    """Return the stripped string, ``None`` for an explicit clear, or ``_INVALID``."""
    if value is None:
        return None
    if not isinstance(value, str):
        return _INVALID
    value = value.strip()
    if not value or len(value) > max_len:
        return _INVALID
    return value


def normalize_settings(changes: Any) -> Dict[str, Any]:
    """Return only the recognized keys present in ``changes``, normalized.

    Unknown keys are dropped. A key that is absent stays absent so the client
    keeps its own default for settings the user never saved. For the optional
    string keys an explicit ``None`` is kept (it clears the value), while a
    present but invalid value (wrong type, blank, over the length cap) is
    dropped rather than coerced to ``None``. List and bool keys have no
    "cleared" state: anything that is not a real list (or a non-empty list with
    no valid entry) or a real boolean is dropped.
    """
    if not isinstance(changes, dict):
        return {}
    out: Dict[str, Any] = {}
    for key, value in changes.items():
        if key in _LIST_KEYS:
            # Only a real list is a selection. ``None``, a non-list, or a
            # non-empty list whose every entry is invalid is dropped, so a
            # malformed value can never wipe a saved selection. An empty
            # list is a deliberate "nothing selected" and is kept.
            if not isinstance(value, list):
                continue
            items = _normalize_key_list(value)
            if value and not items:
                continue
            out[key] = items
        elif key in _BOOL_KEYS:
            # Only a real boolean: ``bool("false")`` is True, so coercing
            # would turn a malformed "off" (e.g. auto-approval) on.
            if isinstance(value, bool):
                out[key] = value
        elif key in _STRING_KEYS:
            normalized = _normalize_optional_string(value, _STRING_KEYS[key])
            # An explicit None is a deliberate clear. A present-but-invalid
            # value is dropped so it can never clear the stored value.
            if normalized is not _INVALID:
                out[key] = normalized
        elif key in _ENUM_KEYS:
            if isinstance(value, str) and value in _ENUM_KEYS[key]:
                out[key] = value
    return out


def _loads(raw: Optional[str]) -> Dict[str, Any]:
    try:
        return normalize_settings(json.loads(raw)) if raw else {}
    except (TypeError, ValueError):
        logger.warning("user_settings row has unreadable settings_json")
        return {}


def _state(record: Optional[UserSettingsRecord]) -> Dict[str, Any]:
    if record is None:
        return {"settings": {}, "version": 0, "updated_at": None}
    return {
        "settings": _loads(record.settings_json),
        "version": record.version,
        "updated_at": _iso_utc(record.updated_at),
    }


class UserSettingsRepository:
    """Reads and writes the per-user settings document."""

    def __init__(self, session_factory: sessionmaker):
        self._session_factory = session_factory

    def _get_session(self) -> Session:
        return self._session_factory()

    def get_settings(self, user_email: str) -> Dict[str, Any]:
        """Return ``{"settings", "version", "updated_at"}``; version 0 means unsaved."""
        user_email = require_user_email(user_email)
        with self._get_session() as session:
            return _state(session.get(UserSettingsRecord, user_email))

    def update_settings(
        self, user_email: str, changes: Any, expected_version: int
    ) -> Dict[str, Any]:
        """Merge ``changes`` into the stored document if the version still matches.

        Raises ``SettingsVersionConflict`` (with the current state) when the
        stored version is not ``expected_version``.
        """
        user_email = require_user_email(user_email)
        normalized = normalize_settings(changes)
        now = datetime.now(timezone.utc)

        with self._get_session() as session:
            if expected_version == 0:
                if not normalized:
                    # Every change normalized away: do not create a row (and
                    # burn version 1) for nothing. A stale client that thinks
                    # nothing is saved adopts the row that exists.
                    current = _state(session.get(UserSettingsRecord, user_email))
                    if current["version"] == 0:
                        return current
                    raise SettingsVersionConflict(current)
                record = UserSettingsRecord(
                    user_email=user_email,
                    settings_json=json.dumps(normalized),
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(record)

                def _fail(exc: SQLAlchemyError, *, at_commit: bool) -> None:
                    try:
                        session.rollback()
                    except Exception:
                        logger.warning("Rollback after failed settings insert also failed", exc_info=True)
                    refused = isinstance(exc, IntegrityError) or is_transient_conflict(exc)
                    if not refused:
                        if at_commit:
                            # The connection may have dropped after the server
                            # committed, so it must not be reported as "not saved".
                            raise StorageCommitUncertain("Settings commit outcome is unknown") from exc
                        raise exc
                    # A refused insert: PostgreSQL reports the lost race as
                    # IntegrityError, DuckDB as a TransactionException. The
                    # row that exists now is what makes it a conflict.
                    current = self.get_settings(user_email)
                    if current["version"] == 0:
                        raise exc
                    raise SettingsVersionConflict(current) from None

                # The INSERT runs on its own first: a statement that fails is
                # definitely not saved; only a failed commit leaves the
                # outcome unknown.
                try:
                    session.flush()
                except SQLAlchemyError as exc:
                    _fail(exc, at_commit=False)
                try:
                    session.commit()
                except SQLAlchemyError as exc:
                    _fail(exc, at_commit=True)
                # Built from the values just inserted: a refresh after commit
                # is another round trip that can fail after the write landed.
                return {
                    "settings": normalized,
                    "version": 1,
                    "updated_at": _iso_utc(now),
                }

            record = session.get(UserSettingsRecord, user_email)
            if record is None or record.version != expected_version:
                raise SettingsVersionConflict(_state(record))
            merged = {**_loads(record.settings_json), **normalized}
            if merged == _loads(record.settings_json):
                # Nothing changes: keep the version, so other devices are not
                # pushed into a needless 409.
                return _state(record)
            try:
                result = session.execute(
                    update(UserSettingsRecord)
                    .where(
                        UserSettingsRecord.user_email == user_email,
                        UserSettingsRecord.version == expected_version,
                    )
                    .values(
                        settings_json=json.dumps(merged),
                        version=expected_version + 1,
                        updated_at=now,
                    )
                    # RETURNING, not rowcount: DuckDB's driver reports rowcount
                    # -1 for UPDATE, so only returned rows say the
                    # compare-and-set matched.
                    .returning(UserSettingsRecord.version)
                    .execution_options(synchronize_session=False)
                )
                if len(result.fetchall()) != 1:
                    session.rollback()
                    raise SettingsVersionConflict(self.get_settings(user_email))
            except SQLAlchemyError as exc:
                if not is_transient_conflict(exc):
                    raise
                # Concurrent write-write conflict (DuckDB TransactionException,
                # PostgreSQL serialization failure): someone else wrote first.
                session.rollback()
                raise SettingsVersionConflict(self.get_settings(user_email)) from None
            try:
                session.commit()
            except SQLAlchemyError as exc:
                try:
                    session.rollback()
                except Exception:
                    logger.warning("Rollback after failed settings commit also failed", exc_info=True)
                if is_transient_conflict(exc):
                    # Refused at commit: definitely not stored.
                    raise SettingsVersionConflict(self.get_settings(user_email)) from None
                # Any other commit failure leaves the outcome unknown (the
                # connection may have dropped after the server committed), so
                # it must not be reported as "not saved".
                raise StorageCommitUncertain("Settings commit outcome is unknown") from exc
            return {
                "settings": merged,
                "version": expected_version + 1,
                "updated_at": _iso_utc(now),
            }

    def delete_settings(self, user_email: str) -> bool:
        """Delete the user's settings row. Returns True if one was removed."""
        user_email = require_user_email(user_email)
        with self._get_session() as session:
            record = session.get(UserSettingsRecord, user_email)
            if record is None:
                return False
            session.delete(record)
            session.commit()
            return True
