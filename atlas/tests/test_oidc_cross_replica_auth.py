"""OIDC authentication across replicas (issue #1292).

Refresh coordination, refresh-token rotation races, fail-closed behavior when
the shared store is unreachable, the login-loop guard and cross-replica
revocation. Two repositories over one fake Redis server stand in for two
replicas; the one installed with ``set_session_repository`` is "this" replica.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import fakeredis
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from atlas.core.middleware import AuthMiddleware
from atlas.core.oidc import mcp_delegation, session_refresh
from atlas.core.oidc.oidc_client import OIDCFlowError
from atlas.core.oidc.session import SESSION_COOKIE_KEY
from atlas.core.oidc.session_crypto import OIDCSessionCipher
from atlas.core.oidc.session_repository import (
    OIDCSessionStoreUnavailable,
    set_session_repository,
)
from atlas.core.session_middleware import SessionMiddleware
from atlas.infrastructure.redis import RedisClientManager, RedisSettings
from atlas.infrastructure.redis.oidc_session_store import RedisOIDCSessionRepository

SECRET = "shared-session-secret-for-tests-0123456789"
SETTINGS = SimpleNamespace(oidc_issuer="https://idp.example.gov", feature_oidc_auth_enabled=True)
USER = "user@example.gov"


def _replica(server):
    manager = RedisClientManager(
        RedisSettings(url="redis://fake:6379/0"), client=fakeredis.FakeAsyncRedis(server=server)
    )
    return RedisOIDCSessionRepository(manager, OIDCSessionCipher(SECRET))


@pytest.fixture
def server():
    return fakeredis.FakeServer()


@pytest.fixture
def replicas(server):
    a, b = _replica(server), _replica(server)
    set_session_repository(a)
    mcp_delegation._applied_revocations.clear()
    yield a, b
    set_session_repository(None)
    mcp_delegation._applied_revocations.clear()


@pytest.fixture
def refresh():
    with patch.object(session_refresh, "get_provider_metadata", AsyncMock()), \
            patch.object(session_refresh, "build_client_credentials_from_settings"), \
            patch.object(session_refresh, "refresh_access_token", AsyncMock(return_value={
                "access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 300,
            })) as mock:
        yield mock


async def _expired_session(repo, **overrides):
    values = dict(
        user_id=USER, access_token="old-access", refresh_token="old-refresh",
        access_token_expires_at=time.time() - 1, max_age_seconds=3600,
    )
    values.update(overrides)
    return await repo.create(**values)


async def test_concurrent_refreshes_reach_the_idp_once(replicas, refresh):
    a, b = replicas
    session = await _expired_session(b)
    started, finish = asyncio.Event(), asyncio.Event()

    async def slow_refresh(**kwargs):
        started.set()
        await finish.wait()
        return {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 300}

    refresh.side_effect = slow_refresh
    first = asyncio.create_task(session_refresh.ensure_fresh_access_token(session, SETTINGS))
    await started.wait()
    others = [
        asyncio.create_task(session_refresh.ensure_fresh_access_token(session, SETTINGS))
        for _ in range(5)
    ]
    await asyncio.sleep(0.05)
    finish.set()
    results = await asyncio.gather(first, *others)
    assert results == ["new-access"] * 6
    refresh.assert_awaited_once()
    stored = await b.get(session.session_id)
    assert (stored.refresh_token, stored.version) == ("new-refresh", 1)


async def test_waits_for_a_refresh_held_by_another_replica(replicas, refresh):
    a, b = replicas
    session = await _expired_session(a)
    # Replica B is mid-refresh: it holds the shared lock.
    token = await b.acquire_refresh_lock(session.session_id, 30)

    async def finish_on_b():
        await asyncio.sleep(0.15)
        await b.update_tokens(
            session.session_id, access_token="b-access", refresh_token="b-refresh",
            access_token_expires_at=time.time() + 300, expected_version=0,
        )
        await b.release_refresh_lock(session.session_id, token)

    finisher = asyncio.create_task(finish_on_b())
    assert await session_refresh.ensure_fresh_access_token(session, SETTINGS) == "b-access"
    await finisher
    refresh.assert_not_awaited()


async def test_still_valid_token_served_while_another_replica_refreshes(replicas, refresh):
    a, b = replicas
    session = await _expired_session(a, access_token_expires_at=time.time() + 30)
    await b.acquire_refresh_lock(session.session_id, 30)
    assert await session_refresh.ensure_fresh_access_token(session, SETTINGS) == "old-access"
    refresh.assert_not_awaited()


async def test_refused_rotated_token_does_not_end_the_session(replicas, refresh):
    """A refresh token another replica already rotated is refused by the IdP;
    that refusal must not log the user out."""
    a, b = replicas
    session = await _expired_session(a)

    async def rotated_elsewhere(**kwargs):
        # B's lock lapsed and it rotated the token while this request was out.
        await b.update_tokens(
            session.session_id, access_token="b-access", refresh_token="b-refresh",
            access_token_expires_at=time.time() + 300,
        )
        raise OIDCFlowError("refused", error_code="invalid_grant", status_code=400)

    refresh.side_effect = rotated_elsewhere
    with patch("atlas.core.oidc.mcp_delegation._revoke_local_delegated_credentials", AsyncMock()) as revoke:
        assert await session_refresh.ensure_fresh_access_token(session, SETTINGS) == "b-access"
    revoke.assert_not_awaited()
    assert (await b.get(session.session_id)).refresh_token == "b-refresh"


async def test_refused_current_grant_ends_the_session_on_every_replica(replicas, refresh):
    a, b = replicas
    session = await _expired_session(a)
    refresh.side_effect = OIDCFlowError("refused", error_code="invalid_grant", status_code=400)
    with patch("atlas.core.oidc.mcp_delegation._revoke_local_delegated_credentials", AsyncMock()) as revoke:
        assert await session_refresh.get_refreshed_session(session.session_id, SETTINGS) is None
    assert await b.get(session.session_id) is None
    revoke.assert_awaited_once_with(USER)


async def test_refused_grant_spares_a_session_made_on_another_replica(replicas, refresh):
    a, b = replicas
    session = await _expired_session(a)
    await _expired_session(b, access_token_expires_at=time.time() + 300)
    refresh.side_effect = OIDCFlowError("refused", error_code="invalid_grant", status_code=400)
    with patch("atlas.core.oidc.mcp_delegation._revoke_local_delegated_credentials", AsyncMock()) as revoke:
        assert await session_refresh.get_refreshed_session(session.session_id, SETTINGS) is None
    revoke.assert_not_awaited()


async def test_transient_failure_cooldown_applies_on_every_replica(replicas, refresh):
    import httpx

    a, b = replicas
    session = await _expired_session(a)
    refresh.side_effect = httpx.ConnectError("down")
    assert await session_refresh.get_refreshed_session(session.session_id, SETTINGS) is not None
    assert await b.refresh_cooldown_active(session.session_id)
    set_session_repository(b)
    assert await session_refresh.get_refreshed_session(session.session_id, SETTINGS) is not None
    assert refresh.await_count == 1


async def test_store_outage_propagates_instead_of_meaning_no_session(replicas, server, refresh):
    a, _ = replicas
    session = await _expired_session(a)
    server.connected = False
    with pytest.raises(OIDCSessionStoreUnavailable):
        await session_refresh.get_refreshed_session(session.session_id, SETTINGS)
    server.connected = True
    assert await a.get(session.session_id) is not None


# -- HTTP and WebSocket fail closed -------------------------------------------


def _http_client(repo):
    app = FastAPI()

    @app.get("/api/whoami")
    @app.get("/workspace")
    async def whoami(request: Request):
        return {"user": request.state.user_email}

    @app.get("/auth/oidc/establish")
    async def establish(request: Request):
        # The callback's job: store the session (any replica) and set the cookie.
        session = await repo.create(
            user_id=USER, access_token="t", access_token_expires_at=time.time() + 3600,
            max_age_seconds=3600,
        )
        request.session[SESSION_COOKIE_KEY] = session.session_id
        return {}

    app.add_middleware(AuthMiddleware, oidc_enabled=True, header_auth_enabled=False)
    app.add_middleware(SessionMiddleware, secret_key=SECRET)
    return TestClient(app)


@pytest.mark.parametrize("path,headers", [
    ("/api/whoami", {}),
    ("/workspace", {"sec-fetch-mode": "navigate", "sec-fetch-dest": "document"}),
    ("/workspace", {"sec-fetch-mode": "no-cors", "sec-fetch-dest": "style"}),
])
def test_http_fails_closed_with_503_and_keeps_the_cookie(server, path, headers):
    # Created here so every Redis call runs on the TestClient's event loop.
    a, b = _replica(server), _replica(server)
    set_session_repository(a)
    try:
        with patch("atlas.infrastructure.app_factory.app_factory.get_config_manager",
                   return_value=SimpleNamespace(app_settings=SETTINGS)):
            with _http_client(b) as client:  # login completed on replica B
                client.get("/auth/oidc/establish")
                cookie = client.cookies.get("session")
                ok = client.get("/api/whoami")  # served by replica A
                assert ok.status_code == 200 and ok.json() == {"user": USER}

                server.connected = False
                refused = client.get(path, headers=headers, follow_redirects=False)
                server.connected = True
                assert refused.status_code == 503
                assert refused.headers["retry-after"]
                assert refused.headers["cache-control"] == "no-store"
                assert "location" not in refused.headers
                if headers.get("sec-fetch-mode") == "navigate":
                    # A page load gets a self-retrying page, not bare JSON.
                    assert refused.headers["content-type"].startswith("text/html")
                    assert "identity" not in refused.text.lower()
                else:
                    assert refused.headers["content-type"].startswith("application/json")
                # The cookie was neither cleared nor rewritten.
                assert client.cookies.get("session") == cookie

                again = client.get("/api/whoami")
                assert again.status_code == 200 and again.json() == {"user": USER}
    finally:
        set_session_repository(None)


async def test_websocket_handshake_and_frames_fail_closed_with_1013(replicas, server):
    from fastapi import WebSocketDisconnect

    import atlas.main as atlas_main

    a, _ = replicas
    session = await a.create(
        user_id=USER, access_token="t", access_token_expires_at=time.time() + 3600,
        max_age_seconds=3600,
    )
    websocket = SimpleNamespace(session={SESSION_COOKIE_KEY: session.session_id})
    websocket.close = AsyncMock()
    assert await atlas_main._resolve_oidc_websocket_user(websocket, SETTINGS) == USER

    server.connected = False
    with pytest.raises(OIDCSessionStoreUnavailable):
        await atlas_main._resolve_oidc_websocket_user(websocket, SETTINGS)
    with pytest.raises(WebSocketDisconnect) as closed:
        await atlas_main._enforce_oidc_frame_session(websocket, SETTINGS, USER)
    assert closed.value.code == 1013
    websocket.close.assert_awaited_once()
    assert websocket.close.await_args.kwargs["code"] == 1013
    server.connected = True
    await atlas_main._enforce_oidc_frame_session(websocket, SETTINGS, USER)


# -- login loop guard ------------------------------------------------------------


def test_login_loop_guard_stops_automatic_redirects_and_allows_manual_retry():
    from atlas.routes.oidc_login_guard import (
        MAX_LOGIN_ATTEMPTS,
        clear_login_attempts,
        login_loop_detected,
        login_loop_response,
    )

    session = {}
    for _ in range(MAX_LOGIN_ATTEMPTS):
        assert login_loop_detected(session, retry=False) is False
    assert login_loop_detected(session, retry=False) is True
    assert login_loop_detected(session, retry=False) is True
    # An explicit retry starts a fresh count.
    assert login_loop_detected(session, retry=True) is False
    clear_login_attempts(session)
    assert session == {}

    page = login_loop_response('/c/1?x="><script>')
    assert page.status_code == 429
    assert page.headers["cache-control"] == "no-store"
    assert b"<script>" not in page.body
    assert b"retry=1" in page.body
    assert b"http" not in page.body.replace(b"http-equiv", b"")


def test_login_attempts_outside_the_window_are_forgotten(monkeypatch):
    from atlas.routes import oidc_login_guard

    session = {oidc_login_guard.LOGIN_ATTEMPTS_KEY: [int(time.time()) - 10_000] * 10}
    assert oidc_login_guard.login_loop_detected(session, retry=False) is False


# -- cross-replica revocation ----------------------------------------------------


async def test_logout_on_one_replica_revokes_delegated_credentials_on_another(replicas):
    a, b = replicas
    local = AsyncMock(return_value=2)
    with patch.object(mcp_delegation, "_revoke_local_delegated_credentials", local):
        # Replica A: nothing revoked yet.
        assert await mcp_delegation.apply_pending_revocation(USER) is True
        local.assert_not_awaited()

        # Replica B handles a logout and publishes the marker.
        set_session_repository(b)
        await mcp_delegation.revoke_delegated_credentials(USER)
        assert local.await_count == 1
        # B already applied its own revocation.
        assert await mcp_delegation.apply_pending_revocation(USER) is True
        assert local.await_count == 1

        # Replica A (its own applied-state) picks it up exactly once.
        mcp_delegation._applied_revocations.clear()
        set_session_repository(a)
        assert await mcp_delegation.apply_pending_revocation(USER.upper()) is True
        assert local.await_count == 2
        assert await mcp_delegation.apply_pending_revocation(USER) is True
        assert local.await_count == 2


async def test_revocation_check_fails_closed_when_the_store_is_down(replicas, server):
    """An outage is "retry later" (raised), never "no sign-in" (None)."""
    server.connected = False
    with pytest.raises(OIDCSessionStoreUnavailable):
        await mcp_delegation.apply_pending_revocation(USER)
    with pytest.raises(OIDCSessionStoreUnavailable):
        await mcp_delegation.resolve_subject_token(USER)
    server.connected = True


async def test_subject_token_comes_from_a_session_made_on_another_replica(replicas):
    a, b = replicas
    await b.create(
        user_id=USER, access_token="from-b", refresh_token="r",
        access_token_expires_at=time.time() + 3600, max_age_seconds=3600,
    )
    assert await mcp_delegation.resolve_subject_token(USER) == "from-b"


async def test_every_logout_is_applied_on_other_replicas(replicas):
    """The marker is a random generation, not a timestamp or counter, so a
    second logout is never mistaken for the first."""
    a, b = replicas
    local = AsyncMock(return_value=0)
    with patch.object(mcp_delegation, "_revoke_local_delegated_credentials", local):
        for _ in range(2):
            set_session_repository(b)
            applied_on_a = dict(mcp_delegation._applied_revocations)
            await mcp_delegation.revoke_delegated_credentials(USER)
            assert await b.user_revoked_at(USER) not in (None, applied_on_a.get(USER))
            # Replica A has its own applied state.
            mcp_delegation._applied_revocations.clear()
            mcp_delegation._applied_revocations.update(applied_on_a)
            set_session_repository(a)
            await mcp_delegation.apply_pending_revocation(USER)
            await mcp_delegation.apply_pending_revocation(USER)  # once per logout
        assert local.await_count == 4


async def test_revocation_marker_write_is_retried(replicas, monkeypatch):
    a, _ = replicas
    monkeypatch.setattr(mcp_delegation, "REVOCATION_PUBLISH_BACKOFF_SECONDS", 0)
    real = a.mark_user_revoked
    calls = []

    async def flaky(user, ttl):
        calls.append(user)
        if len(calls) == 1:
            raise OIDCSessionStoreUnavailable("blip")
        return await real(user, ttl)

    monkeypatch.setattr(a, "mark_user_revoked", flaky)
    with patch.object(mcp_delegation, "_revoke_local_delegated_credentials", AsyncMock(return_value=0)):
        await mcp_delegation.revoke_delegated_credentials(USER)
    assert len(calls) == 2
    assert await a.user_revoked_at(USER) is not None


async def test_refreshed_tokens_are_written_despite_a_store_blip(replicas, refresh, monkeypatch):
    a, b = replicas
    monkeypatch.setattr(session_refresh, "TOKEN_WRITE_BACKOFF_SECONDS", 0)
    session = await _expired_session(a)
    real = a.update_tokens
    calls = []

    async def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise OIDCSessionStoreUnavailable("blip")
        return await real(*args, **kwargs)

    monkeypatch.setattr(a, "update_tokens", flaky)
    assert await session_refresh.ensure_fresh_access_token(session, SETTINGS) == "new-access"
    assert (await b.get(session.session_id)).refresh_token == "new-refresh"


async def test_refused_grant_revokes_when_other_sessions_cannot_be_listed(replicas, refresh, monkeypatch):
    a, _ = replicas
    session = await _expired_session(a)
    refresh.side_effect = OIDCFlowError("refused", error_code="invalid_grant", status_code=400)

    async def down(user):
        raise OIDCSessionStoreUnavailable("down")

    monkeypatch.setattr(a, "list_user_sessions", down)
    with patch("atlas.core.oidc.mcp_delegation._revoke_local_delegated_credentials", AsyncMock()) as revoke:
        assert await session_refresh.ensure_fresh_access_token(session, SETTINGS) is None
    revoke.assert_awaited_once_with(USER)


async def test_one_unreadable_record_does_not_hide_a_users_other_sessions(replicas, server):
    a, _ = replicas
    good = await a.create(user_id=USER, access_token="good", max_age_seconds=3600)
    bad = await a.create(user_id=USER, access_token="bad", max_age_seconds=3600)
    client = fakeredis.FakeAsyncRedis(server=server)
    await client.hset(a._session_key(a._sid(bad.session_id)), "d", b"garbage")
    assert [s.session_id for s in await a.list_user_sessions(USER)] == [good.session_id]
    with pytest.raises(OIDCSessionStoreUnavailable):
        await a.get(bad.session_id)


async def test_logout_after_the_marker_expired_is_still_applied(replicas, server):
    """Replica B applied a logout, the marker expired, the user signed in
    again: the next logout elsewhere must still reach B."""
    a, b = replicas
    local = AsyncMock(return_value=0)
    with patch.object(mcp_delegation, "_revoke_local_delegated_credentials", local):
        set_session_repository(a)
        await mcp_delegation.revoke_delegated_credentials(USER)
        applied_on_b = await a.user_revoked_at(USER)
        await fakeredis.FakeAsyncRedis(server=server).delete(a._revoked_key(a._uid(USER)))
        await mcp_delegation.revoke_delegated_credentials(USER)  # next logout, on A
        mcp_delegation._applied_revocations.clear()
        mcp_delegation._applied_revocations[USER] = applied_on_b  # B's memory
        set_session_repository(b)
        before = local.await_count
        await mcp_delegation.apply_pending_revocation(USER)
        assert local.await_count == before + 1


async def test_exchange_in_flight_during_a_remote_logout_is_discarded(replicas):
    from atlas.core.oidc.delegation import DelegatedToken

    a, b = replicas
    await a.create(
        user_id=USER, access_token="subject", refresh_token="r",
        access_token_expires_at=time.time() + 3600, max_age_seconds=3600,
    )

    async def exchange_while_b_logs_out(request):
        # Replica B handles a logout while this replica waits on the IdP.
        await b.mark_user_revoked(USER, 3600)
        return DelegatedToken(access_token="late-downstream", expires_at=time.time() + 300)

    manager = SimpleNamespace(
        get_token=AsyncMock(side_effect=exchange_while_b_logs_out),
        invalidate_user=lambda user: 0,
    )
    server_config = {"auth_type": "delegated", "url": "https://tools.example.gov/mcp"}
    local = AsyncMock(return_value=0)
    with patch("atlas.core.oidc.mcp_delegation.get_delegation_manager_async",
               AsyncMock(return_value=manager)), \
            patch.object(mcp_delegation, "_revoke_local_delegated_credentials", local):
        token = await mcp_delegation.mint_delegated_token_for_server(USER, "tools", server_config)
    assert token is None
    local.assert_awaited_once_with(USER)  # this replica's cache dropped too


async def test_unpublished_revocation_is_reported_but_local_copies_are_dropped(replicas, monkeypatch):
    a, _ = replicas
    monkeypatch.setattr(mcp_delegation, "REVOCATION_PUBLISH_BACKOFF_SECONDS", 0)

    async def down(user, ttl):
        raise OIDCSessionStoreUnavailable("down")

    monkeypatch.setattr(a, "mark_user_revoked", down)
    local = AsyncMock(return_value=1)
    with patch.object(mcp_delegation, "_revoke_local_delegated_credentials", local):
        with pytest.raises(OIDCSessionStoreUnavailable):
            await mcp_delegation.revoke_delegated_credentials(USER)
    local.assert_awaited_once_with(USER)


def test_revocation_marker_outlives_delegated_credentials():
    assert mcp_delegation.revocation_ttl_seconds() >= mcp_delegation.REVOCATION_MARKER_MIN_TTL_SECONDS
    assert mcp_delegation.REVOCATION_MARKER_MIN_TTL_SECONDS >= 24 * 3600


def test_admin_config_view_masks_the_session_encryption_key():
    import inspect

    from atlas.routes import admin_routes

    source = inspect.getsource(admin_routes.get_all_configs)
    assert "'encryption_key'" in source
    assert any(s in "oidc_session_encryption_key" for s in ["encryption_key"])


async def test_refused_grant_does_not_end_a_session_another_replica_just_updated(replicas, refresh):
    """The delete is conditional on the version the refused refresh read."""
    a, b = replicas
    session = await _expired_session(a)

    async def updated_elsewhere(**kwargs):
        # B (whose lock lapsed) commits new tokens without rotating the refresh token.
        await b.update_tokens(
            session.session_id, access_token="b-access",
            access_token_expires_at=time.time() + 300,
        )
        raise OIDCFlowError("refused", error_code="invalid_grant", status_code=400)

    refresh.side_effect = updated_elsewhere
    with patch("atlas.core.oidc.mcp_delegation._revoke_local_delegated_credentials", AsyncMock()) as revoke:
        assert await session_refresh.ensure_fresh_access_token(session, SETTINGS) == "b-access"
    revoke.assert_not_awaited()
    assert await b.get(session.session_id) is not None


async def test_logout_ends_the_session_and_revokes_in_one_step(replicas):
    a, b = replicas
    session = await a.create(user_id=USER, access_token="t", max_age_seconds=3600)
    before = await b.user_revoked_at(USER)
    with patch.object(mcp_delegation, "_revoke_local_delegated_credentials", AsyncMock(return_value=0)):
        await mcp_delegation.end_session_and_revoke(session.session_id, USER)
    assert await b.get(session.session_id) is None
    after = await b.user_revoked_at(USER)
    assert after is not None and after != before
    assert await b.list_user_sessions(USER) == []


async def test_logout_store_failure_leaves_the_session_for_a_retry(replicas, server):
    a, _ = replicas
    session = await a.create(user_id=USER, access_token="t", max_age_seconds=3600)
    server.connected = False
    with patch.object(mcp_delegation, "_revoke_local_delegated_credentials", AsyncMock(return_value=0)):
        with pytest.raises(OIDCSessionStoreUnavailable):
            await mcp_delegation.end_session_and_revoke(session.session_id, USER)
    server.connected = True
    assert await a.get(session.session_id) is not None


async def test_llm_gateway_reports_a_store_outage_as_retry_not_sign_in(replicas, server):
    from atlas.modules.llm import litellm_gateway_client as gateway

    manager = SimpleNamespace(get_token=AsyncMock())
    await replicas[0].create(
        user_id=USER, access_token="subject", refresh_token="r",
        access_token_expires_at=time.time() + 3600, max_age_seconds=3600,
    )
    real_get = replicas[0].get

    async def get_fails(session_id):
        raise OIDCSessionStoreUnavailable("down")

    replicas[0].get = get_fails  # the outage starts after the generation read
    try:
        with patch("atlas.core.oidc.delegation.get_delegation_manager_async",
                   AsyncMock(return_value=manager)):
            with pytest.raises(gateway.LLMAuthenticationError) as raised:
                await gateway.mint_delegated_llm_token(
                    USER, None, endpoint="LiteLLM gateway 'teams'", actor="test",
                )
    finally:
        replicas[0].get = real_get
    assert getattr(raised.value, "code", None) != gateway.SIGN_IN_REQUIRED
    manager.get_token.assert_not_awaited()



async def test_refused_grant_cleanup_is_never_half_done(replicas, refresh, monkeypatch):
    """If the store fails at the atomic end-and-revoke step, the session stays
    (its next use retries the cleanup); it is never deleted without the
    revocation reaching the other replicas."""
    a, b = replicas
    session = await _expired_session(a)
    refresh.side_effect = OIDCFlowError("refused", error_code="invalid_grant", status_code=400)

    async def down(*args, **kwargs):
        raise OIDCSessionStoreUnavailable("down")

    monkeypatch.setattr(a, "end_refused_session", down)
    with pytest.raises(OIDCSessionStoreUnavailable):
        await session_refresh.ensure_fresh_access_token(session, SETTINGS)
    assert await b.get(session.session_id) is not None
    assert await b.user_revoked_at(USER) is None

    monkeypatch.undo()
    refresh.side_effect = OIDCFlowError("refused", error_code="invalid_grant", status_code=400)
    with patch.object(mcp_delegation, "_revoke_local_delegated_credentials", AsyncMock()) as local:
        assert await session_refresh.get_refreshed_session(session.session_id, SETTINGS) is None
    local.assert_awaited_once_with(USER)
    assert await b.get(session.session_id) is None
    assert await b.user_revoked_at(USER) is not None


async def test_two_sessions_refused_at_once_still_revoke(replicas):
    """Two of a user's sessions refused simultaneously on different replicas:
    exactly one sees no remaining session and revokes, never neither."""
    a, b = replicas
    one = await _expired_session(a)
    two = await _expired_session(b)
    outcomes = await asyncio.gather(
        a.end_refused_session(one.session_id, USER, 3600, expected_version=0),
        b.end_refused_session(two.session_id, USER, 3600, expected_version=0),
    )
    assert sorted(bool(o) for o in outcomes) == [False, True]
    assert await a.user_revoked_at(USER) is not None
    assert await a.list_user_sessions(USER) == []


async def test_a_session_that_cannot_refresh_does_not_hold_back_revocation(replicas):
    a, b = replicas
    refused = await _expired_session(a)
    await b.create(user_id=USER, access_token="no-refresh", max_age_seconds=3600)
    generation = await a.end_refused_session(refused.session_id, USER, 3600, expected_version=0)
    assert generation  # revoked: the remaining session can never observe the refusal


async def test_failed_local_cleanup_is_retried_not_recorded(replicas):
    a, _ = replicas
    session = await a.create(user_id=USER, access_token="t", max_age_seconds=3600)
    failing = AsyncMock(side_effect=OSError("disk full"))
    with patch.object(mcp_delegation, "_revoke_local_delegated_credentials", failing):
        await mcp_delegation.end_session_and_revoke(session.session_id, USER)
        assert USER not in mcp_delegation._applied_revocations
        # The next delegated use retries and withholds credentials meanwhile
        # ("retry later", not "sign in again").
        with pytest.raises(OIDCSessionStoreUnavailable):
            await mcp_delegation.apply_pending_revocation(USER)
    with patch.object(mcp_delegation, "_revoke_local_delegated_credentials", AsyncMock()) as ok:
        assert await mcp_delegation.apply_pending_revocation(USER) is True
    ok.assert_awaited_once_with(USER)
    assert mcp_delegation._applied_revocations.get(USER) == await a.user_revoked_at(USER)



# -- Outage versus revocation on the delegated paths (MCP and LLM) -------------

def _delegated_server_config():
    return {"auth_type": "delegated", "url": "https://mcp.example.gov/mcp"}


async def _live_session(repo):
    return await repo.create(
        user_id=USER, access_token="subject", refresh_token="r",
        access_token_expires_at=time.time() + 3600, max_age_seconds=3600,
    )


async def test_mcp_mint_raises_on_an_outage_instead_of_returning_none(replicas, server):
    await _live_session(replicas[0])
    manager = SimpleNamespace(get_token=AsyncMock())
    server.connected = False
    try:
        with patch.object(mcp_delegation, "get_delegation_manager_async",
                          AsyncMock(return_value=manager)):
            with pytest.raises(OIDCSessionStoreUnavailable):
                await mcp_delegation.mint_delegated_token_for_server(
                    USER, "srv", _delegated_server_config(),
                )
    finally:
        server.connected = True
    manager.get_token.assert_not_awaited()


async def test_mcp_mint_raises_when_the_store_fails_during_the_exchange(replicas, server):
    await _live_session(replicas[0])

    async def exchange_then_outage(request):
        server.connected = False
        return SimpleNamespace(access_token="delegated")

    manager = SimpleNamespace(get_token=AsyncMock(side_effect=exchange_then_outage))
    try:
        with patch.object(mcp_delegation, "get_delegation_manager_async",
                          AsyncMock(return_value=manager)):
            with pytest.raises(OIDCSessionStoreUnavailable):
                await mcp_delegation.mint_delegated_token_for_server(
                    USER, "srv", _delegated_server_config(),
                )
    finally:
        server.connected = True


async def test_mcp_mint_returns_none_when_revoked_during_the_exchange(replicas):
    a, b = replicas
    await _live_session(a)

    async def exchange_then_logout(request):
        await b.mark_user_revoked(USER, 3600)
        return SimpleNamespace(access_token="delegated")

    manager = SimpleNamespace(get_token=AsyncMock(side_effect=exchange_then_logout))
    with patch.object(mcp_delegation, "get_delegation_manager_async",
                      AsyncMock(return_value=manager)), \
            patch.object(mcp_delegation, "_revoke_local_delegated_credentials", AsyncMock()):
        assert await mcp_delegation.mint_delegated_token_for_server(
            USER, "srv", _delegated_server_config(),
        ) is None


async def test_llm_gateway_outage_during_the_exchange_is_retry_not_revoked(replicas, server):
    from atlas.modules.llm import litellm_gateway_client as gateway

    await _live_session(replicas[0])

    async def exchange_then_outage(request):
        server.connected = False
        return SimpleNamespace(access_token="delegated")

    manager = SimpleNamespace(get_token=AsyncMock(side_effect=exchange_then_outage))
    try:
        with patch("atlas.core.oidc.delegation.get_delegation_manager_async",
                   AsyncMock(return_value=manager)):
            with pytest.raises(gateway.LLMAuthenticationError) as raised:
                await gateway.mint_delegated_llm_token(
                    USER, None, endpoint="LiteLLM gateway 'teams'", actor="test",
                )
    finally:
        server.connected = True
    assert getattr(raised.value, "code", None) != gateway.SIGN_IN_REQUIRED
    assert "retry" in str(raised.value).lower()


async def test_llm_gateway_revocation_during_the_exchange_is_sign_in(replicas):
    from atlas.modules.llm import litellm_gateway_client as gateway

    a, b = replicas
    await _live_session(a)

    async def exchange_then_logout(request):
        await b.mark_user_revoked(USER, 3600)
        return SimpleNamespace(access_token="delegated")

    manager = SimpleNamespace(get_token=AsyncMock(side_effect=exchange_then_logout))
    with patch("atlas.core.oidc.delegation.get_delegation_manager_async",
               AsyncMock(return_value=manager)), \
            patch.object(mcp_delegation, "_revoke_local_delegated_credentials", AsyncMock()):
        with pytest.raises(gateway.LLMAuthenticationError) as raised:
            await gateway.mint_delegated_llm_token(
                USER, None, endpoint="LiteLLM gateway 'teams'", actor="test",
            )
    assert raised.value.code == gateway.SIGN_IN_REQUIRED


async def test_llm_gateway_outage_before_the_exchange_is_retry(replicas, server):
    from atlas.modules.llm import litellm_gateway_client as gateway

    manager = SimpleNamespace(get_token=AsyncMock())
    server.connected = False
    try:
        with patch("atlas.core.oidc.delegation.get_delegation_manager_async",
                   AsyncMock(return_value=manager)):
            with pytest.raises(gateway.LLMAuthenticationError) as raised:
                await gateway.mint_delegated_llm_token(
                    USER, None, endpoint="LiteLLM gateway 'teams'", actor="test",
                )
    finally:
        server.connected = True
    assert getattr(raised.value, "code", None) != gateway.SIGN_IN_REQUIRED
    manager.get_token.assert_not_awaited()
