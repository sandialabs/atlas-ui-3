"""The tool call timeout does not run while the user is answering (#905).

MCP_CALL_TIMEOUT (120 s by default) bounds the server; each question has its
own, longer wait (the approval timeout). Without the pause a user taking more
than the call timeout to answer would lose the tool call.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from atlas.domain.messages.models import ToolCall
from atlas.modules.mcp_tools.mcp_routing import CallDeadline, call_deadline


def _legacy_context():
    context = MagicMock()
    context.session.protocol_version = "2025-11-25"
    context.meta = None
    return context


@pytest.fixture
def manager():
    from atlas.modules.mcp_tools.client import MCPToolManager
    return MCPToolManager(config_path="/tmp/nonexistent_mcp_test.json")


class TestCallDeadline:
    @pytest.mark.asyncio
    async def test_paused_time_is_not_counted(self):
        async with call_deadline(0.2) as deadline:
            deadline.pause()
            await asyncio.sleep(0.3)
            deadline.resume()
            await asyncio.sleep(0.05)

    @pytest.mark.asyncio
    async def test_time_outside_a_pause_still_counts(self):
        with pytest.raises(TimeoutError):
            async with call_deadline(0.2) as deadline:
                deadline.pause()
                await asyncio.sleep(0.05)
                deadline.resume()
                await asyncio.sleep(0.3)

    @pytest.mark.asyncio
    async def test_overlapping_pauses_resume_once_the_last_one_ends(self):
        with pytest.raises(TimeoutError):
            async with call_deadline(0.15) as deadline:
                deadline.pause()
                deadline.pause()
                deadline.resume()
                await asyncio.sleep(0.2)  # still paused: one question is open
                deadline.resume()
                await asyncio.sleep(0.3)

    @pytest.mark.asyncio
    async def test_resume_after_the_call_ended_is_harmless(self):
        async with call_deadline(1) as deadline:
            deadline.pause()
        deadline.resume()
        assert isinstance(deadline, CallDeadline)


class TestElicitationPausesTheCall:
    @pytest.mark.asyncio
    async def test_a_slow_answer_does_not_time_the_call_out(self, manager):
        from atlas.application.chat.elicitation_manager import get_elicitation_manager

        handler = manager._create_elicitation_handler("srv")

        async def update_cb(event):
            if event.get("type") == "elicitation_request":
                async def answer_later():
                    await asyncio.sleep(0.4)  # longer than the call timeout
                    get_elicitation_manager().handle_elicitation_response(
                        event["elicitation_id"], "accept", "Ada", user_email="alice@example.com",
                    )
                asyncio.get_running_loop().create_task(answer_later())

        client = MagicMock()

        async def call_tool(name, arguments, **kwargs):
            # A handshake-era server asking over the back-channel, from the
            # session's receive loop rather than the calling task.
            result = await asyncio.get_running_loop().create_task(
                handler("Name?", str, None, _legacy_context())
            )
            return result

        client.call_tool = AsyncMock(side_effect=call_tool)
        call = ToolCall(id="call_1", name="tool", arguments={})
        async with manager._use_elicitation_context("srv", call, update_cb, "alice@example.com"):
            result = await manager._call_tool_announcing_tasks(
                client, "srv", "tool", {}, {}, call_timeout=0.2,
            )

        assert result.action == "accept"
        assert result.content == {"value": "Ada"}

    @pytest.mark.asyncio
    async def test_a_slow_server_still_times_out(self, manager):
        client = MagicMock()

        async def call_tool(name, arguments, **kwargs):
            await asyncio.sleep(1)

        client.call_tool = AsyncMock(side_effect=call_tool)
        call = ToolCall(id="call_1", name="tool", arguments={})
        async with manager._use_elicitation_context("srv", call, AsyncMock(), "alice@example.com"):
            with pytest.raises(TimeoutError):
                await manager._call_tool_announcing_tasks(
                    client, "srv", "tool", {}, {}, call_timeout=0.1,
                )
