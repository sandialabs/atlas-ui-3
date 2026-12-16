"""Per-peer request limits for the A2A endpoint (in-process, sliding window)."""
from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

WINDOW_SECONDS = 60.0


@dataclass
class RateLimiter:
    """Sliding-window counters and open-stream counts, keyed by peer name.

    Keys are operator-provisioned peer names, so memory is bounded by the peer
    file. State is per process: with several replicas each enforces its own
    budget.
    """

    clock: Callable[[], float] = time.monotonic
    hits: dict[tuple[str, str], deque] = field(default_factory=dict)
    streams: dict[str, int] = field(default_factory=dict)

    def check(self, peer: str, bucket: str, limit: int) -> int:
        """Record one hit; 0 if allowed, else whole seconds until a slot frees up."""
        if limit <= 0:
            return 0
        now = self.clock()
        window = self.hits.setdefault((peer, bucket), deque())
        while window and now - window[0] >= WINDOW_SECONDS:
            window.popleft()
        if len(window) >= limit:
            return max(1, math.ceil(WINDOW_SECONDS - (now - window[0])))
        window.append(now)
        return 0

    def streams_open(self, peer: str) -> int:
        return self.streams.get(peer, 0)

    def stream_opened(self, peer: str) -> None:
        self.streams[peer] = self.streams.get(peer, 0) + 1

    def stream_closed(self, peer: str) -> None:
        left = self.streams.get(peer, 0) - 1
        if left > 0:
            self.streams[peer] = left
        else:
            self.streams.pop(peer, None)
