"""Keeping an OIDC session's access token usable for its whole lifetime.

An Atlas login session lasts hours; the IdP's access token usually lasts
minutes. Without this, a session that is still perfectly valid would carry a
long-dead access token, and everything downstream of it -- delegation above
all -- would start failing partway through the session with no signal to the
user beyond a tool going unauthenticated.

The refresh token never leaves the server-side session store, so refreshing is
something only Atlas can do on the user's behalf.

Coordination across replicas (issue #1292)
------------------------------------------
Every replica may notice the same expiring token at once. Providers that
rotate refresh tokens accept each one exactly once, and some revoke the whole
grant when one is replayed, so two replicas refreshing together could end the
user's login. Refresh therefore runs under a per-session lock held in the
session store (Redis when shared): one replica refreshes, the others keep
serving the still-valid token or wait briefly for the new one. The result is
written compare-and-set, and a refused grant is checked against the stored
refresh token before the session is ended -- if another replica rotated it in
the meantime, the refusal was for a token that is already retired, not for
the user's login.

Store failures propagate as ``OIDCSessionStoreUnavailable``: the caller fails
closed instead of treating an unreachable store as "no session".
"""

import asyncio
import logging
import time
from typing import Optional

from atlas.core.oidc.client_authentication import (
    ClientAuthenticationError,
    build_client_credentials_from_settings,
)
from atlas.core.oidc.discovery import OIDCDiscoveryError, get_provider_metadata
from atlas.core.oidc.oidc_client import (
    TOKEN_TIMEOUT_SECONDS,
    OIDCFlowError,
    refresh_access_token,
)
from atlas.core.oidc.session import OIDCSession, normalize_user_id
from atlas.core.oidc.session_repository import (
    OIDCSessionStoreUnavailable,
    get_default_memory_repository,
    get_session_repository,
)

logger = logging.getLogger(__name__)

# A transient refresh failure briefly blocks further IdP attempts for the same
# session, on every replica. Without this cooldown, an IdP outage makes every
# queued request wait behind its own refresh timeout before failing.
REFRESH_FAILURE_COOLDOWN_SECONDS = 10.0

# The refresh lock outlives the slowest refresh (discovery plus the token
# request), so it cannot lapse while its holder is still talking to the IdP.
REFRESH_LOCK_TTL_SECONDS = 2 * TOKEN_TIMEOUT_SECONDS + 15.0

# How long a caller whose token has already expired waits for another
# replica's refresh to land before giving up on this request.
REFRESH_WAIT_SECONDS = TOKEN_TIMEOUT_SECONDS + 5.0
REFRESH_WAIT_POLL_SECONDS = 0.1

# Writing refreshed tokens is retried: the IdP has already retired the old
# refresh token, so losing this write would end the session at the next refresh.
TOKEN_WRITE_ATTEMPTS = 3
TOKEN_WRITE_BACKOFF_SECONDS = 0.2

# Token-endpoint errors that describe Atlas's client, not the user's grant.
_CLIENT_CONFIGURATION_ERRORS = frozenset(
    {"invalid_client", "unauthorized_client", "unsupported_grant_type"}
)
# Client errors that only mean "try later"; a new sign-in would not help.
_RETRY_LATER_ERRORS = frozenset({"temporarily_unavailable", "slow_down"})


def _still_valid(session: OIDCSession) -> bool:
    expires_at = session.access_token_expires_at
    return bool(session.access_token) and expires_at is not None and time.time() < expires_at


def forget_refresh_state(session_id: Optional[str]) -> None:
    """Drop process-local refresh bookkeeping (lock and failure cooldown).

    Removing a session from any store already clears its shared refresh
    state; this covers the in-memory repository's local maps.
    """
    get_default_memory_repository().forget_refresh_state(session_id)


async def _wait_for_concurrent_refresh(session_id: str) -> Optional[OIDCSession]:
    """Wait for another holder's refresh; return the session as it then stands."""
    repo = get_session_repository()
    deadline = time.monotonic() + REFRESH_WAIT_SECONDS
    while time.monotonic() < deadline:
        await asyncio.sleep(REFRESH_WAIT_POLL_SECONDS)
        current = await repo.get(session_id)
        if current is None or not current.access_token_needs_refresh():
            return current
        token = await repo.acquire_refresh_lock(session_id, 0.001)
        if token is not None:
            # The holder gave up (failure or lapse) without a new token.
            await repo.release_refresh_lock(session_id, token)
            return current
    return await repo.get(session_id)


async def ensure_fresh_access_token(
    session: OIDCSession, settings=None
) -> Optional[str]:
    """Return a usable access token for ``session``, refreshing if needed.

    Returns None when the token cannot be refreshed. An invalid grant also
    removes the login session and its delegated credentials; transient failures
    leave the session available for a later retry. Raises
    ``OIDCSessionStoreUnavailable`` when the session store cannot be reached.
    """
    repo = get_session_repository()
    current = await repo.get(session.session_id)
    if current is None:
        return None
    if not current.access_token_needs_refresh():
        return current.access_token

    if not current.refresh_token:
        logger.info("OIDC access token expired and the session has no refresh token")
        return None

    if settings is None:
        from atlas.infrastructure.app_factory import app_factory

        settings = app_factory.get_config_manager().app_settings

    lock_token = await repo.acquire_refresh_lock(session.session_id, REFRESH_LOCK_TTL_SECONDS)
    if lock_token is None:
        # A refresh is already in flight (here or on another replica). A
        # still-valid token is served right away instead of queueing behind
        # the IdP round trip; an expired one waits for the new token.
        if _still_valid(current):
            return current.access_token
        refreshed = await _wait_for_concurrent_refresh(session.session_id)
        if refreshed is None:
            return None
        if not refreshed.access_token_needs_refresh() or _still_valid(refreshed):
            return refreshed.access_token
        return None

    try:
        return await _refresh_under_lock(session.session_id, settings)
    finally:
        await repo.release_refresh_lock(session.session_id, lock_token)


async def _refresh_under_lock(session_id: str, settings) -> Optional[str]:
    repo = get_session_repository()
    # Logout, a refused refresh, or another replica's refresh may have
    # happened while the lock was taken.
    current = await repo.get(session_id)
    if current is None:
        return None
    if not current.access_token_needs_refresh():
        return current.access_token
    if not current.refresh_token:
        return None
    # A recent transient failure already burned a refresh timeout for this
    # session; fail fast instead of queueing behind the IdP again. A token
    # that is still valid keeps working during the cooldown.
    if await repo.refresh_cooldown_active(session_id):
        return current.access_token if _still_valid(current) else None

    used_refresh_token = current.refresh_token
    try:
        metadata = await get_provider_metadata(settings.oidc_issuer or "")
        credentials = build_client_credentials_from_settings(
            settings, metadata.token_endpoint
        )
        response = await refresh_access_token(
            token_endpoint=metadata.token_endpoint,
            refresh_token=used_refresh_token,
            credentials=credentials,
        )
    except (OIDCDiscoveryError, ClientAuthenticationError, OIDCFlowError) as exc:
        if (
            isinstance(exc, OIDCFlowError)
            and exc.error_code == "invalid_grant"
            and exc.status_code is not None
            and 400 <= exc.status_code < 500
        ):
            latest = await repo.get(session_id)
            if latest is not None and latest.refresh_token != used_refresh_token:
                # Another holder rotated the refresh token after this one was
                # read (its lock lapsed); the refusal was for a retired token.
                logger.info(
                    "OIDC refresh grant refused for an already-rotated refresh token;"
                    " keeping the session"
                )
                return latest.access_token if _still_valid(latest) else None
            if not await _end_session_after_refused_grant(current):
                # The session changed after it was read (another holder whose
                # lock lapsed committed rotated tokens): keep it.
                latest = await repo.get(session_id)
                if latest is not None and _still_valid(latest):
                    return latest.access_token
            return None
        await repo.set_refresh_cooldown(session_id, REFRESH_FAILURE_COOLDOWN_SECONDS)
        _log_refresh_failure(exc)
        return None
    except Exception as exc:  # network surprises
        await repo.set_refresh_cooldown(session_id, REFRESH_FAILURE_COOLDOWN_SECONDS)
        logger.warning(
            "Unexpected error refreshing the OIDC access token: %s", exc, exc_info=True
        )
        return None

    expires_in = response.get("expires_in")
    expires_at = (
        time.time() + float(expires_in)
        if isinstance(expires_in, (int, float)) and expires_in > 0
        else None
    )
    for attempt in range(TOKEN_WRITE_ATTEMPTS):
        try:
            updated = await repo.update_tokens(
                session_id,
                access_token=response.get("access_token"),
                refresh_token=response.get("refresh_token"),
                access_token_expires_at=expires_at,
                scope=str(response.get("scope")) if response.get("scope") else None,
                expected_version=current.version,
            )
            break
        except OIDCSessionStoreUnavailable:
            if attempt + 1 == TOKEN_WRITE_ATTEMPTS:
                logger.error(
                    "[AUTH] Refreshed OIDC tokens could not be saved; the session"
                    " will need a new sign-in if its refresh token was rotated"
                )
                raise
            await asyncio.sleep(TOKEN_WRITE_BACKOFF_SECONDS * (attempt + 1))
    if updated is None:
        # The session was dropped (logout, expiry) while we refreshed, or a
        # writer whose lock lapsed got there first; never resurrect or
        # overwrite either.
        latest = await repo.get(session_id)
        if latest is None:
            forget_refresh_state(session_id)
            return None
        logger.warning("OIDC session changed during refresh; keeping the newer tokens")
        return latest.access_token if _still_valid(latest) else None
    await repo.clear_refresh_cooldown(session_id)
    logger.info("Refreshed the OIDC access token for a live session")
    return updated.access_token


async def _end_session_after_refused_grant(session: OIDCSession) -> bool:
    """The IdP no longer accepts this grant: end the session and, when no
    other session can still discover the refusal, the delegated credentials.

    Returns False, changing nothing, when the session is no longer at the
    version the refused refresh read: a replica whose lock lapsed may have
    committed rotated tokens in between, and that refresh succeeded.

    When the user's credentials are revoked, the session is deleted and the
    revocation generation replaced in one atomic store step, so the
    revocation can never be lost between them (the deleted session could not
    trigger the cleanup again). If that step fails the session stays, and
    its next use retries the whole cleanup.
    """
    from atlas.core.oidc.mcp_delegation import end_session_and_revoke

    repo = get_session_repository()
    # A session with a refresh token and a known access-token expiry refreshes
    # on use and would be refused the same way. A session that cannot refresh
    # can never observe the refusal, so it must not keep the cleanup waiting --
    # otherwise a disabled user's delegated credentials would stay alive.
    wanted = normalize_user_id(session.user_id)
    try:
        candidates = await repo.list_user_sessions(session.user_id)
    except OIDCSessionStoreUnavailable:
        # Unknown whether another session survives: revoke (fail safe).
        candidates = []
    others = [
        other
        for other in candidates
        if normalize_user_id(other.user_id) == wanted
        and other.session_id != session.session_id
        and other.refresh_token
        and other.access_token_expires_at is not None
    ]
    if others:
        if not await repo.remove(session.session_id, expected_version=session.version):
            return False
        forget_refresh_state(session.session_id)
        logger.info(
            "OIDC session ended because the IdP refused its refresh grant;"
            " %d other live session(s) keep the user's delegated credentials",
            len(others),
        )
        return True
    if not await end_session_and_revoke(
        session.session_id, session.user_id, expected_version=session.version
    ):
        return False
    forget_refresh_state(session.session_id)
    logger.info(
        "OIDC session ended because the IdP refused its refresh grant;"
        " delegated credentials revoked"
    )
    return True


def _log_refresh_failure(exc: Exception) -> None:
    if isinstance(exc, OIDCFlowError) and exc.error_code in _CLIENT_CONFIGURATION_ERRORS:
        # Atlas's own registration or credentials are at fault; no user
        # sign-in can fix that, so don't suggest one.
        logger.warning(
            "Could not refresh the OIDC access token: %s. The IdP rejected"
            " Atlas's client registration or credentials; check the OIDC"
            " client configuration.",
            exc,
        )
    elif (
        isinstance(exc, OIDCFlowError)
        and exc.status_code is not None
        and 400 <= exc.status_code < 500
        and exc.status_code != 429
        and exc.error_code not in _RETRY_LATER_ERRORS
    ):
        # Not a definitive refusal of the grant, so the session is kept and
        # retried, but the same request will usually be rejected again: name
        # the recovery and the IdP's support identifiers.
        logger.warning(
            "Could not refresh the OIDC access token: %s. The IdP rejected"
            " the refresh request; the session is kept and retried, and"
            " signing in again starts a fresh session.",
            exc,
        )
    else:
        logger.warning("Could not refresh the OIDC access token: %s", exc)


async def get_refreshed_session(session_id: Optional[str], settings=None) -> Optional[OIDCSession]:
    """Refresh on authenticated use, retaining sessions during transient outages.

    Raises ``OIDCSessionStoreUnavailable`` when the store cannot answer.
    """
    repo = get_session_repository()
    session = await repo.get(session_id)
    if session is None:
        return None
    if not session.access_token_needs_refresh():
        return session
    await ensure_fresh_access_token(session, settings)
    # A failed refresh can mean either a transient outage or a removed session.
    # Re-read after awaiting rather than authenticating from a stale reference.
    return await repo.get(session_id)
