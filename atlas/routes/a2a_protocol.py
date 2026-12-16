"""A2A 1.0 wire translation for ATLAS run records.

This module has no network, execution, or authentication side effects.
The caller must authorize the run before invoking the projection.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from datetime import datetime, timezone
from typing import Any, Mapping, Optional
from uuid import NAMESPACE_URL, uuid5

PROTOCOL_VERSION = "1.0"
_STATE = {
    "queued": "TASK_STATE_SUBMITTED",
    "running": "TASK_STATE_WORKING",
    "waiting_for_input": "TASK_STATE_INPUT_REQUIRED",
    "completed": "TASK_STATE_COMPLETED",
    "failed": "TASK_STATE_FAILED",
    "cancelled": "TASK_STATE_CANCELED",
}
TERMINAL_RUN_STATES = frozenset({"completed", "failed", "cancelled"})
# SendMessage stops blocking at a terminal or an interrupted state (spec 3.2.2).
SETTLED_RUN_STATES = TERMINAL_RUN_STATES | {"waiting_for_input"}
_STATUS_NOTES = {
    "TASK_STATE_SUBMITTED": "ATLAS accepted the task; poll GetTask with this task id.",
    "TASK_STATE_WORKING": "ATLAS is still working on the task; poll GetTask with this task id.",
    "TASK_STATE_INPUT_REQUIRED": "The ATLAS run is waiting for its user to act in ATLAS.",
    "TASK_STATE_FAILED": "The ATLAS run failed.",
}
_RESULT_READY = {"available": False, "available_truncated": True}
_PART_KEYS = {"text", "raw", "url", "data", "filename", "mediaType", "metadata"}
_PART_CONTENT = ("text", "raw", "url", "data")
DEFAULT_MAX_PART_BYTES = 64 * 1024
MAX_PROMPT_TEXT = 16000
# Media types ATLAS can read as text. Everything else (images, PDFs, archives,
# unknown) is refused: the agent run takes a text prompt only.
ACCEPTED_INPUT_MODES = ["text/plain", "text/markdown", "text/csv", "application/json",
                        "application/xml", "application/yaml"]
_MESSAGE_KEYS = {
    "messageId", "role", "parts", "contextId", "taskId", "metadata",
    "extensions", "referenceTaskIds",
}
MAX_ID_LENGTH = 200


class ContentTypeError(ValueError):
    """A part whose media type this agent does not accept (ContentTypeNotSupportedError)."""


def version_supported(value: Optional[str]) -> bool:
    """Major.Minor match against 1.0; a missing value means 0.3 (spec 3.2.6)."""
    value = (value or "").strip() or "0.3"
    parts = value.split(".")
    return len(parts) >= 2 and parts[0] == "1" and parts[1] == "0" and all(
        p.isdigit() for p in parts
    )


def _timestamp(value: Any) -> str:
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def task_state(run: Mapping[str, Any]) -> str:
    state = _STATE.get(run["status"])
    if state is None:
        raise ValueError("Unsupported run state")
    return state


def project_status(
    run: Mapping[str, Any], *, context_id: str, include_result: bool = True,
) -> dict[str, Any]:
    """The A2A TaskStatus of a previously authorized run."""
    run_id = run["run_id"]
    state = task_state(run)
    status: dict[str, Any] = {"state": state}
    if run.get("updated_at") is not None:
        status["timestamp"] = _timestamp(run["updated_at"])
    note = _STATUS_NOTES.get(state) if include_result else None
    if note:
        # Generic, fixed text: clients that read only status.message (no
        # artifact yet) learn what to do next; no run internals are exposed.
        status["message"] = {
            "messageId": str(uuid5(NAMESPACE_URL, f"atlas:run:{run_id}:status:{state}")),
            "role": "ROLE_AGENT", "contextId": context_id, "taskId": run_id,
            "parts": [{"text": note}],
        }
    return status


def reply_artifact_id(run_id: str) -> str:
    """The id of a run's reply artifact: stable, so streamed chunks and the final artifact agree."""
    return str(uuid5(NAMESPACE_URL, f"atlas:run:{run_id}:reply"))


def project_artifact(run: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The final-reply artifact of a completed run, else None."""
    truncated = _RESULT_READY.get(run.get("result_status"))
    result = run.get("result")
    if (task_state(run) != "TASK_STATE_COMPLETED" or truncated is None
            or not isinstance(result, str) or not result):
        return None
    artifact: dict[str, Any] = {
        "artifactId": reply_artifact_id(run["run_id"]),
        "name": "Final reply",
        "parts": [{"text": result}],
    }
    if truncated:
        artifact["metadata"] = {"truncated": True}
    return artifact


def project_history(
    run: Mapping[str, Any], *, context_id: str, user_message: Optional[Mapping[str, Any]],
    length: int,
) -> list[dict[str, Any]]:
    """The last ``length`` messages of a task: the peer's own message, then ATLAS's reply.

    ATLAS keeps no per-task transcript for A2A, so this is what the A2A layer
    recorded (the peer's message text) plus the final reply of a completed run.
    """
    run_id = run["run_id"]
    messages: list[dict[str, Any]] = []
    if user_message and isinstance(user_message.get("text"), str) and user_message["text"]:
        messages.append({
            "messageId": user_message.get("message_id") or str(
                uuid5(NAMESPACE_URL, f"atlas:run:{run_id}:request")),
            "role": "ROLE_USER", "contextId": context_id, "taskId": run_id,
            "parts": [{"text": user_message["text"]}],
        })
    artifact = project_artifact(run)
    if artifact is not None:
        messages.append({
            "messageId": str(uuid5(NAMESPACE_URL, f"atlas:run:{run_id}:reply-message")),
            "role": "ROLE_AGENT", "contextId": context_id, "taskId": run_id,
            "parts": artifact["parts"],
        })
    return messages[-length:] if length > 0 else []


def project_task(
    run: Mapping[str, Any],
    *,
    context_id: Optional[str] = None,
    include_result: bool = True,
    history_length: int = 0,
    user_message: Optional[Mapping[str, Any]] = None,
    include_artifacts: bool = True,
) -> dict[str, Any]:
    """Translate a previously authorized run; do not expose internal metadata.

    ``context_id`` replaces the ATLAS conversation id with the caller-facing
    context alias. ``include_result`` False yields a status-only task.
    """
    run_id = run["run_id"]
    context = context_id if context_id is not None else run["conversation_id"]
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("Missing run identity")
    if not isinstance(context, str) or not context:
        raise ValueError("Missing context identity")
    task: dict[str, Any] = {
        "id": run_id, "contextId": context,
        "status": project_status(run, context_id=context, include_result=include_result),
    }
    artifact = project_artifact(run) if include_result and include_artifacts else None
    if artifact is not None:
        task["artifacts"] = [artifact]
    if include_result and history_length > 0:
        history = project_history(run, context_id=context, user_message=user_message,
                                  length=history_length)
        if history:
            task["history"] = history
    return task


def _check_id(value: Any, what: str) -> Optional[str]:
    if value is None:
        return None
    if (not isinstance(value, str) or not value.strip() or len(value) > MAX_ID_LENGTH
            or not value.isprintable()):
        raise ValueError(f"Invalid {what}")
    return value


def _media_type(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Invalid media type")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Invalid media type")
    media = value.split(";", 1)[0].lower()
    if not re.fullmatch(r"[a-z0-9!#$%&'*+.^_`|~-]+/[a-z0-9!#$%&'*+.^_`|~-]+", media):
        raise ValueError("Invalid media type")
    return media


def _text_like(media: Optional[str]) -> bool:
    return media is not None and (
        media.startswith("text/") or media in {
            "application/json", "application/xml", "application/yaml", "application/x-yaml"}
        or media.endswith(("+json", "+xml")))


def _safe_name(value: Any) -> str:
    if value is None:
        return "unnamed"
    if not isinstance(value, str):
        raise ValueError("Invalid filename")
    return re.sub(r"[^A-Za-z0-9._ -]", "_", value)[:100] or "unnamed"


def _parse_part(part: Any, max_part_bytes: int) -> tuple[str, str]:
    """(prompt text, history summary) for one part."""
    if not isinstance(part, dict) or set(part) - _PART_KEYS:
        raise ContentTypeError("Unsupported part")
    present = [key for key in _PART_CONTENT if key in part]
    if len(present) != 1:
        raise ValueError("A part carries exactly one of text, raw, url or data")
    kind = present[0]
    media = _media_type(part.get("mediaType"))
    if kind == "text":
        if media not in (None, "text/plain"):
            raise ContentTypeError("Only text/plain parts are supported")
        if not isinstance(part["text"], str):
            raise ValueError("Invalid text part")
        return part["text"], part["text"]
    if kind == "url":
        # ATLAS never fetches a peer-supplied URL.
        raise ContentTypeError("URL parts are not supported; send the content inline")
    if kind == "data":
        if media not in (None, "application/json"):
            raise ContentTypeError("Data parts are application/json")
        try:
            body = json.dumps(part["data"], sort_keys=True, indent=2, ensure_ascii=False,
                              allow_nan=False)
        except (TypeError, ValueError):
            raise ValueError("Invalid data part") from None
        size = len(body.encode("utf-8"))
        if size > max_part_bytes:
            raise ValueError(f"Data part exceeds the {max_part_bytes} byte limit")
        return (f"[Attached JSON data]\n{body}\n[End of attached data]",
                f"[attached JSON data, {size} bytes]")
    name = _safe_name(part.get("filename"))
    if not _text_like(media):
        raise ContentTypeError("Only text-like file parts are supported")
    raw = part["raw"]
    if not isinstance(raw, str) or len(raw) > max_part_bytes * 4 // 3 + 8:
        raise ValueError(f"File part exceeds the {max_part_bytes} byte limit")
    try:
        content = base64.b64decode(raw, validate=True)
        text = content.decode("utf-8")
    except (binascii.Error, ValueError):
        raise ValueError("File part is not base64-encoded UTF-8 text") from None
    if len(content) > max_part_bytes:
        raise ValueError(f"File part exceeds the {max_part_bytes} byte limit")
    return (f'[Attached file "{name}" ({media})]\n{text}\n[End of attached file]',
            f"[attached file {name} ({media}, {len(content)} bytes)]")


def parse_message(message: Any, *, max_part_bytes: int = DEFAULT_MAX_PART_BYTES) -> dict[str, Any]:
    """Validate a user Message; returns id, prompt text, history summary, taskId, contextId.

    Text parts are used as is; text-like file parts and data parts are inlined
    as labelled text. Identity, workspace, model, and authorization must come
    from the trusted caller context, never from message fields or metadata
    (metadata is ignored).
    """
    if not isinstance(message, dict) or message.get("role") != "ROLE_USER":
        raise ValueError("Expected a user message")
    if set(message) - _MESSAGE_KEYS:
        raise ValueError("Unsupported message fields")
    message_id = _check_id(message.get("messageId"), "message identifier")
    if message_id is None:
        raise ValueError("Invalid message identifier")
    parts = message.get("parts")
    if not isinstance(parts, list) or not 1 <= len(parts) <= 64:
        raise ValueError("Expected message parts")
    texts, summaries = [], []
    for part in parts:
        text, summary = _parse_part(part, max_part_bytes)
        texts.append(text)
        summaries.append(summary)
    text = "\n".join(texts)
    if not text.strip() or len(text) > MAX_PROMPT_TEXT:
        raise ValueError("Invalid message length")
    return {
        "message_id": message_id,
        "text": text,
        "summary": "\n".join(summaries),
        "task_id": _check_id(message.get("taskId"), "task identifier"),
        "context_id": _check_id(message.get("contextId"), "context identifier"),
    }


def parse_new_message(params: Mapping[str, Any]) -> tuple[str, str]:
    """Pilot envelope: a fresh text-only message with no continuation."""
    if params.get("tenant") or params.get("configuration"):
        raise ValueError("Tenant or configuration not supported by this pilot")
    parsed = parse_message(params.get("message"))
    if parsed["task_id"] or parsed["context_id"]:
        raise ValueError("Continuation not supported by this pilot")
    return parsed["message_id"], parsed["text"]
