"""A2A task listing and pagination."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

from atlas.routes.a2a_backend import Backend, _project, _read_run
from atlas.routes.a2a_protocol import project_status
from atlas.routes.a2a_rpc_errors import INVALID_PARAMS, TASK_NOT_FOUND, RpcError

if TYPE_CHECKING:
    from atlas.routes.a2a_routes import Peer


LIST_DEFAULT_PAGE, LIST_MAX_PAGE, LIST_MAX_SCAN = 50, 100, 500
_TASK_STATES = frozenset({
    "TASK_STATE_UNSPECIFIED", "TASK_STATE_SUBMITTED", "TASK_STATE_WORKING",
    "TASK_STATE_INPUT_REQUIRED", "TASK_STATE_COMPLETED", "TASK_STATE_FAILED",
    "TASK_STATE_CANCELED", "TASK_STATE_REJECTED", "TASK_STATE_AUTH_REQUIRED",
})


def _page_offset(token: Any) -> int:
    if token in (None, ""):
        return 0
    try:
        if not isinstance(token, str) or not token.startswith("o"):
            raise ValueError
        offset = int(token[1:])
        if offset < 0 or offset > 10**7:
            raise ValueError
        return offset
    except ValueError:
        raise RpcError(INVALID_PARAMS, "Invalid pageToken") from None


def _parse_timestamp(value: Any) -> float:
    if not isinstance(value, str):
        raise RpcError(INVALID_PARAMS, "Invalid statusTimestampAfter")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise RpcError(INVALID_PARAMS, "Invalid statusTimestampAfter") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


async def _list_tasks(params: Any, peer: Peer, backend: Backend) -> dict:
    params = params if params is not None else {}
    if not isinstance(params, dict) or set(params) - {
            "contextId", "status", "pageSize", "pageToken", "historyLength",
            "statusTimestampAfter", "includeArtifacts"}:
        raise RpcError(INVALID_PARAMS, "Invalid params")
    context = params.get("contextId") or None
    if context is not None and not isinstance(context, str):
        raise RpcError(INVALID_PARAMS, "Invalid contextId")
    status = params.get("status") or None
    if status is not None and status not in _TASK_STATES:
        raise RpcError(INVALID_PARAMS, "Invalid status")
    if status == "TASK_STATE_UNSPECIFIED":
        status = None
    size = params.get("pageSize", LIST_DEFAULT_PAGE)
    if type(size) is not int or not 1 <= size <= LIST_MAX_PAGE:
        raise RpcError(INVALID_PARAMS, f"pageSize must be 1-{LIST_MAX_PAGE}")
    history = params.get("historyLength", 0)
    if type(history) is not int or history < 0:
        raise RpcError(INVALID_PARAMS, "Invalid historyLength")
    artifacts = params.get("includeArtifacts", False)
    if not isinstance(artifacts, bool):
        raise RpcError(INVALID_PARAMS, "Invalid includeArtifacts")
    after = (_parse_timestamp(params["statusTimestampAfter"])
             if params.get("statusTimestampAfter") else None)
    offset = _page_offset(params.get("pageToken"))

    # Only tasks this peer created: observation grants are status-only, per task.
    candidates = [tid for tid, grant in backend.store.tasks_of(peer)
                  if context is None or grant.get("context") == context]
    run_filter = status is not None or after is not None

    async def fetch(task_id: str) -> Optional[Mapping[str, Any]]:
        try:
            return await _read_run(backend, task_id)
        except RpcError as exc:
            if exc.code == TASK_NOT_FOUND:
                return None  # reaped from the runs layer
            raise

    def matches(run: Mapping[str, Any]) -> bool:
        if status is not None and project_status(
                run, context_id="x", include_result=False)["state"] != status:
            return False
        return after is None or (run.get("updated_at") is not None
                                 and run["updated_at"] > after)

    selected: list[tuple[str, Mapping[str, Any]]] = []
    next_token = ""
    if run_filter:
        found = []
        for task_id in candidates[:LIST_MAX_SCAN]:
            run = await fetch(task_id)
            if run is not None and matches(run):
                found.append((task_id, run))
        total = len(found)
        selected = found[offset:offset + size]
        if offset + size < total:
            next_token = f"o{offset + size}"
    else:
        total = len(candidates)
        for task_id in candidates[offset:offset + size]:
            run = await fetch(task_id)
            if run is not None:
                selected.append((task_id, run))
        if offset + size < total:
            next_token = f"o{offset + size}"
    tasks = []
    for task_id, run in selected:
        grant = backend.store.tasks[task_id]
        tasks.append(_project(run, grant["context"], True, history_length=history,
                              backend=backend, include_artifacts=artifacts))
    return {"tasks": tasks, "nextPageToken": next_token, "pageSize": size, "totalSize": total}
