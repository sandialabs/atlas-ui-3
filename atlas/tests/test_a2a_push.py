# ruff: noqa: F811  (fixtures are imported from test_a2a_routes)
"""A2A push notifications: config CRUD, SSRF policy, delivery."""
import asyncio
import json

import httpx
import pytest

from atlas.routes.a2a_push import PushConfigError, PushPolicy, parse_allowed_hosts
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

HOOK = "http://hook.internal:9000/notify"


class Net:
    """Resolver and sender stand-ins; records what would have been sent."""

    def __init__(self):
        self.addresses = {"hook.internal": ["10.1.2.3"], "other.internal": ["10.9.9.9"]}
        self.sent, self.status = [], 200

    async def resolve(self, host, port):
        if host not in self.addresses:
            raise OSError("no such host")
        return self.addresses[host]

    async def send(self, url, headers, body):
        self.sent.append((url, dict(headers), json.loads(body)))
        return self.status

    def policy(self, hosts=("hook.internal",)):
        return PushPolicy(allowed_hosts=frozenset(hosts), resolve=self.resolve, send=self.send,
                          retry_delay=0)


@pytest.fixture
def net():
    return Net()


def enabled(net, **extra):
    return {"a2a_push_allowed_hosts": "hook.internal",
            "_backend": {"push": net.policy(), "watch_interval": 0, **extra}}


async def call(client, method, params, token=None):
    headers = auth(token) if token else auth()
    return (await client.post("/a2a", json=rpc(method, params), headers=headers)).json()


async def make_task(client, mid="m1", **message):
    body = send("hello", messageId=mid, **message)
    return (await client.post("/a2a", json=body, headers=auth())).json()["result"]["task"]["id"]


async def settle(times=40):
    for _ in range(times):
        await asyncio.sleep(0.005)


# --- policy -------------------------------------------------------------------


def test_allowed_hosts_parsing():
    assert parse_allowed_hosts(" Hook.Internal, 10.0.0.5 ,,[::1]") == {
        "hook.internal", "10.0.0.5", "::1"}
    assert parse_allowed_hosts("") == frozenset() and parse_allowed_hosts(None) == frozenset()
    assert parse_allowed_hosts("a/b,c@d") == frozenset()


@pytest.mark.parametrize("url", [
    "http://evil.example/x", "https://hook.internal.evil.example/x",
    "http://hook.internal@evil.example/x", "http://user:pw@hook.internal/x",
    "http://hook.internal/x#frag", "file:///etc/passwd", "ftp://hook.internal/x",
    "gopher://hook.internal/", "http://169.254.169.254/latest/meta-data",
    "http://[::1]/x", "http://127.0.0.1/x", "http://localhost/x", "//hook.internal/x",
    "hook.internal/x", "http://hook.internal:99999/x", "http://", "", None, 5,
    "http://hook.internal/" + "a" * 3000, "http://hook.internal/\nx",
])
def test_urls_outside_the_allowlist_are_refused(url):
    policy = PushPolicy(allowed_hosts=frozenset({"hook.internal"}))
    with pytest.raises(PushConfigError):
        policy.check_url(url)


async def test_allowlisted_name_resolving_to_a_blocked_address_is_refused(net):
    policy = net.policy()
    for bad in ("169.254.169.254", "fe80::1", "::ffff:169.254.169.254", "0.0.0.0",
                "224.0.0.1", "ff02::1"):
        net.addresses["hook.internal"] = ["10.1.2.3", bad]
        with pytest.raises(PushConfigError):
            await policy.check_destination(HOOK)
    net.addresses["hook.internal"] = ["10.1.2.3", "fd00::5"]
    await policy.check_destination(HOOK)  # private and unique-local are internal: fine
    del net.addresses["hook.internal"]
    with pytest.raises(PushConfigError):
        await policy.check_destination(HOOK)


async def test_allowlisted_blocked_ip_literal_is_refused(net):
    policy = PushPolicy(allowed_hosts=frozenset({"169.254.169.254"}), resolve=net.resolve)
    with pytest.raises(PushConfigError):
        await policy.check_destination("http://169.254.169.254/x")


async def test_send_does_not_follow_redirects(monkeypatch):
    from atlas.routes import a2a_push

    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})

    real = httpx.AsyncClient
    monkeypatch.setattr(a2a_push.httpx, "AsyncClient", lambda **kw: real(
        transport=httpx.MockTransport(handler), **kw))
    status = await a2a_push._send("http://hook.internal/x", {}, b"{}")
    assert status == 302 and seen == ["http://hook.internal/x"]


# --- config RPCs --------------------------------------------------------------


async def test_push_is_off_without_an_allowlist(client_for, runs):
    async with client_for() as client:
        task_id = await make_task(client)
        card = (await client.get("/.well-known/agent-card.json")).json()
        create = await call(client, "CreateTaskPushNotificationConfig",
                            {"taskId": task_id, "url": HOOK})
        with_send = send("x", messageId="m2")
        with_send["params"]["configuration"] = {"taskPushNotificationConfig": {"url": HOOK}}
        inline = (await client.post("/a2a", json=with_send, headers=auth())).json()
    assert card["capabilities"]["pushNotifications"] is False
    assert create["error"]["code"] == -32003 and inline["error"]["code"] == -32003


async def test_card_advertises_push_when_configured(client_for, net):
    async with client_for(**enabled(net)) as client:
        card = (await client.get("/.well-known/agent-card.json")).json()
    assert card["capabilities"]["pushNotifications"] is True


async def test_config_lifecycle_never_echoes_secrets(client_for, runs, net):
    async with client_for(**enabled(net)) as client:
        task_id = await make_task(client)
        made = await call(client, "CreateTaskPushNotificationConfig", {
            "taskId": task_id, "id": "cfg1", "url": HOOK, "token": "tok-secret",
            "authentication": {"scheme": "Bearer", "credentials": "cred-secret"}})
        got = await call(client, "GetTaskPushNotificationConfig", {"taskId": task_id, "id": "cfg1"})
        listed = await call(client, "ListTaskPushNotificationConfigs", {"taskId": task_id})
        gone = await call(client, "DeleteTaskPushNotificationConfig",
                          {"taskId": task_id, "id": "cfg1"})
        again = await call(client, "GetTaskPushNotificationConfig", {"taskId": task_id, "id": "cfg1"})
        empty = await call(client, "ListTaskPushNotificationConfigs", {"taskId": task_id})
    expected = {"id": "cfg1", "taskId": task_id, "url": HOOK,
                "authentication": {"scheme": "Bearer"}}
    assert made["result"] == expected and got["result"] == expected
    assert listed["result"] == {"configs": [expected], "nextPageToken": ""}
    assert "secret" not in json.dumps([made, got, listed])
    assert gone["result"] == {}
    assert again["error"]["code"] == -32001
    assert empty["result"]["configs"] == []


async def test_config_id_is_generated_and_replacing_keeps_one(client_for, runs, net):
    async with client_for(**enabled(net)) as client:
        task_id = await make_task(client)
        first = await call(client, "CreateTaskPushNotificationConfig",
                           {"taskId": task_id, "url": HOOK})
        again = await call(client, "CreateTaskPushNotificationConfig",
                           {"taskId": task_id, "id": first["result"]["id"], "url": HOOK + "2"})
        listed = await call(client, "ListTaskPushNotificationConfigs", {"taskId": task_id})
    assert first["result"]["id"]
    assert [c["url"] for c in listed["result"]["configs"]] == [HOOK + "2"] and "result" in again


async def test_config_list_paging_and_cap(client_for, runs, net):
    async with client_for(**enabled(net)) as client:
        task_id = await make_task(client)
        for i in range(5):
            ok = await call(client, "CreateTaskPushNotificationConfig",
                            {"taskId": task_id, "id": f"c{i}", "url": HOOK})
            assert "result" in ok
        sixth = await call(client, "CreateTaskPushNotificationConfig",
                           {"taskId": task_id, "id": "c5", "url": HOOK})
        page = (await call(client, "ListTaskPushNotificationConfigs",
                           {"taskId": task_id, "pageSize": 2}))["result"]
        rest = (await call(client, "ListTaskPushNotificationConfigs", {
            "taskId": task_id, "pageSize": 10, "pageToken": page["nextPageToken"]}))["result"]
    assert sixth["error"]["code"] == -32602
    assert [c["id"] for c in page["configs"]] == ["c0", "c1"] and page["nextPageToken"]
    assert [c["id"] for c in rest["configs"]] == ["c2", "c3", "c4"]


@pytest.mark.parametrize("url", ["http://169.254.169.254/x", "http://evil.example/x",
                                 "file:///etc/passwd", "http://hook.internal@evil.example/"])
async def test_create_refuses_unsafe_urls(client_for, runs, net, url):
    async with client_for(**enabled(net)) as client:
        task_id = await make_task(client)
        body = await call(client, "CreateTaskPushNotificationConfig",
                          {"taskId": task_id, "url": url})
    assert body["error"]["code"] == -32602
    assert "169.254" not in json.dumps(body["error"])


async def test_create_refuses_a_host_that_resolves_somewhere_blocked(client_for, runs, net):
    net.addresses["hook.internal"] = ["169.254.169.254"]
    async with client_for(**enabled(net)) as client:
        task_id = await make_task(client)
        body = await call(client, "CreateTaskPushNotificationConfig",
                          {"taskId": task_id, "url": HOOK})
    assert body["error"]["code"] == -32602


@pytest.mark.parametrize("params", [
    {}, {"url": HOOK}, {"taskId": "T"}, {"taskId": "T", "url": HOOK, "extra": 1},
    {"taskId": "T", "url": HOOK, "id": "bad id!"},
    {"taskId": "T", "url": HOOK, "token": "a\nb"},
    {"taskId": "T", "url": HOOK, "authentication": {"scheme": "x y"}},
    {"taskId": "T", "url": HOOK, "authentication": "Bearer x"},
])
async def test_create_rejects_malformed_params(client_for, runs, net, params):
    async with client_for(**enabled(net)) as client:
        task_id = await make_task(client)
        params = {k: (task_id if v == "T" else v) for k, v in params.items()}
        body = await call(client, "CreateTaskPushNotificationConfig", params)
    assert body["error"]["code"] == -32602


async def test_configs_are_scoped_to_the_task_owner(client_for, runs, net):
    async with client_for(**enabled(net)) as client:
        task_id = await make_task(client)
        await call(client, "CreateTaskPushNotificationConfig",
                   {"taskId": task_id, "id": "mine", "url": HOOK})
        for token in (TOKEN_B, TOKEN_OBS):
            for method, params in (
                    ("CreateTaskPushNotificationConfig", {"taskId": task_id, "url": HOOK}),
                    ("GetTaskPushNotificationConfig", {"taskId": task_id, "id": "mine"}),
                    ("ListTaskPushNotificationConfigs", {"taskId": task_id}),
                    ("DeleteTaskPushNotificationConfig", {"taskId": task_id, "id": "mine"})):
                body = await call(client, method, params, token)
                assert body["error"]["code"] == -32001, (token[:1], method)
        still = await call(client, "GetTaskPushNotificationConfig",
                           {"taskId": task_id, "id": "mine"})
    assert "result" in still


# --- delivery -----------------------------------------------------------------


async def test_status_updates_are_delivered_with_credentials(client_for, runs, net):
    runs.hold = True
    body = send("hello", messageId="m1")
    body["params"]["configuration"] = {"returnImmediately": True, "taskPushNotificationConfig": {
        "url": HOOK, "token": "tok-1", "authentication": {"scheme": "Bearer",
                                                           "credentials": "cred-1"}}}
    async with client_for(**enabled(net)) as client:
        task = (await client.post("/a2a", json=body, headers=auth())).json()["result"]["task"]
        await settle()
        runs.hold = False
        await settle()
    assert net.sent, "nothing was delivered"
    url, headers, payload = net.sent[-1]
    assert url == HOOK
    assert headers["Authorization"] == "Bearer cred-1"
    assert headers["X-A2A-Notification-Token"] == "tok-1"
    kinds = [next(iter(p)) for _, _, p in net.sent]
    assert kinds[-2:] == ["artifactUpdate", "statusUpdate"]
    assert payload["statusUpdate"]["taskId"] == task["id"]
    assert payload["statusUpdate"]["status"]["state"] == "TASK_STATE_COMPLETED"
    assert net.sent[-2][2]["artifactUpdate"]["artifact"]["parts"] == [{"text": "reply run-1"}]


async def test_config_added_later_gets_notified(client_for, runs, net):
    runs.hold = True
    body = send("hello", messageId="m1")
    body["params"]["configuration"] = {"returnImmediately": True}
    async with client_for(**enabled(net)) as client:
        task_id = (await client.post("/a2a", json=body, headers=auth())).json()["result"]["task"]["id"]
        await call(client, "CreateTaskPushNotificationConfig", {"taskId": task_id, "url": HOOK})
        await settle()
        assert net.sent == [] or all(
            p["statusUpdate"]["status"]["state"] != "TASK_STATE_COMPLETED"
            for _, _, p in net.sent if "statusUpdate" in p)
        runs.hold = False
        await settle()
    assert net.sent[-1][2]["statusUpdate"]["status"]["state"] == "TASK_STATE_COMPLETED"


async def test_inline_config_is_validated_before_the_run_starts(client_for, runs, net):
    body = send("hello", messageId="m1")
    body["params"]["configuration"] = {"taskPushNotificationConfig": {
        "url": "http://169.254.169.254/latest"}}
    async with client_for(**enabled(net)) as client:
        response = (await client.post("/a2a", json=body, headers=auth())).json()
    assert response["error"]["code"] == -32602
    assert runs.launches == [] and net.sent == []


async def test_delivery_rechecks_the_destination(client_for, runs, net):
    runs.hold = True
    async with client_for(**enabled(net)) as client:
        body = send("hello", messageId="m1")
        body["params"]["configuration"] = {"returnImmediately": True}
        task_id = (await client.post("/a2a", json=body, headers=auth())).json()["result"]["task"]["id"]
        await call(client, "CreateTaskPushNotificationConfig", {"taskId": task_id, "url": HOOK})
        net.addresses["hook.internal"] = ["169.254.169.254"]  # DNS changed after registration
        runs.hold = False
        await settle()
    assert net.sent == []


async def test_failed_delivery_is_retried_and_never_breaks_the_task(client_for, runs, net, caplog):
    net.status = 500
    body = send("hello", messageId="m1")
    body["params"]["configuration"] = {"taskPushNotificationConfig": {
        "url": HOOK, "token": "tok-secret-9"}}
    async with client_for(**enabled(net)) as client:
        task = (await client.post("/a2a", json=body, headers=auth())).json()["result"]["task"]
        await settle(100)
        got = await call(client, "GetTask", {"id": task["id"]})
    assert got["result"]["status"]["state"] == "TASK_STATE_COMPLETED"
    assert len(net.sent) >= 3  # retried
    assert "tok-secret-9" not in caplog.text and "hook.internal" not in caplog.text


async def test_push_config_persists_in_the_state_file(tmp_path, runs, net):
    from atlas.routes.a2a_routes import parse_peers
    from atlas.routes.a2a_store import A2AStore

    peer = parse_peers(PEERS_DOC)[0]
    path = str(tmp_path / "state.json")
    store = A2AStore(path=path)
    store.record(peer, task_id="run-1", alias="c", conversation_id="x", message_id="m")
    store.set_push("run-1", "cfg", {"url": HOOK, "token": "t"})
    again = A2AStore(path=path)
    assert again.push_configs("run-1") == {"cfg": {"url": HOOK, "token": "t"}}
    again.delete_push("run-1", "cfg")
    assert A2AStore(path=path).push_configs("run-1") == {}
