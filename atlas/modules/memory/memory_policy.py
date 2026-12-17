"""Policy for built-in memory: what a well-formed memory and topic look like.

Every memory is one fact: a one-sentence *summary* (what search ranks) plus a
Markdown *body* for detail, filed under at least two topics from a curated
per-partition topic list. These validators are pure functions with no database
access, shared by the model-facing tools and the REST API, so a user and the
model are held to the same shape.

Error messages are written for a model to read and act on: they say what was
wrong and what to do next. The same text is shown to users in the Memory tab.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, List, Optional

MIN_TOPICS_PER_MEMORY = 2
TOPIC_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
TOPIC_NAME_MIN, TOPIC_NAME_MAX = 3, 48
TOPIC_DESCRIPTION_MIN, TOPIC_DESCRIPTION_MAX = 10, 300
TOPIC_JUSTIFICATION_MIN = 20
NEAR_DUPLICATE_RATIO = 0.8
SUMMARY_MIN, SUMMARY_MAX = 15, 240
BODY_MAX = 64 * 1024
REASON_MIN = 10
CONFIDENCE = ("observed", "stated", "inferred")

STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "how", "i", "in", "is", "it",
    "of", "on", "or", "that", "the", "this", "to", "was", "what", "when", "where", "which", "who",
    "with", "you", "your", "me", "my", "we", "our", "do", "does", "did", "about",
})

_ABBREVIATIONS = frozenset({
    "e.g", "eg", "i.e", "ie", "etc", "vs", "cf", "dr", "mr", "mrs", "ms", "st", "no",
    "approx", "min", "max",
})

_RELATIVE_RE = re.compile(r"^(\d+)\s*([hdwmy])$", re.IGNORECASE)
_NO_EXPIRY = frozenset({"", "never", "none", "durable", "permanent"})


class MemoryPolicyError(ValueError):
    """A policy or lookup failure; the message is safe to show to a model or user."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def as_utc(value: Optional[datetime]) -> Optional[datetime]:
    """Normalize a stored timestamp to an aware UTC datetime.

    DuckDB hands back naive datetimes for timezone-aware columns in some
    driver versions; every stored value is UTC, so a naive one is read as UTC.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def iso(value: Optional[datetime]) -> Optional[str]:
    value = as_utc(value)
    return value.strftime("%Y-%m-%dT%H:%M:%SZ") if value else None


def parse_when(value: str, now: datetime) -> datetime:
    """Parse ISO-8601 or a relative span like ``12h``, ``7d``, ``2w``, ``6m``, ``1y``."""
    text = str(value).strip()
    match = _RELATIVE_RE.match(text)
    if match:
        count, unit = int(match.group(1)), match.group(2).lower()
        hours = {"h": 1, "d": 24, "w": 24 * 7, "m": 24 * 30, "y": 24 * 365}[unit] * count
        try:
            return now + timedelta(hours=hours)
        except OverflowError as exc:
            raise MemoryPolicyError(
                f"time {value!r} is too far in the future; use a date before the year 9999"
            ) from exc
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise MemoryPolicyError(
            f"could not parse time {value!r}; use ISO-8601 (2026-12-31 or 2026-12-31T08:00:00Z) "
            "or a relative span like 12h, 7d, 2w, 6m, 1y"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone(timezone.utc)
    except OverflowError as exc:
        # e.g. 9999-12-31T23:59:59-01:00 is past datetime.max once in UTC.
        raise MemoryPolicyError(
            f"time {value!r} is out of range once converted to UTC; "
            "use a date between the years 0002 and 9998"
        ) from exc


def parse_expiry(value: Optional[str], now: datetime) -> Optional[datetime]:
    """Validate an optional expiry; ``None``/``never``/``durable`` mean no expiry."""
    if value is None or str(value).strip().lower() in _NO_EXPIRY:
        return None
    when = parse_when(value, now)
    if when <= now:
        raise MemoryPolicyError(
            f"expires_at {value!r} resolves to {iso(when)}, which is not in the future"
        )
    return when


def validate_summary(summary: str) -> str:
    text = " ".join(str(summary or "").split())
    if len(text) < SUMMARY_MIN:
        raise MemoryPolicyError(
            f"summary is too short ({len(text)} chars; minimum {SUMMARY_MIN}); "
            "state the fact in one full sentence"
        )
    if len(text) > SUMMARY_MAX:
        raise MemoryPolicyError(
            f"summary is too long ({len(text)} chars; maximum {SUMMARY_MAX}); "
            "keep it to one sentence and put detail in body"
        )
    if text[-1] not in ".!?":
        raise MemoryPolicyError("summary must be one complete sentence ending with a period")
    # A terminator followed by whitespace starts a second sentence unless the
    # word before it is one of the listed abbreviations ("e.g.", "etc.").
    # Nothing else is exempt: "port 8080. It restarts nightly." is two.
    for match in re.finditer(r"(\S+)[.!?]\s+\S", text[:-1]):
        word = match.group(1).lower().rstrip(".!?")
        if word in _ABBREVIATIONS:
            continue
        raise MemoryPolicyError("summary must be exactly one sentence; move the rest into body")
    return text


def validate_body(body: str) -> str:
    text = str(body or "").strip("\n")
    if not text.strip():
        raise MemoryPolicyError(
            "body must not be empty; if the summary says it all, repeat it as the body"
        )
    if len(text.encode("utf-8")) > BODY_MAX:
        raise MemoryPolicyError(
            f"body exceeds {BODY_MAX // 1024} KB; split it into several memories"
        )
    return text


def validate_topic_name(name: str) -> str:
    slug = str(name or "").strip().lower()
    if not (TOPIC_NAME_MIN <= len(slug) <= TOPIC_NAME_MAX) or not TOPIC_NAME_RE.match(slug):
        raise MemoryPolicyError(
            f"topic name {name!r} is invalid; use {TOPIC_NAME_MIN}-{TOPIC_NAME_MAX} lowercase "
            "letters, digits and single hyphens, e.g. 'deployment-notes'"
        )
    return slug


def validate_topic_description(description: str) -> str:
    text = " ".join(str(description or "").split())
    if not (TOPIC_DESCRIPTION_MIN <= len(text) <= TOPIC_DESCRIPTION_MAX):
        raise MemoryPolicyError(
            f"description must be {TOPIC_DESCRIPTION_MIN}-{TOPIC_DESCRIPTION_MAX} characters "
            "describing what belongs in the topic"
        )
    return text


def validate_justification(justification: str) -> str:
    text = " ".join(str(justification or "").split())
    if len(text) < TOPIC_JUSTIFICATION_MIN:
        raise MemoryPolicyError(
            f"justification must be at least {TOPIC_JUSTIFICATION_MIN} characters explaining "
            "why no existing topic fits"
        )
    return text


def validate_reason(reason: str, what: str = "reason") -> str:
    text = " ".join(str(reason or "").split())
    if len(text) < REASON_MIN:
        raise MemoryPolicyError(f"{what} must explain why in at least {REASON_MIN} characters")
    return text


def validate_confidence(confidence: Optional[str]) -> str:
    value = (confidence or "stated").strip().lower()
    if value not in CONFIDENCE:
        raise MemoryPolicyError(f"confidence must be one of {', '.join(CONFIDENCE)}")
    return value


def split_topic_string(text: str) -> List[str]:
    """Topic names from one string: names never hold commas or spaces, so
    ``"ops"``, ``"ops, deploy"`` and ``"ops deploy"`` all mean what they say,
    rather than being iterated character by character."""
    return [part for part in re.split(r"[\s,]+", text) if part]


def topic_list_arg(value: Any, field: str) -> Optional[List[str]]:
    """A model-supplied topic list, as a list of strings (``None`` if absent).

    Accepts a list of names or one string of names; anything else is refused
    with a message the model can act on.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return split_topic_string(value)
    if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
        return list(value)
    raise MemoryPolicyError(f"{field} must be a list of topic names, e.g. [\"deploy\", \"ops\"]")


def normalize_topic_list(names: Optional[Iterable[str]]) -> List[str]:
    """Lower-cased, de-duplicated topic names in the order given."""
    if isinstance(names, str):
        names = split_topic_string(names)
    wanted: List[str] = []
    for name in names or []:
        if not isinstance(name, str):
            continue
        slug = name.strip().lower()
        if slug and slug not in wanted:
            wanted.append(slug)
    return wanted


def require_min_topics(names: List[str]) -> None:
    if len(names) < MIN_TOPICS_PER_MEMORY:
        raise MemoryPolicyError(
            f"a memory needs at least {MIN_TOPICS_PER_MEMORY} distinct topics (got {len(names)}); "
            "call atlas_memory_list_topics to pick existing ones or atlas_memory_create_topic to add one"
        )


def stem(token: str) -> str:
    """Crude suffix stripper so 'ports'/'porting'/'ported' meet 'port'."""
    if len(token) > 4:
        for suffix in ("ing", "ed", "s"):
            if token.endswith(suffix):
                return token[: -len(suffix)]
    return token


# A word: a run of Unicode letters, digits or underscores, so "café", "Ölwanne"
# and "設定" are words, not separators.
WORD_RE = re.compile(r"[^\W]+")


def query_terms(query: Optional[str]) -> tuple:
    """(phrases, tokens) from free text: quoted phrases kept, stopwords dropped."""
    text = str(query or "")
    phrases = [p.strip().lower() for p in re.findall(r'"([^"]+)"', text) if p.strip()]
    rest = re.sub(r'"[^"]+"', " ", text)
    tokens = []
    for tok in WORD_RE.findall(rest.lower()):
        if tok in STOPWORDS or len(tok) <= 1 or tok in tokens:
            continue
        tokens.append(tok)
    return phrases, tokens[:12]
