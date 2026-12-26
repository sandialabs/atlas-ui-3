"""Per-tool "Always allow" auto-approval (issue #1310).

The user's switch is all or nothing. The allowlist lets a user stop being
asked about one tool while every other tool still asks. It must never answer
anything the switch itself may not: admin-required tools, calls a policy hook
escalated to "ask", and tools a launched child calls all stay on the gate.
"""

from types import SimpleNamespace

import pytest

from atlas.application.chat.approval_manager import get_approval_manager
from atlas.application.chat.runs.context import clear_current_run, set_current_run
from atlas.application.chat.runs.registry import get_run_registry, reset_run_registry
from atlas.application.chat.utilities.tool_executor import (
    execute_single_tool,
    server_auto_approval_source,
    server_auto_approves_user_tool,
)
from atlas.domain.tool_auto_approval import (
    AUTO_APPROVED_BY_SWITCH,
    AUTO_APPROVED_BY_TOOL,
    MAX_ALLOWLIST_ENTRIES,
    MAX_ALWAYS_ALLOWED_TOOLS,
    MAX_TOOL_NAME_LENGTH,
    TOOL_NAMES_FIELD,
    allowlist_covers,
    allowlist_from_frame,
    is_tool_name,
    normalize_tool_allowlist,
)

USER = "owner@example.com"
ALLOWED = "docs_search"
OTHER_TOOL = "mail_send"


class _FakeToolManager:
    def get_tool_schema(self, tool_name):
        return {"type": "object", "properties": {"value": {"type": "string"}}}

    def get_tools_schema(self, *args, **kwargs):
        return []

    async def execute_tool(self, tool_call_obj, context=None):
        return SimpleNamespace(content="ran", success=True, error=None)


def _tool_call(call_id, name):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments='{"value": "x"}'),
    )


@pytest.fixture
def registry():
    reset_run_registry()
    clear_current_run()
    yield get_run_registry()
    clear_current_run()
    reset_run_registry()


@pytest.fixture
def approval_manager():
    manager = get_approval_manager()
    yield manager
    for request in list(manager.get_pending_requests().values()):
        manager.cleanup_request(request.tool_call_id, user_email=request.user_email)


def _patch_gate(monkeypatch, *, admin_required=False, timeout=0.2):
    monkeypatch.setattr(
        "atlas.application.chat.utilities.tool_executor.requires_approval",
        lambda tool_name, cm: (True, True, admin_required),
    )
    monkeypatch.setattr(
        "atlas.application.chat.utilities.tool_executor.resolve_approval_timeout",
        lambda: timeout,
    )


async def _run(call_id, name, session_context, frames):
    async def update_callback(message):
        frames.append(message)

    return await execute_single_tool(
        _tool_call(call_id, name),
        session_context,
        _FakeToolManager(),
        update_callback=update_callback,
        config_manager=SimpleNamespace(),
    )


def _asked(frames):
    return any(frame.get("type") == "tool_approval_request" for frame in frames)


# ---- validation -------------------------------------------------------------


def test_absent_or_malformed_list_means_unchanged():
    assert allowlist_from_frame({}) is None
    assert allowlist_from_frame({"auto_approve_tools": True}) is None
    assert allowlist_from_frame({TOOL_NAMES_FIELD: "docs_search"}) is None
    assert allowlist_from_frame({TOOL_NAMES_FIELD: {"docs_search": True}}) is None
    assert allowlist_from_frame("not a frame") is None


def test_list_keeps_only_plausible_tool_names():
    names = normalize_tool_allowlist(
        [ALLOWED, ALLOWED, "", 3, None, {"x": 1}, "y" * (MAX_TOOL_NAME_LENGTH + 1)]
    )
    assert names == frozenset({ALLOWED})
    assert normalize_tool_allowlist([]) == frozenset()


def test_oversized_list_is_refused_whole():
    too_many = [f"tool_{i}" for i in range(MAX_ALWAYS_ALLOWED_TOOLS + 1)]
    assert normalize_tool_allowlist(too_many) == frozenset()


def test_list_counts_the_cap_after_cleaning():
    # The browser's alwaysAllowedTools uses the same rule: clean, de-duplicate,
    # then refuse the whole list only if more than the cap remain.
    at_cap = [f"tool_{i}" for i in range(MAX_ALWAYS_ALLOWED_TOOLS)]
    padded = at_cap + ["tool_0", "", None, "bad\nname"]
    assert len(normalize_tool_allowlist(padded)) == MAX_ALWAYS_ALLOWED_TOOLS


def _counted(items):
    """A wire list, and a record that gains each entry as it is read."""
    read = []

    class CountedList(list):
        def __iter__(self):
            for item in super().__iter__():
                read.append(item)
                yield item

    return CountedList(items), read


def test_reading_stops_at_the_first_name_past_the_cap():
    names, read = _counted(f"tool_{i}" for i in range(MAX_ALLOWLIST_ENTRIES))
    assert normalize_tool_allowlist(names) == frozenset()
    assert len(read) == MAX_ALWAYS_ALLOWED_TOOLS + 1


def test_a_list_longer_than_the_entry_bound_is_refused_unread():
    junk, read = _counted([""] * (MAX_ALLOWLIST_ENTRIES + 1))
    assert normalize_tool_allowlist(junk) == frozenset()
    assert read == []
    # Up to the bound, padding still does not push a list over the cap.
    padded = [f"tool_{i}" for i in range(MAX_ALWAYS_ALLOWED_TOOLS)]
    padded += ["tool_0"] * (MAX_ALLOWLIST_ENTRIES - len(padded))
    assert len(normalize_tool_allowlist(padded)) == MAX_ALWAYS_ALLOWED_TOOLS


def test_control_characters_are_not_tool_names():
    for bad in ("a\nb", "a\x00", "tab\tname", "del\x7f", "c1\x85"):
        assert is_tool_name(bad) is False
    assert normalize_tool_allowlist(["a\nb", ALLOWED]) == frozenset({ALLOWED})
    assert is_tool_name(ALLOWED) is True
    assert is_tool_name("caf\u00e9_lookup") is True


def test_cover_is_an_exact_name_match():
    allowlist = frozenset({ALLOWED})
    assert allowlist_covers(allowlist, ALLOWED) is True
    assert allowlist_covers(allowlist, "docs_search_v2") is False
    assert allowlist_covers(allowlist, "DOCS_SEARCH") is False
    assert allowlist_covers(allowlist, None) is False
    assert allowlist_covers(None, ALLOWED) is False


# ---- the tool gate ----------------------------------------------------------


@pytest.mark.asyncio
async def test_always_allowed_tool_runs_without_asking(registry, approval_manager, monkeypatch):
    _patch_gate(monkeypatch)
    record = registry.start(conversation_id="conv-1", user_email=USER)
    record.note_auto_approve({"auto_approve_tools": False, TOOL_NAMES_FIELD: [ALLOWED]})
    set_current_run(record.run_id, record.conversation_id)
    frames = []

    result = await _run("call_allowed", ALLOWED, {"user_email": USER, "session_id": "s1"}, frames)

    assert result.success is True
    assert result.content == "ran"
    assert not _asked(frames)


@pytest.mark.asyncio
async def test_a_tool_not_on_the_list_still_asks(registry, approval_manager, monkeypatch):
    _patch_gate(monkeypatch)
    record = registry.start(conversation_id="conv-2", user_email=USER)
    record.note_auto_approve({"auto_approve_tools": False, TOOL_NAMES_FIELD: [ALLOWED]})
    set_current_run(record.run_id, record.conversation_id)
    frames = []

    result = await _run("call_other", OTHER_TOOL, {"user_email": USER, "session_id": "s1"}, frames)

    assert result.success is False
    assert result.error == "Approval timeout"
    request = next(f for f in frames if f.get("type") == "tool_approval_request")
    # The browser may still answer it once the user allows it.
    assert request["auto_approvable"] is True


@pytest.mark.asyncio
async def test_admin_required_tool_asks_even_when_always_allowed(
    registry, approval_manager, monkeypatch
):
    _patch_gate(monkeypatch, admin_required=True)
    record = registry.start(conversation_id="conv-admin", user_email=USER)
    record.note_auto_approve({TOOL_NAMES_FIELD: [ALLOWED]})
    set_current_run(record.run_id, record.conversation_id)
    frames = []

    result = await _run("call_admin", ALLOWED, {"user_email": USER, "session_id": "s1"}, frames)

    assert result.success is False
    assert result.error == "Approval timeout"
    request = next(f for f in frames if f.get("type") == "tool_approval_request")
    assert request["admin_required"] is True
    assert request["auto_approvable"] is False


class _EscalatingHooks:
    def has_hooks(self, event):
        from atlas.hooks import HookEvent

        return event == HookEvent.PERMISSION_REQUEST

    async def run_event(self, event, payload, **kwargs):
        return SimpleNamespace(verdict="require_approval", reason="policy", modified=False, payload={})


@pytest.mark.asyncio
async def test_hook_escalation_asks_even_when_always_allowed(
    registry, approval_manager, monkeypatch
):
    _patch_gate(monkeypatch)
    monkeypatch.setattr(
        "atlas.application.chat.utilities.tool_executor.get_hook_manager", _EscalatingHooks
    )
    record = registry.start(conversation_id="conv-hook", user_email=USER)
    record.note_auto_approve({TOOL_NAMES_FIELD: [ALLOWED]})
    set_current_run(record.run_id, record.conversation_id)
    frames = []

    result = await _run(
        "call_hook", ALLOWED, {"user_email": USER, "session_id": record.session_id}, frames
    )

    assert result.success is False
    request = next(f for f in frames if f.get("type") == "tool_approval_request")
    assert request["auto_approvable"] is False


@pytest.mark.asyncio
async def test_launched_child_is_not_covered_by_the_list(registry, approval_manager, monkeypatch):
    _patch_gate(monkeypatch)
    parent = registry.start(conversation_id="conv-parent", user_email=USER)
    parent.note_auto_approve({TOOL_NAMES_FIELD: [ALLOWED]})
    child = registry.start(
        conversation_id="conv-child",
        user_email=USER,
        parent_run_id=parent.run_id,
        parent_conversation_id=parent.conversation_id,
        depth=1,
    )
    # A child ignores the frame, and the gate ignores a list forced onto it.
    child.note_auto_approve({TOOL_NAMES_FIELD: [ALLOWED]})
    assert child.auto_approve_tool_names == frozenset()
    child.auto_approve_tool_names = frozenset({ALLOWED})
    set_current_run(child.run_id, child.conversation_id)
    frames = []

    result = await _run(
        "call_child",
        ALLOWED,
        {"user_email": USER, "session_id": "s1", TOOL_NAMES_FIELD: [ALLOWED]},
        frames,
    )

    assert result.success is False
    assert _asked(frames)


@pytest.mark.asyncio
async def test_call_with_no_run_reads_the_session_list(approval_manager, monkeypatch):
    _patch_gate(monkeypatch)
    clear_current_run()
    frames = []

    allowed = await _run(
        "call_session_ok", ALLOWED, {"user_email": USER, "session_id": "s1", TOOL_NAMES_FIELD: [ALLOWED]}, frames
    )
    assert allowed.success is True
    assert not _asked(frames)

    frames.clear()
    # A bare string is not a list: it must not match by substring or at all.
    refused = await _run(
        "call_session_str", ALLOWED, {"user_email": USER, "session_id": "s1", TOOL_NAMES_FIELD: ALLOWED}, frames
    )
    assert refused.success is False
    assert _asked(frames)


def test_gate_without_a_tool_name_falls_back_to_the_switch(registry):
    clear_current_run()
    assert server_auto_approves_user_tool({TOOL_NAMES_FIELD: [ALLOWED]}) is False
    assert server_auto_approves_user_tool({TOOL_NAMES_FIELD: [ALLOWED]}, ALLOWED) is True
    assert server_auto_approves_user_tool({"auto_approve_tools": True}) is True


def test_gate_says_which_choice_answered(registry):
    clear_current_run()
    listed = {TOOL_NAMES_FIELD: [ALLOWED]}
    assert server_auto_approval_source(listed, ALLOWED) == AUTO_APPROVED_BY_TOOL
    assert server_auto_approval_source(listed, OTHER_TOOL) is None
    assert server_auto_approval_source({"auto_approve_tools": True}, OTHER_TOOL) == AUTO_APPROVED_BY_SWITCH
    # The switch would have answered alone, so it is the one reported.
    both = {"auto_approve_tools": True, TOOL_NAMES_FIELD: [ALLOWED]}
    assert server_auto_approval_source(both, ALLOWED) == AUTO_APPROVED_BY_SWITCH

    record = registry.start(conversation_id="conv-source", user_email=USER)
    record.note_auto_approve({"auto_approve_tools": False, TOOL_NAMES_FIELD: [ALLOWED]})
    set_current_run(record.run_id, record.conversation_id)
    assert server_auto_approval_source({}, ALLOWED) == AUTO_APPROVED_BY_TOOL
    assert server_auto_approval_source({}, OTHER_TOOL) is None
    record.note_auto_approve({"auto_approve_tools": True})
    assert server_auto_approval_source({}, ALLOWED) == AUTO_APPROVED_BY_SWITCH


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_extra, expected",
    [
        ({TOOL_NAMES_FIELD: [ALLOWED]}, AUTO_APPROVED_BY_TOOL),
        ({"auto_approve_tools": True}, AUTO_APPROVED_BY_SWITCH),
    ],
)
async def test_server_auto_approval_logs_its_source(
    approval_manager, monkeypatch, caplog, session_extra, expected
):
    _patch_gate(monkeypatch)
    clear_current_run()
    metrics = []
    monkeypatch.setattr(
        "atlas.application.chat.utilities.tool_executor.log_metric",
        lambda event, user, **kw: metrics.append((event, user, kw)),
    )
    frames = []

    with caplog.at_level("INFO", logger="atlas.application.chat.utilities.tool_executor"):
        result = await _run(
            "call_source", ALLOWED, {"user_email": USER, "session_id": "s1", **session_extra}, frames
        )

    assert result.success is True
    assert not _asked(frames)
    assert any(f"source={expected}" in r.getMessage() for r in caplog.records)
    assert metrics == [("tool_auto_approved", USER, {"tool_name": ALLOWED, "source": expected})]


# ---- recording and live updates ----------------------------------------------


def test_admission_frame_without_the_field_keeps_the_list(registry):
    record = registry.start(conversation_id="conv-keep", user_email=USER)
    record.note_auto_approve({"auto_approve_tools": False, TOOL_NAMES_FIELD: [ALLOWED]})
    record.note_auto_approve({"auto_approve_tools": True})
    assert record.auto_approve_user_tools is True
    assert record.auto_approve_tool_names == frozenset({ALLOWED})
    # A frame that carries only the list does not touch the switch.
    record.note_auto_approve({TOOL_NAMES_FIELD: []})
    assert record.auto_approve_user_tools is True
    assert record.auto_approve_tool_names == frozenset()


def test_live_update_is_per_user_and_skips_children(registry):
    mine = registry.start(conversation_id="conv-mine", user_email=USER)
    other = registry.start(conversation_id="conv-other", user_email="other@example.com")
    child = registry.start(
        conversation_id="conv-launched",
        user_email=USER,
        parent_run_id=mine.run_id,
        parent_conversation_id=mine.conversation_id,
        depth=1,
    )

    changed = registry.set_auto_approve_user_tools(USER, False, frozenset({ALLOWED}))

    assert changed == 1
    assert mine.auto_approve_tool_names == frozenset({ALLOWED})
    assert other.auto_approve_tool_names == frozenset()
    assert child.auto_approve_tool_names == frozenset()
    # None leaves the list alone; the same values change nothing.
    assert registry.set_auto_approve_user_tools(USER, False) == 0
    assert registry.set_auto_approve_user_tools(USER, False, frozenset({ALLOWED})) == 0
    assert mine.auto_approve_tool_names == frozenset({ALLOWED})
    # Revoking from Settings sends the shorter list.
    assert registry.set_auto_approve_user_tools(USER, False, frozenset()) == 1
    assert mine.auto_approve_tool_names == frozenset()
