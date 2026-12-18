"""Health check routes for service monitoring and load balancing.

Provides simple health check endpoint for monitoring tools, orchestrators,
and load balancers to verify service availability.
"""

import asyncio
import logging
import subprocess
from datetime import datetime, timezone
from typing import Any, Dict

from fastapi import APIRouter

from atlas.version import VERSION

logger = logging.getLogger(__name__)


def _resolve_git_commit() -> str:
    """Read the short git commit hash.

    Checks GIT_COMMIT env var first (set during Docker build), then
    falls back to running git, then to 'unknown'.
    """
    import os

    from_env = os.environ.get("GIT_COMMIT", "").strip()
    if from_env:
        return from_env
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except (FileNotFoundError, PermissionError, subprocess.TimeoutExpired, OSError):
        pass
    return "unknown"


GIT_COMMIT = _resolve_git_commit()

router = APIRouter(prefix="/api", tags=["health"])

# Both dependency probes run concurrently within this budget, so a black-holed
# dependency keeps /api/health under the default kubelet probe timeout (1 s).
HEALTH_PROBE_BUDGET_SECONDS = 0.8


@router.get("/heartbeat")
async def heartbeat() -> Dict[str, str]:
    """Lightweight heartbeat endpoint for uptime monitoring.

    Returns a minimal response to confirm the service is reachable.
    Bypasses authentication but is rate-limited to prevent abuse.
    Intended for frequent polling by load balancers and health checkers.
    """
    return {"status": "ok"}


@router.get("/health")
async def health_check() -> Dict[str, Any]:
    """Health check endpoint for service monitoring.

    Returns basic service status information. This endpoint does not require
    authentication and is intended for use by load balancers, monitoring
    systems, and orchestration platforms.

    Returns:
        Dictionary containing:
        - status: Service health status ("healthy" or "degraded")
        - service: Service name
        - version: Service version
        - timestamp: Current UTC timestamp in ISO-8601 format
        - checks: Startup outcomes of optional features (issue #992), e.g.
          ``{"chat_history": "ok" | "failed" | "disabled", "user_data": ...}``
          (``user_data`` is the workspace / user-settings store, issue #1306), plus
          ``chat_history_db`` ("ok" | "unavailable"): a live probe of the
          database when either started (issue #1129)
        - session_store: Only with a shared session store (issue #1091):
          its backend, reachability and latency.

    "degraded" means an enabled feature failed to start (chat history, workspaces/settings) or a
    shared dependency is unreachable (session store). It still returns
    HTTP 200, matching the session-store convention: the replica answers,
    and a readiness probe that pulled every replica during a database
    outage would turn a degraded feature into a full outage. Error detail
    stays in the server logs; this endpoint is unauthenticated.
    """
    report: Dict[str, Any] = {
        "status": "healthy",
        "service": "atlas-ui-3-backend",
        "version": VERSION,
        "git_commit": GIT_COMMIT,
        "timestamp": datetime.now(timezone.utc).isoformat()
    }
    from atlas.infrastructure.app_factory import app_factory

    # Startup outcomes of optional features (issue #992). A feature that is
    # enabled but failed to initialize degrades the report without failing
    # the endpoint; the error detail stays in the startup logs and in
    # ``app_factory.startup_errors`` (server-side).
    outcomes = getattr(app_factory, "startup_outcomes", {})
    # ``user_data`` covers the workspace / user-settings store (issue #1306),
    # which can be up while chat history is off.
    report["checks"] = {
        "chat_history": outcomes.get("chat_history", "disabled"),
        "user_data": outcomes.get("user_data", "disabled"),
    }
    if "failed" in report["checks"].values():
        report["status"] = "degraded"

    # The startup outcome alone hid a database outage that began after boot
    # (issue #1129): probe the database now (bounded, single-flight), at the
    # same time as the session store so the two bounds do not add up.
    from atlas.infrastructure.dependency_probes import probe_chat_history_db

    async def _skip() -> None:
        return None

    has_redis = getattr(app_factory, "redis", None) is not None
    db, store = await asyncio.gather(
        probe_chat_history_db(app_factory, timeout=HEALTH_PROBE_BUDGET_SECONDS)
        if "ok" in (report["checks"]["chat_history"], report["checks"]["user_data"]) else _skip(),
        app_factory.session_store_health(timeout=HEALTH_PROBE_BUDGET_SECONDS) if has_redis else _skip(),
    )
    if db is not None and db["status"] != "disabled":
        report["checks"]["chat_history_db"] = db["status"]
        if db["status"] != "ok":
            report["status"] = "degraded"

    if store is not None:
        # This endpoint is unauthenticated: report reachability only. The
        # store's address, namespace and counters stay in the startup and
        # error logs, not in an anonymous response.
        report["session_store"] = {
            k: store[k] for k in ("backend", "status", "latency_ms") if k in store
        }
        if store.get("status") != "ok":
            report["status"] = "degraded"
    return report
