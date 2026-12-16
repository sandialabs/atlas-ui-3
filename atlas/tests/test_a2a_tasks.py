# ruff: noqa: F811  (fixtures are imported from test_a2a_routes)
"""A2A ListTasks and task history."""
import hashlib
from dataclasses import replace

import pytest

from atlas.routes.a2a_routes import parse_peers
from atlas.routes.a2a_store import A2AStore
from atlas.tests.test_a2a_routes import (  # noqa: F401
    PEERS_DOC,
    TOKEN_B,
    TOKEN_OBS,
    auth,
    client_for,
    rpc,
    runs,
    send,
)


async def three_tasks(client, ctx=("c1", "c2", "c3")):
    ids = []
    for i, c in enumerate(ctx, 1):
        body = (await client.post("/a2a", json=send(f"question {i}", messageId=f"m{i}",
                                                    contextId=c), headers=auth())).json()
        ids.append(body["result"]["task"]["id"])
    return ids


async def ask(client, method, params, token=None):
    headers = auth(token) if token else auth()
    return (await client.post("/a2a", json=rpc(method, params), headers=headers)).json()


async def test_list_tasks_returns_only_the_callers_tasks_newest_first(client_for, runs):
    async with client_for() as client:
        ids = await three_tasks(client)
        other = await client.post("/a2a", json=send("theirs", messageId="o1"),
                                  headers=auth(TOKEN_B))
        mine = await ask(client, "ListTasks", {})
        theirs = await ask(client, "ListTasks", {}, TOKEN_B)
        observer = await ask(client, "ListTasks", {}, TOKEN_OBS)
    assert other.status_code == 200
    assert [t["id"] for t in mine["result"]["tasks"]] == list(reversed(ids))
    assert mine["result"]["totalSize"] == 3 and mine["result"]["nextPageToken"] == ""
    assert mine["result"]["pageSize"] == 50
    assert [t["id"] for t in theirs["result"]["tasks"]] == ["run-4"]
    assert observer["result"]["tasks"] == [] and observer["result"]["totalSize"] == 0


async def test_list_tasks_pages(client_for, runs):
    async with client_for() as client:
        ids = await three_tasks(client)
        first = (await ask(client, "ListTasks", {"pageSize": 2}))["result"]
        second = (await ask(client, "ListTasks", {
            "pageSize": 2, "pageToken": first["nextPageToken"]}))["result"]
    assert [t["id"] for t in first["tasks"]] == [ids[2], ids[1]]
    assert first["nextPageToken"] and first["totalSize"] == 3
    assert [t["id"] for t in second["tasks"]] == [ids[0]] and second["nextPageToken"] == ""


async def test_list_tasks_filters(client_for, runs):
    async with client_for() as client:
        ids = await three_tasks(client)
        runs.runs[ids[1]]["status"] = "cancelled"
        by_context = await ask(client, "ListTasks", {"contextId": "c2"})
        by_status = await ask(client, "ListTasks", {"status": "TASK_STATE_CANCELED"})
        completed = await ask(client, "ListTasks", {"status": "TASK_STATE_COMPLETED",
                                                    "pageSize": 1})
        after = await ask(client, "ListTasks", {"statusTimestampAfter": "2999-01-01T00:00:00Z"})
        before = await ask(client, "ListTasks", {"statusTimestampAfter": "1969-12-31T00:00:00Z"})
    assert [t["id"] for t in by_context["result"]["tasks"]] == [ids[1]]
    assert [t["id"] for t in by_status["result"]["tasks"]] == [ids[1]]
    assert by_status["result"]["totalSize"] == 1
    assert completed["result"]["totalSize"] == 2 and completed["result"]["nextPageToken"]
    assert after["result"]["tasks"] == [] and len(before["result"]["tasks"]) == 3


async def test_list_tasks_omits_artifacts_and_history_unless_asked(client_for, runs):
    async with client_for() as client:
        await three_tasks(client, ctx=("c1",))
        plain = (await ask(client, "ListTasks", {}))["result"]["tasks"][0]
        rich = (await ask(client, "ListTasks", {"includeArtifacts": True,
                                                "historyLength": 5}))["result"]["tasks"][0]
    assert "artifacts" not in plain and "history" not in plain
    assert rich["artifacts"][0]["parts"] == [{"text": "reply run-1"}]
    assert [m["role"] for m in rich["history"]] == ["ROLE_USER", "ROLE_AGENT"]


async def test_list_tasks_skips_tasks_the_runs_layer_no_longer_has(client_for, runs):
    async with client_for() as client:
        ids = await three_tasks(client)
        del runs.runs[ids[1]]
        body = await ask(client, "ListTasks", {})
    assert [t["id"] for t in body["result"]["tasks"]] == [ids[2], ids[0]]


async def test_list_tasks_rejects_bad_params(client_for, runs):
    async with client_for() as client:
        for params in ({"pageSize": 0}, {"pageSize": 101}, {"pageSize": "5"}, {"pageToken": "zz"},
                       {"status": "NOPE"}, {"historyLength": -1}, {"extra": 1},
                       {"statusTimestampAfter": "yesterday"}, {"includeArtifacts": "yes"},
                       {"contextId": 5}):
            body = await ask(client, "ListTasks", params)
            assert body["error"]["code"] == -32602, params


async def test_get_task_history(client_for, runs):
    async with client_for() as client:
        ids = await three_tasks(client, ctx=("c1",))
        both = (await ask(client, "GetTask", {"id": ids[0], "historyLength": 10}))["result"]
        last = (await ask(client, "GetTask", {"id": ids[0], "historyLength": 1}))["result"]
        none = (await ask(client, "GetTask", {"id": ids[0]}))["result"]
        bad = await ask(client, "GetTask", {"id": ids[0], "historyLength": -1})
    assert [m["role"] for m in both["history"]] == ["ROLE_USER", "ROLE_AGENT"]
    assert both["history"][0]["parts"] == [{"text": "question 1"}]
    assert both["history"][0]["messageId"] == "m1"
    assert both["history"][1]["parts"] == [{"text": "reply run-1"}]
    assert all(m["taskId"] == ids[0] and m["contextId"] == "c1" for m in both["history"])
    assert [m["role"] for m in last["history"]] == ["ROLE_AGENT"]
    assert "history" not in none
    assert bad["error"]["code"] == -32602


async def test_send_message_honours_history_length(client_for, runs):
    body = send("hello", messageId="h1")
    body["params"]["configuration"] = {"historyLength": 1}
    async with client_for() as client:
        task = (await client.post("/a2a", json=body, headers=auth())).json()["result"]["task"]
    assert [m["role"] for m in task["history"]] == ["ROLE_AGENT"]


async def test_observers_never_get_history(client_for, runs):
    runs.runs["granted-run"] = {
        "run_id": "granted-run", "conversation_id": "c", "user": "x", "status": "completed",
        "updated_at": 0, "result_status": "available", "result": "secret"}
    async with client_for() as client:
        body = await ask(client, "GetTask", {"id": "granted-run", "historyLength": 5}, TOKEN_OBS)
    assert "history" not in body["result"] and "artifacts" not in body["result"]


def test_history_text_persists_and_old_state_still_loads(tmp_path):
    path = tmp_path / "a2a.json"
    peer = parse_peers(PEERS_DOC)[0]
    store = A2AStore(path=str(path))
    store.record(peer, task_id="run-1", alias="ctx", conversation_id="conv", message_id="m",
                 text="hi there")
    assert A2AStore(path=str(path)).meta("run-1") == {"message_id": "m", "text": "hi there"}
    path.write_text('{"tasks": {"run-9": {"peer": "hermes", "context": "c"}}, '
                    '"contexts": {}, "messages": {}}')
    old = A2AStore(path=str(path))
    assert old.task(peer, "run-9") and old.meta("run-9") is None
    assert [t for t, _ in old.tasks_of(peer)] == ["run-9"]
    assert hashlib.sha256  # keep import used


def test_scope_binding_survives_reload(tmp_path):
    peer = parse_peers(PEERS_DOC)[0]
    state = str(tmp_path / "state.json")
    store = A2AStore(path=state)
    store.record(peer, task_id="fixture-run", alias="fixture-context",
                 conversation_id="fixture-conversation", message_id="fixture-message")
    reopened = A2AStore(path=state)
    grant = reopened.context(peer, "fixture-context")
    assert grant["scope"] == reopened.scope(peer)
    for changed in (
        replace(peer, workspace="Another workspace"),
        replace(peer, model="another-model"),
        replace(peer, compliance_level="another-level"),
        replace(peer, allow_approval_pause=not peer.allow_approval_pause),
        replace(peer, user="another@example.com"),
    ):
        assert reopened.scope(changed) != grant["scope"]


def test_state_reload_retries_after_read_failure(tmp_path):
    peer = parse_peers(PEERS_DOC)[0]
    path = tmp_path / "state.json"
    store = A2AStore(path=str(path))
    store.record(peer, task_id="fixture-run", alias="fixture-context",
                 conversation_id="fixture-conversation", message_id="fixture-message")
    original = path.read_bytes()
    path.write_text("{")
    reopened = A2AStore(path=str(path))
    with pytest.raises(ValueError):
        reopened.task(peer, "fixture-run")
    assert not reopened.loaded
    assert reopened.tasks == {}
    path.write_bytes(original)
    assert reopened.task(peer, "fixture-run") is not None
    assert reopened.loaded


async def test_filtered_listing_complete_across_pages(client_for, runs, tmp_path):
    peer = parse_peers(PEERS_DOC)[0]
    path = str(tmp_path / "large-state.json")
    store = A2AStore()
    for i in range(510):
        task_id = runs._new(peer.user)["run_id"]
        store.record(peer, task_id=task_id, alias=f"c{i}",
                     conversation_id=f"conv-{i+1}", message_id=f"m{i}")
    store.path = path
    store._save()
    async with client_for(a2a_state_file=path) as client:
        first = (await ask(client, "ListTasks", {
            "status": "TASK_STATE_COMPLETED", "pageSize": 100}))["result"]
        assert first["totalSize"] == 510
        page = first
        seen = [task["id"] for task in page["tasks"]]
        while page["nextPageToken"]:
            page = (await ask(client, "ListTasks", {
                "status": "TASK_STATE_COMPLETED", "pageSize": 100,
                "pageToken": page["nextPageToken"]}))["result"]
            assert page["totalSize"] == 510
            seen.extend(task["id"] for task in page["tasks"])
    assert len(seen) == len(set(seen)) == 510
    assert seen[-1] == "run-1"


async def test_list_tasks_requires_owner_metadata(client_for, runs):
    async with client_for() as client:
        ids = await three_tasks(client)
        runs.runs[ids[1]].pop("user")
        result = (await ask(client, "ListTasks", {}))["result"]
    assert result["totalSize"] == 2
    assert [task["id"] for task in result["tasks"]] == [ids[2], ids[0]]


def test_state_load_validates_nested_records(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"tasks":{"fixture":{}},"contexts":{},"messages":{}}')
    store = A2AStore(path=str(path))
    with pytest.raises(ValueError):
        store.tasks_of(parse_peers(PEERS_DOC)[0])
    assert not store.loaded
    assert store.tasks == {}
