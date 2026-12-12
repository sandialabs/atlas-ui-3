"""A2A backend contract and run projection helpers."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

from atlas.routes.a2a_limits import RateLimiter
from atlas.routes.a2a_protocol import DEFAULT_MAX_PART_BYTES, project_task
from atlas.routes.a2a_push import PushPolicy
from atlas.routes.a2a_rpc_errors import (
    INTERNAL,
    INVALID_PARAMS,
    RUN_REFUSED,
    TASK_NOT_FOUND,
    UNSUPPORTED_OPERATION,
    RpcError,
)
from atlas.routes.a2a_store import A2AStore


@dataclass
class Backend:
    """The agent-runs operations the dispatcher may call (substitutable in tests)."""

    get_run: Callable[[str], Awaitable[Mapping[str, Any]]]
    launch: Callable[..., Awaitable[Mapping[str, Any]]]
    follow_up: Callable[..., Awaitable[Mapping[str, Any]]]
    cancel: Callable[[str], Awaitable[Mapping[str, Any]]]
    store: A2AStore
    blocking_timeout: float = 60.0
    poll_interval: float = 0.5
    stream_timeout: float = 600.0
    max_part_bytes: int = DEFAULT_MAX_PART_BYTES
    push: PushPolicy = field(default_factory=PushPolicy)
    limiter: RateLimiter = field(default_factory=RateLimiter)
    rate_limit_per_minute: int = 120
    launch_limit_per_minute: int = 20
    max_streams: int = 4
    watch_interval: float = 2.0
    token_source: Optional[Callable[..., Any]] = None
    chunk_interval: float = 0.1
    push_watch_max: float = 3600.0
    keepalive_interval: float = 15.0


def _refusal(exc: Exception) -> RpcError:
    code = getattr(exc, "code", "launch_refused")
    if code == "run_not_found":
        return RpcError(TASK_NOT_FOUND, "Task not found")
    if code == "invalid_request":
        return RpcError(INVALID_PARAMS, str(exc))
    if code in ("conversation_busy", "waiting_for_input", "not_continuable"):
        return RpcError(UNSUPPORTED_OPERATION, str(exc), {"reason": code})
    return RpcError(RUN_REFUSED, str(exc), {"reason": code})


async def _read_run(backend: Backend, run_id: str) -> Mapping[str, Any]:
    try:
        run = await backend.get_run(run_id)
    except Exception as exc:  # LaunchRefused and friends
        raise _refusal(exc) from exc
    if not run or run.get("run_id") != run_id:
        raise RpcError(TASK_NOT_FOUND, "Task not found")
    return run


def _project(run: Mapping[str, Any], alias: Optional[str], include_result: bool, *,
             history_length: int = 0, backend: Optional[Backend] = None,
             include_artifacts: bool = True) -> dict:
    user_message = backend.store.meta(run["run_id"]) if backend and history_length else None
    try:
        return project_task(
            {k: run[k] for k in ("run_id", "conversation_id", "status", "updated_at",
                                 "result", "result_status") if k in run},
            context_id=alias, include_result=include_result, history_length=history_length,
            user_message=user_message, include_artifacts=include_artifacts,
        )
    except (KeyError, ValueError, TypeError, OverflowError, OSError) as exc:
        raise RpcError(INTERNAL, "Internal error") from exc
