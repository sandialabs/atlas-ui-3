"""Recovery from expired logins and dead sockets (issue #1266).

Server side of the fix:

- An unauthenticated sub-resource (stylesheet, script, fetch) gets a 401, not
  a redirect to the identity provider. Only a page navigation is redirected.
- ``GET /api/auth/session`` lets the page tell an expired login (401) from an
  outage, without doing any other work.
- ``connection_ping`` gets a ``connection_pong`` so a woken tab can tell a
  live socket from a dead one.
- Authentication failures are logged as ``[AUTH]``, connectivity events as
  ``[CONN]``.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.core.middleware import AuthMiddleware, is_document_navigation
from atlas.routes.session_check_routes import router as session_check_router

NAVIGATION = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
STYLESHEET = {"Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "style"}
SCRIPT = {"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "script"}
IFRAME = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"}


def _app(**middleware_kwargs):
    app = FastAPI()

    @app.get("/assets/index.css")
    def stylesheet():
        return {"css": True}

    @app.get("/")
    def index():
        return {"page": True}

    app.include_router(session_check_router)
    app.add_middleware(AuthMiddleware, debug_mode=False, **middleware_kwargs)
    return TestClient(app, follow_redirects=False)


class TestDocumentNavigation:
    @pytest.mark.parametrize("headers, expected", [
        ({}, True),  # no Fetch Metadata: legacy client keeps the redirect
        (NAVIGATION, True),
        ({"Sec-Fetch-Mode": "navigate"}, True),
        (STYLESHEET, False),
        (SCRIPT, False),
        (IFRAME, False),
        ({"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}, False),
    ])
    def test_classification(self, headers, expected):
        request = MagicMock()
        lowered = {k.lower(): v for k, v in headers.items()}
        request.headers.get = lambda name, default=None: lowered.get(name.lower(), default)
        assert is_document_navigation(request) is expected


class TestUnauthenticatedSubresources:
    def test_stylesheet_gets_401_not_a_redirect(self):
        resp = _app().get("/assets/index.css", headers=STYLESHEET)
        assert resp.status_code == 401
        assert resp.headers["cache-control"] == "no-store"
        assert "location" not in resp.headers

    def test_script_gets_401_not_a_redirect(self):
        resp = _app().get("/assets/index.css", headers=SCRIPT)
        assert resp.status_code == 401

    def test_page_navigation_is_still_redirected(self):
        resp = _app().get("/", headers=NAVIGATION)
        assert resp.status_code == 302
        assert resp.headers["location"] == "/auth"

    def test_client_without_fetch_metadata_is_still_redirected(self):
        resp = _app().get("/")
        assert resp.status_code == 302

    def test_oidc_mode_never_starts_a_login_from_a_stylesheet(self):
        """A sub-resource must not start a login: it would overwrite the
        state the page navigation's login stored, failing that login."""
        client = _app(oidc_enabled=True, header_auth_enabled=False)
        resp = client.get("/assets/index.css", headers=STYLESHEET)
        assert resp.status_code == 401
        nav = client.get("/", headers=NAVIGATION)
        assert nav.status_code == 302
        assert nav.headers["location"].startswith("/auth/oidc/login?next=")

    def test_proxy_secret_failure_on_subresource_is_401(self):
        client = _app(proxy_secret_enabled=True, proxy_secret="s3cret")
        resp = client.get(
            "/assets/index.css",
            headers={**STYLESHEET, "X-User-Email": "user@example.com"},
        )
        assert resp.status_code == 401
        assert resp.headers["cache-control"] == "no-store"
        nav = client.get("/", headers={**NAVIGATION, "X-User-Email": "user@example.com"})
        assert nav.status_code == 302

    def test_authenticated_subresource_is_served(self):
        resp = _app().get(
            "/assets/index.css", headers={**STYLESHEET, "X-User-Email": "user@example.com"}
        )
        assert resp.status_code == 200


class TestSessionProbe:
    def test_authenticated_probe_names_the_user(self):
        resp = _app().get("/api/auth/session", headers={"X-User-Email": "user@example.com"})
        assert resp.status_code == 200
        assert resp.json() == {"authenticated": True, "user": "user@example.com"}
        assert resp.headers["cache-control"] == "no-store"

    def test_unauthenticated_probe_is_401_never_a_redirect(self):
        # Even a navigation-shaped request: an /api/ path is never redirected.
        resp = _app().get("/api/auth/session", headers=NAVIGATION)
        assert resp.status_code == 401
        assert resp.headers["cache-control"] == "no-store"

    def test_auth_failures_are_tagged_in_the_log(self, caplog):
        with caplog.at_level(logging.WARNING, logger="atlas.core.middleware"):
            _app().get("/api/auth/session")
            _app().get("/assets/index.css", headers=STYLESHEET)
        tagged = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[AUTH]")]
        assert len(tagged) == 2

    def test_redirect_log_omits_the_query_string(self, caplog):
        with caplog.at_level(logging.WARNING, logger="atlas.core.middleware"):
            _app().get("/chat?token=s3cret&email=a@b.c", headers=NAVIGATION)
        messages = [r.getMessage() for r in caplog.records if "redirecting to" in r.getMessage()]
        assert messages
        assert all("s3cret" not in m and "a@b.c" not in m for m in messages)

    def test_request_path_cannot_forge_log_lines(self, caplog):
        # A percent-encoded newline in the path must not start a new, forged
        # [AUTH]/[CONN] line in the operator's log.
        forged = "/api/x%0A%5BCONN%5D%20WebSocket%20closed%20code=1000"
        with caplog.at_level(logging.WARNING, logger="atlas.core.middleware"):
            _app().get(forged)
            _app().get("/assets/a.css%0D%0A%5BAUTH%5D%20forged", headers=STYLESHEET)
            _app().get("/chat%0A%5BAUTH%5D%20forged", headers=NAVIGATION)
        messages = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[AUTH]")]
        assert len(messages) == 3
        for message in messages:
            assert "\n" not in message and "\r" not in message


USER = "owner@example.com"


@pytest.fixture
def ws_app():
    from main import app

    from atlas.application.chat.runs import reset_run_registry

    with patch("main.app_factory") as mock_factory:
        cfg = MagicMock()
        cfg.app_settings.test_user = None
        cfg.app_settings.debug_mode = False
        cfg.app_settings.auth_user_header = "X-User-Email"
        cfg.app_settings.auth_user_header_type = "header"
        cfg.app_settings.auth_aws_expected_alb_arn = ""
        cfg.app_settings.auth_aws_region = "us-east-1"
        cfg.app_settings.feature_proxy_secret_enabled = False
        cfg.app_settings.feature_oidc_auth_enabled = False
        cfg.app_settings.feature_header_auth_enabled = True
        cfg.app_settings.feature_websocket_origin_check_enabled = False
        cfg.app_settings.max_concurrent_runs_per_user = 3
        mock_factory.get_config_manager.return_value = cfg

        service = MagicMock()
        service.handle_chat_message = AsyncMock(return_value={})
        service.end_session = AsyncMock()
        service.session_repository.get = AsyncMock(return_value=None)
        mock_factory.create_chat_service.return_value = service
        reset_run_registry()
        yield app, service
        reset_run_registry()


class TestWebSocketLiveness:
    def test_ping_gets_pong_and_touches_nothing(self, ws_app):
        app, service = ws_app
        with TestClient(app).websocket_connect("/ws", headers={"X-User-Email": USER}) as ws:
            ws.send_json({"type": "connection_ping"})
            assert ws.receive_json() == {"type": "connection_pong"}
            # Still usable afterwards.
            ws.send_json({"type": "connection_ping"})
            assert ws.receive_json() == {"type": "connection_pong"}
        service.handle_chat_message.assert_not_called()

    def test_disconnect_is_logged_as_connectivity(self, ws_app, caplog):
        app, _ = ws_app
        with caplog.at_level(logging.INFO, logger="main"):
            with TestClient(app).websocket_connect("/ws", headers={"X-User-Email": USER}) as ws:
                ws.send_json({"type": "connection_ping"})
                ws.receive_json()
        messages = [r.getMessage() for r in caplog.records]
        assert any(m.startswith("[CONN] WebSocket closed") for m in messages)

    def test_unauthenticated_upgrade_is_logged_as_auth(self, ws_app, caplog):
        from starlette.websockets import WebSocketDisconnect

        app, _ = ws_app
        with caplog.at_level(logging.WARNING, logger="main"):
            with pytest.raises(WebSocketDisconnect):
                with TestClient(app).websocket_connect("/ws"):
                    pass
        messages = [r.getMessage() for r in caplog.records]
        assert any(m.startswith("[AUTH] WebSocket authentication failed") for m in messages)
