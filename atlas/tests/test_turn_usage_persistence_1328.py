"""A chat turn's LLM usage reaches the stored conversation (issue #1328).

Drives ``ChatService.handle_chat_message`` with a stand-in orchestrator that
makes several LLM calls into the turn's usage sink (an agent turn), then reads
the conversation back out of DuckDB: the closing reply carries the summary of
every call, its usage columns and the conversation totals are filled, and a
stopped turn is recorded as cancelled with the calls it did make.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from atlas.application.chat.service import ChatService
from atlas.domain.messages.message_usage import LLM_USAGE_METADATA_KEY, TOOL_RESPONSE_MESSAGE_KEY
from atlas.domain.messages.models import Message, MessageRole
from atlas.modules.chat_history import ConversationRepository, get_session_factory, init_database
from atlas.modules.chat_history.database import reset_engine
from atlas.modules.config.config_manager import config_manager
from atlas.modules.llm.usage_tracking import record_invocation, set_agent_step, usage_scope

USER = config_manager.app_settings.test_user


@pytest.fixture(autouse=True)
def _clean():
    reset_engine()
    yield
    reset_engine()


@pytest.fixture
def repo(tmp_path):
    init_database(f"duckdb:///{tmp_path / 'turn.db'}")
    return ConversationRepository(get_session_factory())


def _service(repo):
    sessions = {}

    async def _get(sid):
        return sessions.get(sid)

    async def _put(session):
        sessions[session.id] = session

    session_repo = MagicMock()
    session_repo.get = AsyncMock(side_effect=_get)
    session_repo.create = AsyncMock(side_effect=_put)
    session_repo.update = AsyncMock(side_effect=_put)
    service = ChatService(
        llm=MagicMock(), tool_manager=MagicMock(), connection=MagicMock(),
        config_manager=MagicMock(), session_repository=session_repo,
        conversation_repository=repo,
    )
    return service, sessions


def _call(step, prompt, completion, **extra):
    set_agent_step(step)
    record_invocation(
        {"prompt_tokens": prompt, "completion_tokens": completion},
        model="test-model", provider="openai", latency_ms=50, **extra,
    )


@pytest.mark.asyncio
async def test_agent_turn_usage_is_saved_on_the_reply(repo):
    service, sessions = _service(repo)
    session_id, conversation_id = uuid4(), str(uuid4())

    async def fake_execute(**kwargs):
        session = kwargs["session"]
        with usage_scope(kwargs["usage_sink"]):
            session.history.add_message(Message(role=MessageRole.USER, content=kwargs["content"]))
            _call(1, 100, 10, finish_reason="tool_calls")
            session.history.add_message(Message(
                role=MessageRole.TOOL, content="Tool call: t",
                metadata={"message_type": "tool_call", "tool_name": "t", "status": "completed"},
            ))
            _call(2, 150, 20, finish_reason="stop")
            set_agent_step(None)
            session.history.add_message(Message(role=MessageRole.ASSISTANT, content="done"))
        return {}

    orchestrator = MagicMock()
    orchestrator.execute = AsyncMock(side_effect=fake_execute)
    with patch.object(service, "_get_orchestrator", return_value=orchestrator):
        await service.handle_chat_message(
            session_id=session_id, content="go", model="test-model", user_email=USER,
            agent_mode=True, conversation_id=conversation_id,
        )

    session = sessions[session_id]
    stored = repo.get_conversation(session.context.get("conversation_id", str(session_id)), USER)
    reply = stored["messages"][-1]
    summary = reply["metadata"][LLM_USAGE_METADATA_KEY]
    assert summary["llm_calls"] == 2 and summary["status"] == "completed"
    assert [c["agent_step"] for c in summary["invocations"]] == [1, 2]
    assert reply["usage"]["input_tokens"] == 250 and reply["usage"]["output_tokens"] == 30
    assert reply["usage"]["model"] == "test-model" and reply["usage"]["finish_reason"] == "stop"
    assert stored["usage"]["llm_calls"] == 2 and stored["usage"]["cached_tokens"] is None
    tool_row = stored["messages"][1]
    assert tool_row["metadata"][TOOL_RESPONSE_MESSAGE_KEY] == reply["id"]
    assert stored["messages"][0]["usage"] is None


@pytest.mark.asyncio
async def test_stopped_turn_records_the_calls_it_made(repo):
    service, sessions = _service(repo)
    session_id, conversation_id = uuid4(), str(uuid4())
    started = asyncio.Event()

    async def fake_execute(**kwargs):
        session = kwargs["session"]
        with usage_scope(kwargs["usage_sink"]):
            session.history.add_message(Message(role=MessageRole.USER, content=kwargs["content"]))
            _call(1, 80, 5)
            set_agent_step(None)
            started.set()
            await asyncio.sleep(3600)

    orchestrator = MagicMock()
    orchestrator.execute = AsyncMock(side_effect=fake_execute)

    async def turn():
        with patch.object(service, "_get_orchestrator", return_value=orchestrator):
            await service.handle_chat_message(
                session_id=session_id, content="go", model="test-model", user_email=USER,
                agent_mode=True, conversation_id=conversation_id,
            )

    task = asyncio.create_task(turn())
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)

    session = sessions[session_id]
    stored = repo.get_conversation(session.context.get("conversation_id", str(session_id)), USER)
    closing = stored["messages"][-1]
    assert closing["role"] == "assistant"
    assert closing["usage"]["status"] == "cancelled" and closing["usage"]["input_tokens"] == 80
