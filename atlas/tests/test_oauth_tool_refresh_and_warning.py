"""Tests for bounded per-user OAuth tool refresh and unavailable-tool warnings.

Covers:
- Bounded turn-start refresh for expired/missing per-user OAuth MCP catalogues
  while preserving revocation and cross-user isolation guarantees.
- WARNING logs (with server/tool context) and user-visible warnings when
  selected tools remain unavailable after resolution.
- Integration through ToolsModeRunner, AgenticLoop, and sub-agent launch/follow-up.
"""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from atlas.application.chat.agent.agentic_loop import AgenticLoop
from atlas.application.chat.agent.protocols import AgentContext
from atlas.application.chat.modes.tools import ToolsModeRunner
from atlas.application.chat.runs.context import clear_current_run, set_current_run
from atlas.application.chat.runs.follow_up import follow_up_sub_conversation
from atlas.application.chat.runs.launcher import (
    launch_sub_conversation,
    resolve_child_tools,
)
from atlas.application.chat.runs.registry import get_run_registry, reset_run_registry
from atlas.application.chat.utilities import error_handler
from atlas.application.chat.utilities.tool_availability import find_unavailable_tools
from atlas.domain.messages.models import ConversationHistory
from atlas.domain.sessions.models import Session
from atlas.interfaces.llm import LLMResponse
from atlas.modules.mcp_tools.client import MCPToolManager
from atlas.modules.mcp_tools.mcp_user_discovery import _USER_DISCOVERY_TTL_SECONDS

USER = "user@example.com"
OTHER = "other@example.com"
SERVER = "oauth_svc"


def _tool(name: str, description: str = "test tool") -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        description=description,
        input_schema={"type": "object", "properties": {}},
    )


def _make_oauth_manager(
    servers: dict | None = None,
) -> MCPToolManager:
    manager = MCPToolManager(config_path="/nonexistent/mcp.json")
    manager.servers_config = servers or {
        SERVER: {
            "url": "https://mcp.example.com/mcp",
            "transport": "http",
            "auth_type": "oauth",
            "enabled": True,
        }
    }
    manager.available_tools = {
        name: {"tools": [], "config": cfg}
        for name, cfg in manager.servers_config.items()
    }
    manager._rebuild_tool_index()
    return manager


def _seed_catalogue(
    manager: MCPToolManager,
    user: str,
    server: str,
    tools: list,
    *,
    age_seconds: float = 0.0,
) -> None:
    manager._ensure_user_discovery_state()
    key = manager._user_discovery_key(user, server)
    manager._user_available_tools[key] = {
        "tools": tools,
        "config": manager.servers_config.get(server, {}),
        "discovered_at": time.time() - age_seconds,
    }
    manager._promote_user_tools(server, tools, key[0])


# ---------------------------------------------------------------------------
# Bounded refresh & revocation safety in UserDiscoveryMixin + error_handler
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_expired_oauth_catalogue_refreshes_at_turn_start():
    """An expired (>300s) per-user catalogue is rediscovered before schema resolution."""
    manager = _make_oauth_manager()
    _seed_catalogue(
        manager,
        USER,
        SERVER,
        [_tool("lookup")],
        age_seconds=_USER_DISCOVERY_TTL_SECONDS + 30.0,
    )
    # Without refresh, the expired catalogue is withheld.
    assert manager.get_user_tools_for_server(USER, SERVER) is None

    manager._get_user_client = AsyncMock(return_value=object())
    manager._list_tools_with_client = AsyncMock(return_value=[_tool("lookup")])
    publisher = SimpleNamespace(publish_warning=AsyncMock())

    schemas = await error_handler.safe_get_tools_schema(
        manager,
        [f"{SERVER}_lookup"],
        USER,
        event_publisher=publisher,
    )

    assert [s["function"]["name"] for s in schemas] == [f"{SERVER}_lookup"]
    manager._list_tools_with_client.assert_awaited_once()
    publisher.publish_warning.assert_not_awaited()


@pytest.mark.asyncio
async def test_cold_withdrawn_oauth_catalogue_resolves_server_by_prefix_and_refreshes():
    """When the catalogue is missing from _tool_index (e.g. cold replica), prefix matching refreshes it."""
    manager = _make_oauth_manager()
    assert manager.get_server_for_tool(f"{SERVER}_search") is None

    manager._get_user_client = AsyncMock(return_value=object())
    manager._list_tools_with_client = AsyncMock(return_value=[_tool("search")])
    publisher = SimpleNamespace(publish_warning=AsyncMock())

    schemas = await error_handler.safe_get_tools_schema(
        manager,
        [f"{SERVER}_search"],
        USER,
        event_publisher=publisher,
    )

    assert [s["function"]["name"] for s in schemas] == [f"{SERVER}_search"]
    manager._list_tools_with_client.assert_awaited_once()
    publisher.publish_warning.assert_not_awaited()


@pytest.mark.asyncio
async def test_fresh_oauth_catalogue_does_not_reprobe():
    """A live (<300s) per-user catalogue incurs no extra discovery round-trip."""
    manager = _make_oauth_manager()
    _seed_catalogue(manager, USER, SERVER, [_tool("lookup")], age_seconds=5.0)

    manager._get_user_client = AsyncMock(return_value=object())
    manager._list_tools_with_client = AsyncMock(return_value=[_tool("lookup")])
    publisher = SimpleNamespace(publish_warning=AsyncMock())

    schemas = await error_handler.safe_get_tools_schema(
        manager,
        [f"{SERVER}_lookup"],
        USER,
        event_publisher=publisher,
    )

    assert [s["function"]["name"] for s in schemas] == [f"{SERVER}_lookup"]
    manager._get_user_client.assert_not_awaited()
    manager._list_tools_with_client.assert_not_awaited()
    publisher.publish_warning.assert_not_awaited()


@pytest.mark.asyncio
async def test_longest_prefix_wins_for_overlapping_underscored_server_names():
    """Server names sharing an underscore prefix resolve to the most specific server."""
    manager = _make_oauth_manager(
        servers={
            "oauth_svc": {
                "url": "https://a.example.com/mcp",
                "transport": "http",
                "auth_type": "oauth",
                "enabled": True,
            },
            "oauth_svc_v2": {
                "url": "https://b.example.com/mcp",
                "transport": "http",
                "auth_type": "oauth",
                "enabled": True,
            },
        }
    )

    assert manager.configured_server_for_tool("oauth_svc_v2_query_items") == "oauth_svc_v2"
    assert manager.configured_server_for_tool("unknown_tool") is None


@pytest.mark.asyncio
async def test_unauthorized_user_does_not_trigger_discovery_probe():
    """Group-restricted per-user servers are not probed for unauthorized users."""
    manager = _make_oauth_manager(
        servers={
            SERVER: {
                "url": "https://mcp.example.com/mcp",
                "transport": "http",
                "auth_type": "oauth",
                "groups": ["restricted_group"],
                "enabled": True,
            }
        }
    )
    manager._get_user_client = AsyncMock(return_value=object())
    manager._list_tools_with_client = AsyncMock(return_value=[_tool("secret")])

    with patch("atlas.core.auth.is_user_in_group", AsyncMock(return_value=False)):
        await manager.refresh_user_tools_for_selection(USER, [f"{SERVER}_secret"])

    manager._get_user_client.assert_not_awaited()
    manager._list_tools_with_client.assert_not_awaited()


@pytest.mark.asyncio
async def test_revoked_user_never_receives_stale_catalogue_and_gets_warning(caplog):
    """When an expired user's token is revoked, stale tools are withdrawn and a warning is emitted."""
    manager = _make_oauth_manager()
    _seed_catalogue(
        manager,
        USER,
        SERVER,
        [_tool("lookup")],
        age_seconds=_USER_DISCOVERY_TTL_SECONDS + 10.0,
    )
    # Token is gone / revoked: _get_user_client returns None.
    manager._get_user_client = AsyncMock(return_value=None)
    publisher = SimpleNamespace(publish_warning=AsyncMock())

    with caplog.at_level(logging.WARNING):
        schemas = await error_handler.safe_get_tools_schema(
            manager,
            [f"{SERVER}_lookup"],
            USER,
            event_publisher=publisher,
        )

    assert schemas == []
    assert manager.get_user_tools_for_server(USER, SERVER) is None
    assert manager.available_tools[SERVER]["tools"] == []

    publisher.publish_warning.assert_awaited_once()
    warn_msg = publisher.publish_warning.call_args.kwargs["message"]
    assert f"{SERVER}_lookup" in warn_msg
    assert "Tools panel" in warn_msg

    warning_records = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(SERVER in msg and f"{SERVER}_lookup" in msg for msg in warning_records)


@pytest.mark.asyncio
async def test_disconnect_during_inflight_refresh_discards_result():
    """Clearing the user's cache while turn-start refresh is in flight prevents republication."""
    manager = _make_oauth_manager()
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_list(server_name, client):
        started.set()
        await release.wait()
        return [_tool("lookup")]

    manager._get_user_client = AsyncMock(return_value=object())
    manager._list_tools_with_client = AsyncMock(side_effect=_slow_list)
    publisher = SimpleNamespace(publish_warning=AsyncMock())

    task = asyncio.create_task(
        error_handler.safe_get_tools_schema(
            manager, [f"{SERVER}_lookup"], USER, event_publisher=publisher
        )
    )
    await started.wait()
    manager.clear_user_tool_cache(USER, SERVER)
    release.set()

    schemas = await task
    assert schemas == []
    assert manager.get_user_tools_for_server(USER, SERVER) is None
    publisher.publish_warning.assert_awaited_once()


@pytest.mark.asyncio
async def test_bounded_timeout_returns_promptly_logs_warning_and_notifies_user(caplog):
    """A hanging OAuth server hits wait_timeout promptly and warns instead of dropping silently."""
    manager = _make_oauth_manager()
    _seed_catalogue(
        manager,
        USER,
        SERVER,
        [_tool("lookup")],
        age_seconds=_USER_DISCOVERY_TTL_SECONDS + 5.0,
    )
    release = asyncio.Event()

    async def _hanging_list(server_name, client):
        await release.wait()
        return [_tool("lookup")]

    manager._get_user_client = AsyncMock(return_value=object())
    manager._list_tools_with_client = AsyncMock(side_effect=_hanging_list)
    publisher = SimpleNamespace(publish_warning=AsyncMock())

    try:
        with patch(
            "atlas.modules.mcp_tools.mcp_user_discovery.TURN_START_DISCOVERY_WAIT_SECONDS",
            0.05,
        ):
            with caplog.at_level(logging.WARNING):
                t0 = time.monotonic()
                schemas = await error_handler.safe_get_tools_schema(
                    manager,
                    [f"{SERVER}_lookup"],
                    USER,
                    event_publisher=publisher,
                )
                elapsed = time.monotonic() - t0
    finally:
        release.set()
        if manager._user_discovery_tasks:
            await asyncio.gather(*list(manager._user_discovery_tasks), return_exceptions=True)

    assert elapsed < 1.0
    assert schemas == []
    publisher.publish_warning.assert_awaited_once()
    warning_records = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(f"servers={SERVER}" in msg for msg in warning_records)


@pytest.mark.asyncio
async def test_other_users_catalogue_remains_isolated_on_failed_refresh():
    """Another user's live catalogue is never returned when the requester has no token."""
    manager = _make_oauth_manager()
    _seed_catalogue(manager, OTHER, SERVER, [_tool("private_tool")], age_seconds=1.0)
    manager._get_user_client = AsyncMock(return_value=None)
    publisher = SimpleNamespace(publish_warning=AsyncMock())

    schemas = await error_handler.safe_get_tools_schema(
        manager,
        [f"{SERVER}_private_tool"],
        USER,
        event_publisher=publisher,
    )

    assert schemas == []
    # Other user's live catalogue is untouched.
    assert [s["function"]["name"] for s in manager.get_tools_schema([f"{SERVER}_private_tool"], OTHER)] == [
        f"{SERVER}_private_tool"
    ]
    publisher.publish_warning.assert_awaited_once()


@pytest.mark.asyncio
async def test_notice_does_not_reveal_whether_a_server_or_tool_exists():
    """An unknown name and another user's tool read the same to the requester."""
    manager = _make_oauth_manager()
    _seed_catalogue(manager, OTHER, SERVER, [_tool("private")])
    manager._get_user_client = AsyncMock(return_value=None)

    messages = []
    for name in (f"{SERVER}_private", "nosuch_tool"):
        publisher = SimpleNamespace(publish_warning=AsyncMock())
        await error_handler.safe_get_tools_schema(manager, [name], USER, publisher)
        messages.append(publisher.publish_warning.call_args.kwargs["message"].replace(name, "X"))

    assert messages[0] == messages[1]


@pytest.mark.asyncio
async def test_failed_refresh_or_publish_does_not_fail_the_turn():
    manager = _make_oauth_manager()
    manager.discover_tools_for_user_servers = AsyncMock(side_effect=RuntimeError("down"))
    publisher = SimpleNamespace(publish_warning=AsyncMock(side_effect=RuntimeError("closed")))

    assert await error_handler.safe_get_tools_schema(
        manager, [f"{SERVER}_search"], USER, publisher
    ) == []


def test_builtin_tools_are_not_reported_as_unavailable():
    assert find_unavailable_tools(["atlas_search", "srv_x", "srv_x"], []) == ["srv_x"]


@pytest.mark.asyncio
async def test_many_unavailable_tools_warning_is_concise():
    """Selecting many unavailable tools produces a bounded preview rather than a huge wall of text."""
    manager = _make_oauth_manager()
    manager._get_user_client = AsyncMock(return_value=None)
    selected = [f"{SERVER}_tool_{i}" for i in range(10)]
    publisher = SimpleNamespace(publish_warning=AsyncMock())

    schemas = await error_handler.safe_get_tools_schema(
        manager, selected, USER, event_publisher=publisher
    )

    assert schemas == []
    warn_msg = publisher.publish_warning.call_args.kwargs["message"]
    assert "and 5 more" in warn_msg
    assert f"{SERVER}_tool_5" not in warn_msg


# ---------------------------------------------------------------------------
# Integration: ToolsModeRunner & AgenticLoop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tools_mode_refreshes_expired_oauth_catalogue_before_llm_call():
    """ToolsModeRunner refreshes expired per-user catalogues so the LLM receives the tool schema."""
    manager = _make_oauth_manager()
    _seed_catalogue(
        manager,
        USER,
        SERVER,
        [_tool("search")],
        age_seconds=_USER_DISCOVERY_TTL_SECONDS + 20.0,
    )
    manager._get_user_client = AsyncMock(return_value=object())
    manager._list_tools_with_client = AsyncMock(return_value=[_tool("search")])

    captured_schemas = []

    async def _fake_stream(model, messages, tools_schema, tool_choice, **kwargs):
        captured_schemas.append(tools_schema)
        yield "done"
        yield LLMResponse(content="done", tool_calls=[])

    llm = SimpleNamespace(stream_with_tools=_fake_stream)
    publisher = SimpleNamespace(
        publish_token_stream=AsyncMock(),
        publish_warning=AsyncMock(),
        publish_response_complete=AsyncMock(),
        send_json=AsyncMock(),
    )
    runner = ToolsModeRunner(llm=llm, tool_manager=manager, event_publisher=publisher)
    session = Session(id=uuid4(), user_email=USER, history=ConversationHistory())

    await runner.run_streaming(
        session=session,
        model="gpt-4o",
        messages=[{"role": "user", "content": "hi"}],
        selected_tools=[f"{SERVER}_search"],
        user_email=USER,
    )

    assert len(captured_schemas) == 1
    assert [s["function"]["name"] for s in captured_schemas[0]] == [f"{SERVER}_search"]
    publisher.publish_warning.assert_not_awaited()


@pytest.mark.asyncio
async def test_tools_mode_warns_user_when_oauth_tool_remains_unavailable():
    """ToolsModeRunner surfaces a warning when an OAuth tool cannot be refreshed."""
    manager = _make_oauth_manager()
    manager._get_user_client = AsyncMock(return_value=None)

    async def _fake_stream(model, messages, tools_schema, tool_choice, **kwargs):
        yield "reply"
        yield LLMResponse(content="reply", tool_calls=[])

    llm = SimpleNamespace(stream_with_tools=_fake_stream)
    publisher = SimpleNamespace(
        publish_token_stream=AsyncMock(),
        publish_warning=AsyncMock(),
        publish_response_complete=AsyncMock(),
        send_json=AsyncMock(),
    )
    runner = ToolsModeRunner(llm=llm, tool_manager=manager, event_publisher=publisher)
    session = Session(id=uuid4(), user_email=USER, history=ConversationHistory())

    await runner.run_streaming(
        session=session,
        model="gpt-4o",
        messages=[{"role": "user", "content": "hi"}],
        selected_tools=[f"{SERVER}_search"],
        user_email=USER,
    )

    publisher.publish_warning.assert_awaited_once()
    assert f"{SERVER}_search" in publisher.publish_warning.call_args.kwargs["message"]


@pytest.mark.asyncio
async def test_agentic_loop_refreshes_expired_oauth_catalogue_and_warns_on_failure():
    """AgenticLoop refreshes expired catalogues and warns when tools stay unavailable."""
    # Case 1: Refresh succeeds.
    manager = _make_oauth_manager()
    _seed_catalogue(
        manager,
        USER,
        SERVER,
        [_tool("search")],
        age_seconds=_USER_DISCOVERY_TTL_SECONDS + 15.0,
    )
    manager._get_user_client = AsyncMock(return_value=object())
    manager._list_tools_with_client = AsyncMock(return_value=[_tool("search")])

    captured = []

    async def _fake_call_with_tools(model, messages, tools_schema, tool_choice, **kwargs):
        captured.append(tools_schema)
        return LLMResponse(content="answer", tool_calls=[])

    llm = SimpleNamespace(call_with_tools=_fake_call_with_tools)
    publisher = SimpleNamespace(publish_warning=AsyncMock())
    loop = AgenticLoop(llm=llm, tool_manager=manager, prompt_provider=None)
    ctx = AgentContext(
        session_id=uuid4(),
        user_email=USER,
        files={},
        history=ConversationHistory(),
    )

    await loop.run(
        model="gpt-4o",
        messages=[{"role": "user", "content": "go"}],
        context=ctx,
        selected_tools=[f"{SERVER}_search"],
        data_sources=[],
        max_steps=3,
        temperature=0.0,
        event_handler=AsyncMock(),
        streaming=False,
        event_publisher=publisher,
    )

    assert [s["function"]["name"] for s in captured[0]] == [f"{SERVER}_search"]
    publisher.publish_warning.assert_not_awaited()

    # Case 2: Refresh fails -> warning emitted.
    failing_manager = _make_oauth_manager()
    failing_manager._get_user_client = AsyncMock(return_value=None)
    publisher2 = SimpleNamespace(publish_warning=AsyncMock())
    loop2 = AgenticLoop(llm=llm, tool_manager=failing_manager, prompt_provider=None)

    await loop2.run(
        model="gpt-4o",
        messages=[{"role": "user", "content": "go"}],
        context=ctx,
        selected_tools=[f"{SERVER}_search"],
        data_sources=[],
        max_steps=3,
        temperature=0.0,
        event_handler=AsyncMock(),
        streaming=False,
        event_publisher=publisher2,
    )

    publisher2.publish_warning.assert_awaited_once()
    assert f"{SERVER}_search" in publisher2.publish_warning.call_args.kwargs["message"]


# ---------------------------------------------------------------------------
# Integration: Sub-agent launch and follow-up
# ---------------------------------------------------------------------------


def _subagent_settings():
    return SimpleNamespace(
        feature_atlas_launch_enabled=True,
        feature_chat_history_enabled=True,
        feature_agent_mode_available=True,
        atlas_launch_max_depth=2,
        atlas_launch_max_children_per_run=2,
        max_concurrent_runs_per_user=5,
    )


class _SubagentWorkspaces:
    def __init__(self, tools: list[str]):
        self._ws = {
            "id": "ws-1",
            "name": "Research",
            "config": {"selected_tools": list(tools), "rag_enabled": False},
        }

    def list_workspaces(self, user_email):
        return [self._ws]

    def get_workspace(self, workspace_id, user_email):
        return self._ws if workspace_id == "ws-1" else None


class _SubagentChatService:
    def __init__(self, connection, tool_manager):
        from atlas.application.chat.policies.tool_authorization import (
            ToolAuthorizationService,
        )

        self.connection = connection
        self.tool_manager = tool_manager
        self.tool_authorization = ToolAuthorizationService(tool_manager=tool_manager)
        self.agent_mode = SimpleNamespace(
            agent_loop_factory=SimpleNamespace(skip_approval=False)
        )
        self.calls = []
        self.release = asyncio.Event()

    async def handle_chat_message(self, **kwargs):
        self.calls.append(kwargs)
        await self.release.wait()
        return {"type": "chat_response", "message": "ok"}


class _SubagentFactory:
    def __init__(self, tool_manager, workspace_tools):
        self.tool_manager = tool_manager
        self.workspace_repository = _SubagentWorkspaces(workspace_tools)
        self.services = []

    def get_config_manager(self):
        return SimpleNamespace(
            app_settings=_subagent_settings(),
            llm_config=SimpleNamespace(models={"gpt-4o": SimpleNamespace(groups=None)}),
        )

    def create_chat_service(self, connection=None):
        svc = _SubagentChatService(connection, self.tool_manager)
        self.services.append(svc)
        return svc


@pytest.mark.asyncio
async def test_resolve_child_tools_refreshes_expired_oauth_catalogue():
    """resolve_child_tools refreshes expired per-user catalogues before sub-agent execution."""
    manager = _make_oauth_manager()
    _seed_catalogue(
        manager,
        USER,
        SERVER,
        [_tool("search")],
        age_seconds=_USER_DISCOVERY_TTL_SECONDS + 25.0,
    )
    manager._get_user_client = AsyncMock(return_value=object())
    manager._list_tools_with_client = AsyncMock(return_value=[_tool("search")])
    service = _SubagentChatService(connection=None, tool_manager=manager)

    tools = await resolve_child_tools(
        service, {"selected_tools": [f"{SERVER}_search"]}, USER
    )

    assert tools == [f"{SERVER}_search"]
    manager._list_tools_with_client.assert_awaited_once()
    assert [s["function"]["name"] for s in manager.get_tools_schema(tools, USER)] == [
        f"{SERVER}_search"
    ]


@pytest.mark.asyncio
async def test_subagent_launch_refreshes_oauth_tools_and_warns_when_unavailable(caplog):
    """Launching a sub-agent refreshes expired catalogues and reports unavailable tools loudly."""
    reset_run_registry()
    clear_current_run()
    try:
        # 1. Expired catalogue that successfully refreshes at sub-agent launch.
        manager = _make_oauth_manager()
        _seed_catalogue(
            manager,
            USER,
            SERVER,
            [_tool("search")],
            age_seconds=_USER_DISCOVERY_TTL_SECONDS + 30.0,
        )
        manager._get_user_client = AsyncMock(return_value=object())
        manager._list_tools_with_client = AsyncMock(return_value=[_tool("search")])

        factory = _SubagentFactory(manager, [f"{SERVER}_search"])
        parent_frames = []

        async def _capture(frame):
            parent_frames.append(frame)

        handle = await launch_sub_conversation(
            {"workspace": "Research", "model": "gpt-4o", "prompt": "investigate"},
            {"user_email": USER, "update_callback": _capture},
            factory=factory,
        )
        assert handle["tools"] == [f"{SERVER}_search"]
        assert "tools_unavailable" not in handle
        assert not [f for f in parent_frames if f.get("type") == "warning"]
        for svc in factory.services:
            svc.release.set()

        # 2. Revoked / failed discovery at sub-agent launch -> WARNING log, handle warning, parent frame.
        reset_run_registry()
        parent = get_run_registry().start(
            conversation_id="parent-conv-1", user_email=USER
        )
        set_current_run(parent.run_id, parent.conversation_id)
        failing_manager = _make_oauth_manager()
        failing_manager._get_user_client = AsyncMock(return_value=None)
        failing_factory = _SubagentFactory(failing_manager, [f"{SERVER}_search"])
        failing_frames = []

        async def _capture_failing(frame):
            failing_frames.append(frame)

        with caplog.at_level(logging.WARNING):
            handle2 = await launch_sub_conversation(
                {"workspace": "Research", "model": "gpt-4o", "prompt": "investigate"},
                {"user_email": USER, "update_callback": _capture_failing},
                factory=failing_factory,
            )

        assert handle2["tools_unavailable"] == [f"{SERVER}_search"]
        warning_frames = [f for f in failing_frames if f.get("type") == "warning"]
        assert len(warning_frames) == 1
        assert f"{SERVER}_search" in warning_frames[0]["message"]
        assert any(
            r.levelno >= logging.WARNING and SERVER in r.getMessage()
            for r in caplog.records
        )

        for svc in failing_factory.services:
            svc.release.set()

        # Wait briefly so background task finishes cleanly before follow-up.
        await asyncio.sleep(0.05)

        # 3. Follow-up sub-agent also reports unavailable tools when still unreachable.
        follow = await follow_up_sub_conversation(
            {"run_id": handle2["run_id"], "message": "continue"},
            {"user_email": USER, "update_callback": _capture_failing},
            factory=failing_factory,
        )
        assert follow["tools_unavailable"] == [f"{SERVER}_search"]
        for svc in failing_factory.services:
            svc.release.set()
        await asyncio.sleep(0.05)
    finally:
        clear_current_run()
        reset_run_registry()
