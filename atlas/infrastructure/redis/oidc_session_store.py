"""OIDC login sessions shared by every replica through Redis (issue #1292).

Layout under the shared prefix (``<p>`` = ``REDIS_KEY_PREFIX``). ``<sid>`` and
``<uid>`` are HMAC-SHA256 names (:mod:`atlas.core.oidc.session_crypto`): the
cookie's session id and the user's email never appear in Redis.

- ``<p>:oidc:session:<sid>`` -- hash ``{d: encrypted session, v: version,
  u: <uid>}``. Expires with the login session (``OIDC_SESSION_MAX_AGE_SECONDS``).
- ``<p>:oidc:user:<uid>`` -- set of that user's ``<sid>`` names, so delegation
  and the refused-grant cleanup can find a user's other sessions without a
  scan. Members whose session expired are pruned when read.
- ``<p>:oidc:refresh-lock:<sid>`` -- the one replica refreshing this session's
  access token right now (``SET NX PX`` with a random token; released only by
  its holder).
- ``<p>:oidc:refresh-cooldown:<sid>`` -- set after a transient refresh failure
  so no replica retries the IdP for a few seconds.
- ``<p>:oidc:revoked:<uid>`` -- a counter bumped by every logout or
  credential revocation of the user. Replicas compare it with the value they
  last applied and drop their own cached delegated credentials when it differs.

Token updates are compare-and-set on ``v`` (a Lua script), so a replica
holding a stale copy cannot overwrite a newer refresh. Every Redis failure --
and a session that does not decrypt -- raises
:class:`~atlas.core.oidc.session_repository.OIDCSessionStoreUnavailable`;
there is no fallback to process-local state.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from typing import Any, Dict, List, Optional

from atlas.core.oidc.session import OIDCSession, normalize_user_id
from atlas.core.oidc.session_crypto import OIDCSessionCipher, OIDCSessionCipherError
from atlas.core.oidc.session_repository import OIDCSessionStoreUnavailable
from atlas.infrastructure.redis.client import RedisClientManager

logger = logging.getLogger(__name__)

# Fallback lifetime for a session created without a maximum age.
DEFAULT_SESSION_TTL_SECONDS = 28800

# KEYS[1] session hash. ARGV[1] new blob, ARGV[2] expected version or "".
# Returns the new version, -1 when the session is gone, -2 on a version
# conflict. HSET keeps the key's TTL.
UPDATE_SCRIPT = """
local v = redis.call('HGET', KEYS[1], 'v')
if not v then return -1 end
if ARGV[2] ~= '' and v ~= ARGV[2] then return -2 end
local nv = tonumber(v) + 1
redis.call('HSET', KEYS[1], 'd', ARGV[1], 'v', tostring(nv))
return nv
"""

# KEYS[1] lock. ARGV[1] holder token. Deletes only the caller's own lock.
RELEASE_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""

# KEYS[1] revocation counter. ARGV[1] ttl seconds. A counter, not a time:
# replicas' clocks may disagree, and a marker that could move backwards (or
# stand still) would let a second logout go unnoticed.
REVOKE_SCRIPT = """
local n = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], ARGV[1])
return n
"""


def _store_errors() -> tuple:
    from redis.exceptions import RedisError

    return (RedisError, OSError, asyncio.TimeoutError)


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


class RedisOIDCSessionRepository:
    """``OIDCSessionRepository`` over the process's shared Redis pool."""

    shared = True
    backend = "redis"

    def __init__(self, redis: RedisClientManager, cipher: OIDCSessionCipher):
        self._redis = redis
        self._cipher = cipher
        client = redis.client
        self._update = client.register_script(UPDATE_SCRIPT)
        self._release = client.register_script(RELEASE_SCRIPT)
        self._revoke = client.register_script(REVOKE_SCRIPT)

    # -- naming ------------------------------------------------------------

    def _sid(self, session_id: str) -> str:
        return self._cipher.key_id(session_id)

    def _uid(self, user_id: str) -> str:
        return self._cipher.key_id(normalize_user_id(user_id))

    def _session_key(self, sid: str) -> str:
        return self._redis.key("oidc", "session", sid)

    def _user_key(self, uid: str) -> str:
        return self._redis.key("oidc", "user", uid)

    def _lock_key(self, sid: str) -> str:
        return self._redis.key("oidc", "refresh-lock", sid)

    def _cooldown_key(self, sid: str) -> str:
        return self._redis.key("oidc", "refresh-cooldown", sid)

    def _revoked_key(self, uid: str) -> str:
        return self._redis.key("oidc", "revoked", uid)

    # -- error translation ---------------------------------------------------

    def _unavailable(self, exc: BaseException, op: str) -> OIDCSessionStoreUnavailable:
        self._redis.stats.record_error(exc, op=f"oidc_{op}")
        logger.error(
            "[AUTH] OIDC session store unavailable during %s (%s); failing closed",
            op, type(exc).__name__,
        )
        return OIDCSessionStoreUnavailable(f"OIDC session store unavailable ({op})")

    def _decode(self, sid: str, record: Dict[Any, Any]) -> Optional[OIDCSession]:
        blob = record.get(b"d") or record.get("d")
        if not blob:
            return None
        try:
            data = self._cipher.decrypt(blob if isinstance(blob, bytes) else blob.encode())
        except OIDCSessionCipherError as exc:
            logger.error("[AUTH] %s", exc)
            raise OIDCSessionStoreUnavailable(str(exc)) from exc
        # The payload names its own session; one copied under another name is
        # refused rather than served for the wrong cookie.
        if self._sid(str(data.get("session_id", ""))) != sid:
            logger.error("[AUTH] A stored OIDC session does not match its key; refusing it")
            raise OIDCSessionStoreUnavailable("stored OIDC session does not match its key")
        version_raw = record.get(b"v") or record.get("v") or b"0"
        session = OIDCSession.from_storage_dict(data, version=int(_text(version_raw)))
        if session.is_expired():
            return None
        return session

    # -- sessions --------------------------------------------------------------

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
        ttl = int(max_age_seconds or DEFAULT_SESSION_TTL_SECONDS)
        session = OIDCSession(
            session_id=secrets.token_urlsafe(32),
            user_id=user_id,
            subject=subject,
            id_token_claims=id_token_claims or {},
            access_token=access_token,
            refresh_token=refresh_token,
            access_token_expires_at=access_token_expires_at,
            scope=scope,
            expires_at=time.time() + ttl,
        )
        sid, uid = self._sid(session.session_id), self._uid(user_id)
        blob = self._cipher.encrypt(session.to_storage_dict())
        try:
            pipe = self._redis.client.pipeline(transaction=True)
            pipe.hset(self._session_key(sid), mapping={"d": blob, "v": "0", "u": uid})
            pipe.expire(self._session_key(sid), ttl)
            pipe.sadd(self._user_key(uid), sid)
            # Every session gets the same maximum age, so the newest member
            # always expires last; stale members are pruned on read.
            pipe.expire(self._user_key(uid), ttl)
            await pipe.execute()
        except _store_errors() as exc:
            raise self._unavailable(exc, "create") from exc
        return session

    async def get(self, session_id: Optional[str]) -> Optional[OIDCSession]:
        if not session_id:
            return None
        sid = self._sid(session_id)
        try:
            record = await self._redis.client.hgetall(self._session_key(sid))
        except _store_errors() as exc:
            raise self._unavailable(exc, "get") from exc
        if not record:
            return None
        return self._decode(sid, record)

    async def remove(self, session_id: Optional[str]) -> bool:
        if not session_id:
            return False
        sid = self._sid(session_id)
        try:
            uid = await self._redis.client.hget(self._session_key(sid), "u")
            pipe = self._redis.client.pipeline(transaction=True)
            pipe.delete(self._session_key(sid))
            pipe.delete(self._lock_key(sid), self._cooldown_key(sid))
            if uid:
                pipe.srem(self._user_key(_text(uid)), sid)
            results = await pipe.execute()
        except _store_errors() as exc:
            raise self._unavailable(exc, "remove") from exc
        return bool(results and results[0])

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
        current = await self.get(session_id)
        if current is None:
            return None
        if expected_version is not None and current.version != expected_version:
            return None
        current.access_token = access_token
        # An omitted refresh token means "keep the one you have".
        if refresh_token:
            current.refresh_token = refresh_token
        current.access_token_expires_at = access_token_expires_at
        if scope is not None:
            current.scope = scope
        blob = self._cipher.encrypt(current.to_storage_dict())
        try:
            result = await self._update(
                keys=[self._session_key(self._sid(session_id))],
                args=[blob, str(current.version)],
            )
        except _store_errors() as exc:
            raise self._unavailable(exc, "update") from exc
        if int(result) < 0:
            return None
        current.version = int(result)
        return current

    async def list_user_sessions(self, user_id: str) -> List[OIDCSession]:
        if not normalize_user_id(user_id):
            return []
        uid = self._uid(user_id)
        try:
            members = await self._redis.client.smembers(self._user_key(uid))
            sids = sorted(_text(m) for m in members)
            records = []
            if sids:
                pipe = self._redis.client.pipeline(transaction=False)
                for sid in sids:
                    pipe.hgetall(self._session_key(sid))
                records = await pipe.execute()
        except _store_errors() as exc:
            raise self._unavailable(exc, "list") from exc
        sessions: List[OIDCSession] = []
        gone: List[str] = []
        for sid, record in zip(sids, records):
            try:
                session = self._decode(sid, record) if record else None
            except OIDCSessionStoreUnavailable:
                # One unreadable record must not hide the user's other
                # sessions; get() of that session still fails closed.
                continue
            if session is None:
                gone.append(sid)
            else:
                sessions.append(session)
        if gone:
            try:
                await self._redis.client.srem(self._user_key(uid), *gone)
            except _store_errors():  # pruning is housekeeping only
                logger.debug("Could not prune expired OIDC session index entries", exc_info=True)
        return sessions

    # -- refresh coordination ------------------------------------------------

    async def acquire_refresh_lock(self, session_id: str, ttl_seconds: float) -> Optional[str]:
        token = secrets.token_hex(16)
        try:
            acquired = await self._redis.client.set(
                self._lock_key(self._sid(session_id)), token,
                nx=True, px=max(1, int(ttl_seconds * 1000)),
            )
        except _store_errors() as exc:
            raise self._unavailable(exc, "refresh_lock") from exc
        return token if acquired else None

    async def release_refresh_lock(self, session_id: str, token: str) -> None:
        try:
            await self._release(keys=[self._lock_key(self._sid(session_id))], args=[token])
        except _store_errors():
            # The lock expires on its own; a failed release only delays the
            # next refresh by at most its TTL.
            logger.warning("Could not release an OIDC refresh lock; it will expire on its own")

    async def refresh_cooldown_active(self, session_id: str) -> bool:
        try:
            return bool(await self._redis.client.exists(self._cooldown_key(self._sid(session_id))))
        except _store_errors() as exc:
            raise self._unavailable(exc, "refresh_cooldown") from exc

    async def set_refresh_cooldown(self, session_id: str, seconds: float) -> None:
        try:
            await self._redis.client.set(
                self._cooldown_key(self._sid(session_id)), "1", px=max(1, int(seconds * 1000))
            )
        except _store_errors():
            logger.warning("Could not record an OIDC refresh cooldown")

    async def clear_refresh_cooldown(self, session_id: str) -> None:
        try:
            await self._redis.client.delete(self._cooldown_key(self._sid(session_id)))
        except _store_errors():
            logger.debug("Could not clear an OIDC refresh cooldown", exc_info=True)

    # -- cross-replica revocation ---------------------------------------------

    async def mark_user_revoked(self, user_id: str, ttl_seconds: int) -> float:
        try:
            stored = await self._revoke(
                keys=[self._revoked_key(self._uid(user_id))],
                args=[str(max(1, int(ttl_seconds)))],
            )
        except _store_errors() as exc:
            raise self._unavailable(exc, "revoke") from exc
        return float(_text(stored))

    async def user_revoked_at(self, user_id: str) -> Optional[float]:
        try:
            value = await self._redis.client.get(self._revoked_key(self._uid(user_id)))
        except _store_errors() as exc:
            raise self._unavailable(exc, "revoked_at") from exc
        return float(_text(value)) if value else None
