"""A2A push notification lifecycle."""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Optional

from atlas.routes.a2a_backend import Backend, _read_run
from atlas.routes.a2a_protocol import TERMINAL_RUN_STATES
from atlas.routes.a2a_push import PushConfigError, PushPolicy, valid_id
from atlas.routes.a2a_rpc_errors import INVALID_PARAMS, PUSH_NOT_SUPPORTED, TASK_NOT_FOUND, RpcError
from atlas.routes.a2a_stream_events import _transition_events
from atlas.routes.a2a_task_lifecycle import _authorized_run
from atlas.routes.a2a_task_listing import LIST_DEFAULT_PAGE, LIST_MAX_PAGE, _page_offset

if TYPE_CHECKING:
    from atlas.routes.a2a_routes import Peer

logger = logging.getLogger("atlas.routes.a2a_routes")


_watchers: dict[str, asyncio.Task] = {}


def _require_push(backend: Backend) -> PushPolicy:
    if not backend.push.enabled:
        raise RpcError(PUSH_NOT_SUPPORTED, "Push notifications are not supported")
    return backend.push


async def _checked_push_config(backend: Backend, raw: Any) -> tuple[str, dict[str, Any]]:
    """(config id, storable config) after the URL passed the destination policy."""
    policy = _require_push(backend)
    config_id = raw.get("id") if isinstance(raw, dict) else None
    if config_id is not None and valid_id(config_id) is None:
        raise RpcError(INVALID_PARAMS, "Invalid push notification config id")
    try:
        config = policy.parse_config(raw)
        await policy.check_destination(config["url"])
    except PushConfigError as exc:
        raise RpcError(INVALID_PARAMS, str(exc)) from exc
    return config_id or uuid.uuid4().hex, config


def _push_view(task_id: str, config_id: str, config: Mapping[str, Any]) -> dict[str, Any]:
    """The config as the peer sees it: never the token or credentials it supplied."""
    view: dict[str, Any] = {"id": config_id, "taskId": task_id, "url": config["url"]}
    auth = config.get("authentication")
    if auth:
        view["authentication"] = {"scheme": auth["scheme"]}
    return view


def _ensure_watch(backend: Backend, task_id: str, alias: Optional[str], seen: str) -> None:
    running = _watchers.get(task_id)
    if running is not None and not running.done():
        return
    _watchers[task_id] = asyncio.get_running_loop().create_task(
        _watch_run(backend, task_id, alias, seen))


async def _watch_run(backend: Backend, task_id: str, alias: Optional[str], seen: str) -> None:
    """Deliver each later state change of a task to its registered callbacks."""
    deadline = time.monotonic() + backend.push_watch_max
    try:
        while time.monotonic() < deadline:
            await asyncio.sleep(backend.watch_interval)
            configs = backend.store.push_configs(task_id)
            if not configs:
                return
            try:
                run = await _read_run(backend, task_id)
                if run.get("status") != seen:
                    seen = run.get("status")
                    for event in _transition_events(run, alias, True):
                        body = json.dumps(event, separators=(",", ":")).encode("utf-8")
                        for config in configs.values():
                            await backend.push.deliver(config, body)
            except RpcError:
                return
            if run.get("status") in TERMINAL_RUN_STATES:
                return
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("A2A push watcher failed")
    finally:
        if _watchers.get(task_id) is asyncio.current_task():
            del _watchers[task_id]


async def _push_task(params: Any, peer: Peer, backend: Backend, allowed: set[str]):
    _require_push(backend)
    if not isinstance(params, dict) or set(params) - allowed:
        raise RpcError(INVALID_PARAMS, "Invalid params")
    run, alias, _ = await _authorized_run(peer, backend, params.get("taskId"))
    if alias is None:  # observation grants never configure callbacks
        raise RpcError(TASK_NOT_FOUND, "Task not found")
    return run, alias


async def _create_push(params: Any, peer: Peer, backend: Backend) -> dict:
    run, alias = await _push_task(
        params, peer, backend, {"tenant", "id", "taskId", "url", "token", "authentication"})
    task_id = run["run_id"]
    config_id, config = await _checked_push_config(backend, params)
    existing = backend.store.push_configs(task_id)
    if config_id not in existing and len(existing) >= backend.push.max_configs_per_task:
        raise RpcError(INVALID_PARAMS, "Too many push notification configs for this task")
    backend.store.set_push(task_id, config_id, config)
    if run.get("status") not in TERMINAL_RUN_STATES:
        _ensure_watch(backend, task_id, alias, str(run.get("status") or ""))
    return _push_view(task_id, config_id, config)


def _config_id(params: Mapping[str, Any]) -> str:
    config_id = valid_id(params.get("id"))
    if config_id is None:
        raise RpcError(INVALID_PARAMS, "Invalid push notification config id")
    return config_id


async def _get_push(params: Any, peer: Peer, backend: Backend) -> dict:
    run, _ = await _push_task(params, peer, backend, {"tenant", "taskId", "id"})
    config_id = _config_id(params)
    config = backend.store.push_configs(run["run_id"]).get(config_id)
    if config is None:
        raise RpcError(TASK_NOT_FOUND, "Push notification config not found")
    return _push_view(run["run_id"], config_id, config)


async def _list_push(params: Any, peer: Peer, backend: Backend) -> dict:
    run, _ = await _push_task(params, peer, backend, {"tenant", "taskId", "pageSize", "pageToken"})
    size = params.get("pageSize", LIST_DEFAULT_PAGE)
    if type(size) is not int or not 1 <= size <= LIST_MAX_PAGE:
        raise RpcError(INVALID_PARAMS, f"pageSize must be 1-{LIST_MAX_PAGE}")
    offset = _page_offset(params.get("pageToken"))
    items = list(backend.store.push_configs(run["run_id"]).items())
    page = items[offset:offset + size]
    return {"configs": [_push_view(run["run_id"], cid, cfg) for cid, cfg in page],
            "nextPageToken": f"o{offset + size}" if offset + size < len(items) else ""}


async def _delete_push(params: Any, peer: Peer, backend: Backend) -> dict:
    run, _ = await _push_task(params, peer, backend, {"tenant", "taskId", "id"})
    if not backend.store.delete_push(run["run_id"], _config_id(params)):
        raise RpcError(TASK_NOT_FOUND, "Push notification config not found")
    return {}
