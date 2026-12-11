"""Shared, encrypted OIDC session store in Redis (issue #1292).

Two repositories over one fake Redis server stand in for two API replicas.
"""

import time
from types import SimpleNamespace

import fakeredis
import pytest

from atlas.core.oidc.session_crypto import (
    OIDCSessionCipher,
    OIDCSessionCipherError,
    build_cipher_from_settings,
)
from atlas.core.oidc.session_repository import (
    InMemoryOIDCSessionRepository,
    OIDCSessionStoreUnavailable,
    resolve_session_store_type,
)
from atlas.infrastructure.redis import RedisClientManager, RedisSettings
from atlas.infrastructure.redis.oidc_session_store import RedisOIDCSessionRepository

SECRET = "shared-session-secret-for-tests-0123456789"
ACCESS = "access-token-plaintext-marker"
REFRESH = "refresh-token-plaintext-marker"
USER = "Alice@Example.gov"


def _replica(server, secret=SECRET, keys=None, prefix="atlas"):
    manager = RedisClientManager(
        RedisSettings(url="redis://fake:6379/0", key_prefix=prefix),
        client=fakeredis.FakeAsyncRedis(server=server),
    )
    return manager, RedisOIDCSessionRepository(manager, OIDCSessionCipher(secret, keys))


@pytest.fixture
def server():
    return fakeredis.FakeServer()


async def _login(repo, user=USER, **overrides):
    values = dict(
        user_id=user, subject="sub-1", id_token_claims={"email": user},
        access_token=ACCESS, refresh_token=REFRESH,
        access_token_expires_at=time.time() + 300, scope="openid", max_age_seconds=3600,
    )
    values.update(overrides)
    return await repo.create(**values)


async def _raw_dump(server) -> bytes:
    client = fakeredis.FakeAsyncRedis(server=server)
    out = b""
    for key in await client.keys("*"):
        out += key
        kind = await client.type(key)
        if kind == b"hash":
            for field, value in (await client.hgetall(key)).items():
                out += field + value
        elif kind == b"set":
            out += b"".join(await client.smembers(key))
        elif kind == b"string":
            out += await client.get(key) or b""
    return out


async def test_session_created_on_one_replica_resolves_on_another(server):
    _, a = _replica(server)
    _, b = _replica(server)
    session = await _login(a)

    seen = await b.get(session.session_id)
    assert seen is not None
    assert seen.user_id == USER
    assert seen.access_token == ACCESS
    assert seen.refresh_token == REFRESH
    assert seen.id_token_claims == {"email": USER}
    assert seen.version == 0


async def test_tokens_session_ids_and_users_never_stored_in_clear(server):
    _, a = _replica(server)
    session = await _login(a)
    raw = await _raw_dump(server)

    assert ACCESS.encode() not in raw
    assert REFRESH.encode() not in raw
    assert session.session_id.encode() not in raw
    assert USER.lower().encode() not in raw
    assert b"Example.gov" not in raw


async def test_session_key_expires_with_the_login(server):
    manager, a = _replica(server)
    session = await _login(a, max_age_seconds=120)
    ttl = await manager.client.ttl(a._session_key(a._sid(session.session_id)))
    assert 0 < ttl <= 120


async def test_replica_with_a_different_secret_fails_closed(server):
    _, a = _replica(server)
    _, wrong = _replica(server, secret="another-secret-entirely-0123456789")
    session = await _login(a)
    # Different key names: the session is simply not found under that secret.
    assert await wrong.get(session.session_id) is None
    # Same names but a different encryption key: refused loudly, not "no session".
    _, wrong_key = _replica(server, keys="some-other-encryption-passphrase")
    with pytest.raises(OIDCSessionStoreUnavailable):
        await wrong_key.get(session.session_id)


async def test_encryption_key_rotation_keeps_old_sessions_readable(server):
    _, old = _replica(server, keys="first-key-passphrase")
    session = await _login(old)
    _, rotated = _replica(server, keys="second-key-passphrase,first-key-passphrase")
    assert (await rotated.get(session.session_id)).access_token == ACCESS
    await rotated.update_tokens(session.session_id, access_token="rotated-access")
    # Written with the new key now; a replica with only the new key reads it.
    _, new_only = _replica(server, keys="second-key-passphrase")
    assert (await new_only.get(session.session_id)).access_token == "rotated-access"


async def test_a_record_copied_under_another_session_name_is_refused(server):
    manager, a = _replica(server)
    first = await _login(a)
    second = await _login(a)
    client = manager.client
    blob = await client.hget(a._session_key(a._sid(first.session_id)), "d")
    await client.hset(a._session_key(a._sid(second.session_id)), "d", blob)
    with pytest.raises(OIDCSessionStoreUnavailable):
        await a.get(second.session_id)


async def test_update_is_compare_and_set_and_visible_everywhere(server):
    _, a = _replica(server)
    _, b = _replica(server)
    session = await _login(a)

    updated = await b.update_tokens(
        session.session_id, access_token="new-access", refresh_token="new-refresh",
        access_token_expires_at=time.time() + 600, expected_version=0,
    )
    assert updated.version == 1
    # A writer holding the old version is refused instead of overwriting.
    assert await a.update_tokens(
        session.session_id, access_token="stale", expected_version=0,
    ) is None
    seen = await a.get(session.session_id)
    assert (seen.access_token, seen.refresh_token, seen.version) == ("new-access", "new-refresh", 1)
    # An omitted refresh token keeps the stored one.
    await a.update_tokens(session.session_id, access_token="third")
    assert (await b.get(session.session_id)).refresh_token == "new-refresh"


async def test_update_of_a_removed_session_does_not_resurrect_it(server):
    _, a = _replica(server)
    _, b = _replica(server)
    session = await _login(a)
    removed = await b.remove(session.session_id)
    assert removed is True
    assert await a.update_tokens(session.session_id, access_token="x") is None
    assert await a.get(session.session_id) is None


async def test_user_index_lists_every_replicas_sessions_and_prunes(server):
    _, a = _replica(server)
    _, b = _replica(server)
    one = await _login(a)
    two = await _login(b, user=USER.upper())
    await _login(b, user="someone-else@example.gov")

    ids = {s.session_id for s in await a.list_user_sessions("alice@example.gov")}
    assert ids == {one.session_id, two.session_id}

    await b.remove(one.session_id)
    ids = {s.session_id for s in await a.list_user_sessions(USER)}
    assert ids == {two.session_id}


async def test_refresh_lock_is_exclusive_across_replicas_and_released_by_owner(server):
    _, a = _replica(server)
    _, b = _replica(server)
    session = await _login(a)

    token = await a.acquire_refresh_lock(session.session_id, 30)
    assert token is not None
    result = await b.acquire_refresh_lock(session.session_id, 30)
    assert result is None
    await b.release_refresh_lock(session.session_id, "not-the-holder")
    result = await b.acquire_refresh_lock(session.session_id, 30)
    assert result is None
    await a.release_refresh_lock(session.session_id, token)
    result = await b.acquire_refresh_lock(session.session_id, 30)
    assert result is not None


async def test_refresh_cooldown_is_shared(server):
    _, a = _replica(server)
    _, b = _replica(server)
    session = await _login(a)
    await a.set_refresh_cooldown(session.session_id, 30)
    assert await b.refresh_cooldown_active(session.session_id)
    await b.clear_refresh_cooldown(session.session_id)
    assert not await a.refresh_cooldown_active(session.session_id)


async def test_revocation_generation_is_shared_and_never_repeats(server):
    manager, a = _replica(server)
    _, b = _replica(server)
    assert await b.user_revoked_at(USER) is None
    first = await a.mark_user_revoked(USER, 3600)
    assert await b.user_revoked_at("alice@example.gov") == first
    second = await b.mark_user_revoked(USER, 3600)
    assert second != first
    # Even after the key expires and is created again, the value is new.
    await manager.client.delete(a._revoked_key(a._uid(USER)))
    third = await a.mark_user_revoked(USER, 3600)
    assert third not in (first, second)


async def test_outage_raises_store_unavailable_everywhere(server):
    manager, a = _replica(server)
    session = await _login(a)
    server.connected = False
    for call in (
        lambda: a.get(session.session_id),
        lambda: _login(a),
        lambda: a.remove(session.session_id),
        lambda: a.update_tokens(session.session_id, access_token="x"),
        lambda: a.list_user_sessions(USER),
        lambda: a.acquire_refresh_lock(session.session_id, 5),
        lambda: a.refresh_cooldown_active(session.session_id),
        lambda: a.mark_user_revoked(USER, 60),
        lambda: a.user_revoked_at(USER),
    ):
        with pytest.raises(OIDCSessionStoreUnavailable):
            await call()
    assert manager.stats.command_errors >= 9
    server.connected = True
    assert (await a.get(session.session_id)).access_token == ACCESS


def test_cipher_round_trip_and_tamper_detection():
    cipher = OIDCSessionCipher(SECRET)
    blob = cipher.encrypt({"session_id": "x", "access_token": ACCESS})
    assert ACCESS.encode() not in blob
    assert cipher.decrypt(blob)["access_token"] == ACCESS
    with pytest.raises(OIDCSessionCipherError):
        cipher.decrypt(blob[:-4] + b"AAAA")
    # Key names are stable for a secret and differ between secrets.
    assert cipher.key_id("x") == OIDCSessionCipher(SECRET).key_id("x")
    assert cipher.key_id("x") != OIDCSessionCipher("other-secret-0123456789").key_id("x")


def test_cipher_accepts_a_fernet_key_and_refuses_no_key_material():
    from cryptography.fernet import Fernet

    key = Fernet.generate_key().decode()
    cipher = OIDCSessionCipher(SECRET, key)
    assert Fernet(key.encode()).decrypt(cipher.encrypt({"a": 1})) == b'{"a":1}'
    with pytest.raises(ValueError):
        OIDCSessionCipher("", None)


def test_cipher_from_settings_uses_dedicated_key_when_set():
    from types import SimpleNamespace

    derived = build_cipher_from_settings(SimpleNamespace(oidc_session_secret=SECRET))
    dedicated = build_cipher_from_settings(
        SimpleNamespace(oidc_session_secret=SECRET, oidc_session_encryption_key="dedicated-key")
    )
    blob = dedicated.encrypt({"a": 1})
    with pytest.raises(OIDCSessionCipherError):
        derived.decrypt(blob)


@pytest.mark.parametrize("configured,redis,expected", [
    ("auto", True, "redis"), ("auto", False, "memory"), ("memory", True, "memory"),
    ("redis", True, "redis"), ("REDIS", True, "redis"),
])
def test_store_type_resolution(configured, redis, expected):
    from types import SimpleNamespace

    assert resolve_session_store_type(
        SimpleNamespace(oidc_session_store=configured), redis_available=redis
    ) == expected


@pytest.mark.parametrize("configured", ["redis", "postgres"])
def test_store_type_refuses_redis_without_a_pool_or_unknown_values(configured):
    from types import SimpleNamespace

    with pytest.raises(ValueError):
        resolve_session_store_type(SimpleNamespace(oidc_session_store=configured), redis_available=False)


def test_app_factory_installs_the_redis_store_only_with_a_pool():
    from types import SimpleNamespace

    from atlas.core.oidc import session_repository
    from atlas.infrastructure.app_factory import AppFactory

    factory = AppFactory.__new__(AppFactory)
    settings = SimpleNamespace(
        oidc_session_store="auto", feature_oidc_auth_enabled=True,
        oidc_session_secret=SECRET, oidc_session_encryption_key=None,
    )
    try:
        factory.redis = RedisClientManager(
            RedisSettings(url="redis://fake:6379/0"), client=fakeredis.FakeAsyncRedis()
        )
        factory._configure_oidc_session_store(settings)
        assert isinstance(session_repository.get_session_repository(), RedisOIDCSessionRepository)
        factory.redis = None
        factory._configure_oidc_session_store(settings)
        assert isinstance(
            session_repository.get_session_repository(), InMemoryOIDCSessionRepository
        )
    finally:
        session_repository.set_session_repository(None)


async def test_in_memory_repository_honours_the_same_contract():
    from atlas.core.oidc.session import OIDCSessionStore

    repo = InMemoryOIDCSessionRepository(OIDCSessionStore())
    session = await _login(repo)
    assert (await repo.get(session.session_id)) is session
    assert await repo.update_tokens(session.session_id, access_token="n", expected_version=5) is None
    assert (await repo.update_tokens(session.session_id, access_token="n", expected_version=0)).version == 1
    assert [s.session_id for s in await repo.list_user_sessions("alice@example.gov")] == [session.session_id]
    token = await repo.acquire_refresh_lock(session.session_id, 30)
    second = await repo.acquire_refresh_lock(session.session_id, 30)
    assert token and second is None
    await repo.release_refresh_lock(session.session_id, token)
    result = await repo.acquire_refresh_lock(session.session_id, 30)
    assert result
    result = await repo.remove(session.session_id)
    assert result
    assert await repo.get(session.session_id) is None
    repo.reset()


async def test_a_user_cannot_grow_the_keyspace_without_bound(server, monkeypatch):
    from atlas.infrastructure.redis import oidc_session_store

    monkeypatch.setattr(oidc_session_store, "MAX_SESSIONS_PER_USER", 3)
    manager, a = _replica(server)
    sessions = [await _login(a) for _ in range(5)]
    live = [s.session_id for s in await a.list_user_sessions(USER)]
    assert live == [s.session_id for s in sessions[2:]]
    assert await a.get(sessions[0].session_id) is None
    assert await manager.client.zcard(a._user_key(a._uid(USER))) == 3


@pytest.mark.parametrize("record", [
    {"v": "0", "u": "x"},                      # payload missing
    {"d": b"placeholder", "v": "not-a-number"},  # version malformed (blob replaced below)
])
async def test_damaged_records_fail_closed_instead_of_signing_out(server, record):
    manager, a = _replica(server)
    session = await _login(a)
    key = a._session_key(a._sid(session.session_id))
    if "d" in record:
        record = dict(record, d=await manager.client.hget(key, "d"))
    await manager.client.delete(key)
    await manager.client.hset(key, mapping=record)
    with pytest.raises(OIDCSessionStoreUnavailable):
        await a.get(session.session_id)


def test_only_a_canonical_fernet_key_is_used_as_is():
    import secrets as _secrets

    from cryptography.fernet import Fernet

    from atlas.core.oidc.session_crypto import _fernet_for

    key = Fernet.generate_key().decode()
    assert Fernet(key.encode()).decrypt(_fernet_for(key).encrypt(b"x")) == b"x"
    # 43-character url-safe tokens decode leniently to 32 bytes but are
    # derived from, never used as raw keys.
    token = _secrets.token_urlsafe(32)
    assert len(token) == 43
    from cryptography.fernet import InvalidToken
    with pytest.raises((InvalidToken, ValueError)):
        Fernet(base64_pad(token)).decrypt(_fernet_for(token).encrypt(b"x"))


def base64_pad(token: str) -> bytes:
    return (token + "=").encode()



# -- One definition of "a stored session" for read, logout and cleanup --------

async def _strip_version(manager, repo, session):
    key = repo._session_key(repo._sid(session.session_id))
    await manager.client.hdel(key, "v")
    return key


async def test_a_record_without_a_version_reads_as_version_zero(server):
    manager, a = _replica(server)
    session = await _login(a)
    await _strip_version(manager, a, session)
    read = await a.get(session.session_id)
    assert read is not None and read.version == 0


async def test_logout_deletes_a_record_without_a_version(server):
    """Read accepts it as version 0, so logout must delete it (it used to be
    treated as absent by the Lua script, leaving it authenticatable)."""
    manager, a = _replica(server)
    session = await _login(a)
    key = await _strip_version(manager, a, session)
    generation = await a.end_session_and_revoke(session.session_id, USER, 3600)
    assert generation
    assert not await manager.client.exists(key)
    assert await a.get(session.session_id) is None
    assert await a.list_user_sessions(USER) == []


async def test_plain_remove_deletes_a_record_without_a_version(server):
    manager, a = _replica(server)
    session = await _login(a)
    key = await _strip_version(manager, a, session)
    removed = await a.remove(session.session_id)
    assert removed is True
    assert not await manager.client.exists(key)


async def test_refused_grant_cleanup_deletes_a_record_without_a_version(server):
    manager, a = _replica(server)
    session = await _login(a)
    key = await _strip_version(manager, a, session)
    read = await a.get(session.session_id)
    generation = await a.end_refused_session(
        session.session_id, USER, 3600, expected_version=read.version,
    )
    assert generation  # it was the user's last session: revoked
    assert not await manager.client.exists(key)


async def test_update_of_a_record_without_a_version_succeeds_from_zero(server):
    manager, a = _replica(server)
    session = await _login(a)
    await _strip_version(manager, a, session)
    updated = await a.update_tokens(
        session.session_id, access_token="new", expected_version=0,
    )
    assert updated is not None and updated.version == 1


async def test_a_record_with_a_malformed_version_is_never_half_handled(server):
    """Read refuses it (fails closed); the version-conditional cleanup leaves
    it alone; logout still deletes it."""
    from atlas.core.oidc.session_repository import OIDCSessionRecordDamaged

    manager, a = _replica(server)
    session = await _login(a)
    key = a._session_key(a._sid(session.session_id))
    await manager.client.hset(key, "v", "garbage")
    with pytest.raises(OIDCSessionRecordDamaged):
        await a.get(session.session_id)
    assert await a.end_refused_session(
        session.session_id, USER, 3600, expected_version=0,
    ) is None
    await a.discard_damaged(session.session_id, 3600)
    assert not await manager.client.exists(key)
    assert await a.user_revoked_at(USER) is not None


async def test_logout_route_deletes_an_unreadable_record(server, monkeypatch):
    """A damaged record fails authentication closed, but logout removes it
    (and revokes the owner it names) instead of returning 503 forever."""
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from atlas.core.oidc.session import SESSION_COOKIE_KEY
    from atlas.core.oidc.session_repository import set_session_repository
    from atlas.core.session_middleware import SessionMiddleware
    from atlas.routes import oidc_auth_routes

    manager, a = _replica(server)
    session = await _login(a)
    key = a._session_key(a._sid(session.session_id))
    await manager.client.hdel(key, "d")
    set_session_repository(a)
    monkeypatch.setattr(oidc_auth_routes, "_oidc_enabled", lambda: True)
    settings = SimpleNamespace(oidc_issuer=None)
    monkeypatch.setattr(
        oidc_auth_routes.app_factory, "get_config_manager",
        lambda: SimpleNamespace(app_settings=settings),
    )
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="x" * 32)
    app.include_router(oidc_auth_routes.browser_router)

    @app.get("/test-establish")
    async def establish(request: Request):
        request.session[SESSION_COOKIE_KEY] = session.session_id
        return {}

    try:
        client = TestClient(app)
        client.get("/test-establish")
        page = client.get("/auth/oidc/logout")
        import re as _re
        token = _re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        # TestClient runs the app in its own loop; fakeredis is loop-agnostic.
        response = client.post(
            "/auth/oidc/logout", data={"csrf_token": token}, follow_redirects=False,
        )
    finally:
        set_session_repository(None)
    assert response.status_code == 303
    assert not await manager.client.exists(key)
    assert await a.user_revoked_at(USER) is not None
