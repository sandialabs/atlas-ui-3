"""Decide what a tool-approval response did (issue #1122).

The executor replica holds the in-process future. A response can land on
another replica, or arrive twice. The first write of the shared outcome wins.
A later response returns that outcome instead of "no matching approval", and
it does not resume a run this replica does not own.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional, Tuple

from atlas.application.chat.always_allow import ALREADY_ANSWERED, remember_always_allow
from atlas.application.chat.approval_manager import get_approval_manager
from atlas.application.chat.runs.execution_state import (
    approval_storage_key,
    get_execution_store,
    list_execution_snapshots,
    public_projection,
)
from atlas.core.user_identity import normalize_user_email

logger = logging.getLogger(__name__)

Kind = str  # "accepted" | "recorded" | "duplicate" | "unknown"


def _frame(outcome: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "type": "tool_approval_settled",
        "already_resolved": True,
        "approved": bool(outcome.get("approved")),
        "tool_call_id": outcome.get("tool_call_id") or data.get("tool_call_id"),
        "invocation_id": outcome.get("invocation_id") or data.get("invocation_id"),
        "run_id": outcome.get("run_id") or data.get("run_id"),
        "status": outcome.get("status") or ("approved" if outcome.get("approved") else "rejected"),
        "always_allow": outcome.get("always_allow") is True,
    }


def _unknown(data: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "type": "error",
        "message": "No matching pending tool approval",
        "error_type": "unknown_tool_approval",
        "tool_call_id": data.get("tool_call_id"),
        "invocation_id": data.get("invocation_id"),
        "run_id": data.get("run_id"),
    }


def _outcome(data: Dict[str, Any], request=None, user_email: Optional[str] = None) -> Dict[str, Any]:
    # The matched request's identity wins over the response's. The outcome
    # key is built from it, so a response can only record an outcome for the
    # request it actually resolved.
    approved = bool(data.get("approved"))
    if request is not None:
        invocation_id = getattr(request, "invocation_id", None)
        run_id = getattr(request, "run_id", None) or data.get("run_id")
        tool_call_id = getattr(request, "tool_call_id", None) or data.get("tool_call_id")
    else:
        invocation_id = data.get("invocation_id")
        run_id = data.get("run_id")
        tool_call_id = data.get("tool_call_id")
    owner = user_email or getattr(request, "user_email", None) or ""
    return {
        "approved": approved,
        "arguments": data.get("arguments"),
        "reason": data.get("reason"),
        "tool_call_id": tool_call_id,
        "invocation_id": invocation_id,
        "run_id": run_id,
        "user_email": normalize_user_email(owner),
        "status": "approved" if approved else "rejected",
        # Kept so a later answer from another tab can be told whether its own
        # Always allow was the one that counted (issue #1310).
        "always_allow": approved and data.get("always_allow") is True,
    }


async def _put(key: Optional[str], outcome: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not key:
        return None
    try:
        return await get_execution_store().put_resolution(key, outcome)
    except Exception:
        logger.warning("approval outcome write failed", exc_info=True)
        return None


async def _read(key: Optional[str]) -> Optional[Dict[str, Any]]:
    if not key:
        return None
    try:
        return await get_execution_store().read_resolution(key)
    except Exception:
        logger.warning("approval outcome read failed", exc_info=True)
        return None


def _owns(owner: Optional[str], user_email: str) -> bool:
    if not owner:
        return True
    return normalize_user_email(owner) == normalize_user_email(user_email)


async def _pending_matches(user_email: str, data: Dict[str, Any]):
    invocation_id = data.get("invocation_id")
    tool_call_id = data.get("tool_call_id")
    run_id = data.get("run_id")
    conversation_id = data.get("conversation_id")
    projections = []
    try:
        store = get_execution_store()
        if conversation_id:
            doc = await store.get(str(conversation_id), user_email)
            if doc:
                projections = [public_projection(doc)]
        else:
            projections = await list_execution_snapshots(user_email)
    except Exception:
        logger.warning("approval projection scan failed", exc_info=True)
        return []
    matches = []
    for projection in projections:
        if run_id and projection.get("run_id") and projection["run_id"] != run_id:
            continue
        for request in projection.get("pending_requests") or []:
            if invocation_id:
                if request.get("invocation_id") == invocation_id:
                    matches.append(request)
                continue
            if tool_call_id and request.get("tool_call_id") == tool_call_id:
                if run_id and request.get("run_id") and request["run_id"] != run_id:
                    continue
                matches.append(request)
    return matches


async def _offered_definition(data: Dict[str, Any], user_email: str) -> Optional[Tuple[str, str]]:
    """The tool and definition fingerprint of the request ``data`` answers.

    From this server's own request, or its copy in the shared store when
    another replica runs the call; never from the answer. None when the request
    is not this user's, or did not offer Always allow.
    """
    request = get_approval_manager().find_open_request(
        data.get("tool_call_id"), data.get("invocation_id"), data.get("run_id"), user_email
    )
    if request is not None:
        if not _owns(request.user_email, user_email):
            return None
        name, fingerprint = request.tool_name, request.definition_fingerprint
    else:
        matches = await _pending_matches(user_email, data)
        if len(matches) != 1:
            return None
        name, fingerprint = matches[0].get("tool_name"), matches[0].get("definition_fingerprint")
    return (name, fingerprint) if name and fingerprint else None


async def answer_tool_approval(
    data: Dict[str, Any], user_email: str
) -> Tuple[Kind, Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Decide one approval response and keep its Always allow choice.

    Returns :func:`decide_tool_approval`'s pair and the
    ``tool_always_allow_result`` frame for the answering page, or None when
    there is nothing to tell it.

    The replica that takes the answer saves the choice right away. Leaving it
    to the replica running the call would let one that stalled save an old
    answer after the user had already removed the tool.
    """
    asked = bool(data.get("approved")) and data.get("always_allow") is True
    offered = await _offered_definition(data, user_email) if asked else None
    kind, frame = await decide_tool_approval(data, user_email)
    if not asked:
        return kind, frame, None
    if kind in ("accepted", "recorded") and offered:
        tool_name, fingerprint = offered
        not_saved = await remember_always_allow(tool_name, user_email, fingerprint)
    elif kind == "duplicate" and not (frame or {}).get("always_allow"):
        # Another tab's answer counted, and it did not choose Always allow.
        tool_name, not_saved = None, ALREADY_ANSWERED
    else:
        return kind, frame, None
    # No run or conversation id: this reports on the page's own click, also
    # when it has moved to another conversation since.
    return kind, frame, {
        "type": "tool_always_allow_result",
        "tool_name": tool_name,
        "saved": not_saved is None,
        "reason": not_saved,
    }


async def decide_tool_approval(data: Dict[str, Any], user_email: str) -> Tuple[Kind, Optional[Dict[str, Any]]]:
    """Classify one approval response.

    ``accepted`` means this response woke a local future. ``recorded`` means
    it only wrote the shared outcome for the executor replica to observe, so
    nothing local resumes; it carries that outcome. ``duplicate`` carries the
    settled frame and must not resume the run. ``unknown`` carries the error
    frame.
    """
    manager = get_approval_manager()
    tool_call_id = data.get("tool_call_id")
    invocation_id = data.get("invocation_id")
    run_id = data.get("run_id")
    request = manager.find_open_request(tool_call_id, invocation_id, run_id, user_email)
    if request is not None:
        # A user who does not own the local request must not fall through to
        # the projection scan and write the shared outcome.
        if not _owns(request.user_email, user_email):
            return "unknown", _unknown(data)
        if not request.future.done():
            # The shared outcome is claimed before the local future. A rejection
            # that already won on another replica is what this future resolves
            # to, including when this response said approved.
            outcome = _outcome(data, request, user_email)
            key = approval_storage_key(
                outcome.get("invocation_id"), outcome.get("tool_call_id"), user_email,
            )
            stored = await _put(key, outcome)
            if stored and stored.get("already_resolved"):
                request.set_response(
                    bool(stored.get("approved")),
                    stored.get("arguments"),
                    stored.get("reason"),
                )
                return "duplicate", _frame(stored, data)
            result = manager.handle_approval_response(
                tool_call_id=tool_call_id or request.tool_call_id or "",
                approved=bool(data.get("approved")),
                arguments=data.get("arguments"),
                reason=data.get("reason"),
                user_email=user_email,
                invocation_id=invocation_id or request.invocation_id,
                run_id=run_id or request.run_id,
            )
            if result is False:
                if stored is not None:
                    # This response's outcome is the one recorded. The local
                    # request went away in between because the executor saw
                    # that record through the shared-store poll and moved on,
                    # so the tool runs with this answer.
                    return "accepted", None
                return "unknown", _unknown(data)
            return "accepted", None
        remembered = manager.handle_approval_response(
            tool_call_id=tool_call_id or request.tool_call_id or "",
            approved=bool(data.get("approved")),
            arguments=data.get("arguments"),
            reason=data.get("reason"),
            user_email=user_email,
            invocation_id=invocation_id or request.invocation_id,
            run_id=run_id or request.run_id,
        )
        if isinstance(remembered, dict) and remembered.get("already_resolved"):
            return "duplicate", _frame(remembered, data)
        # A cancelled wait (timeout race) has no local outcome. The shared
        # store holds what the timeout claimed, normally `expired`.
        key = approval_storage_key(request.invocation_id, request.tool_call_id, user_email)
        existing = await _read(key)
        if existing and _owns(existing.get("user_email"), user_email):
            return "duplicate", _frame(existing, data)
        return "unknown", _unknown(data)

    result = manager.handle_approval_response(
        tool_call_id=tool_call_id or "",
        approved=bool(data.get("approved")),
        arguments=data.get("arguments"),
        reason=data.get("reason"),
        user_email=user_email,
        invocation_id=invocation_id,
        run_id=run_id,
    )
    if result is True:
        found = manager.find_open_request(tool_call_id, invocation_id, run_id, user_email)
        outcome = _outcome(data, found, user_email)
        key = approval_storage_key(
            outcome.get("invocation_id"), outcome.get("tool_call_id"), user_email,
        )
        await _put(key, outcome)
        return "accepted", None
    if isinstance(result, dict) and result.get("already_resolved"):
        return "duplicate", _frame(result, data)

    key = approval_storage_key(invocation_id, tool_call_id, user_email)
    existing = await _read(key)
    if existing and _owns(existing.get("user_email"), user_email):
        return "duplicate", _frame(existing, data)

    matches = await _pending_matches(user_email, data)
    if len(matches) != 1:
        return "unknown", _unknown(data)
    # The only pending request this caller owns that the response names. Its
    # own invocation id is the outcome key; without one there is nothing the
    # executor replica could observe, so the response settled nothing.
    request = matches[0]
    if not request.get("invocation_id"):
        return "unknown", _unknown(data)
    outcome = _outcome(data, user_email=user_email)
    for field in ("invocation_id", "run_id", "tool_call_id"):
        if request.get(field):
            outcome[field] = request[field]
    storage = approval_storage_key(
        outcome.get("invocation_id"), outcome.get("tool_call_id"), user_email,
    )
    if not storage:
        return "unknown", _unknown(data)
    stored = await _put(storage, outcome)
    if stored is None:
        return "unknown", _unknown(data)
    if stored.get("already_resolved"):
        return "duplicate", _frame(stored, data)
    # The recorded outcome names the run and invocation, so the caller can
    # wake the executor replica (issue #1128) instead of leaving it to poll.
    return "recorded", stored
