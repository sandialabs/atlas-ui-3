"""Per-message LLM usage and attribution (issue #1328).

A chat turn may make many LLM calls -- an agent turn makes one per step, plus
retries and compaction summaries. Every call is recorded in the turn's
:class:`~atlas.modules.llm.usage_tracking.UsageSink`; when the turn is
committed, :func:`attach_turn_usage` writes one summary of those calls onto
the turn's closing assistant message under ``metadata["llm_usage"]``:

* the model, provider and LiteLLM team that answered;
* input, output, cached and reasoning token totals across *all* calls;
* the number of calls, total LLM latency and the first call's time to first
  token;
* the final finish reason and the turn's outcome;
* one entry per call (``invocations``), each with its own id, agent step,
  tokens and timing, so an agent turn's consumption can be read call by call.

Tool-call rows of the same turn get ``response_message_id`` (the closing
assistant message) next to the ``llm_invocation_id`` the recorder stamped when
the call started, which links call -> result -> response.

Unknown stays unknown: a token count no call reported is ``None``, never 0,
and a message from before this existed simply has no ``llm_usage``.

The frequently queried fields are also written to dedicated columns of
``conversation_messages``; :func:`usage_columns` is the single mapping.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

LLM_USAGE_METADATA_KEY = "llm_usage"
USAGE_SCHEMA_VERSION = 1

# Metadata keys on a tool_call row linking it into the turn (issue #1328).
TOOL_INVOCATION_KEY = "llm_invocation_id"
TOOL_RESPONSE_MESSAGE_KEY = "response_message_id"

TURN_COMPLETED = "completed"
TURN_CANCELLED = "cancelled"
TURN_FAILED = "failed"
_TURN_STATUSES = frozenset({TURN_COMPLETED, TURN_CANCELLED, TURN_FAILED})

_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens")
_INVOCATION_FIELDS = (
    "invocation_id", "agent_step", "model", "provider", "provider_model", "response_model",
    "team_id", "team_name", "streaming", *_TOKEN_FIELDS, "latency_ms",
    "time_to_first_token_ms", "finish_reason", "status", "error_type",
)


def _int_or_none(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _str_or_none(value: Any, limit: int) -> Optional[str]:
    if not isinstance(value, str) or not value:
        return None
    return value[:limit]


def _sum_known(values: Iterable[Any]) -> Optional[int]:
    """Sum of the reported values; None when no value was reported at all."""
    known = [v for v in (_int_or_none(x) for x in values) if v is not None]
    return sum(known) if known else None


def _aggregate_of(calls: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The aggregate a usage sink keeps, computed from a list of call records."""
    errors = [c for c in calls if c.get("status") == "error"]
    successes = [c for c in calls if c.get("status") == "success"]
    return {
        **{name: _sum_known(c.get(name) for c in calls) for name in (*_TOKEN_FIELDS, "latency_ms")},
        "time_to_first_token_ms": next(
            (c["time_to_first_token_ms"] for c in calls
             if _int_or_none(c.get("time_to_first_token_ms")) is not None),
            None,
        ),
        "failed_calls": len(errors),
        "last_error_type": errors[-1].get("error_type") if errors else None,
        "models": sorted({c["model"] for c in calls if isinstance(c.get("model"), str) and c["model"]}),
        "last": calls[-1] if calls else {},
        "last_success": successes[-1] if successes else None,
    }


def summarize_invocations(
    invocations: List[Dict[str, Any]],
    invocation_count: Optional[int] = None,
    turn_status: Optional[str] = None,
    aggregate: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """One message's usage summary from its turn's call records, or None.

    ``aggregate`` (``UsageSink.aggregate()``) covers every call, including
    those past the record cap; without it the totals come from
    ``invocations`` alone.
    """
    if not invocations and not invocation_count:
        return None
    calls = [{k: inv.get(k) for k in _INVOCATION_FIELDS} for inv in invocations]
    agg = aggregate if isinstance(aggregate, dict) else _aggregate_of(calls)
    last = agg.get("last") or {}
    primary = agg.get("last_success") or last
    if turn_status in _TURN_STATUSES:
        status = turn_status
    elif last.get("status") == "error":
        status = TURN_FAILED
    elif last.get("status") == "cancelled":
        status = TURN_CANCELLED
    else:
        status = TURN_COMPLETED
    failed = _int_or_none(agg.get("failed_calls")) or 0
    summary: Dict[str, Any] = {
        "schema_version": USAGE_SCHEMA_VERSION,
        "model": primary.get("model"),
        "provider": primary.get("provider"),
        "provider_model": primary.get("provider_model"),
        "response_model": primary.get("response_model"),
        "team_id": primary.get("team_id"),
        "team_name": primary.get("team_name"),
        "models": list(agg.get("models") or []),
        "llm_calls": max(invocation_count or 0, len(calls)),
        "failed_calls": failed,
        **{name: _int_or_none(agg.get(name)) for name in _TOKEN_FIELDS},
        "latency_ms": _int_or_none(agg.get("latency_ms")),
        "time_to_first_token_ms": _int_or_none(agg.get("time_to_first_token_ms")),
        "finish_reason": last.get("finish_reason"),
        "status": status,
        "error_type": agg.get("last_error_type") if failed and status != TURN_COMPLETED else None,
        "invocations": calls,
    }
    if invocation_count and invocation_count > len(calls):
        summary["invocations_truncated"] = True
    return summary


def _is_display_only(message: Any) -> bool:
    from atlas.domain.messages.models import DISPLAY_ONLY_MESSAGE_TYPES

    return (getattr(message, "metadata", None) or {}).get("message_type") in DISPLAY_ONLY_MESSAGE_TYPES


def attach_turn_usage(
    messages: List[Any],
    pre_turn_ids: Optional[Iterable[Any]],
    sink: Any,
    turn_status: Optional[str] = None,
) -> Optional[Any]:
    """Write the turn's usage onto its closing assistant message.

    ``pre_turn_ids`` are the ids of the messages that existed before the turn
    ran: only a message this turn added can receive the summary, so a turn
    that produced no reply (a manual compaction, a refused prompt) never
    relabels an earlier answer. Returns the message written to, or None.
    """
    if sink is None or not messages:
        return None
    existing = set(pre_turn_ids or ())
    new_messages = [m for m in messages if getattr(m, "id", None) not in existing]
    closing = None
    for message in reversed(new_messages):
        role = getattr(getattr(message, "role", None), "value", None)
        if role == "assistant" and not _is_display_only(message):
            closing = message
            break
    if closing is None:
        return None
    aggregate = sink.aggregate() if callable(getattr(sink, "aggregate", None)) else None
    summary = summarize_invocations(
        list(getattr(sink, "invocations", []) or []),
        getattr(sink, "invocation_count", None),
        turn_status,
        aggregate,
    )
    if summary is None:
        return closing
    closing.metadata[LLM_USAGE_METADATA_KEY] = summary
    for message in new_messages:
        metadata = getattr(message, "metadata", None)
        if isinstance(metadata, dict) and metadata.get("message_type") == "tool_call":
            metadata.setdefault(TOOL_RESPONSE_MESSAGE_KEY, str(closing.id))
    return closing


# Column name -> (summary key, kind, string limit)
_COLUMN_MAP = (
    ("llm_provider", "provider", "str", 100),
    ("llm_model", "model", "str", 255),
    ("input_tokens", "input_tokens", "int", None),
    ("output_tokens", "output_tokens", "int", None),
    ("cached_tokens", "cached_tokens", "int", None),
    ("reasoning_tokens", "reasoning_tokens", "int", None),
    ("llm_call_count", "llm_calls", "int", None),
    ("latency_ms", "latency_ms", "int", None),
    ("time_to_first_token_ms", "time_to_first_token_ms", "int", None),
    ("finish_reason", "finish_reason", "str", 50),
    ("response_status", "status", "str", 20),
)
USAGE_COLUMNS = tuple(column for column, *_ in _COLUMN_MAP)


def usage_columns(metadata: Any) -> Dict[str, Any]:
    """Column values for a message's usage summary; every column None when absent."""
    summary = metadata.get(LLM_USAGE_METADATA_KEY) if isinstance(metadata, dict) else None
    if not isinstance(summary, dict):
        return {column: None for column in USAGE_COLUMNS}
    values: Dict[str, Any] = {}
    for column, key, kind, limit in _COLUMN_MAP:
        raw = summary.get(key)
        values[column] = _int_or_none(raw) if kind == "int" else _str_or_none(raw, limit)
    return values


def usage_from_columns(row: Any) -> Optional[Dict[str, Any]]:
    """The public usage view of a stored message row, or None when none recorded."""
    values = {column: getattr(row, column, None) for column in USAGE_COLUMNS}
    if all(value is None for value in values.values()):
        return None
    return {
        "provider": values["llm_provider"],
        "model": values["llm_model"],
        "input_tokens": values["input_tokens"],
        "output_tokens": values["output_tokens"],
        "cached_tokens": values["cached_tokens"],
        "reasoning_tokens": values["reasoning_tokens"],
        "llm_calls": values["llm_call_count"],
        "latency_ms": values["latency_ms"],
        "time_to_first_token_ms": values["time_to_first_token_ms"],
        "finish_reason": values["finish_reason"],
        "status": values["response_status"],
    }


def conversation_totals(column_rows: Iterable[Dict[str, Any]]) -> Dict[str, Optional[int]]:
    """Conversation-level totals over its messages' usage columns.

    A total no message reported is None (unknown), so a conversation saved
    before usage was recorded reads as unknown, not as zero tokens.
    """
    rows = list(column_rows)
    return {
        "total_input_tokens": _sum_known(r.get("input_tokens") for r in rows),
        "total_output_tokens": _sum_known(r.get("output_tokens") for r in rows),
        "total_cached_tokens": _sum_known(r.get("cached_tokens") for r in rows),
        "total_reasoning_tokens": _sum_known(r.get("reasoning_tokens") for r in rows),
        "llm_call_count": _sum_known(r.get("llm_call_count") for r in rows),
    }
