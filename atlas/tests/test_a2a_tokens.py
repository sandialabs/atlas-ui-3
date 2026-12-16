# ruff: noqa: F811  (fixtures are imported from test_a2a_routes)
"""A2A token streaming: artifact chunks fed by the run registry's token listener."""
import asyncio
import json

import pytest

from atlas.routes.a2a_tokens import TokenFeed
from atlas.tests.test_a2a_routes import (  # noqa: F401
    TOKEN_OBS,
    FakeRuns,
    auth,
    client_for,
    rpc,
    send,
)
from atlas.tests.test_a2a_streaming import frames

REPLY_ARTIFACT_ID = None  # derived per run below


class FakeTokens:
    """Stand-in for the registry hook: remembers listeners and the open segment."""

    def __init__(self):
        self.listeners, self.buffer, self.attached = {}, {}, []

    def source(self, run_id, listener):
        self.attached.append(run_id)
        self.listeners.setdefault(run_id, []).append(listener)

        def off():
            if listener in self.listeners.get(run_id, []):
                self.listeners[run_id].remove(listener)

        return self.buffer.get(run_id, ""), off

    def emit(self, run_id, token, first=False, last=False):
        if first:
            self.buffer[run_id] = ""
        self.buffer[run_id] = "" if last else self.buffer.get(run_id, "") + token
        for listener in list(self.listeners.get(run_id, [])):
            listener(token, first, last)

    def live(self, run_id):
        return len(self.listeners.get(run_id, []))


class Scripted(FakeRuns):
    """Each poll of a held, running run executes the next scripted step."""

    def __init__(self, tokens):
        super().__init__(hold=True)
        self.tokens, self.script = tokens, []

    async def get_run(self, run_id):
        run = self.runs.get(run_id)
        if self.script and run and run["status"] == "running":
            self.script.pop(0)(run_id, run)
        return await super().get_run(run_id)


def complete(run, text):
    run.update(status="completed", result_status="available", result=text)


@pytest.fixture
def tokens():
    return FakeTokens()


@pytest.fixture
def runs(tokens):
    return Scripted(tokens)


def backend(tokens, **kw):
    return {"_backend": {"token_source": tokens.source, "chunk_interval": 0, **kw}}


def streaming(text="tell me"):
    body = send(text)
    body["method"] = "SendStreamingMessage"
    return body


def chunks(events):
    return [e["result"]["artifactUpdate"] for e in events if "artifactUpdate" in e["result"]]


def texts(updates):
    return [u["artifact"]["parts"][0]["text"] for u in updates]


# --- chunk order -------------------------------------------------------------


async def test_tokens_stream_as_appended_chunks_then_close(client_for, runs, tokens):
    runs.script = [
        lambda rid, run: tokens.emit(rid, "Hel", first=True),
        lambda rid, run: tokens.emit(rid, "lo, "),
        lambda rid, run: (tokens.emit(rid, "world."), tokens.emit(rid, "", last=True),
                          complete(run, "Hello, world.")),
    ]
    async with client_for(**backend(tokens)) as client:
        events = frames(await client.post("/a2a", json=streaming(), headers=auth()))
    updates = chunks(events)
    assert texts(updates) == ["Hel", "lo, ", "world.", ""]
    assert [u.get("append", False) for u in updates] == [False, True, True, True]
    assert [u.get("lastChunk", False) for u in updates] == [False, False, False, True]
    assert len({u["artifact"]["artifactId"] for u in updates}) == 1
    kinds = [next(iter(e["result"])) for e in events]
    assert kinds[0] == "task" and kinds[-1] == "statusUpdate"
    assert events[-1]["result"]["statusUpdate"]["status"]["state"] == "TASK_STATE_COMPLETED"
    assert max(i for i, k in enumerate(kinds) if k == "artifactUpdate") < len(kinds) - 1
    assert tokens.live("run-1") == 0  # unsubscribed when the stream ended


async def test_chunk_artifact_id_matches_the_final_artifact(client_for, runs, tokens):
    runs.script = [lambda rid, run: (tokens.emit(rid, "hi", first=True), complete(run, "hi"))]
    async with client_for(**backend(tokens)) as client:
        events = frames(await client.post("/a2a", json=streaming(), headers=auth()))
        got = (await client.post("/a2a", json=rpc("GetTask", {"id": "run-1"}),
                                 headers=auth())).json()
    assert chunks(events)[0]["artifact"]["artifactId"] == got["result"]["artifacts"][0][
        "artifactId"]


async def test_trailing_whitespace_in_the_final_answer_is_not_a_divergence(
        client_for, runs, tokens):
    runs.script = [lambda rid, run: (tokens.emit(rid, "abc", first=True),
                                     complete(run, "abc\n"))]
    async with client_for(**backend(tokens)) as client:
        events = frames(await client.post("/a2a", json=streaming(), headers=auth()))
    assert texts(chunks(events)) == ["abc", ""]


# --- divergence --------------------------------------------------------------


async def test_diverging_answer_gets_a_final_full_non_append_artifact(client_for, runs, tokens):
    runs.script = [
        lambda rid, run: tokens.emit(rid, "Hello", first=True),
        lambda rid, run: complete(run, "Hello, world."),
    ]
    async with client_for(**backend(tokens)) as client:
        events = frames(await client.post("/a2a", json=streaming(), headers=auth()))
    updates = chunks(events)
    assert texts(updates) == ["Hello", "Hello, world."]
    final = updates[-1]
    assert not final.get("append") and final["lastChunk"] is True


async def test_no_tokens_means_the_existing_final_artifact_only(client_for, runs, tokens):
    runs.script = [lambda rid, run: complete(run, "plain answer")]
    async with client_for(**backend(tokens)) as client:
        events = frames(await client.post("/a2a", json=streaming(), headers=auth()))
    updates = chunks(events)
    assert texts(updates) == ["plain answer"] and updates[0]["lastChunk"] is True
    assert not updates[0].get("append")
    assert tokens.live("run-1") == 0


# --- multiple segments -------------------------------------------------------


async def test_a_new_segment_replaces_the_artifact_and_the_last_one_wins(
        client_for, runs, tokens):
    runs.script = [
        lambda rid, run: tokens.emit(rid, "Let me look", first=True),
        lambda rid, run: tokens.emit(rid, "", last=True),
        lambda rid, run: tokens.emit(rid, "The answer", first=True),
        lambda rid, run: (tokens.emit(rid, " is 4.", ), tokens.emit(rid, "", last=True),
                          complete(run, "The answer is 4.")),
    ]
    async with client_for(**backend(tokens)) as client:
        events = frames(await client.post("/a2a", json=streaming(), headers=auth()))
    updates = chunks(events)
    assert texts(updates) == ["Let me look", "The answer", " is 4.", ""]
    assert [u.get("append", False) for u in updates] == [False, False, True, True]
    assert updates[-1]["lastChunk"] is True


async def test_segment_after_a_closed_one_with_no_text_still_resets(client_for, runs, tokens):
    runs.script = [
        lambda rid, run: tokens.emit(rid, "draft", first=True),
        lambda rid, run: tokens.emit(rid, "", first=True),  # empty new segment
        lambda rid, run: complete(run, "final"),
    ]
    async with client_for(**backend(tokens)) as client:
        events = frames(await client.post("/a2a", json=streaming(), headers=auth()))
    assert texts(chunks(events)) == ["draft", "final"]  # stale draft is replaced in full


# --- late subscribe ----------------------------------------------------------


async def test_subscribe_replays_the_open_segment_first(client_for, runs, tokens):
    async with client_for(**backend(tokens)) as client:
        sent = send()
        sent["params"]["configuration"] = {"returnImmediately": True}
        task_id = (await client.post("/a2a", json=sent, headers=auth())).json()[
            "result"]["task"]["id"]
        tokens.emit(task_id, "already ", first=True)
        tokens.emit(task_id, "said")
        runs.script = [
            lambda rid, run: None,  # absorbed by the authorisation read
            lambda rid, run: tokens.emit(rid, " more"),
            lambda rid, run: (tokens.emit(rid, "!"), complete(run, "already said more!")),
        ]
        events = frames(await client.post(
            "/a2a", json=rpc("SubscribeToTask", {"id": task_id}), headers=auth()))
    updates = chunks(events)
    assert texts(updates) == ["already said", " more", "!", ""]
    assert [u.get("append", False) for u in updates] == [False, True, True, True]


async def test_subscribe_between_segments_starts_clean(client_for, runs, tokens):
    async with client_for(**backend(tokens)) as client:
        sent = send()
        sent["params"]["configuration"] = {"returnImmediately": True}
        task_id = (await client.post("/a2a", json=sent, headers=auth())).json()[
            "result"]["task"]["id"]
        runs.script = [lambda rid, run: None,
                       lambda rid, run: (tokens.emit(rid, "go", first=True),
                                         complete(run, "go"))]
        events = frames(await client.post(
            "/a2a", json=rpc("SubscribeToTask", {"id": task_id}), headers=auth()))
    assert texts(chunks(events)) == ["go", ""]


# --- cancel ------------------------------------------------------------------


async def test_cancel_mid_stream_closes_the_artifact_as_partial(client_for, runs, tokens):
    def cancel(rid, run):
        run["status"] = "cancelled"

    runs.script = [lambda rid, run: tokens.emit(rid, "partial thou", first=True), cancel]
    async with client_for(**backend(tokens)) as client:
        events = frames(await client.post("/a2a", json=streaming(), headers=auth()))
    updates = chunks(events)
    assert texts(updates) == ["partial thou", ""]
    assert updates[-1]["lastChunk"] is True and updates[-1]["metadata"] == {"partial": True}
    assert events[-1]["result"]["statusUpdate"]["status"]["state"] == "TASK_STATE_CANCELED"
    assert tokens.live("run-1") == 0


# --- consumers ---------------------------------------------------------------


async def test_observers_never_get_conversation_tokens(client_for, runs, tokens):
    runs.runs["granted-run"] = {
        "run_id": "granted-run", "conversation_id": "c", "user": "x", "status": "running",
        "updated_at": 0, "result_status": "pending", "result": None}
    runs.script = [lambda rid, run: None,
                   lambda rid, run: (tokens.emit(rid, "secret", first=True),
                                     complete(run, "secret"))]
    async with client_for(**backend(tokens)) as client:
        response = await client.post(
            "/a2a", json=rpc("SubscribeToTask", {"id": "granted-run"}), headers=auth(TOKEN_OBS))
    assert "secret" not in response.text
    assert tokens.attached == []


async def test_closing_the_stream_early_unsubscribes(client_for, runs, tokens):
    import hashlib

    from atlas.routes.a2a_routes import Backend, Peer, dispatch
    from atlas.routes.a2a_store import A2AStore

    peer = Peer("p", hashlib.sha256(b"x").digest(), frozenset(), "u@x", "w", "m")
    be = Backend(get_run=runs.get_run, launch=runs.launch, follow_up=runs.follow_up,
                 cancel=runs.cancel, store=A2AStore(), poll_interval=0, chunk_interval=0,
                 token_source=tokens.source)
    reply = await dispatch(streaming(), peer, be)
    runs.script = [lambda rid, run: tokens.emit(rid, "x", first=True)] * 5
    events = reply.events
    await events.__anext__()  # the task snapshot
    await events.__anext__()  # first live event
    assert tokens.live("run-1") == 1
    await events.aclose()
    assert tokens.live("run-1") == 0


async def test_a_burst_before_the_consumer_wakes_is_coalesced_into_one_chunk(
        client_for, runs, tokens):
    def burst(rid, run):
        tokens.emit(rid, "", first=True)
        for i in range(1000):
            tokens.emit(rid, f"{i % 10}")
        complete(run, "".join(f"{i % 10}" for i in range(1000)))

    runs.script = [burst]
    async with client_for(**backend(tokens)) as client:
        events = frames(await client.post("/a2a", json=streaming(), headers=auth()))
    updates = chunks(events)
    assert len(texts(updates)[0]) == 1000 and texts(updates)[1] == ""
    assert len(updates) == 2


# --- TokenFeed unit: backpressure --------------------------------------------


def test_feed_never_blocks_and_stays_bounded_for_a_slow_consumer():
    feed = TokenFeed(max_pending=100, max_segment=1000)
    feed.on_token("", True, False)
    for _ in range(10_000):  # synchronous: the producer is never made to wait
        feed.on_token("0123456789", False, False)
    chunk = feed.drain()
    assert chunk is not None and len(chunk.text) <= 100
    assert feed.lossy is True
    feed.on_token("more", False, False)  # still dropped: no holes in what is sent
    assert feed.drain() is None
    feed.on_token("fresh", True, False)  # a new segment starts clean
    assert feed.lossy is False
    chunk = feed.drain()
    assert chunk.text == "fresh" and chunk.append is False


def test_feed_flags_text_it_cannot_vouch_for_once_the_segment_cap_is_passed():
    feed = TokenFeed(max_pending=100, max_segment=50)
    feed.on_token("a" * 40, True, False)
    feed.drain()
    feed.on_token("b" * 40, False, False)
    feed.drain()
    assert feed.lossy is True and feed.matches("a" * 40 + "b" * 40) is False


def test_feed_matches_compares_what_the_client_holds():
    feed = TokenFeed()
    feed.on_token("Hello", True, False)
    feed.drain()
    feed.on_token(", world", False, False)
    feed.drain()
    assert feed.client_text == "Hello, world"
    assert feed.matches("Hello, world\n") and not feed.matches("Hello")


def test_feed_survives_a_failing_wakeup_and_bad_input():
    feed = TokenFeed()
    feed.on_token(None, True, False)  # type: ignore[arg-type]
    feed.on_token(5, False, False)  # type: ignore[arg-type]
    assert feed.drain() is None


async def test_feed_wait_returns_on_token_or_timeout():
    feed = TokenFeed()
    assert await feed.wait(0.01) is False
    asyncio.get_running_loop().call_later(0.01, feed.on_token, "x", True, False)
    assert await feed.wait(1.0) is True
    assert json.dumps(feed.drain().text) == '"x"'
