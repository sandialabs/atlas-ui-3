"""FastAPI middleware for authentication and logging."""

import logging
from typing import Optional
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from atlas.core.agent_runs_paths import is_agent_runs_path
from atlas.core.auth import resolve_user_from_auth_header_async
from atlas.core.capabilities import verify_file_token
from atlas.core.log_sanitizer import sanitize_for_logging
from atlas.infrastructure.app_factory import app_factory

logger = logging.getLogger(__name__)


def is_document_navigation(request: Request) -> bool:
    """Whether the browser is loading a page, as opposed to a sub-resource.

    Only a top-level page load may be answered with a redirect to sign in.
    A stylesheet, script, image or ``fetch()`` that is redirected ends up at
    the identity provider, where the browser blocks it (the CSP violation
    reported in issue #1266) -- and with OIDC login enabled every such
    redirect also starts a login flow of its own, overwriting the state of
    the one the page navigation started, so that login then fails its state
    check. Those requests get a 401 instead; the page decides how to sign in.

    Decided from the Fetch Metadata headers every current browser sends. A
    client that sends none (an older browser, curl) keeps the redirect it
    always got.

    A frame load (``Sec-Fetch-Dest: iframe``/``frame``) is not a document
    navigation either, so an unauthenticated Atlas page embedded in an iframe
    gets a 401 rather than the sign-in redirect. Deliberate: identity
    providers generally refuse to be framed, and a login started in a frame
    would overwrite the state of one running in the top-level window. See
    "Embedding Atlas in an iframe" in docs/admin/authentication.md.
    """
    mode = request.headers.get("sec-fetch-mode")
    if mode is None:
        return True
    if mode != "navigate":
        return False
    return request.headers.get("sec-fetch-dest") in (None, "document")


def _without_query(url: str) -> str:
    """The URL for a log line, without its query string or fragment.

    A redirect target carries the original page URL (``next=...``), whose
    query may hold tokens or personal data that do not belong in a log.
    """
    return url.split("?", 1)[0].split("#", 1)[0]


# Seconds a client should wait before retrying while the shared OIDC session
# store is unreachable.
AUTH_STORE_RETRY_AFTER_SECONDS = 5


_AUTH_STORE_UNAVAILABLE_PAGE = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Temporarily unavailable</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="10"></head>
<body style="font-family: sans-serif; max-width: 36rem; margin: 4rem auto; padding: 0 1rem;">
<h1>Temporarily unavailable</h1>
<p>Atlas cannot check your sign-in right now. You are still signed in; this
page will retry on its own in a few seconds.</p>
<p><a href="">Retry now</a></p>
</body>
</html>
"""


def auth_store_unavailable_response(request: Optional[Request] = None) -> Response:
    """503 for a request whose OIDC session cannot be checked right now.

    Fail closed, but never as a 401 or a sign-in redirect: the session may be
    perfectly valid, and sending the browser to the identity provider on every
    store hiccup is the login loop issue #1292 describes. The cookie is left
    alone so the session works again as soon as the store answers. A page
    navigation gets a small self-contained page that retries itself (against
    Atlas, never the identity provider); everything else gets JSON.
    """
    headers = {
        "Cache-Control": "no-store",
        "Retry-After": str(AUTH_STORE_RETRY_AFTER_SECONDS),
    }
    if (
        request is not None
        and not request.url.path.startswith("/api/")
        and is_document_navigation(request)
    ):
        return HTMLResponse(_AUTH_STORE_UNAVAILABLE_PAGE, status_code=503, headers=headers)
    return JSONResponse(
        status_code=503,
        content={"detail": "Authentication service temporarily unavailable. Please retry shortly."},
        headers={
            "Cache-Control": "no-store",
            "Retry-After": str(AUTH_STORE_RETRY_AFTER_SECONDS),
        },
    )


def unauthorized_json(detail: str) -> JSONResponse:
    """A 401 that no cache may keep: a stale one would outlive a fresh login."""
    return JSONResponse(
        status_code=401,
        content={"detail": detail},
        headers={"Cache-Control": "no-store"},
    )


class AuthMiddleware(BaseHTTPMiddleware):
    """Middleware to handle authentication and logging."""

    def __init__(
        self,
        app,
        debug_mode: bool = False,
        auth_header_name: str = "X-User-Email",
        auth_header_type: str = "email-string",
        auth_aws_expected_alb_arn: str = "",
        auth_aws_region: str = "us-east-1",
        proxy_secret_enabled: bool = False,
        proxy_secret_header: str = "X-Proxy-Secret",
        proxy_secret: str = None,
        auth_redirect_url: str = "/auth",
        oidc_enabled: bool = False,
        oidc_login_url: str = "/auth/oidc/login",
        header_auth_enabled: bool = True,
    ):
        super().__init__(app)
        self.debug_mode = debug_mode
        self.auth_header_name = auth_header_name
        self.auth_header_type = auth_header_type
        self.auth_aws_expected_alb_arn = auth_aws_expected_alb_arn
        self.auth_aws_region = auth_aws_region
        self.proxy_secret_enabled = proxy_secret_enabled
        self.proxy_secret_header = proxy_secret_header
        self.proxy_secret = proxy_secret
        self.auth_redirect_url = auth_redirect_url
        self.oidc_enabled = oidc_enabled
        self.oidc_login_url = oidc_login_url
        self.header_auth_enabled = header_auth_enabled

    def _unauthenticated_redirect_url(self, request: Request) -> str:
        """Where to send an unauthenticated browser.

        With OIDC login enabled there is nothing upstream to hand the user to,
        so start the login flow rather than bouncing to the reverse proxy's
        auth endpoint. The requested path rides along as ``?next=`` so a deep
        link survives the round trip -- without it every login lands on ``/``,
        which silently breaks shared links to a workspace or conversation. The
        login route re-validates the value against its own allowlist, so
        nothing here is trusted downstream.
        """
        if not self.oidc_enabled:
            return self.auth_redirect_url
        target = request.url.path
        if request.url.query:
            target = f"{target}?{request.url.query}"
        return f"{self.oidc_login_url}?{urlencode({'next': target})}"

    async def _resolve_oidc_user(self, request: Request) -> Optional[str]:
        """Resolve identity from an established OIDC login session.

        Returns None whenever OIDC login is disabled, the session middleware is
        absent, or no live session backs the cookie. The caller then falls
        through to the header-based path -- unless header auth is disabled, in
        which case the request is unauthenticated.

        Raises ``OIDCSessionStoreUnavailable`` when the session store cannot
        answer; the cookie is then kept, because the session may well be
        valid -- only an authoritative "no such session" clears it.
        """
        if not self.oidc_enabled:
            return None
        from atlas.core.oidc.session import SESSION_COOKIE_KEY
        from atlas.core.oidc.session_refresh import get_refreshed_session

        try:
            session_id = request.session.get(SESSION_COOKIE_KEY)
        except (AssertionError, KeyError):
            # SessionMiddleware is not installed (or not outside this one).
            return None
        if not session_id:
            return None
        oidc_session = await get_refreshed_session(session_id)
        if oidc_session is None:
            # The shared store answered: the session ended (logout, expiry,
            # refused refresh) on whichever replica handled it.
            request.session.pop(SESSION_COOKIE_KEY, None)
        else:
            # Recorded on conversations this request saves (issue #1328).
            from atlas.core.user_identity import set_current_user_oid, user_oid_from_claims

            set_current_user_oid(user_oid_from_claims(oidc_session.id_token_claims))
        return oidc_session.user_id if oidc_session else None

    async def _resolve_user(self, header_value: Optional[str]) -> Optional[str]:
        """Resolve identity from the auth header, honouring the configured type.

        Async so JWT verification's blocking key fetch runs off the event
        loop -- dispatch is a coroutine, so a cache miss here would otherwise
        stall every concurrent request for up to the 5s HTTP timeout.
        """
        return await resolve_user_from_auth_header_async(
            header_value,
            header_type=self.auth_header_type,
            expected_alb_arn=self.auth_aws_expected_alb_arn,
            aws_region=self.auth_aws_region,
        )

    async def dispatch(self, request: Request, call_next) -> Response:
        # Log request
        logger.debug("Request: %s %s", request.method, request.url.path)

        # Skip auth for static files, health/heartbeat check, configured auth endpoint,
        # and Globus OAuth browser routes (login redirect and callback need to work pre-auth)
        if (request.url.path.startswith('/static') or
            request.url.path == '/api/health' or
            request.url.path == '/api/heartbeat' or
            request.url.path.startswith('/auth/globus/') or
            request.url.path.startswith('/auth/oidc/') or
            request.url.path == self.auth_redirect_url):
            return await call_next(request)

        # Agent-runs service API (#1105): authenticated exclusively by its own
        # bearer key, checked by the router's dependency on every route. It is
        # called by a trusted service, not a browser, so neither the identity
        # header nor the proxy secret nor an OIDC session applies -- and none
        # of them may stand in for the key.
        if is_agent_runs_path(request.url.path):
            return await call_next(request)

        # MCP file download path: authenticate exclusively via HMAC capability tokens.
        # This path bypasses both proxy secret and header-based auth because MCP servers
        # and other non-browser clients lack session cookies and nginx auth headers.
        # In nginx, /mcp/ paths skip auth_request entirely.
        if request.url.path.startswith('/mcp/files/download/'):
            token = request.query_params.get('token')
            if token:
                claims = verify_file_token(token)
                if claims:
                    user_email = claims.get('u')
                    if user_email:
                        logger.debug("MCP download authenticated via capability token for user: %s", user_email)
                        request.state.user_email = user_email
                        return await call_next(request)
                    else:
                        logger.warning("Valid MCP token but missing user email claim")
                else:
                    logger.warning("Invalid MCP capability token provided")
            else:
                logger.warning("MCP download path requires a capability token")
            return JSONResponse(
                status_code=401,
                content={"detail": "Unauthorized: valid capability token required"}
            )

        # An established OIDC login session authenticates the request on its
        # own, ahead of both the proxy-secret gate and the auth header. Atlas
        # terminated this login itself: the browser holds a signed cookie
        # carrying an opaque id that only resolves against Atlas's own
        # session store (in-process, or shared and encrypted in Redis), so
        # reaching the backend directly does not let anyone forge one. That
        # is strictly stronger than the header-spoofing protection the proxy
        # secret exists to provide, which is what makes it safe to run OIDC mode with no reverse proxy in front.
        from atlas.core.oidc.session_repository import OIDCSessionStoreUnavailable

        try:
            oidc_user = await self._resolve_oidc_user(request)
        except OIDCSessionStoreUnavailable:
            # Fail closed without ending the session: no identity is granted,
            # and no other credential stands in for the one that could not be
            # checked.
            logger.warning(
                "[AUTH] OIDC session store unavailable; refusing %s with 503",
                sanitize_for_logging(request.url.path),
            )
            return auth_store_unavailable_response(request)
        if oidc_user:
            request.state.user_email = oidc_user
            request.state.auth_source = "oidc"
            return await self._finish(request, call_next, oidc_user)

        # Validate proxy secret if enabled (skip in debug mode for local development).
        # The secret exists to make the identity header trustworthy; with
        # header auth disabled no header is trusted, so the gate has nothing
        # to protect and would only turn the OIDC login redirect (and signed
        # download links) into 503s on a deployment with no proxy in front.
        if self.proxy_secret_enabled and not self.debug_mode and self.header_auth_enabled:
            if not self.proxy_secret:
                # Fail closed: proxy secret is required but not configured
                logger.error("Proxy secret validation enabled but PROXY_SECRET is not set — rejecting request")
                if request.url.path.startswith('/api/'):
                    return JSONResponse(
                        status_code=503,
                        content={"detail": "Server misconfigured: proxy secret not set"}
                    )
                else:
                    return JSONResponse(
                        status_code=503,
                        content={"detail": "Server misconfigured"}
                    )

            proxy_secret_value = request.headers.get(self.proxy_secret_header)

            if not proxy_secret_value or proxy_secret_value != self.proxy_secret:
                logger.warning("[AUTH] Invalid or missing proxy secret for %s", sanitize_for_logging(request.url.path))
                # API endpoints and sub-resources get a 401; only a page
                # navigation is redirected to sign in.
                if request.url.path.startswith('/api/') or not is_document_navigation(request):
                    return unauthorized_json("Unauthorized: Invalid proxy secret")
                return RedirectResponse(
                    url=self._unauthenticated_redirect_url(request), status_code=302
                )

        # Check for capability token in /api/files/download/ (backward compatibility).
        # Browser requests normally authenticate via X-User-Email from nginx, but
        # tokens are still accepted on the /api/ path for legacy clients.
        # Note: Middleware only validates token authenticity (authentication).
        # The route handler validates that the token's file key matches the requested
        # file (authorization), keeping middleware focused on authentication.
        if request.url.path.startswith('/api/files/download/'):
            token = request.query_params.get('token')
            if token:
                claims = verify_file_token(token)
                if claims:
                    user_email = claims.get('u')
                    if user_email:
                        logger.debug("Authenticated via capability token for user: %s", user_email)
                        request.state.user_email = user_email
                        return await call_next(request)
                    else:
                        logger.warning("Valid token but missing user email claim")
                else:
                    logger.warning("Invalid capability token provided")

        # OIDC-only mode: with header auth disabled the OIDC session checked
        # above was the only credential. The identity header is never read --
        # not with a valid proxy secret, not in debug mode -- so asserting an
        # identity cannot stand in for a login.
        if not self.header_auth_enabled:
            return self._unauthenticated_response(request)

        # Check authentication via configured header (default: X-User-Email)
        user_email = None
        if self.debug_mode:
            # In debug mode, honor auth header if provided, otherwise use config test user
            x_auth_header = request.headers.get(self.auth_header_name)
            if x_auth_header:
                # Apply same authentication logic as production for testing
                user_email = await self._resolve_user(x_auth_header)
            else:
                # Get test user from config
                config_manager = app_factory.get_config_manager()
                user_email = config_manager.app_settings.test_user
            # logger.info(f"Debug mode: using user {user_email}")
        else:
            x_auth_header = request.headers.get(self.auth_header_name)

            # Extract the user's email, depending on the datatype of auth header
            user_email = await self._resolve_user(x_auth_header)

            if not user_email:
                return self._unauthenticated_response(request)

        # Add user to request state
        request.state.user_email = user_email
        return await self._finish(request, call_next, user_email)

    def _unauthenticated_response(self, request: Request) -> Response:
        """401 for API callers, a redirect to sign in for browser navigation."""
        # /mcp/ paths are handled above (token-only auth), but included here
        # defensively for any future /mcp/ endpoints that reach this point.
        # [AUTH] marks an authentication failure in the logs, so it is not
        # mistaken for a connectivity problem ([CONN]) -- issue #1266.
        if request.url.path.startswith('/api/') or request.url.path.startswith('/mcp/'):
            logger.warning("[AUTH] Missing authentication for API endpoint: %s", sanitize_for_logging(request.url.path))
            return unauthorized_json("Unauthorized")
        if not is_document_navigation(request):
            # A sub-resource is never sent to the identity provider (see
            # is_document_navigation); the page itself handles sign-in.
            logger.warning(
                "[AUTH] Missing authentication for sub-resource request: %s", sanitize_for_logging(request.url.path)
            )
            return unauthorized_json("Unauthorized")
        redirect_target = self._unauthenticated_redirect_url(request)
        if self.header_auth_enabled:
            logger.warning(
                "[AUTH] Missing %s, redirecting to %s",
                sanitize_for_logging(self.auth_header_name),
                sanitize_for_logging(_without_query(redirect_target)),
            )
        else:
            logger.warning("[AUTH] No OIDC login session, redirecting to %s", sanitize_for_logging(_without_query(redirect_target)))
        return RedirectResponse(url=redirect_target, status_code=302)

    async def _finish(self, request: Request, call_next, user_email: str) -> Response:
        """Shared tail of dispatch: side-effects that apply to any auth source."""
        # Capture the Wormhole subtoken (if present) so it can be forwarded to
        # Wormhole-enabled MCP servers. No-ops when the feature is disabled.
        try:
            from atlas.modules.mcp_tools.wormhole_token_store import capture_subtoken_from_headers
            capture_subtoken_from_headers(request.headers, user_email)
        except Exception:  # pragma: no cover - never block a request on this
            logger.debug("Failed to capture Wormhole subtoken from request headers", exc_info=True)

        return await call_next(request)
