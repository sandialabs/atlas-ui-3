"""Inbound A2A 1.0 (JSON-RPC binding) over the agent-runs machinery.

``GET /.well-known/agent-card.json`` serves the Agent Card and ``POST /a2a``
takes JSON-RPC 2.0 requests. Both are off (404) unless ``FEATURE_A2A_ENABLED``
and the agent-runs API ground (``FEATURE_AGENT_RUNS_API_ENABLED``, chat
history, agent mode) are on.

Each peer is provisioned by the operator in ``A2A_PEERS_FILE`` with its own
bearer token (stored only as a SHA-256 hash), and a fixed ATLAS user,
workspace and model. Nothing in a request -- message fields, metadata,
tenant -- can choose identity or scope. A peer reaches only tasks it created
here (or ids the operator granted it explicitly, status-only).

Implemented: SendMessage (new task, or follow-up through ``contextId``),
GetTask, CancelTask, ListTasks, SendStreamingMessage and SubscribeToTask (SSE), and
push-notification configs with delivery to operator-allowlisted callback hosts.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from atlas.core.agent_runs_paths import A2A_CARD_PATH, A2A_RPC_PATH
from atlas.routes import a2a_signing
from atlas.routes.a2a_backend import Backend
from atlas.routes.a2a_card import agent_card
from atlas.routes.a2a_dispatch import METHOD_ALIASES as METHOD_ALIASES
from atlas.routes.a2a_dispatch import canonical_method, dispatch
from atlas.routes.a2a_limits import RateLimiter
from atlas.routes.a2a_protocol import (
    DEFAULT_MAX_PART_BYTES,
    PROTOCOL_VERSION,
    version_supported,
)
from atlas.routes.a2a_protocol import (
    MAX_PROMPT_TEXT as MAX_PROMPT_TEXT,
)
from atlas.routes.a2a_push import PushPolicy, parse_allowed_hosts
from atlas.routes.a2a_rpc_errors import (
    PARSE_ERROR,
    RATE_LIMITED,
    VERSION_NOT_SUPPORTED,
    rpc_error,
)
from atlas.routes.a2a_store import A2AStore as A2AStore
from atlas.routes.a2a_store import get_store
from atlas.routes.a2a_stream_events import (
    StreamReply,
    sse_stream,
)
from atlas.routes.a2a_stream_events import (
    sse_frame as sse_frame,
)
from atlas.routes.a2a_task_admission import A2A_TASK_PREAMBLE as A2A_TASK_PREAMBLE

logger = logging.getLogger(__name__)

class _ReservedStreamResponse(StreamingResponse):
    """Release the admission slot even if ASGI disconnects before iteration."""

    def __init__(self, *args, release: Callable[[], None], **kwargs):
        super().__init__(*args, **kwargs)
        self._release = release

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._release()


MAX_BODY_BYTES = 256 * 1024
_HEX64 = re.compile(r"^[0-9a-f]{64}$")

LAUNCH_METHODS = frozenset({"SendMessage", "SendStreamingMessage"})

# ---------------------------------------------------------------------------
# Peers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Peer:
    """Operator-provisioned peer: one credential, one fixed ATLAS scope."""

    name: str
    token_sha256: bytes
    task_ids: frozenset[str] = frozenset()
    user: str = ""
    workspace: str = ""
    model: str = ""
    compliance_level: Optional[str] = None
    allow_approval_pause: bool = False
    rate_limit_per_minute: Optional[int] = None
    max_streams: Optional[int] = None

    @property
    def can_launch(self) -> bool:
        return bool(self.user and self.workspace and self.model)


def authenticate(authorization: str, peers: tuple[Peer, ...]) -> Peer | None:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not 32 <= len(token) <= 512:
        return None
    if not token.isascii() or any(c.isspace() for c in token):
        return None
    digest = hashlib.sha256(token.encode("ascii")).digest()
    matches = [peer for peer in peers if hmac.compare_digest(peer.token_sha256, digest)]
    return matches[0] if len(matches) == 1 else None


def parse_peers(document: Any) -> tuple[Peer, ...]:
    """Validate ``{"peers": [...]}``; any defect rejects the whole file."""
    if not isinstance(document, dict) or not isinstance(document.get("peers"), list):
        raise ValueError("Expected an object with a 'peers' list")
    peers, names, digests = [], set(), set()
    allowed = {"name", "token_sha256", "task_ids", "user", "workspace", "model",
               "compliance_level", "allow_approval_pause", "rate_limit_per_minute",
               "max_streams"}
    for entry in document["peers"]:
        if not isinstance(entry, dict) or set(entry) - allowed:
            raise ValueError("Invalid peer entry")
        name = entry.get("name")
        digest = str(entry.get("token_sha256", "")).lower()
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name):
            raise ValueError("Invalid peer name")
        if not _HEX64.match(digest):
            raise ValueError(f"Peer {name}: token_sha256 must be 64 hex characters")
        if name in names or digest in digests:
            raise ValueError("Peer names and tokens must be unique")
        task_ids = entry.get("task_ids") or []
        if not isinstance(task_ids, list) or not all(isinstance(t, str) and t for t in task_ids):
            raise ValueError(f"Peer {name}: task_ids must be a list of ids")
        scope = [entry.get(k) or "" for k in ("user", "workspace", "model")]
        if any(not isinstance(v, str) for v in scope) or (any(scope) and not all(scope)):
            raise ValueError(f"Peer {name}: user, workspace and model are set together")
        level = entry.get("compliance_level")
        if level is not None and not isinstance(level, str):
            raise ValueError(f"Peer {name}: invalid compliance_level")
        limits = {}
        for key in ("rate_limit_per_minute", "max_streams"):
            value = entry.get(key)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"Peer {name}: {key} must be a non-negative integer")
            limits[key] = value
        names.add(name)
        digests.add(digest)
        peers.append(Peer(
            name=name, token_sha256=bytes.fromhex(digest), task_ids=frozenset(task_ids),
            user=scope[0], workspace=scope[1], model=scope[2], compliance_level=level,
            allow_approval_pause=bool(entry.get("allow_approval_pause", False)),
            **limits,
        ))
    return tuple(peers)


_peer_cache: dict[str, tuple[float, tuple[Peer, ...]]] = {}


def load_peers(path: Optional[str]) -> tuple[Peer, ...]:
    """Peers from the configured file, reloaded when it changes."""
    if not path:
        raise ValueError("A2A_PEERS_FILE is not set")
    mtime = os.stat(path).st_mtime
    cached = _peer_cache.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    with open(path, encoding="utf-8") as handle:
        peers = parse_peers(json.load(handle))
    _peer_cache[path] = (mtime, peers)
    return peers


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def get_factory() -> Any:
    from atlas.routes.agent_run_routes import get_factory as runs_factory

    return runs_factory()


def a2a_enabled(settings: Any) -> bool:
    from atlas.application.chat.runs.external_runs import agent_runs_api_enabled

    return bool(getattr(settings, "feature_a2a_enabled", False)) and agent_runs_api_enabled(settings)


def _settings(factory: Any) -> Any:
    return getattr(factory.get_config_manager(), "app_settings", None)


def _limit(peer_value: Optional[int], default: int) -> int:
    return default if peer_value is None else peer_value


def _rate_limited(wait: int, request_id: Any = None, message: str = "Rate limit exceeded"):
    body = rpc_error(request_id if type(request_id) in (str, int) else None, RATE_LIMITED, message,
                     {"retryAfterSeconds": wait})
    return _json(429, body, {"Retry-After": str(wait)})


def _json(status: int, body: dict, headers: Optional[dict] = None) -> JSONResponse:
    return JSONResponse(status_code=status, content=body, headers=headers)


def _not_found() -> JSONResponse:
    return _json(404, {"detail": "Not Found"})


_LIMITER = RateLimiter()


def registry_token_source(run_id: str, listener: Callable[[str, bool, bool], None]):
    """(open token segment, unsubscribe) for a live run on this replica, else None."""
    from atlas.application.chat.runs.registry import get_run_registry

    registry = get_run_registry()
    record = registry.get(run_id)
    if record is None or record.is_terminal:
        return None
    return record.stream.text(), registry.add_token_listener(run_id, listener)


def default_backend(factory: Any, settings: Any) -> Backend:
    from atlas.application.chat.runs.commands import cancel_api_run_addressed
    from atlas.application.chat.runs.external_runs import (
        follow_up_api_run,
        get_api_run_anywhere,
        launch_api_run,
    )

    async def launch(**kwargs):
        return await launch_api_run(factory, **kwargs)

    async def follow_up(run_id, **kwargs):
        return await follow_up_api_run(factory, run_id, **kwargs)

    timeout = float(getattr(settings, "a2a_blocking_timeout_seconds", 60) or 0)
    return Backend(
        get_run=get_api_run_anywhere, launch=launch, follow_up=follow_up,
        cancel=cancel_api_run_addressed,
        store=get_store(getattr(settings, "a2a_state_file", None) or None),
        blocking_timeout=max(0.0, min(timeout, 600.0)),
        limiter=_LIMITER,
        rate_limit_per_minute=int(getattr(settings, "a2a_rate_limit_per_minute", 120) or 0),
        launch_limit_per_minute=int(getattr(settings, "a2a_launch_limit_per_minute", 20) or 0),
        max_streams=int(getattr(settings, "a2a_max_streams_per_peer", 4) or 0),
        stream_timeout=max(1.0, min(float(getattr(settings, "a2a_stream_max_seconds", 600) or 600),
                                    3600.0)),
        token_source=registry_token_source if getattr(settings, "a2a_stream_tokens", True) else None,
        push=PushPolicy(allowed_hosts=parse_allowed_hosts(
            getattr(settings, "a2a_push_allowed_hosts", None))),
        max_part_bytes=int(getattr(settings, "a2a_max_part_bytes", DEFAULT_MAX_PART_BYTES)
                           or DEFAULT_MAX_PART_BYTES),
    )


def get_backend_builder() -> Callable[[Any, Any], Backend]:
    """A dependency so tests can substitute the agent-runs operations."""
    return default_backend


router = APIRouter(tags=["a2a"])


@router.get(A2A_CARD_PATH, include_in_schema=False)
async def get_agent_card(factory: Any = Depends(get_factory)):
    settings = _settings(factory)
    if not a2a_enabled(settings):
        return _not_found()
    from atlas.version import VERSION

    try:
        card = agent_card(
            getattr(settings, "a2a_public_url", None) or "", VERSION,
            allow_http=bool(getattr(settings, "a2a_allow_http_url", False)),
            push=bool(parse_allowed_hosts(getattr(settings, "a2a_push_allowed_hosts", None))))
    except ValueError:
        logger.error("A2A is enabled but A2A_PUBLIC_URL is missing or not allowed")
        return _json(503, {"detail": "A2A is not configured"})
    key_file = getattr(settings, "a2a_card_signing_key_file", None)
    if key_file:
        try:
            card = a2a_signing.load_signer(key_file).sign(card)
        except (OSError, ValueError, TypeError):
            logger.error("A2A card signing is configured but the key is not usable")
            return _json(503, {"detail": "A2A is not configured"})
    return JSONResponse(card, media_type="application/a2a+json")


@router.post(A2A_RPC_PATH, include_in_schema=False)
async def a2a_rpc(
    request: Request,
    factory: Any = Depends(get_factory),
    build_backend: Callable[[Any, Any], Backend] = Depends(get_backend_builder),
):
    settings = _settings(factory)
    if not a2a_enabled(settings):
        return _not_found()
    try:
        peers = load_peers(getattr(settings, "a2a_peers_file", None))
    except (OSError, ValueError) as exc:
        logger.error("A2A peers are not usable: %s", type(exc).__name__)
        return _json(503, {"detail": "A2A is not configured"})
    peer = authenticate(request.headers.get("authorization", ""), peers)
    if peer is None:
        logger.warning("A2A request with a missing or invalid peer token")
        return _json(401, {"detail": "A valid bearer token is required."},
                     {"WWW-Authenticate": "Bearer"})
    backend = build_backend(factory, settings)
    wait = backend.limiter.check(
        peer.name, "all", _limit(peer.rate_limit_per_minute, backend.rate_limit_per_minute))
    if wait:
        return _rate_limited(wait)
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            length = int(declared)
        except ValueError:
            return _json(400, {"detail": "Invalid Content-Length"})
        if length < 0:
            return _json(400, {"detail": "Invalid Content-Length"})
        if length > MAX_BODY_BYTES:
            return _json(413, {"detail": "Request too large"})
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            return _json(413, {"detail": "Request too large"})
        body.extend(chunk)
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return _json(200, rpc_error(None, PARSE_ERROR, "Parse error"))
    version = request.headers.get("a2a-version") or request.query_params.get("A2A-Version")
    if not version_supported(version):
        request_id = payload.get("id") if isinstance(payload, dict) else None
        return _json(200, rpc_error(request_id, VERSION_NOT_SUPPORTED,
                                    "Only A2A protocol version 1.0 is supported",
                                    {"supported": [PROTOCOL_VERSION]}))
    if isinstance(payload, dict) and canonical_method(payload.get("method")) in LAUNCH_METHODS:
        wait = backend.limiter.check(peer.name, "launch", backend.launch_limit_per_minute)
        if wait:
            return _rate_limited(wait, payload.get("id"))
    method = canonical_method(payload.get("method")) if isinstance(payload, dict) else None
    reserved = method in ("SendStreamingMessage", "SubscribeToTask")
    if reserved:
        cap = _limit(peer.max_streams, backend.max_streams)
        if cap and backend.limiter.streams_open(peer.name) >= cap:
            return _rate_limited(5, payload.get("id"), "Too many open streams")
        backend.limiter.stream_opened(peer.name)
    transferred = False
    try:
        reply = await dispatch(payload, peer, backend)
        if isinstance(reply, StreamReply):
            response = _ReservedStreamResponse(
                sse_stream(reply), release=lambda: backend.limiter.stream_closed(peer.name),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
            transferred = True
            return response
        return JSONResponse(reply, media_type="application/a2a+json")
    finally:
        if reserved and not transferred:
            backend.limiter.stream_closed(peer.name)
