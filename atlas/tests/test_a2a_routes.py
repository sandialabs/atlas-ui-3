"""Inbound A2A endpoint: peer boundaries, wire behavior and run mapping.

Offline: the agent-runs operations are substituted, so these pin what the
A2A layer itself guarantees -- who may reach which task, that identity and
scope never come from the request, and that only built features answer.
"""
import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from atlas.application.chat.runs.launcher import LaunchRefused
from atlas.core.agent_runs_paths import is_a2a_path
from atlas.routes import a2a_routes
from atlas.routes.a2a_protocol import MAX_PROMPT_TEXT
from atlas.routes.a2a_routes import (
    Backend,
    Peer,
    agent_card,
    authenticate,
    dispatch,
    get_backend_builder,
    get_factory,
    parse_peers,
)
from atlas.routes.a2a_store import A2AStore
from atlas.routes.a2a_task_admission import A2A_TASK_PREAMBLE

TOKEN_A, TOKEN_B, TOKEN_OBS = "a" * 40, "b" * 40, "o" * 40
V = {"A2A-Version": "1.0"}


def _sha(token):
    return hashlib.sha256(token.encode()).hexdigest()


PEERS_DOC = {"peers": [
    {"name": "hermes", "token_sha256": _sha(TOKEN_A), "user": "a@example.com",
     "workspace": "Research", "model": "m1"},
    {"name": "other", "token_sha256": _sha(TOKEN_B), "user": "b@example.com",
     "workspace": "Other", "model": "m1"},
    {"name": "observer", "token_sha256": _sha(TOKEN_OBS), "task_ids": ["granted-run"]},
]}


class FakeRuns:
    """Agent-runs stand-in: runs complete on the first poll unless held."""

    def __init__(self, *, hold=False):
        self.runs, self.launches, self.follow_ups, self.cancels = {}, [], [], []
        self.hold = hold
        self.refuse = None
        self.counter = 0

    def _new(self, user, conversation_id=None):
        self.counter += 1
        run_id = f"run-{self.counter}"
        self.runs[run_id] = {
            "run_id": run_id, "conversation_id": conversation_id or f"conv-{self.counter}",
            "user": user, "status": "running", "updated_at": 0,
            "result_status": "pending", "result": None, "error": "internal detail",
        }
        return {"run_id": run_id, "conversation_id": self.runs[run_id]["conversation_id"],
                "user": user, "status": "queued"}

    async def get_run(self, run_id):
        if run_id not in self.runs:
            raise LaunchRefused("No retained API run with that id.", code="run_not_found")
        run = self.runs[run_id]
        if not self.hold and run["status"] == "running":
            run.update(status="completed", result_status="available", result=f"reply {run_id}")
        return dict(run)

    async def launch(self, **kwargs):
        if self.refuse:
            raise LaunchRefused("refused", code=self.refuse)
        self.launches.append(kwargs)
        return self._new(kwargs["user_email"])

    async def follow_up(self, run_id, **kwargs):
        if self.refuse:
            raise LaunchRefused("refused", code=self.refuse)
        self.follow_ups.append((run_id, kwargs))
        prev = self.runs[run_id]
        return self._new(prev["user"], prev["conversation_id"])

    async def cancel(self, run_id):
        self.cancels.append(run_id)
        self.runs[run_id]["status"] = "cancelled"
        return {"ok": True, "payload": {"status": dict(self.runs[run_id])}}


def _settings(tmp_path, **overrides):
    peers = tmp_path / "peers.json"
    peers.write_text(json.dumps(PEERS_DOC))
    base = dict(
        feature_a2a_enabled=True, feature_agent_runs_api_enabled=True,
        feature_chat_history_enabled=True, feature_agent_mode_available=True,
        a2a_public_url="https://atlas.example.invalid/a2a", a2a_allow_http_url=False,
        a2a_peers_file=str(peers), a2a_state_file=None, a2a_blocking_timeout_seconds=5,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture
def runs():
    return FakeRuns()


@pytest.fixture
def client_for(tmp_path, runs):
    stores = []

    def make(**overrides):
        backend_kw = overrides.pop("_backend", {})
        settings = _settings(tmp_path, **overrides)
        factory = SimpleNamespace(get_config_manager=lambda: SimpleNamespace(app_settings=settings))
        store = A2AStore(path=settings.a2a_state_file)
        stores.append(store)
        app = FastAPI()
        app.include_router(a2a_routes.router)
        app.dependency_overrides[get_factory] = lambda: factory
        app.dependency_overrides[get_backend_builder] = lambda: (
            lambda f, s: Backend(get_run=runs.get_run, launch=runs.launch,
                                 follow_up=runs.follow_up, cancel=runs.cancel, store=store,
                                 blocking_timeout=2, poll_interval=0, **backend_kw))
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")

    return make


def rpc(method, params, rid=1):
    return {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}


def send(text="hello", **message):
    return rpc("SendMessage", {"message": {
        "role": "ROLE_USER", "messageId": message.pop("messageId", "m1"),
        "parts": [{"text": text}], **message}})


def auth(token=TOKEN_A):
    return {"Authorization": f"Bearer {token}", **V}


# --- feature flag, card, auth -------------------------------------------------


@pytest.mark.parametrize("flags", [
    {"feature_a2a_enabled": False},
    {"feature_agent_runs_api_enabled": False},
    {"feature_chat_history_enabled": False},
])
async def test_off_unless_a2a_and_agent_runs_ground_are_on(client_for, runs, flags):
    async with client_for(**flags) as client:
        card = await client.get("/.well-known/agent-card.json")
        call = await client.post("/a2a", json=send(), headers=auth())
    assert card.status_code == 404 and call.status_code == 404
    assert runs.launches == []


async def test_card_advertises_only_what_is_built(client_for):
    async with client_for() as client:
        response = await client.get("/.well-known/agent-card.json")
    card = response.json()
    assert response.status_code == 200
    assert card["supportedInterfaces"] == [{
        "url": "https://atlas.example.invalid/a2a", "protocolBinding": "JSONRPC",
        "protocolVersion": "1.0"}]
    assert card["capabilities"] == {"streaming": True, "pushNotifications": False,
                                    "extendedAgentCard": False}
    assert card["defaultInputModes"][0] == "text/plain"
    assert card["defaultOutputModes"] == ["text/plain"]
    assert card["securityRequirements"] == [{"schemes": {"peerBearer": {"list": []}}}]


async def test_card_requires_https_unless_http_is_allowed(client_for):
    async with client_for(a2a_public_url="http://atlas-ui-3:8000/a2a") as client:
        assert (await client.get("/.well-known/agent-card.json")).status_code == 503
    async with client_for(a2a_public_url="http://atlas-ui-3:8000/a2a",
                          a2a_allow_http_url=True) as client:
        assert (await client.get("/.well-known/agent-card.json")).status_code == 200
    for url in ("https://user@example.invalid/a2a", "https://example.invalid/?x=y", "/a2a"):
        with pytest.raises(ValueError):
            agent_card(url, "1", allow_http=True)


@pytest.mark.parametrize("headers", [
    V, {"Authorization": "Bearer wrong" + "x" * 40, **V},
    {"Authorization": TOKEN_A, **V}, {"Authorization": f"Basic {TOKEN_A}", **V},
    {"X-User-Email": "a@example.com", **V},
])
async def test_every_call_needs_a_peer_token(client_for, runs, headers):
    async with client_for() as client:
        response = await client.post("/a2a", json=send(), headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert runs.launches == []


async def test_unusable_peer_file_fails_closed(client_for, tmp_path):
    async with client_for(a2a_peers_file=str(tmp_path / "missing.json")) as client:
        assert (await client.post("/a2a", json=send(), headers=auth())).status_code == 503


@pytest.mark.parametrize("version,ok", [(None, False), ("0.3", False), ("2.0", False),
                                        ("1.0", True), ("1.0.2", True)])
async def test_a2a_version_header(client_for, version, ok):
    headers = {"Authorization": f"Bearer {TOKEN_A}"}
    if version:
        headers["A2A-Version"] = version
    async with client_for() as client:
        body = (await client.post("/a2a", json=send(), headers=headers)).json()
    if ok:
        assert "result" in body
    else:
        assert body["error"]["code"] == -32009


def test_paths_bypassing_browser_auth_are_exact():
    assert is_a2a_path("/a2a") and is_a2a_path("/.well-known/agent-card.json")
    for path in ("/a2a/x", "/a2ax", "/.well-known/other", "/api/a2a"):
        assert not is_a2a_path(path)


async def test_browser_identity_is_not_a_credential_through_auth_middleware(client_for):
    from atlas.core.middleware import AuthMiddleware

    async with client_for() as client:
        app = client._transport.app
    app.add_middleware(AuthMiddleware, debug_mode=False, proxy_secret_enabled=True,
                       proxy_secret="proxy-secret")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t") as client:
        browser = await client.post("/a2a", json=send(), headers={
            "X-User-Email": "a@example.com", "X-Proxy-Secret": "proxy-secret", **V})
        peer = await client.post("/a2a", json=send(), headers=auth())
        card = await client.get("/.well-known/agent-card.json")
    assert browser.status_code == 401
    assert peer.status_code == 200 and card.status_code == 200


# --- SendMessage / follow-up --------------------------------------------------


async def test_send_runs_as_the_peers_fixed_scope_and_blocks_until_done(client_for, runs):
    msg = send("do it", metadata={"user": "admin@example.com", "workspace": "Admin"})
    msg["params"]["metadata"] = {"user": "admin@example.com", "model": "big"}
    async with client_for() as client:
        body = (await client.post("/a2a", json=msg, headers=auth())).json()
    task = body["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert task["artifacts"][0]["parts"] == [{"text": "reply run-1"}]
    assert task["contextId"] != "conv-1"  # the ATLAS conversation id stays internal
    (launch,) = runs.launches
    assert (launch["user_email"], launch["workspace"], launch["model"]) == (
        "a@example.com", "Research", "m1")
    assert launch["message"] == A2A_TASK_PREAMBLE + "do it"
    assert launch["idempotency_key"].startswith("a2a-")


async def test_return_immediately_does_not_wait(client_for, runs):
    runs.hold = True
    msg = send()
    msg["params"]["configuration"] = {"returnImmediately": True}
    async with client_for() as client:
        body = (await client.post("/a2a", json=msg, headers=auth())).json()
    assert body["result"]["task"]["status"]["state"] == "TASK_STATE_WORKING"


async def test_blocking_send_returns_working_task_at_timeout(client_for, runs):
    runs.hold = True
    async with client_for() as client:
        body = (await client.post("/a2a", json=send(), headers=auth())).json()
    assert body["result"]["task"]["status"]["state"] == "TASK_STATE_WORKING"


async def test_client_context_is_preserved_and_continues_the_conversation(client_for, runs):
    async with client_for() as client:
        first = (await client.post("/a2a", json=send("one", contextId="ctx-1"),
                                   headers=auth())).json()["result"]["task"]
        second = (await client.post("/a2a", json=send("two", contextId="ctx-1", messageId="m2"),
                                    headers=auth())).json()["result"]["task"]
        # Another peer using the same alias gets its own conversation.
        third = (await client.post("/a2a", json=send("x", contextId="ctx-1", messageId="m3"),
                                   headers=auth(TOKEN_B))).json()["result"]["task"]
    assert first["contextId"] == second["contextId"] == third["contextId"] == "ctx-1"
    assert runs.follow_ups[0][0] == first["id"] and second["id"] != first["id"]
    assert len(runs.launches) == 2 and runs.launches[1]["user_email"] == "b@example.com"


async def test_delegated_task_framing_preserves_work_and_history(client_for, runs):
    task_text = "Summarize the observations in three sentences."
    follow_text = "Compare the two observations."
    async with client_for() as client:
        first = (await client.post("/a2a", json=send(task_text), headers=auth())).json()["result"]["task"]
        await client.post("/a2a", json=send(follow_text, contextId=first["contextId"], messageId="m2"), headers=auth())
        history = (await client.post("/a2a", json=rpc("GetTask", {"id": first["id"], "historyLength": 5}), headers=auth())).json()["result"]["history"]
    assert runs.launches[0]["message"] == A2A_TASK_PREAMBLE + task_text
    assert runs.follow_ups[0][1]["message"] == A2A_TASK_PREAMBLE + follow_text
    assert history[0]["parts"][0]["text"] == task_text
    assert runs.launches[0]["allow_approval_pause"] is False


async def test_delegated_prompt_length_includes_framing(client_for, runs):
    size = MAX_PROMPT_TEXT - len(A2A_TASK_PREAMBLE)
    async with client_for() as client:
        fits = (await client.post("/a2a", json=send("x" * size), headers=auth())).json()
        exceeds = (await client.post("/a2a", json=send("x" * (size + 1), messageId="m2"), headers=auth())).json()
    assert "result" in fits
    assert exceeds["error"]["code"] == -32602
    assert len(runs.launches) == 1


async def test_retried_message_id_returns_the_same_task(client_for, runs):
    async with client_for() as client:
        a = (await client.post("/a2a", json=send(), headers=auth())).json()
        b = (await client.post("/a2a", json=send(), headers=auth())).json()
    assert a["result"]["task"]["id"] == b["result"]["task"]["id"]
    assert len(runs.launches) == 1


async def test_message_into_a_task_is_refused(client_for, runs):
    async with client_for() as client:
        task = (await client.post("/a2a", json=send(), headers=auth())).json()["result"]["task"]
        again = (await client.post("/a2a", json=send(taskId=task["id"], messageId="m2"),
                                   headers=auth())).json()
        foreign = (await client.post("/a2a", json=send(taskId=task["id"], messageId="m9"),
                                     headers=auth(TOKEN_B))).json()
    assert again["error"]["code"] == -32004
    assert foreign["error"]["code"] == -32001


@pytest.mark.parametrize("params,code", [
    ({"message": {"role": "ROLE_USER", "messageId": "m", "parts": [{"url": "https://x"}]}}, -32005),
    ({"message": {"role": "ROLE_USER", "messageId": "m",
                  "parts": [{"text": "x", "mediaType": "image/png"}]}}, -32005),
    ({"message": {"role": "ROLE_AGENT", "messageId": "m", "parts": [{"text": "x"}]}}, -32602),
    ({"message": {"role": "ROLE_USER", "messageId": "m", "parts": [{"text": "x"}]},
      "configuration": {"taskPushNotificationConfig": {"url": "https://x"}}}, -32003),
    ({"message": {"role": "ROLE_USER", "messageId": "m", "parts": [{"text": "x"}]},
      "configuration": {"acceptedOutputModes": ["image/png"]}}, -32005),
    ({"message": {"role": "ROLE_USER", "messageId": "m", "parts": [{"text": "x"}]},
      "tenant": "t"}, -32602),
])
async def test_send_validation(client_for, runs, params, code):
    async with client_for() as client:
        body = (await client.post("/a2a", json=rpc("SendMessage", params), headers=auth())).json()
    assert body["error"]["code"] == code
    assert runs.launches == []


@pytest.mark.parametrize("reason,code", [("conversation_busy", -32004),
                                         ("no_authorized_tools", -32050),
                                         ("invalid_request", -32602)])
async def test_run_refusals_are_mapped(client_for, runs, reason, code):
    runs.refuse = reason
    async with client_for() as client:
        body = (await client.post("/a2a", json=send(), headers=auth())).json()
    assert body["error"]["code"] == code


async def test_observer_cannot_launch(client_for, runs):
    async with client_for() as client:
        body = (await client.post("/a2a", json=send(), headers=auth(TOKEN_OBS))).json()
    assert body["error"]["code"] == -32004 and runs.launches == []


# --- GetTask / CancelTask -----------------------------------------------------


async def test_get_task_is_scoped_to_the_creating_peer(client_for, runs):
    runs.hold = True
    msg = send()
    msg["params"]["configuration"] = {"returnImmediately": True}
    async with client_for() as client:
        task = (await client.post("/a2a", json=msg, headers=auth())).json()["result"]["task"]
        runs.hold = False
        mine = (await client.post("/a2a", json=rpc("GetTask", {"id": task["id"]}),
                                  headers=auth())).json()
        theirs = (await client.post("/a2a", json=rpc("GetTask", {"id": task["id"]}),
                                    headers=auth(TOKEN_B))).json()
        missing = (await client.post("/a2a", json=rpc("GetTask", {"id": "nope"}),
                                     headers=auth(TOKEN_B))).json()
    assert mine["result"]["status"]["state"] == "TASK_STATE_COMPLETED"
    assert mine["result"]["artifacts"]
    assert theirs["error"] == missing["error"] and theirs["error"]["code"] == -32001


async def test_operator_grant_is_status_only_and_cannot_cancel(client_for, runs):
    runs.runs["granted-run"] = {"run_id": "granted-run", "conversation_id": "c", "user": "x",
                                "status": "completed", "updated_at": 0,
                                "result_status": "available", "result": "private"}
    async with client_for() as client:
        got = (await client.post("/a2a", json=rpc("GetTask", {"id": "granted-run"}),
                                 headers=auth(TOKEN_OBS))).json()
        cancel = (await client.post("/a2a", json=rpc("CancelTask", {"id": "granted-run"}),
                                    headers=auth(TOKEN_OBS))).json()
    assert set(got["result"]) == {"id", "contextId", "status"}
    assert cancel["error"]["code"] == -32001 and runs.cancels == []


async def test_cancel(client_for, runs):
    runs.hold = True
    msg = send()
    msg["params"]["configuration"] = {"returnImmediately": True}
    async with client_for() as client:
        task = (await client.post("/a2a", json=msg, headers=auth())).json()["result"]["task"]
        cancelled = (await client.post("/a2a", json=rpc("CancelTask", {"id": task["id"]}),
                                       headers=auth())).json()
        again = (await client.post("/a2a", json=rpc("CancelTask", {"id": task["id"]}),
                                   headers=auth())).json()
    assert cancelled["result"]["status"]["state"] == "TASK_STATE_CANCELED"
    assert again["error"]["code"] == -32002
    assert runs.cancels == [task["id"]]


@pytest.mark.parametrize("method,code", [
    ("GetExtendedAgentCard", -32004),
    ("message/unknown", -32601), ("Nope", -32601),
])
async def test_unbuilt_methods(client_for, runs, method, code):
    async with client_for() as client:
        body = (await client.post("/a2a", json=rpc(method, {}), headers=auth())).json()
    assert body["error"]["code"] == code


async def test_malformed_json_rpc(client_for):
    async with client_for() as client:
        parse = await client.post("/a2a", content=b"{", headers=auth())
        bad = await client.post("/a2a", json={"id": 1}, headers=auth())
        big = await client.post("/a2a", content=b"x" * (300 * 1024), headers=auth())
    assert parse.json()["error"]["code"] == -32700
    assert bad.json()["error"]["code"] == -32600
    assert big.status_code == 413


# --- peers file and persistence -----------------------------------------------


def test_peer_file_validation():
    assert len(parse_peers(PEERS_DOC)) == 3
    good = PEERS_DOC["peers"][0]
    for bad in (
        {"peers": [good, dict(good, name="dup")]},  # same token twice
        {"peers": [dict(good, token_sha256="abc")]},
        {"peers": [dict(good, workspace="")]},  # partial scope
        {"peers": [dict(good, extra=1)]},
        {"peers": [dict(good, name="bad name")]},
        [],
    ):
        with pytest.raises(ValueError):
            parse_peers(bad)


def test_token_is_scoped():
    peers = parse_peers(PEERS_DOC)
    assert authenticate(f"Bearer {TOKEN_A}", peers).name == "hermes"
    assert authenticate(f"Bearer {TOKEN_B}", peers).name == "other"
    for value in ("", f"Basic {TOKEN_A}", "Bearer short", "Bearer " + "é" * 32):
        assert authenticate(value, peers) is None


def test_grants_persist_with_private_mode(tmp_path):
    path = tmp_path / "state" / "a2a.json"
    peer = parse_peers(PEERS_DOC)[0]
    store = A2AStore(path=str(path))
    store.record(peer, task_id="run-1", alias="ctx", conversation_id="conv", message_id="m")
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    again = A2AStore(path=str(path))
    assert again.task(peer, "run-1") == {"peer": "hermes", "context": "ctx"}
    assert again.task(parse_peers(PEERS_DOC)[1], "run-1") is None
    assert again.context(peer, "ctx")["latest_task"] == "run-1"


async def test_dispatch_without_http(runs):
    peer = Peer("p", hashlib.sha256(b"x").digest(), frozenset(), "u@x", "w", "m")
    backend = Backend(get_run=runs.get_run, launch=runs.launch, follow_up=runs.follow_up,
                      cancel=runs.cancel, store=A2AStore(), poll_interval=0)
    reply = await dispatch(send(), peer, backend)
    assert reply["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"


async def test_body_limit_declared_and_streamed(client_for, runs):
    async def chunks():
        for _ in range(3):
            yield b" " * (a2a_routes.MAX_BODY_BYTES // 2)

    async with client_for() as client:
        declared = await client.post(
            "/a2a", content=b" " * (a2a_routes.MAX_BODY_BYTES + 1), headers=auth())
        streamed = await client.post("/a2a", content=chunks(), headers=auth())
    assert declared.status_code == streamed.status_code == 413
    assert not runs.launches
