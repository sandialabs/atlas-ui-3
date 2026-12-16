"""Interop with the official a2a-sdk client (dev-only ``a2a-interop`` group).

Skipped unless ``a2a-sdk`` is installed: ``uv sync --group a2a-interop``.
The SDK fetches and parses the Agent Card, then sends, polls and cancels
through ATLAS's JSON-RPC endpoint in process.
"""
import json
from types import SimpleNamespace

import httpx
import pytest

pytest.importorskip("a2a")

from a2a.client import A2ACardResolver  # noqa: E402

from atlas.routes import a2a_routes  # noqa: E402
from atlas.routes.a2a_store import A2AStore  # noqa: E402
from atlas.tests.test_a2a_routes import (  # noqa: E402
    PEERS_DOC,
    TOKEN_A,
    FakeRuns,
)


def _app(tmp_path, runs, tokens=None):
    from fastapi import FastAPI

    peers = tmp_path / "peers.json"
    peers.write_text(json.dumps(PEERS_DOC))
    settings = SimpleNamespace(
        feature_a2a_enabled=True, feature_agent_runs_api_enabled=True,
        feature_chat_history_enabled=True, feature_agent_mode_available=True,
        a2a_public_url="https://atlas.test/a2a", a2a_allow_http_url=False,
        a2a_peers_file=str(peers), a2a_state_file=None, a2a_blocking_timeout_seconds=2)
    factory = SimpleNamespace(get_config_manager=lambda: SimpleNamespace(app_settings=settings))
    store = A2AStore()
    app = FastAPI()
    app.include_router(a2a_routes.router)
    app.dependency_overrides[a2a_routes.get_factory] = lambda: factory
    app.dependency_overrides[a2a_routes.get_backend_builder] = lambda: (
        lambda f, s: a2a_routes.Backend(get_run=runs.get_run, launch=runs.launch,
                                        follow_up=runs.follow_up, cancel=runs.cancel,
                                        store=store, blocking_timeout=2, poll_interval=0, chunk_interval=0,
                                        token_source=tokens.source if tokens else None))
    return app


async def test_sdk_client_round_trip(tmp_path):
    from a2a.client import ClientConfig
    from a2a.client.client_factory import create_client
    from a2a.types import GetTaskRequest, Message, Part, Role, SendMessageRequest

    runs = FakeRuns()
    transport = httpx.ASGITransport(app=_app(tmp_path, runs))
    async with httpx.AsyncClient(transport=transport, base_url="https://atlas.test",
                                 headers={"Authorization": f"Bearer {TOKEN_A}"}) as http:
        card = await A2ACardResolver(http, "https://atlas.test").get_agent_card()
        assert card.supported_interfaces[0].protocol_version == "1.0"
        assert card.capabilities.streaming
        client = await create_client(
            card, client_config=ClientConfig(httpx_client=http, streaming=False))
        request = SendMessageRequest(message=Message(
            role=Role.ROLE_USER, message_id="interop-1", parts=[Part(text="hello")]))
        events = [event async for event in client.send_message(request)]
        task = None
        for event in events:
            candidate = event[0] if isinstance(event, tuple) else event
            if hasattr(candidate, "HasField") and candidate.HasField("task"):
                task = candidate.task
            elif getattr(candidate, "id", None):
                task = candidate
        assert task is not None, events
        assert task.status.state == 3  # TASK_STATE_COMPLETED
        assert task.artifacts[0].parts[0].text == "reply run-1"
        fetched = await client.get_task(GetTaskRequest(id=task.id))
        assert fetched.id == task.id


async def test_sdk_client_streams_a_message(tmp_path):
    from a2a.client import ClientConfig
    from a2a.client.client_factory import create_client
    from a2a.types import Message, Part, Role, SendMessageRequest

    runs = FakeRuns()
    transport = httpx.ASGITransport(app=_app(tmp_path, runs))
    async with httpx.AsyncClient(transport=transport, base_url="https://atlas.test",
                                 headers={"Authorization": f"Bearer {TOKEN_A}"}) as http:
        card = await A2ACardResolver(http, "https://atlas.test").get_agent_card()
        client = await create_client(
            card, client_config=ClientConfig(httpx_client=http, streaming=True))
        request = SendMessageRequest(message=Message(
            role=Role.ROLE_USER, message_id="interop-stream", parts=[Part(text="hello")]))
        events = [event async for event in client.send_message(request)]
    assert events, "the SDK client received no stream events"
    text = "".join(str(e) for e in events)
    assert "reply run-1" in text
    assert "TASK_STATE_COMPLETED" in text


async def test_sdk_client_receives_the_reply_as_several_artifact_chunks(tmp_path):
    from a2a.client import ClientConfig
    from a2a.client.client_factory import create_client
    from a2a.types import Message, Part, Role, SendMessageRequest

    from atlas.tests.test_a2a_tokens import FakeTokens, Scripted, complete

    tokens = FakeTokens()
    runs = Scripted(tokens)
    runs.script = [
        lambda rid, run: tokens.emit(rid, "Streaming ", first=True),
        lambda rid, run: tokens.emit(rid, "works "),
        lambda rid, run: (tokens.emit(rid, "end to end."), tokens.emit(rid, "", last=True),
                          complete(run, "Streaming works end to end.")),
    ]
    transport = httpx.ASGITransport(app=_app(tmp_path, runs, tokens))
    async with httpx.AsyncClient(transport=transport, base_url="https://atlas.test",
                                 headers={"Authorization": f"Bearer {TOKEN_A}"}) as http:
        card = await A2ACardResolver(http, "https://atlas.test").get_agent_card()
        client = await create_client(
            card, client_config=ClientConfig(httpx_client=http, streaming=True))
        request = SendMessageRequest(message=Message(
            role=Role.ROLE_USER, message_id="interop-chunks", parts=[Part(text="go")]))
        events = [event async for event in client.send_message(request)]
    updates = []
    for event in events:
        candidate = event[0] if isinstance(event, tuple) else event
        if hasattr(candidate, "HasField") and candidate.HasField("artifact_update"):
            updates.append(candidate.artifact_update)
    assert len(updates) >= 3, events
    assert "".join(u.artifact.parts[0].text for u in updates) == "Streaming works end to end."
    assert updates[-1].last_chunk and any(u.append for u in updates)
    assert len({u.artifact.artifact_id for u in updates}) == 1
