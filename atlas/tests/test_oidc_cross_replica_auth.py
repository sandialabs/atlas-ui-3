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
    with patch("atlas.core.oidc.mcp_delegation.revoke_delegated_credentials", AsyncMock()) as revoke:
        assert await session_refresh.ensure_fresh_access_token(session, SETTINGS) == "b-access"
    revoke.assert_not_awaited()
    assert (await b.get(session.session_id)).refresh_token == "b-refresh"


async def test_refused_current_grant_ends_the_session_on_every_replica(replicas, refresh):
    a, b = replicas
    session = await _expired_session(a)
    refresh.side_effect = OIDCFlowError("refused", error_code="invalid_grant", status_code=400)
    with patch("atlas.core.oidc.mcp_delegation.revoke_delegated_credentials", AsyncMock()) as revoke:
        assert await session_refresh.get_refreshed_session(session.session_id, SETTINGS) is None
    assert await b.get(session.session_id) is None
    revoke.assert_awaited_once_with(USER)


async def test_refused_grant_spares_a_session_made_on_another_replica(replicas, refresh):
    a, b = replicas
    session = await _expired_session(a)
    await _expired_session(b, access_token_expires_at=time.time() + 300)
    refresh.side_effect = OIDCFlowError("refused", error_code="invalid_grant", status_code=400)
    with patch("atlas.core.oidc.mcp_delegation.revoke_delegated_credentials", AsyncMock()) as revoke:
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
    server.connected = False
    assert await mcp_delegation.apply_pending_revocation(USER) is False
    assert await mcp_delegation.resolve_subject_token(USER) is None
    server.connected = True


async def test_subject_token_comes_from_a_session_made_on_another_replica(replicas):
    a, b = replicas
    await b.create(
        user_id=USER, access_token="from-b", refresh_token="r",
        access_token_expires_at=time.time() + 3600, max_age_seconds=3600,
    )
    assert await mcp_delegation.resolve_subject_token(USER) == "from-b"
