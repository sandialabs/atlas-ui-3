"""Where OIDC login sessions live: one replica's memory, or shared Redis.

Issue #1292: with the sessions in a process-local map, a login completed on
one replica was unknown to the others, so a browser whose next request landed
elsewhere was sent back to the identity provider -- over and over. Every
caller now goes through the async :class:`OIDCSessionRepository` contract
returned by :func:`get_session_repository`:

- :class:`InMemoryOIDCSessionRepository` (the default) wraps the process-local
  :class:`~atlas.core.oidc.session.OIDCSessionStore`. Right for one replica.
- ``RedisOIDCSessionRepository`` (``atlas.infrastructure.redis``) shares
  sessions, refresh locks, refresh cooldowns and logout markers between
  replicas, with token material encrypted at rest. Installed by the app
  factory when ``OIDC_SESSION_STORE`` resolves to ``redis``.

A shared store that cannot be reached raises
:class:`OIDCSessionStoreUnavailable`. Callers fail closed on it: the request
is refused (503), never authenticated, and the browser's cookie is kept so the
session works again once the store is back. A missing session (``None``) is
the only answer that means "sign in again".
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from typing import Any, Dict, List, Optional, Protocol, runtime_checkable

from atlas.core.oidc.session import (
    OIDCSession,
    OIDCSessionStore,
    get_session_store,
    normalize_user_id,
)

logger = logging.getLogger(__name__)


class OIDCSessionStoreUnavailable(Exception):
    """The shared session store could not answer; authentication must fail closed."""


class OIDCSessionRecordDamaged(OIDCSessionStoreUnavailable):
    """A stored session exists but cannot be read (incomplete, malformed, or
    not decryptable). Authentication fails closed as for an outage; logout
    deletes the record instead (``discard_damaged``)."""


@runtime_checkable
class OIDCSessionRepository(Protocol):
    """Contract every OIDC session store satisfies."""

    #: Whether sessions are visible to every replica.
    shared: bool
    #: ``"memory"`` or ``"redis"``, for logs and health output.
    backend: str

    async def create(
        self,
        *,
        user_id: str,
        subject: Optional[str] = None,
        id_token_claims: Optional[Dict[str, Any]] = None,
        access_token: Optional[str] = None,
        refresh_token: Optional[str] = None,
        access_token_expires_at: Optional[float] = None,
        scope: str = "",
        max_age_seconds: Optional[int] = None,
    ) -> OIDCSession:
        """See the module docstring."""

    async def get(self, session_id: Optional[str]) -> Optional[OIDCSession]:
        """See the module docstring."""

    async def remove(
        self, session_id: Optional[str], *, expected_version: Optional[int] = None
    ) -> bool:
        """Delete a session; with ``expected_version`` only while still at it."""

    async def end_session_and_revoke(
        self,
        session_id: Optional[str],
        user_id: str,
        ttl_seconds: int,
        *,
        expected_version: Optional[int] = None,
    ) -> Optional[str]:
        """Delete the session and start a new revocation generation, atomically.

        Returns the generation, or None (nothing changed) on a version conflict.
        """

    async def update_tokens(
        self,
        session_id: str,
        *,
        access_token: Optional[str],
        refresh_token: Optional[str] = None,
        access_token_expires_at: Optional[float] = None,
        scope: Optional[str] = None,
        expected_version: Optional[int] = None,
    ) -> Optional[OIDCSession]:
        """See the module docstring."""

    async def discard_damaged(self, session_id: Optional[str], ttl_seconds: int) -> None:
        """Delete a session whose record cannot be read, revoking its owner's
        delegated credentials when the record still names them."""

    async def end_refused_session(
        self, session_id: str, user_id: str, ttl_seconds: int, *, expected_version: int
    ) -> Optional[str]:
        """End a refused-grant session, revoking when it was the user's last
        refresh-capable one -- atomically per user. None on a version
        conflict, "" when another refresh-capable session remains, else the
        new revocation generation."""

    async def list_user_sessions(self, user_id: str) -> List[OIDCSession]:
        """See the module docstring."""

    async def acquire_refresh_lock(self, session_id: str, ttl_seconds: float) -> Optional[str]:
        """See the module docstring."""

    async def release_refresh_lock(self, session_id: str, token: str) -> None:
        """See the module docstring."""

    async def refresh_cooldown_active(self, session_id: str) -> bool:
        """See the module docstring."""

    async def set_refresh_cooldown(self, session_id: str, seconds: float) -> None:
        """See the module docstring."""

    async def clear_refresh_cooldown(self, session_id: str) -> None:
        """See the module docstring."""

    async def mark_user_revoked(self, user_id: str, ttl_seconds: int) -> str:
        """Start a new revocation generation for the user; returns it."""

    async def user_revoked_at(self, user_id: str) -> Optional[str]:
        """The user's current revocation generation, or None."""


class InMemoryOIDCSessionRepository:
    """The process-local store behind the async contract (single replica)."""

    shared = False
    backend = "memory"

    def __init__(self, store: Optional[OIDCSessionStore] = None) -> None:
        self._store = store if store is not None else get_session_store()
        self._guard = threading.Lock()
        # session id -> (lock token, monotonic deadline)
        self._refresh_locks: Dict[str, tuple] = {}
        # session id -> monotonic deadline
        self._cooldowns: Dict[str, float] = {}
        # normalized user id -> revocation generation
        self._revocations: Dict[str, str] = {}

    @property
    def store(self) -> OIDCSessionStore:
        return self._store

    async def create(self, **kwargs: Any) -> OIDCSession:
        return self._store.create(**kwargs)

    async def get(self, session_id: Optional[str]) -> Optional[OIDCSession]:
        session = self._store.get(session_id)
        if session is None and session_id:
            self._forget(session_id)
        return session

    async def remove(
        self, session_id: Optional[str], *, expected_version: Optional[int] = None
    ) -> bool:
        if expected_version is not None:
            current = self._store.get(session_id)
            if current is None or current.version != expected_version:
                return False
        if session_id:
            self._forget(session_id)
        return self._store.remove(session_id)

    async def end_session_and_revoke(
        self,
        session_id: Optional[str],
        user_id: str,
        ttl_seconds: int,
        *,
        expected_version: Optional[int] = None,
    ) -> Optional[str]:
        if expected_version is not None:
            current = self._store.get(session_id)
            # Gone already: revoke anyway (fail safe), as the shared store does.
            if current is not None and current.version != expected_version:
                return None
        await self.remove(session_id)
        return await self.mark_user_revoked(user_id, ttl_seconds)

    async def update_tokens(self, session_id: str, **kwargs: Any) -> Optional[OIDCSession]:
        return self._store.update_tokens(session_id, **kwargs)

    async def discard_damaged(self, session_id: Optional[str], ttl_seconds: int) -> None:
        # In-process records are objects, never damaged; plain removal.
        await self.remove(session_id)

    async def end_refused_session(
        self, session_id: str, user_id: str, ttl_seconds: int, *, expected_version: int
    ) -> Optional[str]:
        # No awaits between the check and the decision: atomic on this loop.
        current = self._store.get(session_id)
        if current is not None and current.version != expected_version:
            return None
        self._forget(session_id)
        self._store.remove(session_id)
        wanted = normalize_user_id(user_id)
        if any(
            normalize_user_id(s.user_id) == wanted
            and s.refresh_token
            and s.access_token_expires_at is not None
            for s in self._store.iter_sessions()
        ):
            return ""
        return await self.mark_user_revoked(user_id, ttl_seconds)

    async def list_user_sessions(self, user_id: str) -> List[OIDCSession]:
        wanted = normalize_user_id(user_id)
        if not wanted:
            return []
        return [s for s in self._store.iter_sessions() if normalize_user_id(s.user_id) == wanted]

    async def acquire_refresh_lock(self, session_id: str, ttl_seconds: float) -> Optional[str]:
        now = time.monotonic()
        with self._guard:
            held = self._refresh_locks.get(session_id)
            if held is not None and held[1] > now:
                return None
            token = secrets.token_hex(16)
            self._refresh_locks[session_id] = (token, now + ttl_seconds)
            return token

    async def release_refresh_lock(self, session_id: str, token: str) -> None:
        with self._guard:
            held = self._refresh_locks.get(session_id)
            if held is not None and held[0] == token:
                del self._refresh_locks[session_id]

    async def refresh_cooldown_active(self, session_id: str) -> bool:
        with self._guard:
            until = self._cooldowns.get(session_id)
            if until is None:
                return False
            if time.monotonic() >= until:
                del self._cooldowns[session_id]
                return False
            return True

    async def set_refresh_cooldown(self, session_id: str, seconds: float) -> None:
        with self._guard:
            self._cooldowns[session_id] = time.monotonic() + seconds

    async def clear_refresh_cooldown(self, session_id: str) -> None:
        with self._guard:
            self._cooldowns.pop(session_id, None)

    async def mark_user_revoked(self, user_id: str, ttl_seconds: int) -> str:
        generation = secrets.token_hex(16)
        with self._guard:
            self._revocations[normalize_user_id(user_id)] = generation
        return generation

    async def user_revoked_at(self, user_id: str) -> Optional[str]:
        with self._guard:
            return self._revocations.get(normalize_user_id(user_id))

    def _forget(self, session_id: str) -> None:
        with self._guard:
            self._refresh_locks.pop(session_id, None)
            self._cooldowns.pop(session_id, None)

    def forget_refresh_state(self, session_id: Optional[str]) -> None:
        """Drop the refresh lock and cooldown of a session that ended."""
        if session_id:
            self._forget(session_id)

    def reset(self) -> None:
        """Test helper: forget every session and all refresh bookkeeping."""
        self._store.clear()
        with self._guard:
            self._refresh_locks.clear()
            self._cooldowns.clear()
            self._revocations.clear()


_default_repository = InMemoryOIDCSessionRepository()
_repository: Optional[OIDCSessionRepository] = None


def get_session_repository() -> OIDCSessionRepository:
    """The OIDC session store this process authenticates against."""
    return _repository if _repository is not None else _default_repository


def get_default_memory_repository() -> InMemoryOIDCSessionRepository:
    """The process-local repository, whichever store is installed."""
    return _default_repository


def set_session_repository(repository: Optional[OIDCSessionRepository]) -> None:
    """Install a store (the app factory, tests); None restores the in-memory one."""
    global _repository
    _repository = repository


def resolve_session_store_type(app_settings: Any, redis_available: bool) -> str:
    """``memory`` or ``redis`` for ``OIDC_SESSION_STORE`` (``auto`` follows Redis).

    Raises ``ValueError`` for an unknown value, or for ``redis`` without a
    shared Redis pool: a deployment that asked for shared sessions must not
    boot into process-local ones and fail only once a second replica serves.
    """
    configured = (getattr(app_settings, "oidc_session_store", "auto") or "auto").strip().lower()
    if configured == "auto":
        return "redis" if redis_available else "memory"
    if configured == "memory":
        return "memory"
    if configured == "redis":
        if not redis_available:
            raise ValueError(
                "OIDC_SESSION_STORE=redis requires the shared Redis pool: set "
                "SESSION_REPOSITORY_TYPE=redis and REDIS_URL"
            )
        return "redis"
    raise ValueError(
        f"Unknown OIDC_SESSION_STORE={configured!r}; expected 'auto', 'memory' or 'redis'"
    )
