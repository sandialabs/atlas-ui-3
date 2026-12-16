"""OIDC login sessions shared by every replica through Redis (issue #1292).

Layout under the shared prefix (``<p>`` = ``REDIS_KEY_PREFIX``). ``<sid>`` and
``<uid>`` are HMAC-SHA256 names (:mod:`atlas.core.oidc.session_crypto`): the
cookie's session id and the user's email never appear in Redis.

- ``<p>:oidc:session:<sid>`` -- hash ``{d: encrypted session, v: version,
  u: <uid>}``. Expires with the login session (``OIDC_SESSION_MAX_AGE_SECONDS``).
- ``<p>:oidc:user:<uid>`` -- sorted set of that user's ``<sid>`` names,
  scored by creation time, so delegation and the refused-grant cleanup can
  find a user's other sessions without a scan. Members whose session expired
  are pruned when read, and a user holds at most ``MAX_SESSIONS_PER_USER``
  sessions (the oldest are ended), so repeated logins cannot grow the
  keyspace without bound.
- ``<p>:oidc:refresh-lock:<sid>`` -- the one replica refreshing this session's
  access token right now (``SET NX PX`` with a random token; released only by
  its holder).
- ``<p>:oidc:refresh-cooldown:<sid>`` -- set after a transient refresh failure
  so no replica retries the IdP for a few seconds.
- ``<p>:oidc:revoked:<uid>`` -- a random generation token, replaced by every
  logout or credential revocation of the user. Replicas compare it with the
  generation they last applied and drop their own cached delegated
  credentials when it differs. Random rather than a counter or a time, so it
  can never repeat -- not across replica clocks, and not after the key
  expired and was created again.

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
from atlas.core.oidc.session_repository import (
    OIDCSessionRecordDamaged,
    OIDCSessionStoreUnavailable,
)
from atlas.infrastructure.redis.client import RedisClientManager

logger = logging.getLogger(__name__)

# Fallback lifetime for a session created without a maximum age.
DEFAULT_SESSION_TTL_SECONDS = 28800

# Live sessions one user may hold (browsers, devices); a new login past this
# ends the user's oldest sessions. The in-process store's global cap does not
# apply to a shared store: every session here required a completed IdP login
# and expires on its own, so the per-user bound is what limits growth.
MAX_SESSIONS_PER_USER = 25

# Every script and _decode() agree on what a stored session is: it exists
# when its hash key exists (whatever fields it holds), and its version is its
# "v" field, "0" when that is missing. A record that reads as a session can
# therefore always be deleted by logout and by the refused-grant cleanup.

# A refused refresh grant: end this session and, when the user has no other
# session that refreshes on use (and so would discover the refusal itself),
# replace the revocation generation -- all in one step, so two of the user's
# sessions refused at once on different replicas cannot each see the other
# and both skip the revocation. KEYS as REMOVE_SCRIPT. ARGV[1] expected
# version, ARGV[2] index member, ARGV[3] generation, ARGV[4] marker TTL,
# ARGV[5] the session key prefix. Reads the other sessions' hashes by name
# (not declared in KEYS): fine on the single logical primary Atlas requires
# (Redis Cluster is not supported, see docs/admin/session-store.md).
# Returns -2 on a version conflict (nothing changed), 2 when the session
# ended and another refresh-capable one remains, 1 when it ended and the
# user's credentials were revoked.
REFUSED_GRANT_SCRIPT = """
local present = redis.call('EXISTS', KEYS[1]) == 1
local v = redis.call('HGET', KEYS[1], 'v') or '0'
if present and v ~= ARGV[1] then return -2 end
if present then redis.call('DEL', KEYS[1], KEYS[2], KEYS[3]) end
redis.call('ZREM', KEYS[4], ARGV[2])
for _, m in ipairs(redis.call('ZRANGE', KEYS[4], 0, -1)) do
  if redis.call('HGET', ARGV[5] .. m, 'r') == '1' then return 2 end
end
redis.call('SET', KEYS[5], ARGV[3], 'EX', ARGV[4])
return 1
"""

# KEYS[1] session hash, KEYS[2] refresh lock, KEYS[3] refresh cooldown,
# KEYS[4] the user's session index, KEYS[5] the user's revocation marker.
# ARGV[1] expected version or "", ARGV[2] the session's index member,
# ARGV[3] new revocation generation or "", ARGV[4] marker TTL seconds.
# Returns 1 when the session was removed, 0 when it was already gone, -2 on
# a version conflict (nothing changed). With a generation, the removal and
# the new revocation generation are one atomic step: no exchange can see the
# new generation while the session still exists.
REMOVE_SCRIPT = """
local present = redis.call('EXISTS', KEYS[1]) == 1
local v = redis.call('HGET', KEYS[1], 'v') or '0'
if present and ARGV[1] ~= '' and v ~= ARGV[1] then return -2 end
local removed = 0
if present then
  redis.call('DEL', KEYS[1], KEYS[2], KEYS[3])
  removed = 1
end
redis.call('ZREM', KEYS[4], ARGV[2])
if ARGV[3] ~= '' then
  redis.call('SET', KEYS[5], ARGV[3], 'EX', ARGV[4])
end
return removed
"""

# KEYS[1] session hash. ARGV[1] new blob, ARGV[2] expected version or "",
# ARGV[3] the refresh-capable flag ("1"/"0").
# Returns the new version, -1 when the session is gone, -2 on a version
# conflict. HSET keeps the key's TTL.
UPDATE_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 0 then return -1 end
local v = redis.call('HGET', KEYS[1], 'v') or '0'
if ARGV[2] ~= '' and v ~= ARGV[2] then return -2 end
local nv = tonumber(v)
if not nv then return -2 end
nv = nv + 1
redis.call('HSET', KEYS[1], 'd', ARGV[1], 'v', tostring(nv), 'r', ARGV[3])
return nv
"""

# KEYS[1] lock. ARGV[1] holder token. Deletes only the caller's own lock.
RELEASE_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""

def _store_errors() -> tuple:
    from redis.exceptions import RedisError

    return (RedisError, OSError, asyncio.TimeoutError)


def _refresh_flag(session: OIDCSession) -> str:
    """Whether the session refreshes on use (and so can discover a refused
    grant itself). Stored in clear as ``r``: a boolean, not token material,
    so the refused-grant script can count a user's remaining sessions."""
    return "1" if session.refresh_token and session.access_token_expires_at is not None else "0"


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
        self._remove = client.register_script(REMOVE_SCRIPT)
        self._refused = client.register_script(REFUSED_GRANT_SCRIPT)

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
            # A record without a payload is damage, not an absent session:
            # treating it as "signed out" would clear the browser's cookie.
            logger.error("[AUTH] A stored OIDC session record is incomplete; refusing it")
            raise OIDCSessionRecordDamaged("stored OIDC session is incomplete")
        try:
            data = self._cipher.decrypt(blob if isinstance(blob, bytes) else blob.encode())
        except OIDCSessionCipherError as exc:
            logger.error("[AUTH] %s", exc)
            raise OIDCSessionRecordDamaged(str(exc)) from exc
        # The payload names its own session; one copied under another name is
        # refused rather than served for the wrong cookie.
        if self._sid(str(data.get("session_id", ""))) != sid:
            logger.error("[AUTH] A stored OIDC session does not match its key; refusing it")
            raise OIDCSessionRecordDamaged("stored OIDC session does not match its key")
        # Missing means "0", exactly as the Lua scripts read it; anything
        # present must be an integer.
        version_raw = record.get(b"v", record.get("v", b"0"))
        try:
            session = OIDCSession.from_storage_dict(data, version=int(_text(version_raw)))
        except (KeyError, TypeError, ValueError) as exc:
            logger.error("[AUTH] A stored OIDC session record is malformed; refusing it")
            raise OIDCSessionRecordDamaged("stored OIDC session is malformed") from exc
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
            pipe.hset(
                self._session_key(sid),
                mapping={"d": blob, "v": "0", "u": uid, "r": _refresh_flag(session)},
            )
            pipe.expire(self._session_key(sid), ttl)
            pipe.zadd(self._user_key(uid), {sid: session.created_at})
            # Every session gets the same maximum age, so the newest member
            # always expires last; stale members are pruned on read.
            pipe.expire(self._user_key(uid), ttl)
            pipe.zcard(self._user_key(uid))
            results = await pipe.execute()
            excess = int(results[-1]) - MAX_SESSIONS_PER_USER
            if excess > 0:
                oldest = await self._redis.client.zrange(self._user_key(uid), 0, excess - 1)
                for member in oldest:
                    await self._remove_by_sid(_text(member), uid)
                logger.info("[AUTH] A user exceeded %d OIDC sessions; ended the oldest", MAX_SESSIONS_PER_USER)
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

    async def _remove_by_sid(
        self,
        sid: str,
        uid: Optional[str],
        *,
        expected_version: Optional[int] = None,
        generation: str = "",
        revoke_ttl: int = 0,
    ) -> int:
        if uid is None:
            raw = await self._redis.client.hget(self._session_key(sid), "u")
            uid = _text(raw) if raw else ""
        return int(await self._remove(
            keys=[
                self._session_key(sid), self._lock_key(sid), self._cooldown_key(sid),
                self._user_key(uid), self._revoked_key(uid),
            ],
            args=[
                "" if expected_version is None else str(expected_version),
                sid, generation, str(max(1, int(revoke_ttl or 1))),
            ],
        ))

    async def remove(
        self, session_id: Optional[str], *, expected_version: Optional[int] = None
    ) -> bool:
        """Delete a session; with ``expected_version`` only while still at it."""
        if not session_id:
            return False
        try:
            result = await self._remove_by_sid(
                self._sid(session_id), None, expected_version=expected_version
            )
        except _store_errors() as exc:
            raise self._unavailable(exc, "remove") from exc
        return result == 1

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
        generation = secrets.token_hex(16)
        sid = self._sid(session_id) if session_id else self._sid(secrets.token_hex(8))
        try:
            result = await self._remove_by_sid(
                sid, self._uid(user_id), expected_version=expected_version,
                generation=generation, revoke_ttl=ttl_seconds,
            )
        except _store_errors() as exc:
            raise self._unavailable(exc, "logout") from exc
        return None if result == -2 else generation

    async def discard_damaged(self, session_id: Optional[str], ttl_seconds: int) -> None:
        """Logout of a session whose record cannot be read: delete it anyway,
        and replace the revocation generation of the owner the record names
        (stored as its HMAC), so the damaged record cannot outlive a logout."""
        if not session_id:
            return
        sid = self._sid(session_id)
        try:
            raw = await self._redis.client.hget(self._session_key(sid), "u")
            uid = _text(raw) if raw else ""
            await self._remove_by_sid(
                sid, uid,
                generation=secrets.token_hex(16) if uid else "",
                revoke_ttl=ttl_seconds,
            )
        except _store_errors() as exc:
            raise self._unavailable(exc, "logout") from exc

    async def end_refused_session(
        self, session_id: str, user_id: str, ttl_seconds: int, *, expected_version: int
    ) -> Optional[str]:
        """End a session whose refresh grant the IdP refused (atomic per user).

        Returns None on a version conflict (nothing changed), ``""`` when the
        session ended and another refresh-capable session of the user
        remains, or the new revocation generation when it was the last one.
        """
        sid, uid = self._sid(session_id), self._uid(user_id)
        generation = secrets.token_hex(16)
        try:
            result = int(await self._refused(
                keys=[
                    self._session_key(sid), self._lock_key(sid), self._cooldown_key(sid),
                    self._user_key(uid), self._revoked_key(uid),
                ],
                args=[
                    str(expected_version), sid, generation, str(max(1, int(ttl_seconds))),
                    self._redis.key("oidc", "session", ""),
                ],
            ))
        except _store_errors() as exc:
            raise self._unavailable(exc, "refused_grant") from exc
        if result == -2:
            return None
        return generation if result == 1 else ""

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
                args=[blob, str(current.version), _refresh_flag(current)],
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
            members = await self._redis.client.zrange(self._user_key(uid), 0, -1)
            sids = [_text(m) for m in members]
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
                await self._redis.client.zrem(self._user_key(uid), *gone)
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

    async def mark_user_revoked(self, user_id: str, ttl_seconds: int) -> str:
        generation = secrets.token_hex(16)
        try:
            await self._redis.client.set(
                self._revoked_key(self._uid(user_id)), generation,
                ex=max(1, int(ttl_seconds)),
            )
        except _store_errors() as exc:
            raise self._unavailable(exc, "revoke") from exc
        return generation

    async def user_revoked_at(self, user_id: str) -> Optional[str]:
        try:
            value = await self._redis.client.get(self._revoked_key(self._uid(user_id)))
        except _store_errors() as exc:
            raise self._unavailable(exc, "revoked_at") from exc
        return _text(value) if value else None
