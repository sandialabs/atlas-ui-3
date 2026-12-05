"""Session probe the browser uses to tell an expired login from an outage.

``GET /api/auth/session`` sits behind ``AuthMiddleware`` like every other
``/api/`` route, so it answers 200 only for an authenticated caller and 401
otherwise. It does no other work -- no LLM, MCP, RAG or gateway lookups -- so
the frontend can call it after a socket drop, when a dormant tab wakes up, or
after any API 401 without adding load or depending on anything but the
identity check itself (issue #1266).

It reads no per-replica state: the identity comes from the request (the
trusted header, or the OIDC session resolved by the middleware), so the answer
is the same whichever replica the load balancer picks.
"""

import logging

from fastapi import APIRouter, Depends, Response

from atlas.core.log_sanitizer import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.get("/session")
async def session_status(
    response: Response,
    current_user: str = Depends(get_current_user),
) -> dict:
    """Confirm the caller is authenticated and name the identity.

    The answer must never be served from a cache: a stale 200 would hide an
    expired login, and a stale 401 would send a signed-in user back to the
    identity provider.
    """
    response.headers["Cache-Control"] = "no-store"
    return {"authenticated": True, "user": current_user}
