"""Per-tool auto-approval: the tools a user set to "Always allow" (issue #1310).

The user's auto-approve switch is all or nothing. Always allow lets a user
stop being asked about one tool while every other tool still asks.

An approval belongs to one user and one definition of one tool. It is made by
answering that tool's approval card, kept on the server, and compared with
the tool's live definition each time the tool is called.
"""

from __future__ import annotations

import re
from typing import Any

# Generous bounds: a deployment exposes tens to a few hundred tools, and an
# exposed name is ``server_tool``.
MAX_ALWAYS_ALLOWED_TOOLS = 500
MAX_TOOL_NAME_LENGTH = 256

# Control characters never belong in a tool name.
_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f-\x9f]")

# Which of the user's choices let the server skip the gate, for logs, span
# attributes and metrics: the all-tools switch, or this tool's own approval.
# The switch wins when both cover a call, since it would have answered alone.
AUTO_APPROVED_BY_SWITCH = "switch"
AUTO_APPROVED_BY_TOOL = "always_allow"


class AlwaysAllowListFull(Exception):
    """The user already has ``MAX_ALWAYS_ALLOWED_TOOLS`` tools on the list."""


def is_tool_name(value: Any) -> bool:
    """A string a tool could be named: non-empty, within the length bound,
    and free of control characters (C0, DEL and C1)."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_TOOL_NAME_LENGTH
        and not _CONTROL_CHARACTER.search(value)
    )
