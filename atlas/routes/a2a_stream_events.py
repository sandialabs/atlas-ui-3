"""A2A streaming event projection and SSE encoding."""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Optional

from atlas.routes.a2a_protocol import SETTLED_RUN_STATES, project_artifact, project_status, reply_artifact_id
from atlas.routes.a2a_rpc_errors import INTERNAL, RpcError, rpc_error
from atlas.routes.a2a_tokens import TokenFeed

logger = logging.getLogger(__name__)


@dataclass
class StreamReply:
    """A validated streaming request: the HTTP layer turns events into SSE frames."""

    request_id: Any
    events: AsyncIterator[Optional[dict]]
    keepalive: bool = True


def _context_for(run: Mapping[str, Any], alias: Optional[str]) -> str:
    return alias if alias is not None else str(run.get("conversation_id") or "")


def _transition_events(run: Mapping[str, Any], alias: Optional[str], include: bool) -> list[dict]:
    """Events for a state change: the final artifact (if any), then the status update."""
    context = _context_for(run, alias)
    events: list[dict] = []
    try:
        if run.get("status") in SETTLED_RUN_STATES and include:
            artifact = project_artifact({k: run.get(k) for k in (
                "run_id", "status", "result", "result_status")})
            if artifact is not None:
                events.append({"artifactUpdate": {
                    "taskId": run["run_id"], "contextId": context,
                    "artifact": artifact, "lastChunk": True}})
        events.append({"statusUpdate": {
            "taskId": run["run_id"], "contextId": context,
            "status": project_status(run, context_id=context, include_result=include)}})
    except (KeyError, ValueError, TypeError, OverflowError, OSError) as exc:
        raise RpcError(INTERNAL, "Internal error") from exc
    return events


def _chunk_event(run: Mapping[str, Any], context: str, chunk: Any) -> dict:
    artifact: dict[str, Any] = {"artifactId": reply_artifact_id(run["run_id"]),
                                "parts": [{"text": chunk.text}]}
    if not chunk.append:
        artifact["name"] = "Final reply"
    return {"artifactUpdate": {"taskId": run["run_id"], "contextId": context,
                               "artifact": artifact, "append": chunk.append,
                               "lastChunk": False}}


def _finish_events(run: Mapping[str, Any], alias: Optional[str], include: bool,
                   feed: Optional[TokenFeed]) -> list[dict]:
    """The closing events of a stream whose artifact was sent as token chunks.

    The artifact the client holds is the sum of the chunks. When that equals the
    completed answer, a ``lastChunk`` marker with no text closes it; when it does
    not (a segment that never streamed, a dropped token, a truncated or edited
    result), the full answer follows as a non-append artifact so the client ends
    with exactly the completed answer. A run that did not complete closes its
    artifact as partial.
    """
    events = _transition_events(run, alias, include)
    if feed is None or not feed.sent_any:
        return events
    context = _context_for(run, alias)
    base = {"taskId": run["run_id"], "contextId": context}
    final = events[0].get("artifactUpdate") if len(events) > 1 else None
    if final is not None:
        answer = final["artifact"]["parts"][0]["text"]
        if feed.matches(answer):
            closing = {**base, "artifact": {"artifactId": final["artifact"]["artifactId"],
                                            "parts": [{"text": ""}]},
                       "append": True, "lastChunk": True}
            return [{"artifactUpdate": closing}, events[-1]]
        return events
    closing = {**base, "artifact": {"artifactId": reply_artifact_id(run["run_id"]),
                                    "parts": [{"text": ""}]},
               "append": True, "lastChunk": True, "metadata": {"partial": True}}
    return [{"artifactUpdate": closing}, events[-1]]


def sse_frame(payload: dict) -> bytes:
    return b"data: " + json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n\n"


async def sse_stream(reply: StreamReply, on_open: Optional[Callable[[], None]] = None,
                     on_close: Optional[Callable[[], None]] = None) -> AsyncIterator[bytes]:
    if on_open:
        on_open()
    try:
        async for event in reply.events:
            if event is None:
                yield b": keepalive\n\n"
            else:
                yield sse_frame({"jsonrpc": "2.0", "id": reply.request_id, "result": event})
    except RpcError as exc:
        yield sse_frame(rpc_error(reply.request_id, exc.code, exc.message, exc.data))
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("A2A stream failed")
        yield sse_frame(rpc_error(reply.request_id, INTERNAL, "Internal error"))
    finally:
        if on_close:
            on_close()
