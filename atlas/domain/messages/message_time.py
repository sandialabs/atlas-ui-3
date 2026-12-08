"""Tell the model what time it is without changing the system prompt (issues #823, #1275).

Issue #823 gave the model the current date/time, plus an elapsed-time note
after a long pause, by appending both to the system prompt on every request.
Prompt caching (Anthropic, Bedrock, OpenAI) matches requests by exact prefix,
and the system prompt is the first thing in every request, so a timestamp
there changed the whole request whenever turns were a minute or more apart
and nothing could be read from cache (issue #1275).

The time now rides on the user messages instead. Each user message carries a
short ``<message_time>`` tag with the time *that* message was sent, rendered
from its stored timestamp -- never from "now". The latest user message is the
current turn, so its tag is the current time; earlier messages keep exactly the
tag they had when they were the latest one. Every message therefore renders the
same bytes on every turn, and both the system prompt and the earlier turns stay
cacheable. When the gap since the previous user message meets the configured
threshold, the tag also says how long it has been.

Code that uses the user's words for something other than the model call -- a
RAG search query, the tool-synthesis question -- removes the tag first with
:func:`strip_message_time` / :func:`strip_message_times`.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone, tzinfo
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

MESSAGE_TIME_TAG = "message_time"

# Exactly the tag ``MessageTimeAnnotator`` writes, and only at the very start
# of the content, where it always puts it. Anything else -- a user who typed a
# ``<message_time>`` line of their own, anywhere in the message -- is left
# alone.
_TAG_PATTERN = re.compile(
    r"\A<message_time>\d{4}-\d{2}-\d{2} \d{2}:\d{2}"
    r"(?: [^<\n;]*)?(?:; about \d+ minutes after the previous user message)?"
    r"</message_time>(?:\n\n|\Z)"
)


def _resolve_zone(timezone_name: str) -> tzinfo:
    """Return a ``tzinfo`` for ``timezone_name``, falling back to UTC on error."""
    try:
        if not timezone_name or timezone_name == "UTC":
            return timezone.utc
        return ZoneInfo(timezone_name)
    except Exception:
        logger.warning(
            "Unknown SYSTEM_PROMPT_TIMEZONE %r; falling back to UTC",
            timezone_name,
        )
        return timezone.utc


def _as_utc(ts: datetime) -> datetime:
    """Naive timestamps (e.g. from an old persisted row) are treated as UTC."""
    return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts


class MessageTimeAnnotator:
    """Render the ``<message_time>`` tag for a user message.

    Args:
        timezone_name: IANA timezone for the displayed wall-clock time (e.g.
            ``"UTC"``, ``"America/Denver"``). Unknown names fall back to UTC.
        refresh_minutes: Add the elapsed-time note when the gap since the
            previous user message meets/exceeds this many minutes. ``0`` (or
            negative) leaves the note out; the time itself is still shown.
    """

    def __init__(self, timezone_name: str = "UTC", refresh_minutes: int = 5) -> None:
        self.zone = _resolve_zone(timezone_name)
        self.refresh_minutes = refresh_minutes

    def tag(self, sent_at: Optional[datetime], previous_sent_at: Optional[datetime] = None) -> str:
        """Return the tag for a message sent at ``sent_at`` (empty when unknown).

        The result depends only on the two timestamps, so the same message
        renders identically on every later turn.
        """
        if sent_at is None:
            return ""
        sent = _as_utc(sent_at)
        text = sent.astimezone(self.zone).strftime("%Y-%m-%d %H:%M %Z").strip()
        if previous_sent_at is not None and self.refresh_minutes and self.refresh_minutes > 0:
            minutes = (sent - _as_utc(previous_sent_at)).total_seconds() / 60.0
            if minutes >= self.refresh_minutes:
                text += f"; about {int(minutes)} minutes after the previous user message"
        return f"<{MESSAGE_TIME_TAG}>{text}</{MESSAGE_TIME_TAG}>"

    def annotate(self, content: str, sent_at: Optional[datetime], previous_sent_at: Optional[datetime] = None) -> str:
        """Return ``content`` with the message's tag in front of it."""
        tag = self.tag(sent_at, previous_sent_at)
        if not tag:
            return content
        return f"{tag}\n\n{content}" if content else tag


def strip_message_time(text: Any) -> Any:
    """Remove the leading ATLAS ``<message_time>`` tag from ``text``.

    Only the tag :class:`MessageTimeAnnotator` prepends is removed; user text
    is never touched. Non-strings pass through.
    """
    if not isinstance(text, str) or not text.startswith(f"<{MESSAGE_TIME_TAG}>"):
        return text
    return _TAG_PATTERN.sub("", text, count=1)


def strip_message_times(messages: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Copy of ``messages`` with the tags removed from user content.

    Handles plain-string content and lists of content blocks; the input is
    never mutated.
    """
    out: List[Dict[str, Any]] = []
    for msg in messages or []:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            out.append(msg)
            continue
        content = msg.get("content")
        if isinstance(content, str):
            stripped = strip_message_time(content)
            out.append(msg if stripped is content else {**msg, "content": stripped})
        elif isinstance(content, list):
            blocks = [
                {**block, "text": strip_message_time(block.get("text"))}
                if isinstance(block, dict) and block.get("type") == "text" else block
                for block in content
            ]
            out.append({**msg, "content": blocks})
        else:
            out.append(msg)
    return out
