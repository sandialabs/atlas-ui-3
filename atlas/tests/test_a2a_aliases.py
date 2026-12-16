# ruff: noqa: F811  (fixtures are imported from test_a2a_routes)
"""v0.3 method names resolve to the 1.0 handlers (wire format stays 1.0)."""
import pytest

from atlas.routes.a2a_dispatch import METHOD_ALIASES, canonical_method
from atlas.tests.test_a2a_limits import Clock, limits  # noqa: F401
from atlas.tests.test_a2a_routes import (  # noqa: F401
    TOKEN_A,
    auth,
    client_for,
    rpc,
    runs,
    send,
)
from atlas.tests.test_a2a_streaming import frames


def test_alias_table():
    assert METHOD_ALIASES == {
        "message/send": "SendMessage",
        "message/stream": "SendStreamingMessage",
        "tasks/get": "GetTask",
        "tasks/cancel": "CancelTask",
        "tasks/resubscribe": "SubscribeToTask",
        "tasks/pushNotificationConfig/set": "CreateTaskPushNotificationConfig",
        "tasks/pushNotificationConfig/get": "GetTaskPushNotificationConfig",
        "tasks/pushNotificationConfig/list": "ListTaskPushNotificationConfigs",
        "tasks/pushNotificationConfig/delete": "DeleteTaskPushNotificationConfig",
        "agent/getAuthenticatedExtendedCard": "GetExtendedAgentCard",
    }
    assert canonical_method("message/send") == "SendMessage"
    assert canonical_method("SendMessage") == "SendMessage"
    assert canonical_method(5) == 5


async def test_message_send_and_tasks_get_work_through_the_old_names(client_for, runs):
    body = send()
    body["method"] = "message/send"
    async with client_for() as client:
        sent = (await client.post("/a2a", json=body, headers=auth())).json()
        task_id = sent["result"]["task"]["id"]
        got = (await client.post("/a2a", json=rpc("tasks/get", {"id": task_id}),
                                 headers=auth())).json()
        cancel = (await client.post("/a2a", json=rpc("tasks/cancel", {"id": task_id}),
                                    headers=auth())).json()
    assert sent["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
    assert got["result"]["id"] == task_id
    assert cancel["error"]["code"] == -32002  # already completed: same as CancelTask


async def test_message_stream_streams(client_for, runs):
    body = send()
    body["method"] = "message/stream"
    async with client_for() as client:
        response = await client.post("/a2a", json=body, headers=auth())
    assert response.headers["content-type"].startswith("text/event-stream")
    assert frames(response)[-1]["result"]["statusUpdate"]["status"]["state"] == (
        "TASK_STATE_COMPLETED")


async def test_aliases_get_no_extra_privileges(client_for, runs):
    async with client_for() as client:
        no_version = await client.post("/a2a", json=rpc("tasks/get", {"id": "x"}),
                                       headers={"Authorization": f"Bearer {TOKEN_A}"})
        no_token = await client.post("/a2a", json=rpc("tasks/get", {"id": "x"}),
                                     headers={"A2A-Version": "1.0"})
        unknown = await client.post("/a2a", json=rpc("tasks/nope", {}), headers=auth())
        extended = await client.post("/a2a", json=rpc("agent/getAuthenticatedExtendedCard", {}),
                                     headers=auth())
    assert no_version.json()["error"]["code"] == -32009
    assert no_token.status_code == 401
    assert unknown.json()["error"]["code"] == -32601
    assert extended.json()["error"]["code"] == -32004


@pytest.mark.parametrize("name", ["message/send", "message/stream"])
async def test_launch_budget_applies_to_the_old_names(client_for, runs, name):
    clock = Clock()
    async with client_for(**limits(clock, launch_limit_per_minute=1)) as client:
        codes = []
        for i in range(2):
            body = send(messageId=f"m{i}")
            body["method"] = name
            codes.append((await client.post("/a2a", json=body, headers=auth())).status_code)
    assert codes == [200, 429]
