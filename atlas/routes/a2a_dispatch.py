"""A2A JSON-RPC method dispatch, independent of the HTTP transport."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from atlas.routes.a2a_backend import Backend
from atlas.routes.a2a_push_lifecycle import _create_push, _delete_push, _get_push, _list_push
from atlas.routes.a2a_rpc_errors import (
    INTERNAL,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    UNSUPPORTED_OPERATION,
    RpcError,
    rpc_error,
)
from atlas.routes.a2a_stream_events import StreamReply
from atlas.routes.a2a_streaming import _send_streaming, _subscribe
from atlas.routes.a2a_task_admission import _send_message
from atlas.routes.a2a_task_lifecycle import _cancel_task, _get_task
from atlas.routes.a2a_task_listing import _list_tasks

if TYPE_CHECKING:
    from atlas.routes.a2a_routes import Peer

logger = logging.getLogger("atlas.routes.a2a_routes")


# A2A 0.3 method names, accepted for callers that still use them. Only the
# names are mapped: requests and replies keep the 1.0 wire format, and the
# A2A-Version header must still say 1.0.
METHOD_ALIASES = {
    "message/send": "SendMessage",
    "message/stream": "SendStreamingMessage",
    "tasks/get": "GetTask",
    "tasks/cancel": "CancelTask",
    "tasks/resubscribe": "SubscribeToTask",
    "tasks/pushNotificationConfig/set": "CreateTaskPushNotificationConfig",
    "tasks/pushNotificationConfig/get": "GetTaskPushNotificationConfig",
    "tasks/pushNotificationConfig/list": "ListTaskPushNotificationConfigs",
    "tasks/pushNotificationConfig/delete": "DeleteTaskPushNotificationConfig",
    "agent/getAuthenticatedExtendedCard": "GetExtendedAgentCard",
}


def canonical_method(name: Any) -> Any:
    return METHOD_ALIASES.get(name, name) if isinstance(name, str) else name


_UNSUPPORTED = {
    "GetExtendedAgentCard": UNSUPPORTED_OPERATION,
}


_STREAMERS = {"SendStreamingMessage": _send_streaming, "SubscribeToTask": _subscribe}


_METHODS = {"GetTask": _get_task, "SendMessage": _send_message, "CancelTask": _cancel_task,
            "ListTasks": _list_tasks,
            "CreateTaskPushNotificationConfig": _create_push,
            "GetTaskPushNotificationConfig": _get_push,
            "ListTaskPushNotificationConfigs": _list_push,
            "DeleteTaskPushNotificationConfig": _delete_push}


async def dispatch(payload: Any, peer: Peer, backend: Backend) -> dict[str, Any] | StreamReply:
    """Handle one JSON-RPC request after transport authentication."""
    if not isinstance(payload, dict):
        return rpc_error(None, INVALID_REQUEST, "Invalid Request")
    request_id = payload.get("id")
    if (payload.get("jsonrpc") != "2.0" or "id" not in payload
            or type(request_id) not in (str, int, type(None))
            or not isinstance(payload.get("method"), str)):
        return rpc_error(None, INVALID_REQUEST, "Invalid Request")
    method = canonical_method(payload["method"])
    params = payload.get("params")
    if isinstance(params, dict) and params.get("tenant"):
        return rpc_error(request_id, INVALID_PARAMS, "Tenant not supported")
    if isinstance(params, dict):
        params = {k: v for k, v in params.items() if k != "tenant"}
    if method in _UNSUPPORTED:
        return rpc_error(request_id, _UNSUPPORTED[method], f"{method} is not supported")
    streamer = _STREAMERS.get(method)
    if streamer is not None:
        try:
            return StreamReply(request_id, await streamer(params, peer, backend))
        except RpcError as exc:
            return rpc_error(request_id, exc.code, exc.message, exc.data)
        except Exception:
            logger.exception("A2A %s failed", method)
            return rpc_error(request_id, INTERNAL, "Internal error")
    handler = _METHODS.get(method)
    if handler is None:
        return rpc_error(request_id, METHOD_NOT_FOUND, "Method not found")
    try:
        result = await handler(params, peer, backend)
    except RpcError as exc:
        return rpc_error(request_id, exc.code, exc.message, exc.data)
    except Exception:
        logger.exception("A2A %s failed", method)
        return rpc_error(request_id, INTERNAL, "Internal error")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}
