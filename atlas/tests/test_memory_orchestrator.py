"""The "Use memory" switch through ChatOrchestrator.execute().

The turn's memory decision lives in ``session.context["memory_enabled"]``
(set server-side by ChatService). These tests pin what the model is offered:
every memory tool when it is on, none when it is off -- even if the client
named them -- and a warning when the user asked for memory the turn cannot use.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from atlas.application.chat.orchestrator import ChatOrchestrator
from atlas.domain.sessions.models import Session
from atlas.infrastructure.sessions.in_memory_repository import InMemorySessionRepository
from atlas.modules.mcp_tools.memory_tool_schemas import MEMORY_TOOL_NAMES


def _config():
    return SimpleNamespace(app_settings=SimpleNamespace(
        feature_rag_enabled=False,
        feature_atlas_rag_tools_enabled=False,
        feature_atlas_search_with_outbound_tools=True,
        feature_memory_enabled=True,
        feature_chat_history_enabled=True,
        memory_effective=True,
        feature_compliance_levels_enabled=False,
        memory_read_only=False,
    ))


class _AllowAll:
    async def filter_authorized_tools(self, selected_tools, user_email=None):
        return list(selected_tools)


def _orchestrator(tools_mode, plain_mode=None):
    orch = ChatOrchestrator(
        llm=MagicMock(),
        event_publisher=AsyncMock(),
        session_repository=InMemorySessionRepository(),
        tools_mode=SimpleNamespace(run_streaming=tools_mode),
        plain_mode=SimpleNamespace(run_streaming=plain_mode or AsyncMock(return_value={"mode": "plain"})),
        config_manager=_config(),
    )
    orch.tool_authorization = _AllowAll()
    return orch


async def _run(orch, context, selected_tools):
    sid = uuid4()
    session = Session(id=sid, user_email="u@example.com")
    session.context.update(context)
    await orch.session_repository.create(session)
    await orch.execute(
        session_id=sid, content="hello", model="test-model",
        selected_tools=selected_tools, files=None,
    )
    return session


@pytest.mark.asyncio
async def test_switch_on_offers_every_memory_tool_without_any_selection():
    tools_mode = AsyncMock(return_value={"mode": "tools"})
    orch = _orchestrator(tools_mode)
    await _run(orch, {"memory_enabled": True, "memory_requested": True}, None)
    assert tools_mode.await_args.kwargs["selected_tools"] == list(MEMORY_TOOL_NAMES)
    orch.event_publisher.publish_warning.assert_not_awaited()


@pytest.mark.asyncio
async def test_switch_off_strips_memory_tools_the_client_named():
    tools_mode = AsyncMock(return_value={"mode": "tools"})
    orch = _orchestrator(tools_mode)
    await _run(orch, {"memory_enabled": False}, ["calc", "atlas_memory_write", "atlas_memory_search"])
    assert tools_mode.await_args.kwargs["selected_tools"] == ["calc"]


@pytest.mark.asyncio
async def test_switch_off_with_only_memory_tools_runs_without_tools():
    tools_mode = AsyncMock(return_value={"mode": "tools"})
    plain_mode = AsyncMock(return_value={"mode": "plain"})
    orch = _orchestrator(tools_mode, plain_mode)
    await _run(orch, {"memory_enabled": False}, ["atlas_memory_write"])
    tools_mode.assert_not_awaited()
    plain_mode.assert_awaited_once()


@pytest.mark.asyncio
async def test_requested_but_refused_memory_warns_once():
    tools_mode = AsyncMock(return_value={"mode": "tools"})
    orch = _orchestrator(tools_mode)
    await _run(orch, {
        "memory_enabled": False,
        "memory_requested": True,
        "memory_refusal": "Memory is off in incognito.",
    }, None)
    orch.event_publisher.publish_warning.assert_awaited_once_with(message="Memory is off in incognito.")


@pytest.mark.asyncio
async def test_no_nudge_when_the_turn_offers_no_memory_tool():
    """A model without tool calling gets no memory tools, so no nudge either."""
    from atlas.application.chat.utilities.memory_turn import MEMORY_NUDGE

    tools_mode = AsyncMock(return_value={"mode": "tools"})
    plain_mode = AsyncMock(return_value={"mode": "plain"})
    orch = _orchestrator(tools_mode, plain_mode)
    orch._model_supports_tools = lambda model: False
    session = await _run(orch, {"memory_enabled": True, "memory_requested": True}, None)
    plain_mode.assert_awaited_once()
    assert session.context["memory_enabled"] is False
    sent = plain_mode.await_args.kwargs.get("messages") or plain_mode.await_args.args[2]
    assert all(MEMORY_NUDGE not in str(m.get("content")) for m in sent)


@pytest.mark.asyncio
async def test_nudge_stays_when_memory_tools_are_offered():
    from atlas.application.chat.utilities.memory_turn import MEMORY_NUDGE

    tools_mode = AsyncMock(return_value={"mode": "tools"})
    orch = _orchestrator(tools_mode)
    session = await _run(orch, {"memory_enabled": True, "memory_requested": True}, None)
    assert session.context["memory_enabled"] is True
    sent = tools_mode.await_args.kwargs["messages"]
    assert MEMORY_NUDGE in sent[0]["content"]


class _KeepHook:
    """A UserPromptSubmit hook that keeps only the listed tools."""

    def __init__(self, keep):
        self.keep = keep

    def has_hooks(self, event):
        return True

    async def run_event(self, event, payload, session_context=None):
        from atlas.hooks import HookOutcome

        return HookOutcome(
            verdict="modify",
            modified=True,
            payload={**payload, "selected_tools": list(self.keep)},
        )


@pytest.mark.asyncio
async def test_hook_narrowed_memory_gets_a_nudge_naming_only_offered_tools(monkeypatch):
    """A hook that keeps only search leaves a search-only nudge and turn."""
    from atlas.application.chat.utilities.memory_turn import MEMORY_NUDGE

    monkeypatch.setattr(
        "atlas.application.chat.orchestrator.get_hook_manager",
        lambda: _KeepHook(["atlas_memory_search"]),
    )
    tools_mode = AsyncMock(return_value={"mode": "tools"})
    orch = _orchestrator(tools_mode)
    session = await _run(orch, {"memory_enabled": True, "memory_requested": True}, None)
    assert tools_mode.await_args.kwargs["selected_tools"] == ["atlas_memory_search"]
    assert session.context["memory_tools"] == ["atlas_memory_search"]
    system = tools_mode.await_args.kwargs["messages"][0]["content"]
    assert MEMORY_NUDGE not in system
    assert "atlas_memory_search" in system
    for absent in ("atlas_memory_write", "atlas_memory_list_topics", "atlas_memory_create_topic"):
        assert absent not in system
    orch.event_publisher.publish_warning.assert_not_awaited()


@pytest.mark.asyncio
async def test_hook_that_removes_every_memory_tool_warns(monkeypatch):
    """The switch reads as on, so the user is told memory is off for this message."""
    monkeypatch.setattr(
        "atlas.application.chat.orchestrator.get_hook_manager", lambda: _KeepHook(["calc"]),
    )
    tools_mode = AsyncMock(return_value={"mode": "tools"})
    orch = _orchestrator(tools_mode)
    session = await _run(
        orch, {"memory_enabled": True, "memory_requested": True}, ["calc"],
    )
    assert session.context["memory_enabled"] is False
    assert session.context["memory_tools"] == []
    orch.event_publisher.publish_warning.assert_awaited_once()
    assert "policy hook" in orch.event_publisher.publish_warning.await_args.kwargs["message"]
