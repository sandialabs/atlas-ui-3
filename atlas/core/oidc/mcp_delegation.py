"""Delegated credentials for MCP servers.

Ties the delegation layer to MCP tool calls: when a server is configured with
``auth_type: "delegated"``, Atlas exchanges the logged-in user's token for a
short-lived, audience-specific token for *that* server instead of forwarding
the user's own access token, which it never does.

Server configuration (``mcp.json``)::

    "some-server": {
      "url": "https://tools.example.gov/mcp",
      "auth_type": "delegated",
      "delegation": {
        "audience": "api://tools.example.gov",
        "scope": "tools.read tools.invoke"
      }
    }

``audience`` defaults to the server's URL, which is what the MCP authorization
specification uses as the canonical resource identifier.
"""

import logging
import re
import threading
from typing import Any, Dict, Optional

from atlas.core.oidc.delegation import (
    DelegationError,
    DelegationRequest,
    get_delegation_manager_async,
)
from atlas.core.oidc.session import normalize_user_id
from atlas.core.oidc.session_repository import (
    OIDCSessionStoreUnavailable,
    get_session_repository,
)

logger = logging.getLogger(__name__)

DELEGATED_AUTH_TYPE = "delegated"

# Marks a stored token as one Atlas minted by delegation rather than one the
# user uploaded, so revocation can tell them apart.
DELEGATION_METADATA_SOURCE = "delegation"

# MCP server names reach the log from configuration, but they also flow from
# request-shaped call paths, so they are re-derived from a strict allowlist
# before being logged rather than merely escaped. A name outside the pattern
# is not a name we can attribute anything to anyway.
_LOGGABLE_NAME = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def loggable_server_name(server_name: str) -> str:
    """Return a form of the server name that is safe to write to a log line.

    Two steps, because either alone leaves a gap: line breaks are stripped so a
    name can never forge an additional log record, and the result must still
    match the allowlist or it is replaced wholesale. A name outside the pattern
    is not one we could attribute anything to anyway.
    """
    stripped = (server_name or "").replace("\r", "").replace("\n", "")
    return stripped if _LOGGABLE_NAME.fullmatch(stripped) else "<invalid-name>"


def is_delegated_server(server_config: Dict[str, Any]) -> bool:
    """Whether this MCP server should be reached with a delegated credential."""
    return (server_config or {}).get("auth_type") == DELEGATED_AUTH_TYPE


def _delegation_settings(server_config: Dict[str, Any]) -> Dict[str, Any]:
    delegation = (server_config or {}).get("delegation")
    return delegation if isinstance(delegation, dict) else {}


async def _find_sessions(user_email: str) -> list:
    """This user's live OIDC sessions that hold an access token, newest first.

    A user may be signed in more than once (two browsers, an old tab), and an
    older session's IdP session can end while the Atlas session lives on.
    Returns an empty list when the user has no OIDC login -- a
    header-authenticated user has no token Atlas may delegate from, and the
    caller degrades to the normal "not authenticated for this server" path
    rather than inventing one. With a shared store this sees the sessions
    established on every replica.
    """
    normalized = normalize_user_id(user_email)
    if not normalized:
        return []
    sessions = [
        session
        for session in await get_session_repository().list_user_sessions(normalized)
        if normalize_user_id(session.user_id) == normalized and session.access_token
    ]
    return sorted(sessions, key=lambda session: session.created_at, reverse=True)


async def resolve_subject_token(user_email: str) -> Optional[str]:
    """The access token to exchange, refreshed first if it is at or past expiry.

    An Atlas session outlives the IdP's access token by hours, so exchanging
    whatever token the session happens to hold would start failing partway
    through an otherwise healthy session. The user's newest session that still
    has a usable token is used: one whose refresh the IdP refuses (its IdP
    session ended) is passed over, so it can't block a newer sign-in.

    None means the user has no session with a usable token (sign in again).
    When the session store cannot be reached -- or a revocation made on
    another replica could not be applied here yet -- this raises
    ``OIDCSessionStoreUnavailable`` instead: that is "retry later", never
    "sign in again", and no delegated credential is minted either way.
    """
    from atlas.core.oidc.session_refresh import ensure_fresh_access_token

    # A logout on another replica must retire this replica's cached exchange
    # results before a subject token for a new exchange is handed out.
    await apply_pending_revocation(user_email)
    try:
        for session in await _find_sessions(user_email):
            # ensure_fresh_access_token re-reads the session, so one that
            # signed out while a newer session refreshed is skipped.
            token = await ensure_fresh_access_token(session)
            if token:
                return token
    except OIDCSessionStoreUnavailable:
        logger.warning("OIDC session store unavailable; no delegated credential minted")
        raise
    return None


async def mint_delegated_token_for_server(
    user_email: str,
    server_name: str,
    server_config: Dict[str, Any],
    *,
    actor: Optional[str] = None,
):
    """Return a :class:`DelegatedToken` for one MCP server, or None.

    None means "no delegated credential is available" -- delegation
    disabled, no OIDC session, a failed exchange, or a revocation during the
    exchange -- and leaves the caller on its existing path (the server is
    reported as needing authentication).

    Raises ``OIDCSessionStoreUnavailable`` when the shared session store
    cannot be read: a temporary outage is "retry later", and must not be
    reported to the user as a missing or revoked sign-in.
    """
    if not is_delegated_server(server_config):
        return None

    manager = await get_delegation_manager_async()
    if manager is None:
        logger.debug(
            "MCP server '%s' requests delegation but delegation is not configured",
            loggable_server_name(server_name),
        )
        return None

    # Read before the exchange and checked after it: a logout on another
    # replica while the IdP answers must not let the late result be cached
    # or used (this replica's own logouts fence it in the manager).
    generation = await revocation_generation(user_email)

    subject_token = await resolve_subject_token(user_email)
    if not subject_token:
        logger.debug(
            "No OIDC session token available to delegate for MCP server '%s'",
            loggable_server_name(server_name),
        )
        return None

    delegation = _delegation_settings(server_config)
    audience = delegation.get("audience") or server_config.get("url")
    request = DelegationRequest(
        user_id=user_email,
        subject_token=subject_token,
        audience=audience,
        resource=delegation.get("resource"),
        scope=delegation.get("scope"),
        actor=actor or f"mcp:{server_name}",
    )

    try:
        token = await manager.get_token(request)
        if not await exchange_still_valid(user_email, generation):
            logger.info(
                "Discarded a delegated token for MCP server '%s': the user's"
                " credentials were revoked during the exchange",
                loggable_server_name(server_name),
            )
            return None
        return token
    except OIDCSessionStoreUnavailable:
        raise
    except DelegationError as exc:
        logger.error(
            "Delegated token exchange failed for MCP server '%s': %s",
            loggable_server_name(server_name),
            exc,
        )
        return None
    except Exception as exc:  # pragma: no cover - network/provider surprises
        logger.error(
            "Unexpected error minting a delegated token for MCP server '%s': %s",
            loggable_server_name(server_name),
            exc,
            exc_info=True,
        )
        return None


# Revocation generations this replica has already acted on, by normalized user id.
_applied_revocations: Dict[str, str] = {}
_applied_revocations_guard = threading.Lock()


# Floor for how long a revocation marker stays readable. A replica that did
# not handle the user since the logout may hold delegated credentials minted
# before it, and those carry the provider's lifetime, not the login's, so
# the marker must outlive any delegated credential, not just the session.
REVOCATION_MARKER_MIN_TTL_SECONDS = 7 * 24 * 3600


def revocation_ttl_seconds() -> int:
    """How long a logout marker must stay visible to other replicas."""
    try:
        from atlas.infrastructure.app_factory import app_factory

        max_age = int(app_factory.get_config_manager().app_settings.oidc_session_max_age_seconds)
    except Exception:  # pragma: no cover - settings unavailable
        max_age = 0
    return max(max_age, REVOCATION_MARKER_MIN_TTL_SECONDS)


# Users whose applied generation this replica remembers. Forgetting one only
# means its next marker is applied once more (a harmless re-drop of local
# copies), so the map is bounded by evicting the oldest entries.
MAX_APPLIED_REVOCATIONS = 10000


def _record_applied(user_email: str, revoked_at: str) -> None:
    key = normalize_user_id(user_email)
    with _applied_revocations_guard:
        _applied_revocations.pop(key, None)
        _applied_revocations[key] = revoked_at
        while len(_applied_revocations) > MAX_APPLIED_REVOCATIONS:
            del _applied_revocations[next(iter(_applied_revocations))]


async def revocation_generation(user_email: str) -> Optional[str]:
    """The user's current revocation generation (None without a shared store).

    Raises ``OIDCSessionStoreUnavailable`` when it cannot be read.
    """
    repo = get_session_repository()
    if not repo.shared or not normalize_user_id(user_email):
        return None
    return await repo.user_revoked_at(user_email)


async def exchange_still_valid(user_email: str, generation: Optional[str]) -> bool:
    """Whether no revocation happened since ``generation`` was read.

    When one did (on any replica), this replica's copies are dropped -- the
    exchange that just finished may already sit in the delegation cache --
    and False is returned so the caller discards its result.

    Raises ``OIDCSessionStoreUnavailable`` when the store cannot be read: the
    result must not be used, but nothing says it was revoked either.
    """
    repo = get_session_repository()
    if not repo.shared or not normalize_user_id(user_email):
        return True
    current = await repo.user_revoked_at(user_email)
    if current == generation:
        return True
    try:
        await apply_pending_revocation(user_email)
    except OIDCSessionStoreUnavailable:
        # Revoked either way; this replica retries the cleanup on next use.
        logger.warning("A revocation seen after an exchange could not be applied yet")
    return False


async def apply_pending_revocation(user_email: str) -> bool:
    """Catch up with a logout or revocation made on another replica.

    Every replica keeps its own delegation cache, token store and MCP clients,
    so a logout handled elsewhere leaves this replica's copies alive until it
    looks. The logging-out replica writes a per-user marker to the shared
    session store; this compares it with the last one acted on here and, when
    it is newer, drops this replica's delegated credentials for the user.

    Raises ``OIDCSessionStoreUnavailable`` when the store cannot be read, or
    when a newer revocation could not be applied here (a local credential
    store failing part way): the caller must not use a delegated credential
    it cannot prove was not revoked, and should report "retry later" -- the
    user is not known to be signed out.
    """
    repo = get_session_repository()
    if not repo.shared or not normalize_user_id(user_email):
        return True
    try:
        revoked_at = await repo.user_revoked_at(user_email)
    except OIDCSessionStoreUnavailable:
        logger.warning("OIDC session store unavailable; withholding delegated credentials")
        raise
    if revoked_at is None:
        return True
    with _applied_revocations_guard:
        applied = _applied_revocations.get(normalize_user_id(user_email))
    # Generations are random, so any difference is a revocation not yet
    # applied here.
    if revoked_at == applied:
        return True
    try:
        await _revoke_local_delegated_credentials(user_email)
    except Exception as exc:
        # Not applied: withhold delegated credentials and retry next time.
        logger.exception("Applying a delegated-credential revocation failed; will retry")
        raise OIDCSessionStoreUnavailable("delegated-credential revocation pending") from exc
    _record_applied(user_email, revoked_at)
    logger.info("Applied a delegated-credential revocation made on another replica")
    return True


async def revoke_delegated_credentials(user_email: str) -> int:
    """Discard every delegated credential held for one user, on every replica.

    Three places hold one, and clearing only the first leaves the credential
    live: the delegation manager's cache, the encrypted token store (a
    delegated token is written there so the existing expiry-driven client
    invalidation keeps working), and any MCP client already built around it.
    A logout or an explicit "drop my delegated tokens" must reach all three,
    or the next tool call simply finds the stored token and carries on.

    This replica's copies are dropped now. With a shared session store a
    revocation marker is also written, which every other replica applies
    (:func:`apply_pending_revocation`) before it next uses a delegated
    credential for this user.

    Returns the number of stored delegated tokens removed here. Raises
    ``OIDCSessionStoreUnavailable`` when the other replicas could not be told
    (after retries): this replica's copies are gone, but the caller must not
    report the revocation as complete.
    """
    removed = await _revoke_local_delegated_credentials(user_email)
    repo = get_session_repository()
    if repo.shared and normalize_user_id(user_email):
        await _publish_revocation(repo, user_email)
    return removed


# A logout's revocation marker is retried briefly: a short store blip must not
# leave other replicas' delegated credentials alive.
REVOCATION_PUBLISH_ATTEMPTS = 3
REVOCATION_PUBLISH_BACKOFF_SECONDS = 0.2


async def _publish_revocation(repo, user_email: str) -> None:
    import asyncio

    for attempt in range(REVOCATION_PUBLISH_ATTEMPTS):
        try:
            revoked_at = await repo.mark_user_revoked(user_email, revocation_ttl_seconds())
            _record_applied(user_email, revoked_at)
            return
        except OIDCSessionStoreUnavailable:
            if attempt + 1 < REVOCATION_PUBLISH_ATTEMPTS:
                await asyncio.sleep(REVOCATION_PUBLISH_BACKOFF_SECONDS * (attempt + 1))
    logger.error(
        "[AUTH] Could not publish a delegated-credential revocation to other"
        " replicas: the OIDC session store is unavailable"
    )
    raise OIDCSessionStoreUnavailable("revocation could not be published")


async def end_session_and_revoke(
    session_id: Optional[str], user_email: str, *, expected_version: Optional[int] = None
) -> bool:
    """End a session and revoke the user's delegated credentials everywhere.

    The session is deleted and the revocation generation replaced in one
    atomic store step, so no delegated exchange on another replica can see
    the new generation while the session still exists (and mint from it),
    and the revocation can never be lost after the session is gone. Then
    this replica's own copies are dropped. With ``expected_version`` nothing
    happens (False) unless the session is still at that version. Raises
    ``OIDCSessionStoreUnavailable`` when the store step fails, leaving the
    session in place for a retry.
    """
    repo = get_session_repository()
    generation = await repo.end_session_and_revoke(
        session_id, user_email, revocation_ttl_seconds(), expected_version=expected_version
    )
    if generation is None:
        return False
    await _apply_locally(user_email, generation)
    return True


async def end_refused_session(
    session_id: str, user_email: str, *, expected_version: int
) -> Optional[bool]:
    """End a session whose refresh grant the IdP refused.

    The user's delegated credentials are revoked (everywhere) only when this
    was their last session that refreshes on use -- a stale tab must not tear
    down credentials a healthy session is using, and a session that cannot
    refresh never keeps the cleanup waiting. The decision, the deletion and
    the revocation are one atomic store step per user, so two sessions
    refused at once on different replicas cannot both skip it.

    Returns None when the session changed since it was read (nothing done),
    False when it ended and another session keeps the credentials, True when
    it ended and the credentials were revoked. Raises
    ``OIDCSessionStoreUnavailable`` (nothing done) when the store fails.
    """
    repo = get_session_repository()
    generation = await repo.end_refused_session(
        session_id, user_email, revocation_ttl_seconds(), expected_version=expected_version
    )
    if generation is None:
        return None
    if not generation:
        return False
    await _apply_locally(user_email, generation)
    return True


async def _apply_locally(user_email: str, generation: str) -> None:
    """Drop this replica's delegated credentials for a revocation that is
    already shared, and only then record it as applied here.

    If the local cleanup fails part way (a token store that cannot be
    saved), the generation stays unapplied, so the next delegated use on
    this replica retries it through :func:`apply_pending_revocation`. The
    shared step already happened, so the sign-out itself stands.
    """
    try:
        await _revoke_local_delegated_credentials(user_email)
    except Exception:
        logger.exception(
            "Dropping this replica's delegated credentials failed; it is retried"
            " before the next delegated credential is used"
        )
        return
    _record_applied(user_email, generation)


async def _revoke_local_delegated_credentials(user_email: str) -> int:
    """Drop this replica's delegated credentials for one user."""
    from atlas.core.oidc.delegation import get_delegation_manager

    manager = get_delegation_manager()
    if manager is not None:
        manager.invalidate_user(user_email)

    from atlas.modules.mcp_tools.token_storage import get_token_storage

    token_storage = get_token_storage()
    delegated_servers = [
        server_name
        for server_name, token in token_storage.get_user_tokens(user_email).items()
        if (token.metadata or {}).get("source") == DELEGATION_METADATA_SOURCE
    ]

    removed = 0
    for server_name in delegated_servers:
        if token_storage.remove_token(user_email, server_name):
            removed += 1

    if delegated_servers:
        try:
            from atlas.infrastructure.app_factory import app_factory

            mcp_manager = app_factory.get_mcp_manager()
            for server_name in delegated_servers:
                await mcp_manager._invalidate_user_client(user_email, server_name)
        except Exception:  # pragma: no cover - never fail a logout on this
            logger.debug("Could not evict MCP user clients after revocation", exc_info=True)

    return removed

