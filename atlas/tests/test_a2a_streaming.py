# ruff: noqa: F811  (fixtures are imported from test_a2a_routes)
"""A2A streaming: SendStreamingMessage and SubscribeToTask over SSE."""
import asyncio
import json

from atlas.tests.test_a2a_routes import (  # noqa: F401
    TOKEN_A,
    TOKEN_B,
    TOKEN_OBS,
    auth,
    client_for,
    rpc,
    runs,
    send,
)


def frames(response):
    """JSON-RPC responses carried by an SSE body (comments are ignored)."""
    out = []
    for block in response.text.split("\n\n"):
        data = [line[5:].lstrip() for line in block.splitlines() if line.startswith("data:")]
        if data:
            out.append(json.loads("\n".join(data)))
    return out


def streaming(text="hello", **message):
    body = send(text, **message)
    body["method"] = "SendStreamingMessage"
    return body


def immediate(text="hello", **message):
    body = send(text, **message)
    body["params"]["configuration"] = {"returnImmediately": True}
    return body


def kinds(events):
    return [next(iter(e["result"])) for e in events]


async def test_streaming_message_emits_task_artifact_then_final_status(client_for, runs):
    async with client_for() as client:
        response = await client.post("/a2a", json=streaming(), headers=auth())
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = frames(response)
    assert kinds(events)[0] == "task"
    assert events[0]["result"]["task"]["status"]["state"] in (
        "TASK_STATE_SUBMITTED", "TASK_STATE_WORKING")
    assert kinds(events)[-2:] == ["artifactUpdate", "statusUpdate"]
    artifact = events[-2]["result"]["artifactUpdate"]
    assert artifact["artifact"]["parts"] == [{"text": "reply run-1"}]
    assert artifact["lastChunk"] is True
    final = events[-1]["result"]["statusUpdate"]
    assert final["status"]["state"] == "TASK_STATE_COMPLETED"
    assert final["taskId"] == "run-1" and final["contextId"]
    assert all(e["jsonrpc"] == "2.0" and e["id"] == 1 for e in events)
    assert len(runs.launches) == 1


async def test_streaming_follows_a_run_that_finishes_later(client_for, runs):
    runs.hold = True
    asyncio.get_running_loop().call_later(0.05, lambda: setattr(runs, "hold", False))
    async with client_for() as client:
        events = frames(await client.post("/a2a", json=streaming(), headers=auth()))
    assert events[-1]["result"]["statusUpdate"]["status"]["state"] == "TASK_STATE_COMPLETED"


async def test_stream_ends_at_the_time_limit_without_cancelling_the_run(client_for, runs):
    runs.hold = True
    async with client_for(_backend={"stream_timeout": 0.05}) as client:
        events = frames(await client.post("/a2a", json=streaming(), headers=auth()))
    assert kinds(events)[0] == "task"
    assert all(e["result"].get("statusUpdate", {}).get("status", {}).get("state")
               != "TASK_STATE_COMPLETED" for e in events)
    assert runs.cancels == []


async def test_streaming_errors_before_the_stream_are_plain_json_rpc(client_for, runs):
    async with client_for() as client:
        bad = await client.post("/a2a", json=rpc("SendStreamingMessage", {"message": {}}),
                                headers=auth())
        none = await client.post("/a2a", json=streaming(), headers={"A2A-Version": "1.0"})
    assert bad.headers["content-type"].startswith("application/a2a+json")
    assert bad.json()["error"]["code"] == -32602
    assert none.status_code == 401
    assert runs.launches == []


async def test_streaming_replay_does_not_launch_twice(client_for, runs):
    async with client_for() as client:
        await client.post("/a2a", json=streaming(messageId="same"), headers=auth())
        again = frames(await client.post("/a2a", json=streaming(messageId="same"), headers=auth()))
    assert len(runs.launches) == 1
    assert again[0]["result"]["task"]["id"] == "run-1"


async def test_subscribe_to_a_running_task_streams_until_it_finishes(client_for, runs):
    runs.hold = True
    async with client_for() as client:
        sent = await client.post("/a2a", json=immediate(), headers=auth())
        task_id = sent.json()["result"]["task"]["id"]
        asyncio.get_running_loop().call_later(0.05, lambda: setattr(runs, "hold", False))
        events = frames(await client.post(
            "/a2a", json=rpc("SubscribeToTask", {"id": task_id}), headers=auth()))
    assert kinds(events)[0] == "task"
    assert events[0]["result"]["task"]["id"] == task_id
    assert events[-1]["result"]["statusUpdate"]["status"]["state"] == "TASK_STATE_COMPLETED"


async def test_subscribe_is_scoped_like_get_task(client_for, runs):
    runs.hold = True
    async with client_for() as client:
        sent = await client.post("/a2a", json=immediate(), headers=auth())
        task_id = sent.json()["result"]["task"]["id"]
        other = await client.post("/a2a", json=rpc("SubscribeToTask", {"id": task_id}),
                                  headers=auth(TOKEN_B))
        missing = await client.post("/a2a", json=rpc("SubscribeToTask", {"id": "nope"}),
                                    headers=auth())
        bad = await client.post("/a2a", json=rpc("SubscribeToTask", {}), headers=auth())
    assert other.json()["error"]["code"] == -32001
    assert missing.json()["error"]["code"] == -32001
    assert bad.json()["error"]["code"] == -32602


async def test_subscribe_to_a_finished_task_is_unsupported(client_for, runs):
    async with client_for() as client:
        sent = await client.post("/a2a", json=send(), headers=auth())
        task_id = sent.json()["result"]["task"]["id"]
        response = await client.post("/a2a", json=rpc("SubscribeToTask", {"id": task_id}),
                                     headers=auth())
    assert response.json()["error"]["code"] == -32004


async def test_observer_subscription_never_carries_conversation_text(client_for, runs):
    runs.hold = True
    runs.runs["granted-run"] = {
        "run_id": "granted-run", "conversation_id": "c", "user": "x", "status": "running",
        "updated_at": 0, "result_status": "pending", "result": None}
    async with client_for() as client:
        asyncio.get_running_loop().call_later(0.05, lambda: setattr(runs, "hold", False))
        response = await client.post(
            "/a2a", json=rpc("SubscribeToTask", {"id": "granted-run"}), headers=auth(TOKEN_OBS))
    events = frames(response)
    assert "artifactUpdate" not in kinds(events)
    assert "reply" not in response.text
    assert events[-1]["result"]["statusUpdate"]["status"]["state"] == "TASK_STATE_COMPLETED"
