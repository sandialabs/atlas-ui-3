"""Where Always allow approvals live, and whether one covers a call (issue #1310).

The server is the only holder of a user's approvals. One is written when the
user answers a tool's approval card with Always allow, and nowhere else: the
browser never sends a list, a tool name to approve, or a fingerprint, so an
old tab or device has nothing it could restore.

The tool gate asks :func:`check_always_allow` on every call. Any doubt (the
store or the tool's server cannot be read, the definition changed) means the
user is asked.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Protocol, Tuple

from atlas.core.log_sanitizer import sanitize_for_logging
from atlas.core.user_identity import normalize_user_email, require_user_email
from atlas.domain.tool_auto_approval import (
    MAX_ALWAYS_ALLOWED_TOOLS,
    AlwaysAllowListFull,
    is_tool_name,
)

logger = logging.getLogger(__name__)

# Why a tool the user had allowed is asking again, on the approval frame.
DEFINITION_CHANGED = "definition_changed"
DEFINITION_UNVERIFIED = "definition_unverified"

# Why an Always allow answer was not remembered, on ``tool_always_allow_result``.
LIST_FULL = "list_full"
STORAGE_FAILED = "storage_failed"
ALREADY_ANSWERED = "already_answered"


class ToolApprovalStore(Protocol):
    """One user's approvals: tool name to approved fingerprint."""

    async def get_fingerprint(self, user_email: str, tool_name: str) -> Optional[str]: ...

    async def list_tools(self, user_email: str) -> List[Dict[str, Any]]: ...

    async def save(self, user_email: str, tool_name: str, fingerprint: str) -> None: ...

    async def remove(self, user_email: str, tool_name: Optional[str] = None) -> int: ...


class DatabaseToolApprovalStore:
    """Approvals in the persistent database, shared by every replica.

    Nothing is cached: a removal made through any replica counts on the next
    call everywhere. The repository blocks, so each call runs in a thread.
    """

    def __init__(self, repository):
        self._repository = repository

    async def get_fingerprint(self, user_email: str, tool_name: str) -> Optional[str]:
        return await asyncio.to_thread(self._repository.get_fingerprint, user_email, tool_name)

    async def list_tools(self, user_email: str) -> List[Dict[str, Any]]:
        return await asyncio.to_thread(self._repository.list_tools, user_email)

    async def save(self, user_email: str, tool_name: str, fingerprint: str) -> None:
        await asyncio.to_thread(self._repository.save, user_email, tool_name, fingerprint)

    async def remove(self, user_email: str, tool_name: Optional[str] = None) -> int:
        return await asyncio.to_thread(self._repository.remove, user_email, tool_name)


class MemoryToolApprovalStore:
    """Approvals for a single server without a database, until it restarts.

    Losing them only means the user is asked again. Never used with Redis
    configured, where a removal on one replica would not reach the others.
    """

    def __init__(self):
        self._approvals: Dict[str, Dict[str, Tuple[str, str]]] = {}

    async def get_fingerprint(self, user_email: str, tool_name: str) -> Optional[str]:
        held = self._approvals.get(require_user_email(user_email), {}).get(tool_name)
        return held[0] if held else None

    async def list_tools(self, user_email: str) -> List[Dict[str, Any]]:
        held = self._approvals.get(require_user_email(user_email), {})
        return [
            {"tool_name": name, "approved_at": approved_at}
            for name, (_fingerprint, approved_at) in sorted(held.items())
        ]

    async def save(self, user_email: str, tool_name: str, fingerprint: str) -> None:
        held = self._approvals.setdefault(require_user_email(user_email), {})
        if tool_name not in held and len(held) >= MAX_ALWAYS_ALLOWED_TOOLS:
            raise AlwaysAllowListFull()
        held[tool_name] = (fingerprint, datetime.now(timezone.utc).isoformat())

    async def remove(self, user_email: str, tool_name: Optional[str] = None) -> int:
        user_email = require_user_email(user_email)
        if tool_name is None:
            return len(self._approvals.pop(user_email, {}))
        held = self._approvals.get(user_email, {})
        removed = held.pop(tool_name, None) is not None
        if not held:
            self._approvals.pop(user_email, None)
        return int(removed)


_store: Optional[ToolApprovalStore] = None


def get_tool_approval_store() -> Optional[ToolApprovalStore]:
    """The configured store, or None when approvals cannot be kept safely.

    With None, Always allow is not offered and every tool asks as usual.
    """
    return _store


def set_tool_approval_store(store: Optional[ToolApprovalStore]) -> None:
    global _store
    _store = store


@dataclass(frozen=True)
class AlwaysAllowCheck:
    """What the gate learned about one call.

    ``covered``: the user allowed this tool and its definition is unchanged.
    ``fingerprint``: the live definition an Always allow answer would approve;
    None means the choice must not be offered.
    ``asking_again``: why a tool the user had allowed is not covered now.
    """

    covered: bool = False
    fingerprint: Optional[str] = None
    asking_again: Optional[str] = None

    @property
    def can_offer(self) -> bool:
        return self.fingerprint is not None


NOT_COVERED = AlwaysAllowCheck()


async def check_always_allow(
    tool_name: str, session_context: Dict[str, Any], tool_manager: Any
) -> AlwaysAllowCheck:
    """Compare the user's approval of ``tool_name`` with its live definition.

    The caller has already kept admin-required tools, hook escalations and
    launched children away from here.
    """
    store = get_tool_approval_store()
    user_email = normalize_user_email(session_context.get("user_email"))
    read_definition = getattr(tool_manager, "current_tool_fingerprint", None)
    if store is None or not user_email or not is_tool_name(tool_name) or read_definition is None:
        return NOT_COVERED
    try:
        live = await read_definition(
            tool_name,
            user_email=session_context.get("user_email"),
            conversation_id=session_context.get("conversation_id"),
            compliance_level=session_context.get("compliance_level"),
        )
        # Read last: the definition check can take seconds, and a removal the
        # user makes meanwhile must count.
        approved = await store.get_fingerprint(user_email, tool_name)
    except Exception as exc:
        # The type only: driver messages can carry bound values.
        logger.warning(
            "Always allow could not be checked; asking the user (%s)", type(exc).__name__
        )
        return NOT_COVERED
    if approved is None:
        return AlwaysAllowCheck(fingerprint=live)
    if live is None:
        return AlwaysAllowCheck(asking_again=DEFINITION_UNVERIFIED)
    if hmac.compare_digest(approved, live):
        return AlwaysAllowCheck(covered=True, fingerprint=live)
    logger.info(
        "Tool %s changed since the user allowed it; asking again",
        sanitize_for_logging(tool_name),
    )
    return AlwaysAllowCheck(fingerprint=live, asking_again=DEFINITION_CHANGED)


async def remember_always_allow(
    tool_name: str, user_email: str, fingerprint: str
) -> Optional[str]:
    """Save the user's Always allow answer. Returns None when saved, else why not.

    ``fingerprint`` is the one read before the card was shown, so what is saved
    is the definition the user was asked about; one that changed while the card
    was open will not match and asks again.
    """
    store = get_tool_approval_store()
    if store is None:
        return STORAGE_FAILED
    try:
        await store.save(user_email, tool_name, fingerprint)
    except AlwaysAllowListFull:
        return LIST_FULL
    except Exception as exc:
        logger.warning("Always allow approval was not saved (%s)", type(exc).__name__)
        return STORAGE_FAILED
    logger.info("Tool %s set to Always allow by the user", sanitize_for_logging(tool_name))
    return None
