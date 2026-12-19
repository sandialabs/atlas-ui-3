"""Utilities for comparing user identity values."""

from contextvars import ContextVar
from typing import Any, Optional


def normalize_user_email(user_email: Optional[str]) -> str:
    """Normalize user emails for case-insensitive identity comparisons.

    Returns an empty string for missing or blank values. Callers that must
    reject missing identity should check for a truthy user value first.
    """
    return user_email.strip().lower() if user_email else ""


def require_user_email(user_email: Optional[str]) -> str:
    """Normalize ``user_email``, refusing an identity that is blank.

    Per-user stores key rows by the normalized identity; a blank one would be
    shared by every caller without an identity.
    """
    normalized = normalize_user_email(user_email)
    if not normalized:
        raise ValueError("A user identity is required")
    return normalized


# The stable directory object id of the authenticated user (Entra ``oid``),
# when the login carried one (issue #1328). Set where an OIDC login session
# authenticates a request or socket; tasks started afterwards inherit it, so a
# chat turn can record it on the conversation it saves. Unknown is None.
_current_user_oid: ContextVar[Optional[str]] = ContextVar("atlas_user_oid", default=None)
_OID_MAX_CHARS = 64


def user_oid_from_claims(claims: Any) -> Optional[str]:
    """The ``oid`` claim of an ID token, if it is a plausible identifier."""
    if not isinstance(claims, dict):
        return None
    value = claims.get("oid")
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > _OID_MAX_CHARS or not all(c.isalnum() or c == "-" for c in value):
        return None
    return value


def set_current_user_oid(oid: Optional[str]) -> None:
    _current_user_oid.set(oid or None)


def current_user_oid() -> Optional[str]:
    return _current_user_oid.get()
