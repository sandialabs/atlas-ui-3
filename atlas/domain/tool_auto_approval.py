"""Per-tool auto-approval: the tools a user marked "Always allow" (issue #1310).

The user's auto-approve switch is all or nothing. This adds a list of
individual tools the user chose to stop being asked about, so a read-only
lookup can run unattended while a tool that writes or sends still asks.

The list is client-supplied, so it is validated here and nowhere else: only
strings, only names a tool could have, de-duplicated and capped. It widens
nothing the switch itself may not answer. The tool gate applies it only to a
request the switch could have answered (not admin-required, not escalated by a
policy hook, not a launched child), and it matches the exact name on the
approval request, so a deprecated alias of an allowed tool still asks.
"""

from __future__ import annotations

import re
from typing import Any, FrozenSet, Iterable, Optional

# Wire field on chat frames and the ``auto_approve_tools`` control frame.
TOOL_NAMES_FIELD = "auto_approve_tool_names"
# Field on the cross-replica ``auto_approve`` run-control command.
COMMAND_TOOL_NAMES_FIELD = "tool_names"
# Generous bounds: a deployment exposes tens to a few hundred tools, and an
# exposed name is ``server_tool``. Anything past these is not a real list.
MAX_ALWAYS_ALLOWED_TOOLS = 500
MAX_TOOL_NAME_LENGTH = 256
# Entries a list may carry on the wire before it is refused unread. The
# browser publishes the cleaned list, so a real one is never longer than the
# cap; the slack keeps clean-then-cap for a list padded with duplicates or
# junk, while bounding the work a hostile frame can ask for.
MAX_ALLOWLIST_ENTRIES = 4 * MAX_ALWAYS_ALLOWED_TOOLS

EMPTY: FrozenSet[str] = frozenset()

# Control characters never belong in a tool name. A name holding one could
# also be confused with list framing in logs or keys.
_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f-\x9f]")

# Which of the user's choices let the server skip the gate, for logs, span
# attributes and metrics: the all-tools switch, or this tool on the list.
# The switch wins when both cover a call, since it would have answered alone.
AUTO_APPROVED_BY_SWITCH = "switch"
AUTO_APPROVED_BY_TOOL = "always_allow"


def is_tool_name(value: Any) -> bool:
    """A string a tool could be named: non-empty, within the length bound,
    and free of control characters (C0, DEL and C1). Same test as
    ``isToolName`` in the browser."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_TOOL_NAME_LENGTH
        and not _CONTROL_CHARACTER.search(value)
    )


def normalize_tool_allowlist(value: Any) -> Optional[FrozenSet[str]]:
    """The always-allowed tool names a frame carries, or None if it says nothing.

    None means the field was absent or not a list, so the caller keeps what it
    had: an older client, or a device where the user never made a choice,
    must not clear a list another device set. A list keeps only tool names
    (``is_tool_name``), de-duplicated; if more than the cap remain, the list
    is refused whole (empty), rather than silently keeping an arbitrary
    prefix of what the user chose. The browser applies the same rule
    (``alwaysAllowedTools`` in ``frontend/src/utils/toolApproval.js``), so
    both sides agree on what a stored list means.

    The work is bounded: a list of more than ``MAX_ALLOWLIST_ENTRIES``
    entries is refused without being read, and reading stops at the first
    name past the cap.
    """
    # A list on the wire; a set from an internal caller that already holds a
    # normalized value.
    if not isinstance(value, (list, tuple, set, frozenset)):
        return None
    if len(value) > MAX_ALLOWLIST_ENTRIES:
        return EMPTY
    names = set()
    for name in value:
        if is_tool_name(name):
            names.add(name)
            if len(names) > MAX_ALWAYS_ALLOWED_TOOLS:
                return EMPTY
    return frozenset(names)


def allowlist_from_frame(frame: Any) -> Optional[FrozenSet[str]]:
    """``normalize_tool_allowlist`` applied to a frame's wire field."""
    if not isinstance(frame, dict) or TOOL_NAMES_FIELD not in frame:
        return None
    return normalize_tool_allowlist(frame.get(TOOL_NAMES_FIELD))


def allowlist_covers(allowlist: Optional[Iterable[str]], tool_name: Any) -> bool:
    """Whether ``tool_name`` is one the user marked "Always allow"."""
    if not allowlist or not isinstance(tool_name, str) or not tool_name:
        return False
    return tool_name in allowlist


def allowlist_to_wire(allowlist: Optional[Iterable[str]]) -> list:
    """A stable, JSON-safe form for frames, session context and commands."""
    return sorted(allowlist or ())
