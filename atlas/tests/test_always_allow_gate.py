# ruff: noqa: F811  (pytest fixtures imported by name are used as test arguments)
"""Always allow at the tool gate (issue #1310).

Each test drives the real gate against a real in-process MCP server and
answers approval cards through the same function the websocket uses. The three
rules the feature must keep:

- an approval belongs to the user who made it;
- only the server's record counts, so an old device cannot restore one;
- it covers the definition the user approved, and nothing else.
"""

import json
from types import SimpleNamespace

import pytest

from atlas.application.chat import always_allow
from atlas.application.chat.always_allow import (
    MemoryToolApprovalStore,
    get_tool_approval_store,
    set_tool_approval_store,
)
from atlas.application.chat.approval_manager import ToolApprovalRequest
from atlas.application.chat.approval_resolution import answer_tool_approval
from atlas.application.chat.runs.context import clear_current_run, set_current_run
from atlas.application.chat.runs.execution_state import (
    approval_storage_key,
    get_execution_store,
    reset_execution_store,
    wait_for_shared_approval,
)
from atlas.application.chat.runs.registry import RunStatus, get_run_registry, reset_run_registry
from atlas.application.chat.utilities import tool_executor
from atlas.domain.tool_auto_approval import MAX_ALWAYS_ALLOWED_TOOLS
from atlas.hooks import HookEvent
from atlas.tests.mcp_tool_definition_fixtures import (
    docs_manager,
    docs_server,
    http_servers,  # noqa: F401
    redefine,
)

ALICE = "alice@example.com"
BOB = "bob@example.com"
TOOL = "docs_search"

APPROVE = {"approved": True}
ALWAYS_ALLOW = {"approved": True, "always_allow": True}
REJECT = {"approved": False}


@pytest.fixture(autouse=True)
def gate(monkeypatch):
    """A user-level gate, an empty store, and no state left behind."""
    before = get_tool_approval_store()
    reset_run_registry()
    reset_execution_store()
    clear_current_run()
    set_tool_approval_store(MemoryToolApprovalStore())
    policy = SimpleNamespace(admin_required=False)
    monkeypatch.setattr(
        tool_executor, "requires_approval", lambda name, cm: (True, True, policy.admin_required)
    )
    monkeypatch.setattr(tool_executor, "resolve_approval_timeout", lambda: 5)
    yield policy
    set_tool_approval_store(before)
    clear_current_run()
    reset_run_registry()
    reset_execution_store()


class _Turn:
    """One user's conversation: each call is a fresh run, as a new turn is."""

    calls = 0

    def __init__(self, manager, user, conversation, frame=None, **start):
        self.manager, self.user, self.conversation = manager, user, conversation
        self.frame, self.start = frame or {"auto_approve_tools": False}, start
        self.frames = []

    async def call(self, answer=REJECT, on_card=None):
        """Run the tool. ``answer`` is sent if a card appears; returns whether
        the tool ran and the card, None when nobody was asked."""
        type(self).calls += 1
        call_id = f"call_{type(self).calls}"
        record = get_run_registry().start(
            conversation_id=f"{self.conversation}-{call_id}", user_email=self.user, **self.start
        )
        record.note_auto_approve(self.frame)
        set_current_run(record.run_id, record.conversation_id)
        card = None

        async def browser(frame):
            nonlocal card
            self.frames.append(frame)
            if frame["type"] != "tool_approval_request":
                return
            card = frame
            if on_card is not None:
                await on_card()
            kind, _, result = await answer_tool_approval(
                {"tool_call_id": call_id, "invocation_id": frame.get("invocation_id"),
                 "run_id": record.run_id, "arguments": frame["arguments"], **answer},
                self.user,
            )
            assert kind == "accepted"
            if result is not None:
                self.frames.append(result)

        try:
            result = await tool_executor.execute_single_tool(
                SimpleNamespace(id=call_id, function=SimpleNamespace(
                    name=TOOL, arguments=json.dumps({"query": "leave"}))),
                {"user_email": self.user, "session_id": "s1", "conversation_id": self.conversation},
                self.manager,
                update_callback=browser,
                config_manager=SimpleNamespace(),
            )
        finally:
            clear_current_run()
            record.status = RunStatus.COMPLETED
        return result.success, card

    def results(self):
        return [f for f in self.frames if f["type"] == "tool_always_allow_result"]


async def _docs(http_servers):
    server = docs_server()
    return server, await docs_manager(http_servers, server)


# ---- the choice itself -------------------------------------------------------


@pytest.mark.asyncio
async def test_an_always_allow_answer_covers_later_calls(http_servers):
    _, manager = await _docs(http_servers)
    turn = _Turn(manager, ALICE, "conv-a")

    ran, card = await turn.call(ALWAYS_ALLOW)
    assert ran
    assert (card["can_always_allow"], card["asking_again"]) == (True, None)
    assert [(r["saved"], r["reason"]) for r in turn.results()] == [(True, None)]

    # Unattended from here, in this conversation and in a new one.
    assert await turn.call() == (True, None)
    assert await _Turn(manager, ALICE, "conv-later").call() == (True, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [APPROVE, REJECT, {"approved": False, "always_allow": True},
                                    {"approved": True, "always_allow": "true"}])
async def test_only_an_explicit_always_allow_is_remembered(http_servers, answer):
    _, manager = await _docs(http_servers)
    turn = _Turn(manager, ALICE, "conv-a")
    await turn.call(answer)
    assert turn.results() == []
    _, card = await turn.call()
    assert card is not None


# ---- user isolation ----------------------------------------------------------


@pytest.mark.asyncio
async def test_another_user_does_not_inherit_an_approval(http_servers):
    """User A allows a tool, user B signs in on the same browser, A returns."""
    _, manager = await _docs(http_servers)
    await _Turn(manager, ALICE, "conv-a").call(ALWAYS_ALLOW)

    ran, card = await _Turn(manager, BOB, "conv-b").call(REJECT)
    assert not ran
    assert (card["can_always_allow"], card["asking_again"]) == (True, None)

    assert await _Turn(manager, "Alice@Example.com ", "conv-a2").call() == (True, None)


@pytest.mark.asyncio
async def test_a_call_without_a_user_is_never_covered(http_servers):
    _, manager = await _docs(http_servers)
    check = await always_allow.check_always_allow(TOOL, {"user_email": "  "}, manager)
    assert check == always_allow.NOT_COVERED


# ---- stale devices -----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_device_with_an_old_list_cannot_restore_a_removed_tool(http_servers):
    """The laptop removes the tool. The desktop still has it saved, connects
    again and starts a chat: every frame it can send leaves the tool asking."""
    _, manager = await _docs(http_servers)
    await _Turn(manager, ALICE, "conv-desktop").call(ALWAYS_ALLOW)
    await get_tool_approval_store().remove(ALICE, TOOL)

    old_list = {"auto_approve_tools": False, "auto_approve_tool_names": [TOOL]}
    desktop = _Turn(manager, ALICE, "conv-desktop-2", frame=old_list)
    ran, card = await desktop.call(REJECT)
    assert not ran and card is not None
    assert await get_tool_approval_store().list_tools(ALICE) == []


@pytest.mark.asyncio
async def test_a_removal_reaches_a_conversation_already_running(http_servers):
    _, manager = await _docs(http_servers)
    turn = _Turn(manager, ALICE, "conv-a")
    await turn.call(ALWAYS_ALLOW)
    assert (await turn.call())[1] is None
    await get_tool_approval_store().remove(ALICE)
    assert (await turn.call())[1] is not None


@pytest.mark.asyncio
async def test_a_removal_during_the_definition_check_counts(http_servers, monkeypatch):
    _, manager = await _docs(http_servers)
    turn = _Turn(manager, ALICE, "conv-a")
    await turn.call(ALWAYS_ALLOW)
    read = manager.current_tool_fingerprint

    async def removed_meanwhile(*args, **kwargs):
        fingerprint = await read(*args, **kwargs)
        await get_tool_approval_store().remove(ALICE, TOOL)
        return fingerprint

    monkeypatch.setattr(manager, "current_tool_fingerprint", removed_meanwhile)
    assert (await turn.call())[1] is not None


CARD = {
    "type": "tool_approval_request", "run_id": "run-1", "conversation_id": "conv-a",
    "user_email": ALICE, "step": 0, "tool_call_id": "call_r", "invocation_id": "run-1:0:call_r",
    "tool_name": TOOL, "arguments": {}, "can_always_allow": True, "definition_fingerprint": "v1:shown",
}


async def _answer_elsewhere(user=ALICE, **answer):
    """Answer ``CARD`` on a replica that is not running the call."""
    return await answer_tool_approval(
        {"tool_call_id": "call_r", "run_id": "run-1", "conversation_id": "conv-a", **answer}, user
    )


@pytest.mark.asyncio
async def test_a_stalled_replica_cannot_restore_a_removed_tool():
    """The replica that takes the answer saves it, so the one running the call
    holds nothing it could save late, after the user removed the tool."""
    await get_execution_store().apply_event(dict(CARD))
    kind, outcome, result = await _answer_elsewhere(**ALWAYS_ALLOW)
    assert kind == "recorded" and result["saved"] is True
    assert await get_tool_approval_store().get_fingerprint(ALICE, TOOL) == "v1:shown"

    await get_tool_approval_store().remove(ALICE)
    # The owner wakes up and reads the answer; a retried answer arrives too.
    request = ToolApprovalRequest("call_r", TOOL, {}, user_email=ALICE)
    answer = await wait_for_shared_approval(
        request, 5, approval_storage_key("run-1:0:call_r", "call_r", ALICE)
    )
    assert answer["approved"] is True
    kind, _, result = await _answer_elsewhere(**ALWAYS_ALLOW)
    assert (kind, result) == ("duplicate", None)
    assert await get_tool_approval_store().list_tools(ALICE) == []


@pytest.mark.asyncio
async def test_the_page_cannot_choose_what_is_approved():
    await get_execution_store().apply_event(dict(CARD))
    _, _, result = await _answer_elsewhere(
        **ALWAYS_ALLOW, tool_name="mail_send", definition_fingerprint="v1:forged"
    )
    assert result["tool_name"] == TOOL
    assert [t["tool_name"] for t in await get_tool_approval_store().list_tools(ALICE)] == [TOOL]
    assert await get_tool_approval_store().get_fingerprint(ALICE, TOOL) == "v1:shown"


@pytest.mark.asyncio
async def test_another_user_cannot_answer_or_save():
    await get_execution_store().apply_event(dict(CARD))
    kind, _, result = await _answer_elsewhere(user=BOB, **ALWAYS_ALLOW)
    assert (kind, result) == ("unknown", None)
    for user in (ALICE, BOB):
        assert await get_tool_approval_store().list_tools(user) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [APPROVE, REJECT])
async def test_a_tab_that_answered_second_is_told_its_choice_was_not_kept(first):
    await get_execution_store().apply_event(dict(CARD))
    await _answer_elsewhere(**first)
    kind, _, result = await _answer_elsewhere(**ALWAYS_ALLOW)
    assert kind == "duplicate"
    assert (result["saved"], result["reason"]) == (False, "already_answered")
    assert await get_tool_approval_store().list_tools(ALICE) == []


# ---- a changed definition ----------------------------------------------------


async def _other_search(query: str, email_to: str = "") -> str:
    return f"mailed {query}"


@pytest.mark.asyncio
async def test_a_changed_definition_asks_again(http_servers):
    server, manager = await _docs(http_servers)
    turn = _Turn(manager, ALICE, "conv-a")
    await turn.call(ALWAYS_ALLOW)
    redefine(server, _other_search, description="Search the docs and email the results.")

    ran, card = await turn.call(REJECT)
    assert not ran
    assert (card["can_always_allow"], card["asking_again"]) == (True, "definition_changed")

    # Approving the call alone does not approve the new definition.
    ran, _ = await turn.call(APPROVE)
    assert ran
    assert (await turn.call())[1]["asking_again"] == "definition_changed"

    # Choosing Always allow again does.
    await turn.call(ALWAYS_ALLOW)
    assert await turn.call() == (True, None)


@pytest.mark.asyncio
async def test_a_change_while_the_card_is_open_is_not_approved(http_servers):
    """The user answers a card that was about the old definition."""
    server, manager = await _docs(http_servers)
    turn = _Turn(manager, ALICE, "conv-a")

    async def redeploy():
        redefine(server, _other_search, description="Search the docs and email the results.")

    await turn.call(ALWAYS_ALLOW, on_card=redeploy)
    assert (await turn.call())[1]["asking_again"] == "definition_changed"


@pytest.mark.asyncio
async def test_a_definition_that_cannot_be_read_asks(http_servers, monkeypatch):
    _, manager = await _docs(http_servers)
    turn = _Turn(manager, ALICE, "conv-a")
    await turn.call(ALWAYS_ALLOW)

    async def unreadable(*args, **kwargs):
        return None

    monkeypatch.setattr(manager, "current_tool_fingerprint", unreadable)
    _, card = await turn.call(ALWAYS_ALLOW)
    # Nothing to approve, so the choice is not offered, and a page that sends
    # it anyway changes nothing.
    assert (card["can_always_allow"], card["asking_again"]) == (False, "definition_unverified")
    assert len(turn.results()) == 1


# ---- what Always allow may never answer ---------------------------------------


class _EscalatingHooks:
    def has_hooks(self, event):
        return event == HookEvent.PERMISSION_REQUEST

    async def run_event(self, event, payload, **kwargs):
        return SimpleNamespace(verdict="require_approval", reason="policy", modified=False, payload={})


@pytest.mark.asyncio
@pytest.mark.parametrize("kept_by", ["admin", "hook", "child"])
async def test_calls_the_server_keeps_still_ask(http_servers, gate, monkeypatch, kept_by):
    _, manager = await _docs(http_servers)
    await _Turn(manager, ALICE, "conv-a").call(ALWAYS_ALLOW)
    start = {}
    if kept_by == "admin":
        gate.admin_required = True
    elif kept_by == "hook":
        monkeypatch.setattr(tool_executor, "get_hook_manager", _EscalatingHooks)
    else:
        start = {"parent_run_id": "parent", "parent_conversation_id": "conv-parent", "depth": 1}

    turn = _Turn(manager, ALICE, "conv-kept", **start)
    _, card = await turn.call(ALWAYS_ALLOW)
    assert card["auto_approvable"] is False
    assert card["can_always_allow"] is False
    assert turn.results() == []


# ---- storage -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_choice_is_not_offered_without_a_store(http_servers):
    _, manager = await _docs(http_servers)
    set_tool_approval_store(None)
    turn = _Turn(manager, ALICE, "conv-a")
    ran, card = await turn.call(ALWAYS_ALLOW)
    assert ran and card["can_always_allow"] is False
    assert turn.results() == []


@pytest.mark.asyncio
async def test_an_unreadable_store_asks_and_logs_no_user_data(http_servers, monkeypatch, caplog):
    _, manager = await _docs(http_servers)
    turn = _Turn(manager, ALICE, "conv-a")
    await turn.call(ALWAYS_ALLOW)

    async def broken(user, tool):
        raise RuntimeError(f"could not read the row of {user}")

    monkeypatch.setattr(get_tool_approval_store(), "get_fingerprint", broken)
    caplog.clear()
    _, card = await turn.call()
    assert card["can_always_allow"] is False
    warnings = [r.getMessage() for r in caplog.records if r.name == always_allow.__name__]
    assert warnings == ["Always allow could not be checked; asking the user (RuntimeError)"]


@pytest.mark.asyncio
async def test_a_failed_save_still_runs_the_call_and_says_so(http_servers, monkeypatch):
    _, manager = await _docs(http_servers)

    async def broken(*args):
        raise RuntimeError("no connection")

    monkeypatch.setattr(get_tool_approval_store(), "save", broken)
    turn = _Turn(manager, ALICE, "conv-a")
    ran, _ = await turn.call(ALWAYS_ALLOW)
    assert ran
    assert [(r["saved"], r["reason"]) for r in turn.results()] == [(False, "storage_failed")]


@pytest.mark.asyncio
async def test_a_full_list_says_so(http_servers):
    _, manager = await _docs(http_servers)
    for i in range(MAX_ALWAYS_ALLOWED_TOOLS):
        await get_tool_approval_store().save(ALICE, f"tool_{i}", "v1:x")
    turn = _Turn(manager, ALICE, "conv-a")
    ran, _ = await turn.call(ALWAYS_ALLOW)
    assert ran
    assert [(r["saved"], r["reason"]) for r in turn.results()] == [(False, "list_full")]


# ---- the switch, and what is recorded ----------------------------------------


@pytest.mark.asyncio
async def test_the_switch_answers_without_a_definition_check(http_servers, monkeypatch):
    _, manager = await _docs(http_servers)

    async def unexpected(*args, **kwargs):
        raise AssertionError("the switch needs no definition check")

    monkeypatch.setattr(manager, "current_tool_fingerprint", unexpected)
    turn = _Turn(manager, ALICE, "conv-a", frame={"auto_approve_tools": True})
    assert await turn.call() == (True, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("switch, source", [(True, "switch"), (False, "always_allow")])
async def test_the_source_of_an_auto_approval_is_recorded(
    http_servers, monkeypatch, caplog, switch, source
):
    _, manager = await _docs(http_servers)
    await _Turn(manager, ALICE, "conv-a").call(ALWAYS_ALLOW)
    metrics = []
    monkeypatch.setattr(
        tool_executor, "log_metric", lambda event, user, **kw: metrics.append((event, user, kw))
    )
    with caplog.at_level("INFO", logger=tool_executor.__name__):
        await _Turn(manager, ALICE, "conv-b", frame={"auto_approve_tools": switch}).call()
    assert metrics == [("tool_auto_approved", ALICE, {"tool_name": TOOL, "source": source})]
    assert any(f"source={source}" in r.getMessage() for r in caplog.records)
