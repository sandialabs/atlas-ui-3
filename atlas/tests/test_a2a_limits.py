# ruff: noqa: F811  (fixtures are imported from test_a2a_routes)
"""Per-peer rate limits and open-stream caps."""
import json

import pytest

from atlas.routes.a2a_limits import RateLimiter
from atlas.routes.a2a_routes import parse_peers
from atlas.tests.test_a2a_routes import (  # noqa: F401
    PEERS_DOC,
    TOKEN_A,
    TOKEN_B,
    auth,
    client_for,
    rpc,
    runs,
    send,
)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def limits(clock, **kw):
    return {"_backend": {"limiter": RateLimiter(clock=clock), **kw}}


async def get_task(client, token=TOKEN_A, task="nope"):
    return await client.post("/a2a", json=rpc("GetTask", {"id": task}), headers=auth(token))


def test_sliding_window():
    clock = Clock()
    limiter = RateLimiter(clock=clock)
    assert [limiter.check("p", "all", 3) for _ in range(3)] == [0, 0, 0]
    assert limiter.check("p", "all", 3) == 60
    clock.now += 45
    assert limiter.check("p", "all", 3) == 15
    clock.now += 15
    assert limiter.check("p", "all", 3) == 0
    assert limiter.check("q", "all", 3) == 0  # other peers have their own budget
    assert limiter.check("p", "launch", 3) == 0  # and each bucket its own
    assert all(limiter.check("z", "all", 0) == 0 for _ in range(1000))  # 0 = unlimited


async def test_requests_over_the_limit_get_429_with_retry_after(client_for, runs):
    clock = Clock()
    async with client_for(**limits(clock, rate_limit_per_minute=3)) as client:
        codes = [(await get_task(client)).status_code for _ in range(3)]
        over = await get_task(client)
        other_peer = await get_task(client, TOKEN_B)
        clock.now += 61
        later = await get_task(client)
    assert codes == [200, 200, 200]
    assert over.status_code == 429
    assert int(over.headers["retry-after"]) >= 1
    assert over.json()["error"]["code"] == -32051
    assert over.json()["error"]["data"]["retryAfterSeconds"] >= 1
    assert other_peer.status_code == 200 and later.status_code == 200


async def test_launches_have_a_tighter_budget_than_reads(client_for, runs):
    clock = Clock()
    async with client_for(**limits(clock, rate_limit_per_minute=100,
                                   launch_limit_per_minute=2)) as client:
        sent = [(await client.post("/a2a", json=send(messageId=f"m{i}"),
                                   headers=auth())).status_code for i in range(3)]
        read = await get_task(client)
    assert sent == [200, 200, 429]
    assert read.status_code == 200
    assert len(runs.launches) == 2


async def test_unauthenticated_calls_do_not_spend_a_peers_budget(client_for, runs):
    clock = Clock()
    async with client_for(**limits(clock, rate_limit_per_minute=2)) as client:
        for _ in range(10):
            assert (await client.post("/a2a", json=send(), headers={"A2A-Version": "1.0"})
                    ).status_code == 401
        assert (await get_task(client)).status_code == 200


async def test_limit_zero_is_unlimited(client_for, runs):
    async with client_for(**limits(Clock(), rate_limit_per_minute=0,
                                   launch_limit_per_minute=0)) as client:
        codes = {(await get_task(client)).status_code for _ in range(30)}
    assert codes == {200}


async def test_peer_file_can_override_the_default(client_for, runs, tmp_path):
    doc = json.loads(json.dumps(PEERS_DOC))
    doc["peers"][0]["rate_limit_per_minute"] = 1
    peers = tmp_path / "other-peers.json"
    peers.write_text(json.dumps(doc))
    async with client_for(a2a_peers_file=str(peers),
                          **limits(Clock(), rate_limit_per_minute=100)) as client:
        first, second = await get_task(client), await get_task(client)
        free = await get_task(client, TOKEN_B)
    assert (first.status_code, second.status_code, free.status_code) == (200, 429, 200)


def test_peer_file_validates_limits():
    good = PEERS_DOC["peers"][0]
    assert parse_peers({"peers": [dict(good, rate_limit_per_minute=5, max_streams=2)]})[0
        ].rate_limit_per_minute == 5
    for bad in ({"rate_limit_per_minute": -1}, {"rate_limit_per_minute": "5"},
                {"max_streams": 1.5}, {"rate_limit_per_minute": True}):
        with pytest.raises(ValueError):
            parse_peers({"peers": [dict(good, **bad)]})


async def test_open_stream_cap(client_for, runs):
    limiter = RateLimiter(clock=Clock())
    body = send()
    body["method"] = "SendStreamingMessage"
    async with client_for(_backend={"limiter": limiter, "max_streams": 1}) as client:
        limiter.stream_opened("hermes")  # one stream already open
        refused = await client.post("/a2a", json=body, headers=auth())
        assert not runs.launches
        limiter.stream_closed("hermes")
        allowed = await client.post("/a2a", json=body, headers=auth())
    assert refused.status_code == 429 and refused.json()["error"]["code"] == -32051
    assert allowed.status_code == 200
    assert limiter.streams_open("hermes") == 0  # released when the stream ended


async def test_stream_slot_released_after_invalid_request(client_for, runs):
    limiter = RateLimiter(clock=Clock())
    async with client_for(_backend={"limiter": limiter, "max_streams": 1}) as client:
        invalid = await client.post(
            "/a2a", json=rpc("SendStreamingMessage", {}), headers=auth())
        assert "error" in invalid.json()
        assert limiter.streams_open("hermes") == 0
