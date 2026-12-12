"""A2A streaming orchestration."""
from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Mapping
from typing import TYPE_CHECKING, Any, Optional

from atlas.routes.a2a_backend import Backend, _project, _read_run
from atlas.routes.a2a_protocol import SETTLED_RUN_STATES
from atlas.routes.a2a_rpc_errors import INVALID_PARAMS, UNSUPPORTED_OPERATION, RpcError
from atlas.routes.a2a_stream_events import _chunk_event, _context_for, _finish_events, _transition_events
from atlas.routes.a2a_task_admission import _admit
from atlas.routes.a2a_task_lifecycle import _authorized_run
from atlas.routes.a2a_tokens import TokenFeed

if TYPE_CHECKING:
    from atlas.routes.a2a_routes import Peer


async def _follow_run(backend: Backend, run: Mapping[str, Any], alias: Optional[str],
                      include: bool) -> AsyncIterator[Optional[dict]]:
    """Task snapshot, then updates until the run settles or the stream time limit passes.

    With a token source the reply arrives as ``artifactUpdate`` chunks while the
    run is still working (see ``_finish_events``); otherwise ATLAS exposes the
    reply only when the run completes, and it arrives as one artifact just before
    the closing status update. ``None`` is a keepalive tick.
    """
    yield {"task": _project(run, alias, include)}
    feed = None
    if include and backend.token_source is not None and run.get("status") not in SETTLED_RUN_STATES:
        candidate = TokenFeed()
        if candidate.attach(backend.token_source, run["run_id"]):
            feed = candidate
    context = _context_for(run, alias)
    try:
        seen = run.get("status")
        started = last_event = time.monotonic()
        next_poll = started + backend.poll_interval
        while run.get("status") not in SETTLED_RUN_STATES:
            now = time.monotonic()
            if now - started >= backend.stream_timeout:
                return
            wait = max(0.0, next_poll - now)
            if feed is not None:
                if await feed.wait(wait) and backend.chunk_interval:
                    await asyncio.sleep(backend.chunk_interval)  # let a burst coalesce
                chunk = feed.drain()
                if chunk is not None:
                    last_event = time.monotonic()
                    yield _chunk_event(run, context, chunk)
                if time.monotonic() < next_poll:
                    continue
            else:
                await asyncio.sleep(wait)
            next_poll = time.monotonic() + backend.poll_interval
            run = await _read_run(backend, run["run_id"])
            if run.get("status") != seen:
                seen = run.get("status")
                last_event = time.monotonic()
                if feed is not None and seen in SETTLED_RUN_STATES:
                    chunk = feed.drain()  # tokens that arrived while the status was read
                    if chunk is not None:
                        yield _chunk_event(run, context, chunk)
                    events = _finish_events(run, alias, include, feed)
                else:
                    events = _transition_events(run, alias, include)
                for event in events:
                    yield event
            elif time.monotonic() - last_event >= backend.keepalive_interval:
                last_event = time.monotonic()
                yield None
    finally:
        if feed is not None:
            feed.close()


async def _send_streaming(params: Any, peer: Peer, backend: Backend):
    admitted = await _admit(params, peer, backend)
    if admitted.snapshot is not None:
        run: Mapping[str, Any] = {"run_id": admitted.run_id, "conversation_id": "",
                                  **admitted.snapshot}
        run = {**run, "status": admitted.snapshot.get("status") or "queued"}
    else:
        run = await _read_run(backend, admitted.run_id)
    return _follow_run(backend, run, admitted.alias, admitted.include)


async def _subscribe(params: Any, peer: Peer, backend: Backend):
    if not isinstance(params, dict) or set(params) - {"id"}:
        raise RpcError(INVALID_PARAMS, "Invalid params")
    run, alias, include = await _authorized_run(peer, backend, params.get("id"))
    if run.get("status") in SETTLED_RUN_STATES:
        raise RpcError(UNSUPPORTED_OPERATION, "Task is not running; use GetTask")
    return _follow_run(backend, run, alias, include)
