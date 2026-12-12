"""A2A task retrieval, cancellation and settled-state waiting."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from atlas.routes.a2a_backend import Backend, _project, _read_run, _refusal
from atlas.routes.a2a_protocol import SETTLED_RUN_STATES, TERMINAL_RUN_STATES
from atlas.routes.a2a_rpc_errors import INVALID_PARAMS, RUN_REFUSED, TASK_NOT_CANCELABLE, TASK_NOT_FOUND, RpcError

if TYPE_CHECKING:
    from atlas.routes.a2a_routes import Peer


async def _authorized_run(peer: Peer, backend: Backend, task_id: Any):
    """(run, alias, include_result) for a task this peer may see, else TaskNotFound."""
    if not isinstance(task_id, str) or not 1 <= len(task_id) <= 200:
        raise RpcError(INVALID_PARAMS, "Invalid params")
    grant = backend.store.task(peer, task_id)
    if grant is None and task_id not in peer.task_ids:
        raise RpcError(TASK_NOT_FOUND, "Task not found")
    run = await _read_run(backend, task_id)
    if grant is not None:
        owner = run.get("user")
        if not peer.user or not isinstance(owner, str) or owner.lower() != peer.user.lower():
            raise RpcError(TASK_NOT_FOUND, "Task not found")
        return run, grant["context"], True
    # Operator-granted observation: status only, no conversation text.
    return run, None, False


async def _get_task(params: Any, peer: Peer, backend: Backend) -> dict:
    if not isinstance(params, dict) or set(params) - {"id", "historyLength"}:
        raise RpcError(INVALID_PARAMS, "Invalid params")
    history = params.get("historyLength", 0)
    if type(history) is not int or history < 0:
        raise RpcError(INVALID_PARAMS, "Invalid params")
    run, alias, include = await _authorized_run(peer, backend, params.get("id"))
    return _project(run, alias, include, history_length=history, backend=backend)


async def _wait_settled(backend: Backend, run: Mapping[str, Any]) -> Mapping[str, Any]:
    deadline = time.monotonic() + backend.blocking_timeout
    while run.get("status") not in SETTLED_RUN_STATES and time.monotonic() < deadline:
        await asyncio.sleep(backend.poll_interval)
        run = await _read_run(backend, run["run_id"])
    return run


async def _cancel_task(params: Any, peer: Peer, backend: Backend) -> dict:
    if not isinstance(params, dict) or set(params) - {"id", "metadata"}:
        raise RpcError(INVALID_PARAMS, "Invalid params")
    run, alias, include = await _authorized_run(peer, backend, params.get("id"))
    if alias is None:
        # Observation grants never control a task.
        raise RpcError(TASK_NOT_FOUND, "Task not found")
    if run.get("status") in TERMINAL_RUN_STATES:
        raise RpcError(TASK_NOT_CANCELABLE, "Task is not cancelable")
    try:
        answer = await backend.cancel(run["run_id"])
    except Exception as exc:
        raise _refusal(exc) from exc
    if not answer.get("ok"):
        raise RpcError(RUN_REFUSED, answer.get("message") or "Cancel was not confirmed; retry",
                       {"reason": answer.get("code") or "unavailable"})
    run = await _read_run(backend, run["run_id"])
    return _project(run, alias, include)
