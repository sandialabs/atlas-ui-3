"""Which memory partition a request may touch.

Built-in memory is partitioned by ``(user, classification)``. Every row the
memory store holds carries both keys, and every query filters on both by exact
equality -- the same set-membership rule ATLAS applies everywhere else
(compliance levels have no ordering, so there is no "lower level is readable").

The partition is resolved only from trusted server state: the authenticated
user and the turn's validated compliance level (``session.context``) for tools,
or the authenticated user and a validated query parameter for REST. It is never
taken from tool arguments.

Rules:

* Compliance levels disabled: one bucket per user (``UNCLASSIFIED``).
* Compliance levels enabled and a defined level active: that level's canonical
  name. Aliases resolve to the canonical name; an undefined level is refused.
* Compliance levels enabled and no level active ("All Levels"): memory is off.
  There is no setting that overrides this.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from atlas.core.user_identity import normalize_user_email

# The classification key used when the deployment has compliance levels turned
# off. It is not a level name and can never equal one (level names are
# validated against compliance-levels.json, which cannot define it).
UNCLASSIFIED = "__unclassified__"


class MemoryUnavailable(Exception):
    """Memory cannot be used for this request; the message is user-facing."""


@dataclass(frozen=True)
class MemoryPartition:
    user_email: str
    classification: str

    def describe(self) -> str:
        if self.classification == UNCLASSIFIED:
            return "unclassified"
        return self.classification


def memory_effective(app_settings: Any) -> bool:
    """Whether built-in memory exists in this deployment at all."""
    if app_settings is None:
        return False
    effective = getattr(app_settings, "memory_effective", None)
    if isinstance(effective, bool):
        return effective
    return bool(
        getattr(app_settings, "feature_memory_enabled", False)
        and getattr(app_settings, "feature_chat_history_enabled", False)
    )


def compliance_enabled(app_settings: Any) -> bool:
    return getattr(app_settings, "feature_compliance_levels_enabled", False) is True


def resolve_partition(
    user_email: Optional[str],
    level: Optional[str],
    app_settings: Any,
    compliance_manager: Any = None,
) -> MemoryPartition:
    """The partition for this user at this level, or ``MemoryUnavailable``.

    ``level`` must come from trusted state: the turn's validated
    ``compliance_level`` or a REST parameter about to be validated here.
    """
    user = normalize_user_email(user_email or "")
    if not user:
        raise MemoryUnavailable("Memory needs an authenticated user.")
    if not compliance_enabled(app_settings):
        return MemoryPartition(user, UNCLASSIFIED)
    if not isinstance(level, str) or not level.strip():
        raise MemoryUnavailable(
            "Memory needs a compliance level. Select a level to use memory."
        )
    if compliance_manager is None:
        from atlas.core.compliance import get_compliance_manager

        compliance_manager = get_compliance_manager()
    # Fail closed: with no level definitions loaded there is nothing to
    # canonicalize against, so no partition can be named safely.
    if not getattr(compliance_manager, "levels", None):
        raise MemoryUnavailable(
            "Memory is unavailable: no compliance levels are defined on this deployment."
        )
    canonical = compliance_manager.get_canonical_name(level.strip())
    if not canonical:
        raise MemoryUnavailable(
            "Memory is unavailable: the selected compliance level is not defined on this deployment."
        )
    return MemoryPartition(user, canonical)


def turn_memory_refusal(context: Optional[dict], app_settings: Any) -> Optional[str]:
    """Why memory must not run for this turn, or None when it may.

    ``context`` is the trusted per-turn context a built-in tool receives (or
    the session context the orchestrator reads). The checks are the same at
    every gate so offering a tool and executing it can never disagree.
    """
    context = context or {}
    if not memory_effective(app_settings):
        return "Memory is not enabled on this deployment."
    if context.get("memory_enabled") is not True:
        return "Memory is turned off for this conversation."
    if context.get("incognito"):
        return "Memory is off in incognito."
    if compliance_enabled(app_settings) and not context.get("compliance_level"):
        return "Memory needs a compliance level. Select a level to use memory."
    return None
