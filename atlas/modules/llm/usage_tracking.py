"""Provider-reported token usage for the LLM calls of one chat turn (issue #877).

A turn opens a :class:`UsageSink` with :func:`usage_scope`; every LLM call made
inside it (the turn's own calls, agent steps, compaction summaries) adds what
the provider reported. Calls outside a scope record nothing, and a provider
that reports no usage simply leaves the sink empty -- the UI then shows the
estimate alone, labelled as such.

Since issue #1328 the sink also keeps one record per provider call
(:meth:`UsageSink.add_invocation`): the model that answered, the agent step it
belongs to, latency and time to first token, finish reason and outcome, and
the cached and reasoning token counts when the provider reports them. The turn
summary written onto the persisted assistant message is built from these
records (``atlas.domain.messages.message_usage``). A value the provider did
not report stays ``None`` -- unknown is never written as zero.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional

# A turn that loops far longer than any configured agent budget still keeps a
# bounded record; the totals keep counting past the cap.
MAX_RECORDED_INVOCATIONS = 200
# Per-call values summed into the turn's aggregate.
AGGREGATED_FIELDS = ("input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens", "latency_ms")


def _count(container: Any, name: str) -> Optional[int]:
    """One non-negative int out of a usage block (object or dict), else None."""
    if container is None:
        return None
    value = container.get(name) if isinstance(container, dict) else getattr(container, name, None)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def cached_prompt_tokens(usage: Any) -> Optional[int]:
    """Prompt tokens served from the provider's cache, when reported.

    OpenAI-style providers nest it under ``prompt_tokens_details``; LiteLLM
    maps Anthropic's prompt cache read to ``cache_read_input_tokens``.
    """
    if usage is None:
        return None
    details = usage.get("prompt_tokens_details") if isinstance(usage, dict) else getattr(
        usage, "prompt_tokens_details", None
    )
    for source, name in ((details, "cached_tokens"), (usage, "cache_read_input_tokens")):
        count = _count(source, name)
        if count is not None:
            return count
    return None


def reasoning_output_tokens(usage: Any) -> Optional[int]:
    """Output tokens spent on reasoning, when reported (see litellm_caller)."""
    if usage is None:
        return None
    details = usage.get("completion_tokens_details") if isinstance(usage, dict) else getattr(
        usage, "completion_tokens_details", None
    )
    for source, name in ((details, "reasoning_tokens"), (usage, "reasoning_tokens"), (usage, "thinking_tokens")):
        count = _count(source, name)
        if count is not None:
            return count
    return None


@dataclass
class UsageSink:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0
    # The prompt size of the most recent reported call: the provider's own
    # count of the latest request, the best check on the running estimate.
    last_prompt_tokens: Optional[int] = None
    # Per-call records (issue #1328). ``invocation_count`` keeps counting
    # after the list reaches MAX_RECORDED_INVOCATIONS, and so does
    # ``_aggregate``: the turn summary is built from it, so a turn longer than
    # the cap is still attributed to its final call and fully counted.
    invocations: List[Dict[str, Any]] = field(default_factory=list)
    invocation_count: int = 0
    last_invocation_id: Optional[str] = None
    _aggregate: Dict[str, Any] = field(default_factory=dict)

    def add(self, prompt_tokens: Any, completion_tokens: Any) -> None:
        prompt = prompt_tokens if isinstance(prompt_tokens, int) and prompt_tokens >= 0 else None
        completion = completion_tokens if isinstance(completion_tokens, int) and completion_tokens >= 0 else None
        if prompt is None and completion is None:
            return
        self.calls += 1
        if prompt is not None:
            self.prompt_tokens += prompt
            self.last_prompt_tokens = prompt
        if completion is not None:
            self.completion_tokens += completion

    def add_invocation(self, record: Dict[str, Any]) -> str:
        """Keep one provider call's record; returns its invocation id."""
        invocation_id = record.get("invocation_id") or str(uuid.uuid4())
        record["invocation_id"] = invocation_id
        self.invocation_count += 1
        if len(self.invocations) < MAX_RECORDED_INVOCATIONS:
            self.invocations.append(record)
        self.last_invocation_id = invocation_id
        self._fold(record)
        return invocation_id

    def _fold(self, record: Dict[str, Any]) -> None:
        agg = self._aggregate
        for name in AGGREGATED_FIELDS:
            value = _non_negative(record.get(name))
            if value is not None:
                agg[name] = (agg.get(name) or 0) + value
        if agg.get("time_to_first_token_ms") is None:
            agg["time_to_first_token_ms"] = _non_negative(record.get("time_to_first_token_ms"))
        if record.get("status") == "error":
            agg["failed_calls"] = agg.get("failed_calls", 0) + 1
            agg["last_error_type"] = record.get("error_type")
        model = record.get("model")
        if isinstance(model, str) and model:
            models = agg.setdefault("models", [])
            if model not in models and len(models) < 50:
                models.append(model)
        agg["last"] = dict(record)
        if record.get("status") == "success":
            agg["last_success"] = dict(record)

    def aggregate(self) -> Dict[str, Any]:
        """Totals and final-call facts over *every* invocation, recorded or not.

        Token and latency totals are None when no call reported them.
        """
        agg = self._aggregate
        return {
            **{name: agg.get(name) for name in AGGREGATED_FIELDS},
            "time_to_first_token_ms": agg.get("time_to_first_token_ms"),
            "failed_calls": agg.get("failed_calls", 0),
            "last_error_type": agg.get("last_error_type"),
            "models": sorted(agg.get("models", [])),
            "last": agg.get("last") or {},
            "last_success": agg.get("last_success"),
        }


_current_sink: ContextVar[Optional[UsageSink]] = ContextVar("atlas_llm_usage_sink", default=None)
# The agent-loop step the running LLM call belongs to (None outside agent mode).
_current_agent_step: ContextVar[Optional[int]] = ContextVar("atlas_llm_agent_step", default=None)


def current_usage_sink() -> Optional[UsageSink]:
    """The sink of the enclosing :func:`usage_scope`, if any."""
    return _current_sink.get()


@contextmanager
def usage_scope(sink: Optional[UsageSink] = None) -> Iterator[UsageSink]:
    sink = sink or UsageSink()
    token = _current_sink.set(sink)
    try:
        yield sink
    finally:
        _current_sink.reset(token)


def set_agent_step(step: Optional[int]) -> None:
    """Attribute the LLM calls that follow to agent-loop step ``step``.

    Set at the top of each agent iteration. The loop runs in its own task
    context, so the value does not leak into the caller's later calls.
    """
    _current_agent_step.set(step if isinstance(step, int) and not isinstance(step, bool) else None)


def current_agent_step() -> Optional[int]:
    return _current_agent_step.get()


def current_invocation_id() -> Optional[str]:
    """The id of the most recent LLM call of this turn (tool rows link to it)."""
    sink = _current_sink.get()
    return sink.last_invocation_id if sink is not None else None


def record_usage(usage: Any) -> None:
    """Add one provider ``usage`` block (object or dict) to the active sink."""
    sink = _current_sink.get()
    if sink is None or usage is None:
        return
    if isinstance(usage, dict):
        sink.add(usage.get("prompt_tokens"), usage.get("completion_tokens"))
    else:
        sink.add(getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None))


def record_invocation(
    usage: Any,
    *,
    model: Optional[str] = None,
    provider: Optional[str] = None,
    provider_model: Optional[str] = None,
    response_model: Optional[str] = None,
    team_id: Optional[str] = None,
    team_name: Optional[str] = None,
    streaming: Optional[bool] = None,
    latency_ms: Optional[int] = None,
    time_to_first_token_ms: Optional[int] = None,
    finish_reason: Optional[str] = None,
    status: str = "success",
    error_type: Optional[str] = None,
) -> Optional[str]:
    """Record one provider call: its token usage and what is known about it.

    Tokens reach the turn totals exactly as :func:`record_usage` adds them, so
    the ``context_usage`` frame is unchanged. Returns the invocation id, or
    None outside a usage scope.
    """
    sink = _current_sink.get()
    if sink is None:
        return None
    record_usage(usage)
    record: Dict[str, Any] = {
        "model": model,
        "provider": provider,
        "provider_model": provider_model,
        "response_model": _bounded(response_model),
        "team_id": team_id,
        "team_name": team_name,
        "agent_step": current_agent_step(),
        "streaming": streaming,
        "input_tokens": _count(usage, "prompt_tokens"),
        "output_tokens": _count(usage, "completion_tokens"),
        "cached_tokens": cached_prompt_tokens(usage),
        "reasoning_tokens": reasoning_output_tokens(usage),
        "latency_ms": _non_negative(latency_ms),
        "time_to_first_token_ms": _non_negative(time_to_first_token_ms),
        "finish_reason": _bounded(finish_reason, 50),
        "status": status,
        "error_type": _bounded(error_type, 100),
    }
    return sink.add_invocation(record)


def _bounded(value: Any, limit: int = 255) -> Optional[str]:
    if not isinstance(value, str) or not value:
        return None
    return value[:limit]


def _non_negative(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


@dataclass
class StreamUsageAccumulator:
    """Merge provider usage snapshots for *one* streaming attempt.

    Providers can repeat cumulative numbers, or report prompt and completion
    separately. Taking the maximum of each independently avoids both double
    counting and losing an earlier nonzero field to a later zero placeholder.
    Keep one accumulator per attempt, since a retry is a separate provider call.
    """

    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    cached_tokens: Optional[int] = None
    reasoning_tokens: Optional[int] = None
    # The provider's own model id, from the first chunk that carries one.
    response_model: Optional[str] = None

    def observe(self, usage: Any) -> None:
        if usage is None:
            return
        for field_name in ("prompt_tokens", "completion_tokens"):
            value = usage.get(field_name) if isinstance(usage, dict) else getattr(usage, field_name, None)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                continue
            self._keep_max(field_name, value)
        cached = cached_prompt_tokens(usage)
        if cached is not None:
            self._keep_max("cached_tokens", cached)
        reasoning = reasoning_output_tokens(usage)
        if reasoning is not None:
            self._keep_max("reasoning_tokens", reasoning)

    def observe_chunk(self, chunk: Any) -> None:
        """Observe one stream chunk: its usage block and the model it names."""
        self.observe(getattr(chunk, "usage", None))
        if self.response_model is None:
            model = getattr(chunk, "model", None)
            if isinstance(model, str) and model:
                self.response_model = model

    def _keep_max(self, field_name: str, value: int) -> None:
        previous = getattr(self, field_name)
        setattr(self, field_name, value if previous is None else max(previous, value))

    def usage_dict(self) -> Dict[str, Any]:
        usage: Dict[str, Any] = {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
        }
        if self.cached_tokens is not None:
            usage["prompt_tokens_details"] = {"cached_tokens": self.cached_tokens}
        if self.reasoning_tokens is not None:
            usage["completion_tokens_details"] = {"reasoning_tokens": self.reasoning_tokens}
        return usage

    def record(self, **details: Any) -> None:
        """Record once, even when the stream failed, emptied, or was closed.

        ``details`` are the call facts :func:`record_invocation` accepts. A
        caller with none to give records the tokens alone (the pre-#1328
        behaviour), so the turn totals never depend on them.
        """
        if not details:
            record_usage(self.usage_dict())
            return
        details.setdefault("response_model", self.response_model)
        record_invocation(self.usage_dict(), streaming=True, **details)


def record_response_usage(response: Any, **details: Any) -> None:
    """Record a non-streaming response: its usage and, given ``details``, the call."""
    usage = getattr(response, "usage", None)
    if not details:
        record_usage(usage)
        return
    choices = getattr(response, "choices", None) or []
    details.setdefault("finish_reason", getattr(choices[0], "finish_reason", None) if choices else None)
    model = getattr(response, "model", None)
    details.setdefault("response_model", model if isinstance(model, str) else None)
    record_invocation(usage, streaming=False, **details)
