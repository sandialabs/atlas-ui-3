"""Owner-aware elicitation routing (#905).

A handshake-era server names the tool call it is asking about only through the
``tool_call_id`` it echoes back. These tests pin down that a server-supplied id
can never carry one user's prompt into another user's dialog, and that another
user's live call can neither steal nor block a prompt on a connection bound to
one user.
"""
from unittest.mock import AsyncMock, MagicMock

import pytest

from atlas.domain.messages.models import ToolCall
from atlas.modules.mcp_tools.mcp_routing import AMBIGUOUS_ROUTING

LEGACY = "2025-11-25"
MODERN = "2026-07-28"


def _context(protocol_version, meta=None):
    context = MagicMock()
    context.session.protocol_version = protocol_version
    context.meta = meta
    return context


@pytest.fixture
def manager():
    from atlas.modules.mcp_tools.client import MCPToolManager
    return MCPToolManager(config_path="/tmp/nonexistent_mcp_test.json")


def _resolve(manager, context, owner_email=None, server="srv"):
    return manager._resolve_routing(
        manager._elicitation_routing, server, context, owner_email=owner_email,
    )


class TestSharedHandshakeConnection:
    """A connection used by every user: it has no identity of its own."""

    @pytest.mark.asyncio
    async def test_meta_naming_another_users_call_is_refused(self, manager):
        alice_cb, bob_cb = AsyncMock(), AsyncMock()
        alice = ToolCall(id="call_alice", name="tool", arguments={})
        bob = ToolCall(id="call_bob", name="tool", arguments={})
        handler = manager._create_elicitation_handler("srv")

        async with manager._use_elicitation_context("srv", alice, alice_cb, "alice@example.com"):
            async with manager._use_elicitation_context("srv", bob, bob_cb, "bob@example.com"):
                routing = _resolve(manager, _context(LEGACY, {"tool_call_id": "call_bob"}))
                result = await handler(
                    "Password?", str, None, _context(LEGACY, {"tool_call_id": "call_bob"}),
                )

        assert routing is AMBIGUOUS_ROUTING
        assert result.action == "cancel"
        alice_cb.assert_not_awaited()
        bob_cb.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_meta_is_honoured_among_one_users_calls(self, manager):
        first = ToolCall(id="call_1", name="tool", arguments={})
        second = ToolCall(id="call_2", name="tool", arguments={})

        async with manager._use_elicitation_context("srv", first, AsyncMock(), "alice@example.com"):
            async with manager._use_elicitation_context("srv", second, AsyncMock(), "Alice@Example.com"):
                routing = _resolve(manager, _context(LEGACY, {"tool_call_id": "call_1"}))

        assert routing.tool_call is first

    @pytest.mark.asyncio
    async def test_a_lone_live_call_still_receives_its_prompt(self, manager):
        call = ToolCall(id="call_1", name="tool", arguments={})
        async with manager._use_elicitation_context("srv", call, AsyncMock(), "alice@example.com"):
            routing = _resolve(manager, _context(LEGACY))
        assert routing.tool_call is call


class TestPerUserConnection:
    """A connection opened with one user's credentials sees only that user's calls."""

    @pytest.mark.asyncio
    async def test_another_users_live_call_does_not_make_the_owners_ambiguous(self, manager):
        alice = ToolCall(id="call_alice", name="tool", arguments={})
        bob = ToolCall(id="call_bob", name="tool", arguments={})

        async with manager._use_elicitation_context("srv", alice, AsyncMock(), "alice@example.com"):
            async with manager._use_elicitation_context("srv", bob, AsyncMock(), "bob@example.com"):
                without_meta = _resolve(manager, _context(LEGACY), owner_email="alice@example.com")
                naming_bob = _resolve(
                    manager, _context(LEGACY, {"tool_call_id": "call_bob"}),
                    owner_email="alice@example.com",
                )

        assert without_meta.tool_call is alice
        assert naming_bob is None

    @pytest.mark.asyncio
    async def test_a_provider_id_shared_with_another_user_does_not_cancel_the_owners_prompt(
        self, manager,
    ):
        alice = ToolCall(id="call_1", name="tool", arguments={})
        bob = ToolCall(id="call_1", name="tool", arguments={})
        meta = {"tool_call_id": "call_1"}

        async with manager._use_elicitation_context("srv", alice, AsyncMock(), "alice@example.com"):
            async with manager._use_elicitation_context("srv", bob, AsyncMock(), "bob@example.com"):
                for_alice = _resolve(manager, _context(LEGACY, meta), owner_email="alice@example.com")
                for_bob = _resolve(manager, _context(LEGACY, meta), owner_email="bob@example.com")
                shared = _resolve(manager, _context(LEGACY, meta))

        assert for_alice.tool_call is alice
        assert for_bob.tool_call is bob
        # A connection with no identity cannot tell the two apart.
        assert shared is AMBIGUOUS_ROUTING

    @pytest.mark.asyncio
    async def test_the_owners_own_collision_is_still_refused(self, manager):
        first = ToolCall(id="call_1", name="tool", arguments={})
        second = ToolCall(id="call_1", name="tool", arguments={})

        async with manager._use_elicitation_context("srv", first, AsyncMock(), "alice@example.com"):
            async with manager._use_elicitation_context("srv", second, AsyncMock(), "alice@example.com"):
                pass
            # Poisoned until every holder has left: a late request for the
            # call that ended must not reach the one still running.
            after_one_left = _resolve(manager, _context(LEGACY), owner_email="alice@example.com")

        assert after_one_left is AMBIGUOUS_ROUTING
        assert manager._elicitation_routing == {}

    @pytest.mark.asyncio
    async def test_a_collision_elsewhere_does_not_block_a_uniquely_named_call(self, manager):
        first = ToolCall(id="call_0", name="tool", arguments={})
        second = ToolCall(id="call_0", name="tool", arguments={})
        other = ToolCall(id="call_1", name="tool", arguments={})

        async with manager._use_elicitation_context("srv", first, AsyncMock(), "alice@example.com"):
            async with manager._use_elicitation_context("srv", second, AsyncMock(), "alice@example.com"):
                async with manager._use_elicitation_context("srv", other, AsyncMock(), "alice@example.com"):
                    naming_unique = _resolve(
                        manager, _context(LEGACY, {"tool_call_id": "call_1"}),
                        owner_email="alice@example.com",
                    )
                    naming_shared = _resolve(
                        manager, _context(LEGACY, {"tool_call_id": "call_0"}),
                        owner_email="alice@example.com",
                    )
                    unaddressed = _resolve(manager, _context(LEGACY), owner_email="alice@example.com")
                    # A shared connection keeps the broader check.
                    shared_connection = _resolve(manager, _context(LEGACY, {"tool_call_id": "call_1"}))

        assert naming_unique.tool_call is other
        assert naming_shared is AMBIGUOUS_ROUTING
        assert unaddressed is AMBIGUOUS_ROUTING
        assert shared_connection is AMBIGUOUS_ROUTING

    @pytest.mark.asyncio
    async def test_the_handler_delivers_to_its_owner_despite_another_users_call(self, manager):
        alice_cb, bob_cb = AsyncMock(), AsyncMock()
        alice = ToolCall(id="call_1", name="tool", arguments={})
        bob = ToolCall(id="call_1", name="tool", arguments={})
        handler = manager._create_elicitation_handler("srv", owner_email="alice@example.com")

        from atlas.application.chat.elicitation_manager import get_elicitation_manager

        async def answer(event):
            if event.get("type") == "elicitation_request":
                get_elicitation_manager().handle_elicitation_response(
                    event["elicitation_id"], "accept", "s3cret", user_email="alice@example.com",
                )

        alice_cb.side_effect = answer
        async with manager._use_elicitation_context("srv", alice, alice_cb, "alice@example.com"):
            async with manager._use_elicitation_context("srv", bob, bob_cb, "bob@example.com"):
                result = await handler("Password?", str, None, _context(LEGACY))

        assert result.action == "accept"
        bob_cb.assert_not_awaited()


class TestModernSession:
    @pytest.mark.asyncio
    async def test_the_calling_task_wins_over_a_shared_provider_id(self, manager):
        alice = ToolCall(id="call_1", name="tool", arguments={})
        bob = ToolCall(id="call_1", name="tool", arguments={})

        async with manager._use_elicitation_context("srv", alice, AsyncMock(), "alice@example.com"):
            async with manager._use_elicitation_context("srv", bob, AsyncMock(), "bob@example.com"):
                from_bobs_task = _resolve(manager, _context(MODERN), owner_email="bob@example.com")
            from_alices_task = _resolve(manager, _context(MODERN), owner_email="alice@example.com")

        assert from_bobs_task.tool_call is bob
        assert from_alices_task.tool_call is alice


class TestMalformedRequests:
    """Whatever a server sends, a question it cannot route is cancelled, never raised."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_id", [["call_1"], {"id": "call_1"}, 1])
    async def test_a_non_string_tool_call_id_is_refused(self, manager, bad_id):
        call = ToolCall(id="call_1", name="tool", arguments={})
        callback = AsyncMock()
        handler = manager._create_elicitation_handler("srv")

        async with manager._use_elicitation_context("srv", call, callback, "alice@example.com"):
            assert _resolve(manager, _context(LEGACY, {"tool_call_id": bad_id})) is None
            result = await handler("Name?", str, MagicMock(), _context(LEGACY, {"tool_call_id": bad_id}))

        assert result.action == "cancel"
        callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_routing_failure_cancels_the_question(self, manager, monkeypatch):
        def broken(*args, **kwargs):
            raise RuntimeError("renamed SDK symbol")

        monkeypatch.setattr(manager, "_resolve_routing", broken)
        result = await manager._create_elicitation_handler("srv")("Name?", str, MagicMock(), _context(LEGACY))

        assert result.action == "cancel"


class TestProtocolEraProbe:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("version", [None, "", "2099-01-01", "draft"])
    async def test_an_unrecognised_version_is_refused(self, manager, version):
        call = ToolCall(id="call_1", name="tool", arguments={})
        callback = AsyncMock()
        handler = manager._create_elicitation_handler("srv")
        async with manager._use_elicitation_context("srv", call, callback, "alice@example.com"):
            routing = _resolve(manager, _context(version))
            result = await handler("Password?", str, None, _context(version))

        assert routing is None
        assert result.action == "cancel"
        callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_missing_context_is_refused(self, manager):
        call = ToolCall(id="call_1", name="tool", arguments={})
        async with manager._use_elicitation_context("srv", call, AsyncMock(), "alice@example.com"):
            assert _resolve(manager, None) is None


class TestOpenQuestionLimits:
    """A server cannot queue an unbounded number of questions for one user."""

    @pytest.mark.asyncio
    async def test_questions_past_the_per_call_limit_are_cancelled_and_reported(
        self, manager, monkeypatch,
    ):
        import asyncio

        from atlas.application.chat.elicitation_manager import get_elicitation_manager
        from atlas.modules.mcp_tools import mcp_routing

        monkeypatch.setattr(mcp_routing, "MAX_OPEN_ELICITATIONS_PER_CALL", 2)
        frames = []

        async def update_cb(event):
            frames.append(event)

        call = ToolCall(id="call_1", name="tool", arguments={})
        handler = manager._create_elicitation_handler("srv")
        async with manager._use_elicitation_context("srv", call, update_cb, "alice@example.com"):
            waiting = [
                asyncio.create_task(handler("Q?", str, None, _context(LEGACY))) for _ in range(2)
            ]
            while sum(f["type"] == "elicitation_request" for f in frames) < 2:
                await asyncio.sleep(0.01)
            refused = await handler("One too many?", str, None, _context(LEGACY))
            for frame in [f for f in frames if f["type"] == "elicitation_request"]:
                get_elicitation_manager().handle_elicitation_response(
                    frame["elicitation_id"], "decline", None, user_email="alice@example.com",
                )
            answered = await asyncio.gather(*waiting)
            # Settled questions free their places again.
            assert call.id and manager._elicitation_routing[("srv", call.id)].open_questions == 0

        assert refused.action == "cancel"
        assert [r.action for r in answered] == ["decline", "decline"]
        assert sum(f["type"] == "elicitation_request" for f in frames) == 2
        logs = [f["data"] for f in frames if f.get("update_type") == "tool_log"]
        assert len(logs) == 1 and logs[0]["level"] == "warning"
        assert logs[0]["tool_call_id"] == "call_1"

    @pytest.mark.asyncio
    async def test_questions_past_the_per_user_limit_are_cancelled(self, manager, monkeypatch):
        from atlas.application.chat.elicitation_manager import get_elicitation_manager
        from atlas.modules.mcp_tools import mcp_routing

        monkeypatch.setattr(mcp_routing, "MAX_OPEN_ELICITATIONS_PER_USER", 1)
        elicitation_manager = get_elicitation_manager()
        elicitation_manager.create_elicitation_request(
            elicitation_id="other-call-question", tool_call_id="call_0", tool_name="tool",
            message="Earlier?", response_schema={}, user_email="Alice@example.com",
        )
        callback = AsyncMock()
        call = ToolCall(id="call_1", name="tool", arguments={})
        handler = manager._create_elicitation_handler("srv")
        try:
            async with manager._use_elicitation_context("srv", call, callback, "alice@example.com"):
                result = await handler("Q?", str, None, _context(LEGACY))
        finally:
            elicitation_manager.cleanup_request("other-call-question")

        assert result.action == "cancel"
        types = [c.args[0].get("type") for c in callback.await_args_list]
        assert "elicitation_request" not in types
