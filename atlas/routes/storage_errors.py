"""Shared request guards for per-user storage routes (issue #1306).

Workspace and settings routes report a commit whose outcome is unknown the
same way -- status 503, a "may have been saved" message and the
``X-Atlas-Commit-Uncertain`` header the browser keys its re-read on -- so the
two cannot drift apart.
"""

from fastapi import Depends, HTTPException

from atlas.core.log_sanitizer import get_current_user
from atlas.core.user_identity import normalize_user_email

COMMIT_UNCERTAIN_HEADER = "X-Atlas-Commit-Uncertain"


def commit_uncertain_error(detail: str) -> HTTPException:
    """The 503 for a write that may or may not have been stored."""
    return HTTPException(
        status_code=503,
        detail=detail,
        headers={COMMIT_UNCERTAIN_HEADER: "true"},
    )


def get_storage_user(current_user: str = Depends(get_current_user)) -> str:
    """The authenticated user, refused if it is blank once normalized.

    Rows are keyed by the normalized identity: a whitespace-only identity
    would normalize to ``""`` and let unrelated clients share one row.
    """
    if not normalize_user_email(current_user):
        raise HTTPException(status_code=401, detail="Not authenticated: missing user identity")
    return current_user


def log_storage_failure(log, message: str, exc: BaseException) -> None:
    """Log a storage failure by exception type only.

    Driver errors can carry bound user values and connection details in their
    text; the type names (of the error and of what caused it) are enough to
    tell the failures apart, without sending those values to log sinks.
    """
    types = [type(exc).__name__]
    cause = exc.__cause__ or exc.__context__
    if cause is not None:
        types.append(type(cause).__name__)
        orig = getattr(cause, "orig", None)
        if orig is not None:
            types.append(type(orig).__name__)
    orig = getattr(exc, "orig", None)
    if orig is not None:
        types.append(type(orig).__name__)
    log.error("%s (%s)", message, " <- ".join(types))
