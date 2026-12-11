"""Approval settlement and invocation identity (issue #1122)."""

import asyncio
from types import SimpleNamespace

import pytest

from atlas.application.chat.approval_manager import ToolApprovalManager
from atlas.application.chat.approval_resolution import decide_tool_approval
from atlas.application.chat.runs.context import clear_current_run, set_current_run
from atlas.application.chat.runs.execution_state import (
    MemoryExecutionStore,
    approval_storage_key,
    get_execution_store,
    invocation_id,
    public_projection,
    reset_execution_store,
    set_execution_store,
)
from atlas.application.chat.runs.registry import RunRegistry, RunStatus
from atlas.application.chat.utilities.tool_executor import execute_single_tool
from atlas.modules.mcp_tools.mcp_routing import RoutingMixin, _ElicitationRoutingContext

EMAIL = "owner@example.com"
CONV = "conv-approval"
RUN = "run-approval"
TOOL = "approval_gated_tool"


class _FakeToolManager:
    def get_tool_schema(self, tool_name):
        return {"type": "object", "properties": {"value": {"type": "string"}}}

    def get_tools_schema(self, *args, **kwargs):
        return []

    async def execute_tool(self, tool_call_obj, context=None):
        return SimpleNamespace(content="ran", success=True, error=None)


def _call(call_id="call_0"):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=TOOL, arguments='{"value": "x"}'),
    )


def _config():
    return SimpleNamespace(
        app_settings=SimpleNamespace(tool_approval_timeout_seconds=1),
        get_tool_approvals_config=lambda: {"default_requires_approval": True, "tools": {}},
    )


@pytest.fixture
def store():
    memory = MemoryExecutionStore()
    set_execution_store(memory)
    yield memory
    reset_execution_store()
    clear_current_run()


@pytest.fixture
def approval_gate(monkeypatch):
    monkeypatch.setattr(
        "atlas.application.chat.utilities.tool_executor.requires_approval",
        lambda tool_name, cm: (True, True, False),
    )
    monkeypatch.setattr(
        "atlas.application.chat.utilities.tool_executor.resolve_approval_timeout",
        lambda: 0.05,
    )


def _registry():
    registry = RunRegistry()
    record = registry.start(conversation_id=CONV, user_email=EMAIL)
    registry.set_status(record.run_id, RunStatus.RUNNING)
    return registry, record


async def _run_tool(frames, registry, record, session_extra=None):
    async def update_callback(message):
        frames.append(message)
        registry.note_event(record.run_id, message)

    context = {
        "user_email": EMAIL,
        "conversation_id": CONV,
        "session_id": "s1",
        "agent_step": 0,
        "run_id": record.run_id,
    }
    if session_extra:
        context.update(session_extra)
    set_current_run(record.run_id, CONV)
    return await execute_single_tool(
        _call(),
        context,
        _FakeToolManager(),
        update_callback=update_callback,
        config_manager=_config(),
    )


@pytest.mark.asyncio
async def test_timeout_settles_the_run_and_records_the_row(store, approval_gate):
    registry, record = _registry()
    frames = []
    result = await _run_tool(frames, registry, record)
    assert result.success is False
    assert result.error == "Approval timeout"
    errors = [frame for frame in frames if frame.get("type") == "tool_error"]
    assert errors and errors[-1]["status"] == "expired"
    assert errors[-1]["tool_name"] == TOOL
    assert registry.get(record.run_id).status == RunStatus.RUNNING
    projection = public_projection(await store.get(CONV, EMAIL))
    assert projection["pending_requests"] == []
    assert projection["status"] != "waiting_for_input"
    assert projection["invocations"][0]["status"] == "expired"


@pytest.mark.asyncio
async def test_rejection_settles_with_a_failed_row(store, approval_gate, monkeypatch):
    monkeypatch.setattr(
        "atlas.application.chat.utilities.tool_executor.resolve_approval_timeout",
        lambda: 2,
    )
    registry, record = _registry()
    frames = []

    async def update_callback(message):
        frames.append(message)
        registry.note_event(record.run_id, message)
        if message.get("type") == "tool_approval_request":
            from atlas.application.chat.approval_manager import get_approval_manager
            get_approval_manager().handle_approval_response(
                message["tool_call_id"],
                approved=False,
                reason="nope",
                user_email=EMAIL,
                invocation_id=message.get("invocation_id"),
                run_id=record.run_id,
            )

    set_current_run(record.run_id, CONV)
    result = await execute_single_tool(
        _call(),
        {
            "user_email": EMAIL,
            "conversation_id": CONV,
            "session_id": "s1",
            "agent_step": 0,
            "run_id": record.run_id,
        },
        _FakeToolManager(),
        update_callback=update_callback,
        config_manager=_config(),
    )
    assert result.success is False
    assert "nope" in result.content
    assert any(frame.get("status") == "rejected" for frame in frames)
    assert registry.get(record.run_id).status == RunStatus.RUNNING
    projection = public_projection(await store.get(CONV, EMAIL))
    assert projection["invocations"][0]["status"] == "rejected"
    assert projection["pending_requests"] == []


@pytest.mark.asyncio
async def test_timeout_uses_an_approval_that_won_the_race(store, approval_gate):
    frames = []

    async def update_callback(message):
        frames.append(message)
        if message.get("type") == "tool_approval_request":
            await store.put_resolution(
                approval_storage_key(message["invocation_id"], message["tool_call_id"], EMAIL),
                {
                    "approved": True,
                    "arguments": {"value": "x"},
                    "status": "approved",
                    "invocation_id": message["invocation_id"],
                    "tool_call_id": message["tool_call_id"],
                    "user_email": EMAIL,
                },
            )

    set_current_run(RUN, CONV)
    result = await execute_single_tool(
        _call(),
        {"user_email": EMAIL, "conversation_id": CONV, "session_id": "s1", "agent_step": 0, "run_id": RUN},
        _FakeToolManager(),
        update_callback=update_callback,
        config_manager=_config(),
    )
    assert result.success is True
    assert result.content == "ran"


@pytest.mark.asyncio
async def test_cancel_still_drops_the_approval_request(store, monkeypatch):
    monkeypatch.setattr(
        "atlas.application.chat.utilities.tool_executor.requires_approval",
        lambda tool_name, cm: (True, False, False),
    )
    monkeypatch.setattr(
        "atlas.application.chat.utilities.tool_executor.resolve_approval_timeout",
        lambda: None,
    )
    from atlas.application.chat.approval_manager import get_approval_manager
    manager = get_approval_manager()
    seen = asyncio.Event()

    async def update_callback(message):
        if message.get("type") == "tool_approval_request":
            seen.set()

    set_current_run(RUN, CONV)
    task = asyncio.create_task(execute_single_tool(
        _call("call_cancel"),
        {"user_email": EMAIL, "conversation_id": CONV, "session_id": "s1", "agent_step": 2, "run_id": RUN},
        _FakeToolManager(),
        update_callback=update_callback,
        config_manager=_config(),
    ))
    await asyncio.wait_for(seen.wait(), timeout=5)
    task.cancel()
    outcome = None
    try:
        outcome = await task
    except asyncio.CancelledError:
        outcome = "cancelled"
    assert outcome == "cancelled"
    assert manager.find_open_request("call_cancel", invocation_id(RUN, 2, "call_cancel"), RUN) is None


@pytest.mark.asyncio
async def test_two_call_ids_do_not_clobber_and_a_duplicate_is_not_false():
    manager = ToolApprovalManager()
    first = manager.create_approval_request("call_0", "a", {}, user_email=EMAIL, invocation_id="run:0:call_0", run_id="run")
    second = manager.create_approval_request("call_0", "b", {}, user_email=EMAIL, invocation_id="run:1:call_0", run_id="run")
    assert first is not second
    assert manager.handle_approval_response("call_0", True, user_email=EMAIL) is False
    assert manager.handle_approval_response(
        "call_0", True, user_email=EMAIL, invocation_id="run:0:call_0",
    ) is True
    duplicate = manager.handle_approval_response(
        "call_0", False, user_email=EMAIL, invocation_id="run:0:call_0",
    )
    assert isinstance(duplicate, dict)
    assert duplicate["already_resolved"] is True
    assert duplicate["approved"] is True
    assert duplicate is not True
    assert manager.handle_approval_response("only", True, user_email=EMAIL) is False
    lone = manager.create_approval_request("only", "c", {}, user_email=EMAIL)
    assert manager.handle_approval_response("only", True, user_email=EMAIL) is True
    assert lone.future.done()
    # Two outstanding call_0 requests: a bare id must not drop both.
    manager.cleanup_request("call_0")
    assert "run:0:call_0" in manager.get_pending_requests()
    assert "run:1:call_0" in manager.get_pending_requests()
    manager.cleanup_request("run:1:call_0")
    assert "run:1:call_0" not in manager.get_pending_requests()
    assert "run:0:call_0" in manager.get_pending_requests()


@pytest.mark.asyncio
async def test_decide_accepts_locally_and_dedupes(store):
    from atlas.application.chat.approval_manager import get_approval_manager
    manager = get_approval_manager()
    invocation = invocation_id(RUN, 0, "call_0")
    manager.cleanup_request(invocation)
    manager.cleanup_request("call_0")
    manager.create_approval_request(
        "call_0", TOOL, {"value": "x"}, user_email=EMAIL, invocation_id=invocation, run_id=RUN,
    )
    data = {
        "tool_call_id": "call_0",
        "invocation_id": invocation,
        "run_id": RUN,
        "conversation_id": CONV,
        "approved": True,
    }
    kind, frame = await decide_tool_approval(data, EMAIL)
    assert kind == "accepted" and frame is None
    kind, frame = await decide_tool_approval(data, EMAIL)
    assert kind == "duplicate"
    assert frame["type"] == "tool_approval_settled"
    assert frame["already_resolved"] is True
    assert frame["approved"] is True
    manager.cleanup_request(invocation)


@pytest.mark.asyncio
async def test_shared_rejection_wins_over_a_later_local_approval(store):
    from atlas.application.chat.approval_manager import get_approval_manager
    manager = get_approval_manager()
    invocation = invocation_id(RUN, 0, "call_race")
    manager.cleanup_request(invocation)
    request = manager.create_approval_request(
        "call_race", TOOL, {"value": "original"}, user_email=EMAIL,
        invocation_id=invocation, run_id=RUN,
    )
    await store.put_resolution(approval_storage_key(invocation, "call_race", EMAIL), {
        "approved": False,
        "arguments": {"value": "original"},
        "reason": "nope",
        "status": "rejected",
        "invocation_id": invocation,
        "tool_call_id": "call_race",
        "run_id": RUN,
        "user_email": EMAIL,
    })
    kind, frame = await decide_tool_approval({
        "tool_call_id": "call_race",
        "invocation_id": invocation,
        "run_id": RUN,
        "conversation_id": CONV,
        "approved": True,
        "arguments": {"value": "edited"},
    }, EMAIL)
    assert kind == "duplicate"
    assert frame["approved"] is False
    assert request.future.done()
    assert request.future.result()["approved"] is False
    manager.cleanup_request(invocation)


@pytest.mark.asyncio
async def test_decide_on_a_replica_without_the_future_writes_the_outcome(store):
    invocation = invocation_id(RUN, 0, "call_9")
    await store.apply_event({
        "type": "tool_approval_request",
        "run_id": RUN,
        "conversation_id": CONV,
        "user_email": EMAIL,
        "step": 0,
        "tool_call_id": "call_9",
        "tool_name": TOOL,
        "invocation_id": invocation,
        "arguments": {},
    })
    data = {
        "tool_call_id": "call_9",
        "run_id": RUN,
        "conversation_id": CONV,
        "approved": False,
        "reason": "no",
    }
    kind, frame = await decide_tool_approval(data, EMAIL)
    # Recorded, not accepted: nothing on this replica was waiting, so the
    # websocket handler must not resume a local run for it.
    assert kind == "recorded" and frame["already_resolved"] is False
    stored = await store.read_resolution(approval_storage_key(invocation, "call_9", EMAIL))
    assert stored["approved"] is False
    kind, frame = await decide_tool_approval(data, EMAIL)
    assert kind == "duplicate"
    assert frame["approved"] is False


@pytest.mark.asyncio
async def test_decide_ambiguous_bare_id_is_unknown(store):
    for step in (0, 1):
        await store.apply_event({
            "type": "tool_approval_request",
            "run_id": RUN,
            "conversation_id": CONV,
            "user_email": EMAIL,
            "step": step,
            "tool_call_id": "call_0",
            "tool_name": TOOL,
            "invocation_id": invocation_id(RUN, step, "call_0"),
        })
    kind, frame = await decide_tool_approval(
        {"tool_call_id": "call_0", "conversation_id": CONV, "approved": True},
        EMAIL,
    )
    assert kind == "unknown"
    assert frame["error_type"] == "unknown_tool_approval"


@pytest.mark.asyncio
async def test_untracked_call_ids_do_not_share_a_future():
    manager = ToolApprovalManager()
    first = manager.create_approval_request("call_0", "a", {"n": 1}, user_email=EMAIL)
    second = manager.create_approval_request("call_0", "a", {"n": 2}, user_email="other@example.com")
    assert first is not second
    assert first.future is not second.future
    # Each owner's bare call_0 resolves only that owner's request. Another
    # user's pending call_0 neither blocks it nor gets settled by it.
    assert manager.handle_approval_response("call_0", True, user_email=EMAIL) is True
    assert first.future.done() is True
    assert second.future.done() is False


@pytest.mark.asyncio
async def test_untracked_timeout_does_not_satisfy_the_next_call(store, monkeypatch):
    monkeypatch.setattr(
        "atlas.application.chat.utilities.tool_executor.requires_approval",
        lambda tool_name, cm: (True, False, False),
    )
    monkeypatch.setattr(
        "atlas.application.chat.utilities.tool_executor.resolve_approval_timeout",
        lambda: 0.05,
    )
    clear_current_run()
    timed_out = await execute_single_tool(
        _call("call_0"),
        {"user_email": EMAIL, "conversation_id": CONV, "session_id": "s1"},
        _FakeToolManager(),
        config_manager=_config(),
    )
    assert timed_out.success is False
    assert "timed out" in timed_out.content

    async def approve(message):
        if message.get("type") == "tool_approval_request":
            from atlas.application.chat.approval_manager import get_approval_manager
            get_approval_manager().handle_approval_response(
                message["tool_call_id"], True, user_email="other@example.com",
            )

    fresh = await execute_single_tool(
        _call("call_0"),
        {"user_email": "other@example.com", "conversation_id": CONV, "session_id": "s2"},
        _FakeToolManager(),
        update_callback=approve,
        config_manager=_config(),
    )
    assert fresh.success is True
    assert fresh.content == "ran"


@pytest.mark.asyncio
async def test_other_user_cannot_take_a_stored_approval(store):
    from atlas.application.chat.approval_manager import get_approval_manager
    manager = get_approval_manager()
    invocation = invocation_id(RUN, 0, "call_owned")
    manager.cleanup_request(invocation)
    manager.create_approval_request(
        "call_owned", TOOL, {"value": "secret"}, user_email=EMAIL,
        invocation_id=invocation, run_id=RUN,
    )
    kind, frame = await decide_tool_approval({
        "tool_call_id": "call_owned",
        "invocation_id": invocation,
        "run_id": RUN,
        "approved": True,
        "arguments": {"value": "stolen"},
    }, "other@example.com")
    assert kind == "unknown"
    assert frame["error_type"] == "unknown_tool_approval"
    pending = manager.find_open_request("call_owned", invocation, RUN)
    assert pending is not None and pending.future.done() is False
    manager.cleanup_request(invocation)
    await store.put_resolution(approval_storage_key(invocation, "call_owned", EMAIL), {
        "approved": True,
        "user_email": EMAIL,
        "invocation_id": invocation,
        "tool_call_id": "call_owned",
        "status": "approved",
    })
    kind, frame = await decide_tool_approval({
        "tool_call_id": "call_owned",
        "invocation_id": invocation,
        "run_id": RUN,
        "approved": False,
    }, "other@example.com")
    assert kind == "unknown"
    assert frame["error_type"] == "unknown_tool_approval"


@pytest.mark.asyncio
async def test_elicitation_timeout_emits_a_settle_frame(monkeypatch):
    monkeypatch.setattr(
        "atlas.application.chat.approval_manager.resolve_approval_timeout",
        lambda: 0.05,
    )

    class Host(RoutingMixin):
        def __init__(self):
            self._elicitation_routing = {}

    tool_call = SimpleNamespace(id="call_0", name="ask")
    frames = []

    async def update_cb(message):
        frames.append(message)

    host = Host()
    host._elicitation_routing[("srv", "call_0")] = _ElicitationRoutingContext(
        "srv", tool_call, update_cb, EMAIL,
    )
    handler = host._create_elicitation_handler("srv")
    handshake_era = SimpleNamespace(session=SimpleNamespace(protocol_version="2025-11-25"), meta=None)
    result = await handler("Need a value", None, SimpleNamespace(requestedSchema={}), handshake_era)
    assert result.action == "cancel"
    settled = [frame for frame in frames if frame.get("type") == "tool_error"]
    assert settled
    assert settled[0]["status"] == "expired"
    assert settled[0]["elicitation_id"]
    assert settled[0]["tool_call_id"] == "call_0"
    assert get_execution_store() is not None


@pytest.mark.asyncio
async def test_resent_step_zero_response_does_not_settle_step_one(store):
    # Providers reuse call_0 across steps. A late or re-sent response for the
    # step-0 invocation must not fall back to the step-1 call_0 by its bare id.
    from atlas.application.chat.approval_manager import get_approval_manager
    manager = get_approval_manager()
    step0 = invocation_id(RUN, 0, "call_0")
    step1 = invocation_id(RUN, 1, "call_0")
    first = manager.create_approval_request(
        "call_0", TOOL, {"value": "a"}, user_email=EMAIL, invocation_id=step0, run_id=RUN,
    )
    response0 = {
        "tool_call_id": "call_0", "invocation_id": step0, "run_id": RUN,
        "approved": True, "arguments": {"value": "a"},
    }
    kind, _frame = await decide_tool_approval(response0, EMAIL)
    assert kind == "accepted"
    assert first.future.done()
    manager.cleanup_request(first.storage_key)
    second = manager.create_approval_request(
        "call_0", TOOL, {"value": "b"}, user_email=EMAIL, invocation_id=step1, run_id=RUN,
    )
    try:
        kind, frame = await decide_tool_approval(response0, EMAIL)
        assert kind == "duplicate"
        assert frame["invocation_id"] == step0
        assert second.future.done() is False
        assert await store.read_resolution(approval_storage_key(step1, "call_0", EMAIL)) is None
    finally:
        manager.cleanup_request(second.storage_key)


@pytest.mark.asyncio
async def test_fabricated_invocation_id_writes_no_outcome(store):
    # A response naming an invocation that is not pending must not record an
    # outcome under that id, even when its bare tool_call_id matches a real
    # request. Otherwise it could pre-seed a future invocation's approval.
    from atlas.application.chat.approval_manager import get_approval_manager
    manager = get_approval_manager()
    real = invocation_id(RUN, 0, "call_7")
    forged = invocation_id(RUN, 5, "call_7")
    request = manager.create_approval_request(
        "call_7", TOOL, {"value": "a"}, user_email=EMAIL, invocation_id=real, run_id=RUN,
    )
    try:
        kind, frame = await decide_tool_approval({
            "tool_call_id": "call_7", "invocation_id": forged, "run_id": RUN, "approved": True,
        }, EMAIL)
        assert kind == "unknown"
        assert frame["error_type"] == "unknown_tool_approval"
        assert request.future.done() is False
        assert await store.read_resolution(approval_storage_key(forged, "call_7", EMAIL)) is None
        assert await store.read_resolution(approval_storage_key(real, "call_7", EMAIL)) is None
    finally:
        manager.cleanup_request(request.storage_key)


@pytest.mark.asyncio
async def test_projection_match_without_invocation_writes_nothing(store):
    # The replica scan only records an outcome the executor can observe: an
    # owned pending projection request that has an invocation id.
    await store.apply_event({
        "type": "tool_approval_request", "run_id": RUN, "conversation_id": CONV,
        "user_email": EMAIL, "tool_call_id": "call_9", "tool_name": TOOL, "arguments": {},
    })
    kind, frame = await decide_tool_approval({
        "tool_call_id": "call_9", "conversation_id": CONV, "approved": True,
    }, EMAIL)
    assert kind == "unknown"
    assert frame["error_type"] == "unknown_tool_approval"


@pytest.mark.asyncio
async def test_two_users_bare_call_zero_each_resolve_their_own(store):
    from atlas.application.chat.approval_manager import get_approval_manager
    manager = get_approval_manager()
    mine = manager.create_approval_request("call_0", TOOL, {"value": "a"}, user_email=EMAIL)
    theirs = manager.create_approval_request("call_0", TOOL, {"value": "b"}, user_email="other@example.com")
    try:
        assert manager.find_open_request("call_0", user_email=EMAIL) is mine
        assert manager.find_open_request("call_0", user_email="other@example.com") is theirs
        kind, _ = await decide_tool_approval({"tool_call_id": "call_0", "approved": True}, EMAIL)
        assert kind == "accepted"
        assert mine.future.done() and theirs.future.done() is False
        assert mine.future.result()["arguments"] == {"value": "a"}
        kind, _ = await decide_tool_approval(
            {"tool_call_id": "call_0", "approved": False}, "other@example.com",
        )
        assert kind == "accepted"
        assert theirs.future.result()["approved"] is False
    finally:
        manager.cleanup_request(mine.storage_key)
        manager.cleanup_request(theirs.storage_key)


@pytest.mark.asyncio
async def test_bare_cleanup_only_removes_the_callers_request():
    manager = ToolApprovalManager()
    mine = manager.create_approval_request("call_0", TOOL, {}, user_email=EMAIL)
    theirs = manager.create_approval_request("call_0", TOOL, {}, user_email="other@example.com")
    manager.cleanup_request("call_0", user_email=EMAIL)
    pending = manager.get_pending_requests()
    assert mine.storage_key not in pending
    assert theirs.storage_key in pending
    # A direct key owned by another user is not removed either.
    manager.cleanup_request(theirs.storage_key, user_email=EMAIL)
    assert theirs.storage_key in manager.get_pending_requests()


@pytest.mark.asyncio
async def test_canvas_calls_are_not_projected(store, monkeypatch):
    monkeypatch.setattr(
        "atlas.application.chat.utilities.tool_executor.requires_approval",
        lambda tool_name, cm: (False, True, False),
    )
    frames = []

    async def update_callback(message):
        frames.append(message)

    set_current_run(RUN, CONV)
    call = SimpleNamespace(
        id="call_canvas",
        function=SimpleNamespace(name="atlas_canvas", arguments='{"content": "x"}'),
    )
    await execute_single_tool(
        call,
        {"user_email": EMAIL, "conversation_id": CONV, "session_id": "s1", "agent_step": 0, "run_id": RUN},
        _FakeToolManager(),
        update_callback=update_callback,
        config_manager=_config(),
    )
    # No projection row. The frames still carry invocation identity so a
    # reused provider id does not merge two canvas documents (issue #1157).
    assert await store.get(CONV, EMAIL) is None
    stamped = [frame for frame in frames if frame.get("type") in ("tool_start", "canvas_content", "tool_complete")]
    assert stamped
    assert {frame.get("invocation_id") for frame in stamped} == {invocation_id(RUN, 0, "call_canvas")}
    assert all(frame.get("type") != "invocation" for frame in frames)


@pytest.mark.asyncio
async def test_stop_closes_sleeping_and_running_rows_by_invocation(store):
    # A Stop closes every open row, sleeping and in-progress ones included. The
    # notice names the invocation, so the client closes that row and not an
    # earlier step's call_0, and the projection stops spinning it on reload.
    from atlas.application.chat.utilities.tool_history import ToolCallRecorder
    from atlas.domain.messages.models import ConversationHistory

    set_current_run(RUN, CONV)
    sent = []

    async def inner(payload):
        sent.append(payload)

    recorder = ToolCallRecorder(inner, user_email=EMAIL)
    sleeping = invocation_id(RUN, 1, "call_0")
    running = invocation_id(RUN, 1, "call_1")
    for call_id, name, inv in (("call_0", "atlas_sleep", sleeping), ("call_1", TOOL, running)):
        frame = {
            "type": "tool_start", "tool_call_id": call_id, "tool_name": name,
            "run_id": RUN, "conversation_id": CONV, "step": 1, "invocation_id": inv,
            "arguments": {},
        }
        await store.apply_event({**frame, "user_email": EMAIL})
        await recorder(frame)

    history = ConversationHistory()
    await recorder.unwind(history)

    statuses = {m.metadata["invocation_id"]: m.metadata["status"] for m in history.messages}
    assert statuses == {sleeping: "interrupted", running: "interrupted"}
    notices = [p for p in sent if p.get("type") == "tool_interrupted"]
    assert {n["invocation_id"] for n in notices} == {sleeping, running}
    assert all(n["run_id"] == RUN and n["step"] == 1 for n in notices)
    rows = public_projection(await store.get(CONV, EMAIL))["invocations"]
    assert {row["invocation_id"]: row["status"] for row in rows} == statuses


def test_resume_does_not_guess_when_the_named_run_is_elsewhere():
    # Answering conversation A's call_0 on a replica that does not run A must
    # not clear the same user's paused call_0 in conversation B.
    from atlas.main import _resume_waiting_run

    registry = RunRegistry()
    other = registry.start(conversation_id="conv-b", user_email=EMAIL)
    registry.set_status(other.run_id, RunStatus.RUNNING)
    registry.note_event(other.run_id, {"type": "tool_approval_request", "tool_call_id": "call_0"})
    assert registry.get(other.run_id).status == RunStatus.WAITING_FOR_INPUT
    _resume_waiting_run(registry, EMAIL, {
        "tool_call_id": "call_0", "run_id": "run-on-another-replica", "conversation_id": "conv-a",
    })
    current = registry.get(other.run_id)
    assert current.status == RunStatus.WAITING_FOR_INPUT
    assert len(current.pending_requests) == 1
    # A response that names nothing keeps the old single-waiting-run fallback.
    _resume_waiting_run(registry, EMAIL, {"tool_call_id": "call_0"})
    assert registry.get(other.run_id).status == RunStatus.RUNNING


@pytest.mark.asyncio
async def test_elicitation_timeout_does_not_settle_the_running_tool(store):
    from atlas.application.chat.utilities.tool_history import ToolCallRecorder
    from atlas.domain.messages.models import ConversationHistory

    set_current_run(RUN, CONV)
    inv = invocation_id(RUN, 0, "call_0")
    base = {
        "tool_call_id": "call_0", "tool_name": "ask", "run_id": RUN,
        "conversation_id": CONV, "step": 0, "invocation_id": inv,
    }
    recorder = ToolCallRecorder(None, user_email=EMAIL)
    for frame in (
        {**base, "type": "tool_start", "arguments": {}},
        {**base, "type": "elicitation_request", "elicitation_id": "e1"},
        {**base, "type": "tool_error", "elicitation_id": "e1", "status": "expired",
         "error": "Elicitation timed out"},
    ):
        await store.apply_event({**frame, "user_email": EMAIL})
        await recorder(frame)
    projection = public_projection(await store.get(CONV, EMAIL))
    assert projection["pending_requests"] == []
    assert projection["invocations"][0]["status"] == "in_progress"
    assert projection["activity"] == "executing"
    # A later Stop closes the row as interrupted, not expired.
    history = ConversationHistory()
    recorder.flush(history, mark_incomplete=True)
    assert history.messages[0].metadata["status"] == "interrupted"


@pytest.mark.asyncio
async def test_a_late_answer_to_a_timed_out_approval_says_expired(store):
    # The timeout cancels the local future. A response landing in that window
    # must report the expired outcome the timeout recorded, not "rejected".
    from atlas.application.chat.approval_manager import get_approval_manager
    manager = get_approval_manager()
    inv = invocation_id(RUN, 0, "call_late")
    request = manager.create_approval_request(
        "call_late", TOOL, {}, user_email=EMAIL, invocation_id=inv, run_id=RUN,
    )
    try:
        with pytest.raises(asyncio.TimeoutError):
            await request.wait_for_response(timeout=0.01)
        assert request.future.cancelled()
        await store.put_resolution(approval_storage_key(inv, "call_late", EMAIL), {
            "approved": False, "status": "expired", "user_email": EMAIL,
            "invocation_id": inv, "tool_call_id": "call_late", "run_id": RUN,
        })
        kind, frame = await decide_tool_approval({
            "tool_call_id": "call_late", "invocation_id": inv, "run_id": RUN, "approved": True,
        }, EMAIL)
        assert kind == "duplicate"
        assert frame["status"] == "expired"
        assert frame["approved"] is False
    finally:
        manager.cleanup_request(request.storage_key)


@pytest.mark.asyncio
async def test_a_recorded_answer_is_accepted_when_the_executor_moved_on_first(store, monkeypatch):
    # The shared-store poll can see this response's outcome and clean up the
    # local request before handle_approval_response runs. The tool runs with
    # this answer, so the user must not get unknown_tool_approval.
    from atlas.application.chat.approval_manager import get_approval_manager
    manager = get_approval_manager()
    inv = invocation_id(RUN, 0, "call_race")
    request = manager.create_approval_request(
        "call_race", TOOL, {}, user_email=EMAIL, invocation_id=inv, run_id=RUN,
    )

    def gone(*_args, **_kwargs):
        manager.cleanup_request(request.storage_key)
        return False

    monkeypatch.setattr(manager, "handle_approval_response", gone)
    kind, frame = await decide_tool_approval({
        "tool_call_id": "call_race", "invocation_id": inv, "run_id": RUN, "approved": True,
    }, EMAIL)
    assert kind == "accepted" and frame is None
    stored = await store.read_resolution(approval_storage_key(inv, "call_race", EMAIL))
    assert stored["approved"] is True


@pytest.mark.asyncio
async def test_parallel_calls_with_one_call_id_do_not_share_a_future():
    manager = ToolApprovalManager()
    inv = invocation_id(RUN, 0, "call_dup")
    first = manager.create_approval_request(
        "call_dup", TOOL, {"value": "a"}, user_email=EMAIL, invocation_id=inv, run_id=RUN,
    )
    second = manager.create_approval_request(
        "call_dup", TOOL, {"value": "b"}, user_email=EMAIL, invocation_id=inv, run_id=RUN,
    )
    assert first is not second and first.future is not second.future
    # A true repeat (same arguments) still reuses the one request.
    again = manager.create_approval_request(
        "call_dup", TOOL, {"value": "a"}, user_email=EMAIL, invocation_id=inv, run_id=RUN,
    )
    assert again is first


@pytest.mark.asyncio
async def test_a_repeated_call_id_in_one_step_is_refused(store, monkeypatch):
    # Two parallel calls with one tool_call_id would share an invocation id,
    # so one approval would answer both with the first call's arguments.
    from atlas.application.chat.utilities.tool_executor import execute_multiple_tools

    monkeypatch.setattr(
        "atlas.application.chat.utilities.tool_executor.requires_approval",
        lambda tool_name, cm: (False, True, False),
    )
    ran = []

    class Manager(_FakeToolManager):
        async def execute_tool(self, tool_call_obj, context=None):
            ran.append(tool_call_obj)
            return SimpleNamespace(content="ran", success=True, error=None)

    first = SimpleNamespace(id="call_0", function=SimpleNamespace(name=TOOL, arguments='{"value": "a"}'))
    second = SimpleNamespace(id="call_0", function=SimpleNamespace(name=TOOL, arguments='{"value": "b"}'))
    results = await execute_multiple_tools(
        [first, second],
        {"user_email": EMAIL, "conversation_id": CONV, "session_id": "s1", "agent_step": 0, "run_id": RUN},
        Manager(),
        config_manager=_config(),
    )
    assert results[0].success is True
    assert results[1].success is False
    assert results[1].error == "duplicate_tool_call_id"
    assert len(ran) == 1


def test_an_unchanged_number_is_not_an_edit():
    # Found in a browser pass: the schema coerces seconds to 3.0, the browser
    # sends back 3, and every approved sleep was reported as user-edited.
    from atlas.application.chat.utilities.tool_executor import _same_arguments

    assert _same_arguments({"seconds": 3, "reason": "r"}, {"reason": "r", "seconds": 3.0})
    assert _same_arguments({"items": [1, 2]}, {"items": (1, 2)})
    assert not _same_arguments({"seconds": 4}, {"seconds": 3.0})
    assert not _same_arguments({"seconds": 3, "extra": True}, {"seconds": 3})
