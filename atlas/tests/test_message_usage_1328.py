"""Per-call LLM usage and its summary on the turn's assistant message (issue #1328).

Covers the usage sink's invocation records (unknown stays None), the turn
summary across several calls (an agent turn), agent-step attribution, tool
rows linked to the call that issued them and to the closing reply, and the
streaming and non-streaming callers recording what each call reported.
"""

from types import SimpleNamespace

import pytest

from atlas.domain.messages.message_usage import (
    LLM_USAGE_METADATA_KEY,
    TOOL_INVOCATION_KEY,
    TOOL_RESPONSE_MESSAGE_KEY,
    attach_turn_usage,
    conversation_totals,
    summarize_invocations,
    usage_columns,
)
from atlas.domain.messages.models import ConversationHistory, Message, MessageRole
from atlas.modules.llm.usage_tracking import (
    StreamUsageAccumulator,
    UsageSink,
    cached_prompt_tokens,
    current_invocation_id,
    reasoning_output_tokens,
    record_invocation,
    record_usage,
    set_agent_step,
    usage_scope,
)


def _usage(prompt=None, completion=None, cached=None, reasoning=None):
    usage = {"prompt_tokens": prompt, "completion_tokens": completion}
    if cached is not None:
        usage["prompt_tokens_details"] = {"cached_tokens": cached}
    if reasoning is not None:
        usage["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    return usage


class TestUsageSink:
    def test_invocation_records_tokens_and_identity(self):
        with usage_scope() as sink:
            inv = record_invocation(
                _usage(100, 20, cached=40, reasoning=5),
                model="gpt", provider="openai", latency_ms=120, time_to_first_token_ms=30,
                finish_reason="stop",
            )
        assert inv and sink.last_invocation_id == inv
        assert sink.prompt_tokens == 100 and sink.completion_tokens == 20 and sink.calls == 1
        record = sink.invocations[0]
        assert record["cached_tokens"] == 40 and record["reasoning_tokens"] == 5
        assert record["model"] == "gpt" and record["provider"] == "openai"
        assert record["latency_ms"] == 120 and record["time_to_first_token_ms"] == 30

    def test_unreported_usage_is_unknown_not_zero(self):
        with usage_scope() as sink:
            record_invocation(None, model="m", status="error", error_type="Timeout")
        record = sink.invocations[0]
        assert record["input_tokens"] is None and record["output_tokens"] is None
        assert record["cached_tokens"] is None and record["reasoning_tokens"] is None
        # A failed call is an invocation, but not a reported-usage call.
        assert sink.invocation_count == 1 and sink.calls == 0

    def test_outside_a_scope_nothing_is_recorded(self):
        assert record_invocation(_usage(1, 1)) is None
        assert current_invocation_id() is None

    def test_plain_record_usage_is_unchanged(self):
        with usage_scope() as sink:
            record_usage({"prompt_tokens": 3, "completion_tokens": 2})
        assert (sink.prompt_tokens, sink.completion_tokens, sink.calls) == (3, 2, 1)
        assert sink.invocations == []

    def test_agent_step_is_attributed(self):
        with usage_scope() as sink:
            set_agent_step(2)
            record_invocation(_usage(1, 1))
            set_agent_step(None)
            record_invocation(_usage(1, 1))
        assert [r["agent_step"] for r in sink.invocations] == [2, None]

    def test_cached_and_reasoning_token_shapes(self):
        assert cached_prompt_tokens({"cache_read_input_tokens": 7}) == 7
        assert cached_prompt_tokens(SimpleNamespace(prompt_tokens_details=SimpleNamespace(cached_tokens=3))) == 3
        assert cached_prompt_tokens({"prompt_tokens": 9}) is None
        assert reasoning_output_tokens({"reasoning_tokens": 4}) == 4
        assert reasoning_output_tokens({"completion_tokens": 4}) is None

    def test_stream_accumulator_keeps_max_and_model(self):
        acc = StreamUsageAccumulator()
        acc.observe_chunk(SimpleNamespace(usage=None, model="provider-model-1"))
        acc.observe_chunk(SimpleNamespace(usage=_usage(10, 2, cached=4), model="other"))
        acc.observe_chunk(SimpleNamespace(usage=_usage(10, 5, reasoning=1), model=None))
        with usage_scope() as sink:
            acc.record(model="m", status="success")
        record = sink.invocations[0]
        assert record["response_model"] == "provider-model-1"
        assert (record["input_tokens"], record["output_tokens"]) == (10, 5)
        assert record["cached_tokens"] == 4 and record["reasoning_tokens"] == 1
        assert record["streaming"] is True


class TestSummary:
    def test_agent_turn_sums_every_call(self):
        sink = UsageSink()
        with usage_scope(sink):
            set_agent_step(1)
            record_invocation(_usage(100, 10, cached=50), model="m", provider="p", latency_ms=100,
                              time_to_first_token_ms=40, finish_reason="tool_calls")
            set_agent_step(2)
            record_invocation(None, model="m", provider="p", latency_ms=5, status="error", error_type="Timeout")
            record_invocation(_usage(200, 30), model="m", provider="p", latency_ms=300,
                              time_to_first_token_ms=60, finish_reason="stop")
            set_agent_step(None)
        summary = summarize_invocations(sink.invocations, sink.invocation_count)
        assert summary["llm_calls"] == 3 and summary["failed_calls"] == 1
        assert summary["input_tokens"] == 300 and summary["output_tokens"] == 40
        # Only the first call reported a cache hit; the total is what is known.
        assert summary["cached_tokens"] == 50
        assert summary["reasoning_tokens"] is None
        assert summary["latency_ms"] == 405
        assert summary["time_to_first_token_ms"] == 40
        assert summary["finish_reason"] == "stop" and summary["status"] == "completed"
        assert [c["agent_step"] for c in summary["invocations"]] == [1, 2, 2]
        assert len({c["invocation_id"] for c in summary["invocations"]}) == 3

    def test_no_calls_is_no_summary(self):
        assert summarize_invocations([], 0) is None

    def test_turn_status_wins(self):
        summary = summarize_invocations([{"status": "success"}], 1, "cancelled")
        assert summary["status"] == "cancelled"

    def test_columns_and_totals_keep_unknown(self):
        assert all(v is None for v in usage_columns({}).values())
        cols = usage_columns({LLM_USAGE_METADATA_KEY: {
            "model": "m", "provider": "p", "input_tokens": 5, "output_tokens": -1,
            "llm_calls": True, "status": "completed",
        }})
        assert cols["llm_model"] == "m" and cols["input_tokens"] == 5
        # Invalid values are dropped, never coerced to zero.
        assert cols["output_tokens"] is None and cols["llm_call_count"] is None
        totals = conversation_totals([cols, usage_columns({})])
        assert totals["total_input_tokens"] == 5 and totals["total_output_tokens"] is None
        assert all(v is None for v in conversation_totals([usage_columns({})]).values())


class TestAttach:
    def _turn(self):
        history = ConversationHistory()
        earlier = Message(role=MessageRole.ASSISTANT, content="old answer")
        history.add_message(Message(role=MessageRole.USER, content="q0"))
        history.add_message(earlier)
        pre = {m.id for m in history.messages}
        history.add_message(Message(role=MessageRole.USER, content="q1"))
        tool = Message(role=MessageRole.TOOL, content="Tool call: x",
                       metadata={"message_type": "tool_call", TOOL_INVOCATION_KEY: "inv-1"})
        history.add_message(tool)
        reply = Message(role=MessageRole.ASSISTANT, content="answer")
        history.add_message(reply)
        return history, pre, earlier, tool, reply

    def test_summary_lands_on_the_closing_reply_and_links_tools(self):
        history, pre, earlier, tool, reply = self._turn()
        sink = UsageSink()
        with usage_scope(sink):
            record_invocation(_usage(1, 2), model="m")
        assert attach_turn_usage(history.messages, pre, sink) is reply
        assert reply.metadata[LLM_USAGE_METADATA_KEY]["output_tokens"] == 2
        assert tool.metadata[TOOL_RESPONSE_MESSAGE_KEY] == str(reply.id)
        assert LLM_USAGE_METADATA_KEY not in earlier.metadata

    def test_a_turn_without_a_reply_relabels_nothing(self):
        history, _, earlier, _, reply = self._turn()
        pre = {m.id for m in history.messages}  # nothing new this turn
        sink = UsageSink()
        with usage_scope(sink):
            record_invocation(_usage(9, 9), model="summarizer")
        assert attach_turn_usage(history.messages, pre, sink) is None
        assert LLM_USAGE_METADATA_KEY not in reply.metadata
        assert LLM_USAGE_METADATA_KEY not in earlier.metadata


class TestToolRecorderTiming:
    @pytest.mark.asyncio
    async def test_tool_rows_carry_timing_and_invocation(self):
        from atlas.application.chat.utilities.tool_history import ToolCallRecorder

        recorder = ToolCallRecorder(None)
        with usage_scope():
            inv = record_invocation(_usage(1, 1), model="m")
            await recorder({"type": "tool_start", "tool_call_id": "c1", "tool_name": "srv_t", "arguments": {}})
            await recorder({"type": "tool_complete", "tool_call_id": "c1", "tool_name": "srv_t",
                            "success": True, "result": "ok"})
        history = ConversationHistory()
        recorder.flush(history)
        meta = history.messages[0].metadata
        assert meta[TOOL_INVOCATION_KEY] == inv
        assert meta["started_at"] and meta["completed_at"]
        assert isinstance(meta["duration_ms"], int) and meta["duration_ms"] >= 0
        assert "_started_ns" not in meta


class TestCallersRecordInvocations:
    @pytest.mark.parametrize("with_tools", [False, True])
    @pytest.mark.asyncio
    async def test_streaming_records_model_ttft_and_finish(self, monkeypatch, with_tools):
        from atlas.modules.config.models import LLMConfig
        from atlas.modules.llm import litellm_streaming
        from atlas.modules.llm.litellm_caller import LiteLLMCaller

        cfg = LLMConfig.model_validate({"models": {"test": {
            "model_name": "openai/test-model",
            "model_url": "http://127.0.0.1:1/v1",
            "api_key": "synthetic-only",
            "max_tokens": 10,
            "request_stream_usage": True,
        }}})
        caller = LiteLLMCaller(llm_config=cfg)

        async def fake_completion(**kwargs):
            async def response():
                yield SimpleNamespace(
                    model="test-model-2026",
                    choices=[SimpleNamespace(delta=SimpleNamespace(content="hi", tool_calls=None),
                                             finish_reason="stop")],
                    usage=_usage(7, 3, cached=2),
                )
            return response()

        monkeypatch.setattr(litellm_streaming, "acompletion", fake_completion)
        messages = [{"role": "user", "content": "hello"}]
        with usage_scope() as sink:
            if with_tools:
                tools = [{"type": "function", "function": {
                    "name": "noop", "description": "no operation",
                    "parameters": {"type": "object", "properties": {}},
                }}]
                [x async for x in caller.stream_with_tools("test", messages, tools)]
            else:
                [x async for x in caller.stream_plain("test", messages)]
        assert sink.prompt_tokens == 7 and sink.calls == 1
        record = sink.invocations[0]
        assert record["model"] == "test" and record["provider"] == "openai"
        assert record["provider_model"] == "openai/test-model"
        assert record["response_model"] == "test-model-2026"
        assert record["cached_tokens"] == 2 and record["finish_reason"] == "stop"
        assert record["status"] == "success" and record["streaming"] is True
        assert isinstance(record["time_to_first_token_ms"], int)

    @pytest.mark.asyncio
    async def test_non_streaming_retry_counts_each_attempt(self, monkeypatch):
        from atlas.modules.llm import litellm_caller as caller_module
        from atlas.modules.llm.litellm_caller import LiteLLMCaller

        attempts = []

        async def fake_acompletion(**kwargs):
            attempts.append(kwargs)
            if len(attempts) == 1:
                raise RuntimeError("503 server error")
            return SimpleNamespace(
                model="served-model",
                usage=_usage(11, 4),
                choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(tool_calls=None))],
            )

        async def no_sleep(_):
            return None

        monkeypatch.setattr(caller_module, "acompletion", fake_acompletion)
        monkeypatch.setattr(caller_module.asyncio, "sleep", no_sleep)
        caller = LiteLLMCaller.__new__(LiteLLMCaller)
        with usage_scope() as sink:
            await caller._acompletion_with_retry(atlas_model="m", model="openai/x", messages=[])
        assert "atlas_model" not in attempts[0]
        assert [r["status"] for r in sink.invocations] == ["error", "success"]
        assert sink.invocations[0]["input_tokens"] is None
        assert sink.invocations[1]["response_model"] == "served-model"
        summary = summarize_invocations(sink.invocations, sink.invocation_count)
        assert summary["llm_calls"] == 2 and summary["input_tokens"] == 11


class TestRecordCap:
    def test_totals_and_final_call_survive_the_record_cap(self):
        from atlas.modules.llm.usage_tracking import MAX_RECORDED_INVOCATIONS

        history = ConversationHistory()
        pre = {m.id for m in history.messages}
        reply = Message(role=MessageRole.ASSISTANT, content="done")
        history.add_message(reply)
        sink = UsageSink()
        calls = MAX_RECORDED_INVOCATIONS + 1
        with usage_scope(sink):
            for i in range(calls):
                last = i == calls - 1
                record_invocation(
                    _usage(10, 1), model="final" if last else "m", latency_ms=1,
                    finish_reason="stop" if last else "tool_calls",
                )
        attach_turn_usage(history.messages, pre, sink)
        summary = reply.metadata[LLM_USAGE_METADATA_KEY]
        assert len(summary["invocations"]) == MAX_RECORDED_INVOCATIONS
        assert summary["invocations_truncated"] is True
        assert summary["llm_calls"] == calls
        assert summary["input_tokens"] == 10 * calls and summary["output_tokens"] == calls
        assert summary["latency_ms"] == calls
        assert summary["model"] == "final" and summary["finish_reason"] == "stop"
        assert summary["models"] == ["final", "m"]


class TestCallOutcomes:
    def test_an_empty_stream_is_an_error_not_a_success(self):
        from atlas.modules.llm.litellm_streaming import _stream_call_facts

        facts = _stream_call_facts({}, 0, None, None, True, "LLMEmptyStreamError")
        assert facts["status"] == "error"
        assert _stream_call_facts({}, 0, None, "stop", True, None)["status"] == "success"
        assert _stream_call_facts({}, 0, None, None, False, None)["status"] == "cancelled"

    @pytest.mark.asyncio
    async def test_a_cancelled_non_streaming_call_is_recorded(self, monkeypatch):
        import asyncio

        from atlas.modules.llm import litellm_caller as caller_module
        from atlas.modules.llm.litellm_caller import LiteLLMCaller

        started = asyncio.Event()

        async def hanging_acompletion(**kwargs):
            started.set()
            await asyncio.sleep(3600)

        monkeypatch.setattr(caller_module, "acompletion", hanging_acompletion)
        caller = LiteLLMCaller.__new__(LiteLLMCaller)
        sink = UsageSink()

        async def call():
            with usage_scope(sink):
                await caller._acompletion_with_retry(atlas_model="m", model="openai/x", messages=[])

        task = asyncio.create_task(call())
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert [r["status"] for r in sink.invocations] == ["cancelled"]
        assert sink.invocations[0]["input_tokens"] is None and sink.invocations[0]["model"] == "m"


@pytest.mark.asyncio
async def test_retry_backoff_is_not_counted_as_call_latency(monkeypatch):
    """A failed streaming attempt's latency ends when it raised, not after the backoff."""
    from atlas.modules.config.models import LLMConfig
    from atlas.modules.llm import litellm_streaming
    from atlas.modules.llm.litellm_caller import LiteLLMCaller

    cfg = LLMConfig.model_validate({"models": {"test": {
        "model_name": "openai/test-model", "model_url": "http://127.0.0.1:1/v1",
        "api_key": "synthetic-only", "max_tokens": 10,
    }}})
    caller = LiteLLMCaller(llm_config=cfg)
    calls = []

    async def flaky_completion(**kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("503 server error")

        async def response():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="hi", tool_calls=None),
                                         finish_reason="stop")],
                usage=None,
            )
        return response()

    real_sleep = litellm_streaming.asyncio.sleep
    clock = {"skew": 0}
    real_ns = litellm_streaming.time.monotonic_ns

    async def slow_backoff(delay):
        clock["skew"] += 30_000 * 1_000_000  # a 30 s backoff, without waiting
        await real_sleep(0)

    monkeypatch.setattr(litellm_streaming, "acompletion", flaky_completion)
    monkeypatch.setattr(litellm_streaming.asyncio, "sleep", slow_backoff)
    monkeypatch.setattr(litellm_streaming.time, "monotonic_ns", lambda: real_ns() + clock["skew"])
    with usage_scope() as sink:
        [x async for x in caller.stream_plain("test", [{"role": "user", "content": "q"}])]
    assert [r["status"] for r in sink.invocations] == ["error", "success"]
    assert all(r["latency_ms"] < 30_000 for r in sink.invocations)
