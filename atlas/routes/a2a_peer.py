"""Operator-provisioned A2A peer identity.

A leaf module: handlers name ``Peer`` without importing the HTTP routes, so
module initialization stays acyclic.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Peer:
    """Operator-provisioned peer: one credential, one fixed ATLAS scope."""

    name: str
    token_sha256: bytes
    task_ids: frozenset[str] = frozenset()
    user: str = ""
    workspace: str = ""
    model: str = ""
    compliance_level: Optional[str] = None
    allow_approval_pause: bool = False
    rate_limit_per_minute: Optional[int] = None
    max_streams: Optional[int] = None

    @property
    def can_launch(self) -> bool:
        return bool(self.user and self.workspace and self.model)
