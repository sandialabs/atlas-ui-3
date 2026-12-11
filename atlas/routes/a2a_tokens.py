"""Token feed for A2A streaming: a bounded, coalescing hand-off from a run's tokens.

The run registry calls a listener synchronously for every token a tracked run
streams (``RunRegistry.add_token_listener``). That call is on the run's own
task, so :meth:`TokenFeed.on_token` only appends to a small buffer and sets an
event -- it never awaits and never raises. The A2A stream drains the buffer at
its own pace: many tokens arriving while a consumer is slow become one chunk.

What the *client* holds is tracked separately (``client_text``), because an A2A
artifact is whatever the chunks sent so far add up to; at the end the final
answer is compared with it to decide between a closing marker and a full
replacement artifact.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

MAX_PENDING_CHARS = 64 * 1024
MAX_SEGMENT_CHARS = 200_000


@dataclass(frozen=True)
class Chunk:
    text: str
    append: bool


class TokenFeed:
    def __init__(self, max_pending: int = MAX_PENDING_CHARS,
                 max_segment: int = MAX_SEGMENT_CHARS) -> None:
        self.max_pending, self.max_segment = max_pending, max_segment
        self._pending: list[str] = []
        self._pending_len = 0
        self._reset = True  # the next chunk starts the artifact afresh
        self._dropping = False  # tokens were discarded in this segment
        self._overflow = False  # the client's text outgrew what we track
        self._parts: list[str] = []  # what the client's artifact holds
        self._client_len = 0
        self._event = asyncio.Event()
        self._unsubscribe = None
        self.sent_any = False

    # -- producer side (the run's task; synchronous, never raises) ----------

    def on_token(self, token: str, is_first: bool, is_last: bool) -> None:
        try:
            if is_first:
                self._pending, self._pending_len = [], 0
                self._reset, self._dropping = True, False
            if is_last or not isinstance(token, str) or not token or self._dropping:
                self._event.set()
                return
            if self._pending_len + len(token) > self.max_pending:
                # The consumer is too far behind. Stop this segment rather than
                # leave a hole in it; the final answer is sent in full at the end.
                self._dropping = True
            else:
                self._pending.append(token)
                self._pending_len += len(token)
            self._event.set()
        except Exception:  # pragma: no cover - a listener must never break a run
            logger.debug("A2A token feed failed", exc_info=True)

    def seed(self, text: str) -> None:
        """Start from the segment already open (a late subscriber)."""
        if text:
            self.on_token(text[: self.max_pending], True, False)

    # -- consumer side -----------------------------------------------------

    async def wait(self, timeout: float) -> bool:
        """True if tokens (or a segment boundary) arrived, False on timeout."""
        try:
            await asyncio.wait_for(self._event.wait(), timeout=max(0.0, timeout))
        except asyncio.TimeoutError:
            return False
        return True

    def drain(self) -> Optional[Chunk]:
        self._event.clear()
        if not self._pending:
            return None
        text = "".join(self._pending)
        self._pending, self._pending_len = [], 0
        append = not self._reset
        if not append:
            self._parts, self._client_len, self._overflow = [], 0, False
        self._reset = False
        self.sent_any = True
        if not self._overflow:
            if self._client_len + len(text) > self.max_segment:
                self._overflow, self._parts = True, []
            else:
                self._parts.append(text)
                self._client_len += len(text)
        return Chunk(text, append)

    @property
    def client_text(self) -> str:
        return "".join(self._parts)

    @property
    def lossy(self) -> bool:
        """The client's artifact may be missing text (dropped or beyond the tracked size)."""
        return self._dropping or self._overflow

    def matches(self, answer: str) -> bool:
        """The client's artifact already equals ``answer`` (ignoring trailing whitespace)."""
        return (self.sent_any and not self.lossy
                and self.client_text.rstrip() == answer.rstrip())

    # -- lifecycle -----------------------------------------------------------

    def attach(self, source, run_id: str) -> bool:
        """Subscribe through ``source(run_id, listener) -> (open_segment, unsubscribe) | None``."""
        try:
            attached = source(run_id, self.on_token)
        except Exception:
            logger.debug("A2A token source failed", exc_info=True)
            return False
        if not attached:
            return False
        buffered, self._unsubscribe = attached
        self.seed(buffered)
        return True

    def close(self) -> None:
        unsubscribe, self._unsubscribe = self._unsubscribe, None
        if unsubscribe is not None:
            try:
                unsubscribe()
            except Exception:  # pragma: no cover
                logger.debug("A2A token unsubscribe failed", exc_info=True)
