"""OIDC login routes: Atlas as an OAuth relying party.

Browser-facing:
- ``GET /auth/oidc/login``    start the Authorization Code + PKCE flow
- ``GET /auth/oidc/callback`` complete it and establish an Atlas session
- ``GET /auth/oidc/logout``   drop the session (and optionally the IdP session)

JSON API:
- ``GET /api/auth/oidc/status``  whether OIDC login is enabled/active
- ``DELETE /api/auth/oidc/delegated-tokens``  drop cached delegated credentials

Token material never reaches the browser: the cookie holds an opaque session
id and everything else lives in the server-side session store -- in-process
on one replica, or shared (encrypted) through Redis so that any replica can
serve the callback, later requests and logout (issue #1292).
"""

import logging
import re
import time
from typing import Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from atlas.core.log_sanitizer import get_current_user
from atlas.core.oidc.client_authentication import (
    ClientAuthenticationError,
    build_client_credentials_from_settings,
)
from atlas.core.oidc.discovery import OIDCDiscoveryError, get_provider_metadata
from atlas.core.oidc.mcp_delegation import (
    end_session_and_revoke,
    revoke_delegated_credentials,
)
from atlas.core.oidc.oidc_client import (
    OIDCFlowError,
    build_authorize_url,
    exchange_code_for_tokens,
    extract_user_identifier,
    generate_nonce,
    generate_pkce_pair,
    generate_state,
    normalize_scopes,
    validate_id_token,
)
from atlas.core.oidc.session import SESSION_COOKIE_KEY
from atlas.core.oidc.session_refresh import forget_refresh_state
from atlas.core.oidc.session_repository import (
    OIDCSessionStoreUnavailable,
    get_session_repository,
)
from atlas.infrastructure.app_factory import app_factory
from atlas.routes.oidc_login_guard import (
    clear_login_attempts,
    login_loop_detected,
    login_loop_response,
)

logger = logging.getLogger(__name__)

browser_router = APIRouter(prefix="/auth/oidc", tags=["oidc-auth"])
api_router = APIRouter(prefix="/api/auth/oidc", tags=["oidc-auth"])

# Session keys holding the in-flight authorization request.
_STATE_KEY = "oidc_state"
_VERIFIER_KEY = "oidc_code_verifier"
_NONCE_KEY = "oidc_nonce"
_RETURN_TO_KEY = "oidc_return_to"

# Error names echoed to the SPA as a query parameter. Written as a map from a
# constant to itself and read with ``.get``, so the value that reaches the log
# and the redirect is always one of these literals -- an IdP-supplied (or
# attacker-crafted) string is never reflected, only used as a lookup key.
_ALLOWED_IDP_ERROR_NAMES = {
    name: name
    for name in (
        "access_denied", "invalid_request", "unauthorized_client",
        "unsupported_response_type", "invalid_scope", "server_error",
        "temporarily_unavailable", "consent_required", "login_required",
        "interaction_required", "invalid_client",
    )
}


def _oidc_settings():
    """Return app settings, refusing the request when OIDC login is off."""
    settings = app_factory.get_config_manager().app_settings
    if not settings.feature_oidc_auth_enabled:
        raise HTTPException(status_code=404, detail="OIDC auth is not enabled")
    if not settings.oidc_issuer or not settings.oidc_client_id:
        raise HTTPException(
            status_code=500,
            detail="OIDC is not configured (missing OIDC_ISSUER or OIDC_CLIENT_ID)",
        )
    return settings


def _oidc_enabled() -> bool:
    return bool(app_factory.get_config_manager().app_settings.feature_oidc_auth_enabled)


def _redirect_uri(request: Request, settings) -> str:
    return settings.oidc_redirect_uri or str(request.url_for("oidc_callback"))


# A same-site destination: one leading slash, then only characters that cannot
# turn the value into another origin. Matched in full, so a backslash (which
# some browsers normalise to "/"), a scheme, or an authority all fail.
_SAFE_RETURN_TO = re.compile(r"/(?!/)[A-Za-z0-9._~!$&'()*+,;=:@/?%#-]{0,512}")


def _safe_return_to(raw: Optional[str]) -> str:
    """Constrain the post-login destination to a same-site absolute path.

    Without this the ``next`` parameter is an open redirect: an attacker-chosen
    absolute URL would be handed straight to ``RedirectResponse`` after a
    successful login. The allowlist is positive rather than a list of rejected
    prefixes -- ``//evil.example`` is protocol-relative, ``/\\evil.example``
    is normalised to one by some browsers, and enumerating those escapes is how
    open-redirect filters are usually defeated.
    """
    if not raw:
        return "/"
    return raw if _SAFE_RETURN_TO.fullmatch(raw) else "/"


def _error_redirect(code: str) -> RedirectResponse:
    return RedirectResponse(f"/?oidc_error={code}", status_code=302)


@browser_router.get("/login")
async def oidc_login(request: Request, next: Optional[str] = None, retry: Optional[str] = None):
    """Start the Authorization Code flow with PKCE."""
    settings = _oidc_settings()

    # Several sign-ins in a row that never completed means something keeps
    # failing after the IdP; stop bouncing the browser and let the user retry.
    if login_loop_detected(request.session, retry=retry == "1"):
        logger.warning("[AUTH] Repeated OIDC sign-ins did not complete; pausing the redirect loop")
        return login_loop_response(_safe_return_to(next))

    try:
        metadata = await get_provider_metadata(settings.oidc_issuer)
    except OIDCDiscoveryError as exc:
        logger.error("OIDC discovery failed: %s", exc)
        return _error_redirect("discovery_failed")

    if not metadata.supports_pkce_s256():
        logger.error("OIDC provider does not advertise S256 PKCE support")
        return _error_redirect("pkce_unsupported")

    verifier, challenge = generate_pkce_pair()
    state = generate_state()
    nonce = generate_nonce()

    request.session[_STATE_KEY] = state
    request.session[_VERIFIER_KEY] = verifier
    request.session[_NONCE_KEY] = nonce
    request.session[_RETURN_TO_KEY] = _safe_return_to(next)

    authorize_url = build_authorize_url(
        authorization_endpoint=metadata.authorization_endpoint,
        client_id=settings.oidc_client_id,
        redirect_uri=_redirect_uri(request, settings),
        scope=normalize_scopes(settings.oidc_scopes),
        state=state,
        code_challenge=challenge,
        nonce=nonce,
    )
    logger.info("Starting OIDC login flow")
    return RedirectResponse(authorize_url, status_code=302)


@browser_router.get("/callback", name="oidc_callback")
async def oidc_callback(
    request: Request,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
):
    """Complete the flow: verify state, exchange the code, establish a session."""
    if not _oidc_enabled():
        return _error_redirect("auth_disabled")

    if error:
        # Neither this local nor the table it reads may carry "auth", "code",
        # or "token" in its name: CodeQL's clear-text-logging heuristic
        # classifies such identifiers as credentials and flags the log line,
        # even though these are public OAuth error names.
        error_name = _ALLOWED_IDP_ERROR_NAMES.get(error, "unknown_error")
        logger.warning("OIDC authorization error: %s", error_name)
        return _error_redirect(error_name)

    if not code or not state:
        logger.warning("OIDC callback missing code or state")
        return _error_redirect("missing_params")

    expected_state = request.session.get(_STATE_KEY)
    verifier = request.session.get(_VERIFIER_KEY)
    nonce = request.session.get(_NONCE_KEY)
    return_to = _safe_return_to(request.session.get(_RETURN_TO_KEY))

    # Single-use: clear the in-flight request before doing any work, so a
    # replayed callback cannot reuse the same state/verifier pair.
    for key in (_STATE_KEY, _VERIFIER_KEY, _NONCE_KEY, _RETURN_TO_KEY):
        request.session.pop(key, None)

    if not expected_state or state != expected_state:
        logger.warning("OIDC callback state mismatch (potential CSRF)")
        return _error_redirect("invalid_state")
    if not verifier:
        logger.warning("OIDC callback has no stored PKCE verifier")
        return _error_redirect("invalid_state")

    settings = _oidc_settings()
    try:
        metadata = await get_provider_metadata(settings.oidc_issuer)
        credentials = build_client_credentials_from_settings(settings, metadata.token_endpoint)
        token_response = await exchange_code_for_tokens(
            token_endpoint=metadata.token_endpoint,
            code=code,
            redirect_uri=_redirect_uri(request, settings),
            code_verifier=verifier,
            credentials=credentials,
        )
        claims = await validate_id_token(
            token_response.get("id_token", ""),
            jwks_uri=metadata.jwks_uri,
            issuer=metadata.issuer,
            audience=settings.oidc_client_id,
            nonce=nonce,
        )
    except (OIDCDiscoveryError, ClientAuthenticationError) as exc:
        logger.error("OIDC configuration problem during callback: %s", exc)
        return _error_redirect("misconfigured")
    except OIDCFlowError as exc:
        logger.error("OIDC token exchange or validation failed: %s", exc)
        return _error_redirect("token_exchange_failed")

    user_id = extract_user_identifier(claims, settings.oidc_username_claim)
    if not user_id:
        logger.error("OIDC ID token carried no usable identity claim")
        return _error_redirect("no_user_identity")

    expires_in = token_response.get("expires_in")
    access_token_expires_at = (
        time.time() + float(expires_in)
        if isinstance(expires_in, (int, float)) and expires_in > 0
        else None
    )

    try:
        oidc_session = await get_session_repository().create(
            user_id=user_id,
            subject=claims.get("sub"),
            id_token_claims=claims,
            access_token=token_response.get("access_token"),
            refresh_token=token_response.get("refresh_token"),
            access_token_expires_at=access_token_expires_at,
            scope=str(token_response.get("scope") or ""),
            max_age_seconds=settings.oidc_session_max_age_seconds,
        )
    except OIDCSessionStoreUnavailable:
        logger.error("OIDC login could not be saved: the session store is unavailable")
        return _error_redirect("session_store_unavailable")
    request.session[SESSION_COOKIE_KEY] = oidc_session.session_id
    clear_login_attempts(request.session)

    logger.info("OIDC login completed and session established")
    return RedirectResponse(return_to, status_code=302)


def _logout_unavailable_response() -> HTMLResponse:
    """A self-contained page: sign-out did not complete and can be retried."""
    body = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Sign-out not completed</title>
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="font-family: sans-serif; max-width: 36rem; margin: 4rem auto; padding: 0 1rem;">
<h1>Sign-out not completed</h1>
<p>The sign-in service is temporarily unavailable, so your session could not be
ended. You are still signed in. Please try again in a moment.</p>
<p><a href="/auth/oidc/logout">Try signing out again</a></p>
</body>
</html>
"""
    return HTMLResponse(
        body, status_code=503, headers={"Cache-Control": "no-store", "Retry-After": "5"}
    )


def _logout_confirm_response() -> HTMLResponse:
    """Asks the user to confirm a logout that did not come from Atlas itself."""
    body = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Sign out?</title>
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="font-family: sans-serif; max-width: 36rem; margin: 4rem auto; padding: 0 1rem;">
<h1>Sign out?</h1>
<p>Another site sent you here. You are still signed in.</p>
<p><a href="/auth/oidc/logout">Sign out</a> &middot; <a href="/">Return to Atlas</a></p>
</body>
</html>
"""
    return HTMLResponse(body, status_code=403, headers={"Cache-Control": "no-store"})


@browser_router.get("/logout")
async def oidc_logout(request: Request):
    """Drop the Atlas session and, when supported, the IdP session too."""
    if not _oidc_enabled():
        return RedirectResponse("/?oidc_auth=logged_out", status_code=302)

    # Logout is a GET (the SPA links to it). A cross-site request -- another
    # site's link, image or form -- must not sign the user out and revoke
    # their delegated credentials on every replica.
    if request.headers.get("sec-fetch-site") == "cross-site":
        logger.warning("[AUTH] Refused a cross-site OIDC logout request")
        return _logout_confirm_response()

    repo = get_session_repository()
    session_id = request.session.get(SESSION_COOKIE_KEY)
    try:
        existing = await repo.get(session_id)
        if existing:
            # Reaches the delegation cache, the encrypted token store, and any
            # MCP client already built around a delegated credential -- on
            # this replica now, and on every other one through the shared
            # revocation generation, which is replaced in the same atomic step
            # that deletes the session.
            await end_session_and_revoke(session_id, existing.user_id)
        else:
            await repo.remove(session_id)
    except OIDCSessionStoreUnavailable:
        # Not signed out anywhere yet: keep the cookie so the user can retry,
        # rather than report a logout that other replicas never saw.
        logger.error("[AUTH] OIDC logout could not complete: the session store is unavailable")
        return _logout_unavailable_response()
    request.session.pop(SESSION_COOKIE_KEY, None)
    forget_refresh_state(session_id)

    settings = app_factory.get_config_manager().app_settings
    if settings.oidc_issuer:
        try:
            metadata = await get_provider_metadata(settings.oidc_issuer)
        except OIDCDiscoveryError as exc:
            # The local session is already gone; only the IdP sign-out is
            # skipped, so the user may still have a session at the provider.
            logger.warning(
                "OIDC logout: provider discovery failed, skipping IdP sign-out: %s", exc
            )
            metadata = None
        if metadata and metadata.end_session_endpoint:
            params = {"client_id": settings.oidc_client_id or ""}
            if settings.oidc_post_logout_redirect_uri:
                params["post_logout_redirect_uri"] = settings.oidc_post_logout_redirect_uri
            separator = "&" if "?" in metadata.end_session_endpoint else "?"
            logger.info("OIDC logout: redirecting to the provider end-session endpoint")
            return RedirectResponse(
                f"{metadata.end_session_endpoint}{separator}{urlencode(params)}",
                status_code=302,
            )

    logger.info("OIDC logout completed")
    return RedirectResponse("/?oidc_auth=logged_out", status_code=302)


@api_router.get("/status")
async def oidc_status(request: Request):
    """Report whether OIDC login is enabled and whether this browser is logged in."""
    settings = app_factory.get_config_manager().app_settings
    if not settings.feature_oidc_auth_enabled:
        return {"enabled": False, "authenticated": False, "session": None}

    session_id = None
    try:
        session_id = request.session.get(SESSION_COOKIE_KEY)
    except (AssertionError, KeyError):  # pragma: no cover - session middleware absent
        session_id = None

    try:
        oidc_session = await get_session_repository().get(session_id)
    except OIDCSessionStoreUnavailable:
        raise HTTPException(
            status_code=503,
            detail="Authentication service temporarily unavailable",
            headers={"Retry-After": "5", "Cache-Control": "no-store"},
        )
    return {
        "enabled": True,
        "authenticated": oidc_session is not None,
        "delegation_enabled": bool(settings.feature_oidc_delegation_enabled),
        "delegation_provider": (
            settings.oidc_delegation_provider
            if settings.feature_oidc_delegation_enabled
            else None
        ),
        "session": oidc_session.to_public_dict() if oidc_session else None,
    }


@api_router.delete("/delegated-tokens")
async def drop_delegated_tokens(current_user: str = Depends(get_current_user)):
    """Discard every cached delegated credential for the current user."""
    try:
        removed = await revoke_delegated_credentials(current_user)
    except OIDCSessionStoreUnavailable:
        raise HTTPException(
            status_code=503,
            detail="Delegated tokens were removed here but other servers could not be"
                   " notified; please retry.",
            headers={"Retry-After": "5", "Cache-Control": "no-store"},
        )
    return {"removed_count": removed, "message": f"Removed {removed} delegated tokens"}
