"""OIDC login sessions across three replicas (issue #1292).

Three Atlas replicas share one Redis and run OIDC-only (header auth off), in
front of the harness's mock OpenID provider. No load balancer and no sticky
sessions: every test chooses which replica serves each step, and the steps of
one login are deliberately spread across replicas -- the login starts on one,
the IdP calls back to another, and API calls and WebSockets go to a third.

Every replica is configured with the same public callback URL, as behind a
load balancer; the test plays the balancer and delivers each callback to a
replica of its choosing -- by default the one after the replica that started
the login (A -> B -> C -> A).
"""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Optional, Tuple
from urllib.parse import urlencode

import httpx
import pytest
from harness.cluster import Cluster
from harness.infra import freeze_container, thaw_container
from harness.mock_oidc_idp import CLIENT_ID, CLIENT_SECRET, MockOIDCProvider
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

SESSION_SECRET = "multireplica-oidc-session-secret-0123456789abcdef"
# The deployment's public address. Nothing listens there: the test routes
# each request that targets it to a replica, the way a load balancer would.
PUBLIC_URL = "http://atlas-lb.invalid"


@pytest.fixture(scope="session")
def idp():
    provider = MockOIDCProvider()
    provider.start()
    yield provider
    provider.stop()


@pytest.fixture(scope="session")
def _oidc_session_cluster(harness_dir, shared_infra, mock_llm, idp):
    workdir = harness_dir / "oidc"
    workdir.mkdir(parents=True, exist_ok=True)
    cluster = Cluster(workdir, shared_infra, mock_llm, size=3, overrides={
        # OIDC-only: no identity header (and no debug-mode test user) can
        # stand in for a login.
        "FEATURE_HEADER_AUTH_ENABLED": "false",
        "FEATURE_OIDC_AUTH_ENABLED": "true",
        "OIDC_ISSUER": idp.issuer,
        "OIDC_CLIENT_ID": CLIENT_ID,
        "OIDC_CLIENT_SECRET": CLIENT_SECRET,
        "OIDC_SESSION_SECRET": SESSION_SECRET,
        "OIDC_COOKIE_SECURE": "false",
        "OIDC_SESSION_STORE": "redis",
        # Its own keyspace, so these assertions see only this cluster's keys.
        "REDIS_KEY_PREFIX": f"{shared_infra.redis_key_prefix}-oidc",
        "RATE_LIMIT_RPM": "100000",
        "OIDC_REDIRECT_URI": f"{PUBLIC_URL}/auth/oidc/callback",
    })
    try:
        cluster.start()
    except BaseException:
        cluster.close()
        raise
    try:
        yield cluster
    finally:
        cluster.close()


@pytest.fixture
def oidc_cluster(_oidc_session_cluster, request):
    _oidc_session_cluster.heal()
    request.node._multireplica_cluster = _oidc_session_cluster
    yield _oidc_session_cluster
    _oidc_session_cluster.heal()


# -- helpers -----------------------------------------------------------------


def _browser() -> httpx.Client:
    # Cookies ignore ports, so one jar serves every replica, as one browser
    # would behind a load balancer.
    return httpx.Client(timeout=20.0, follow_redirects=False)


def login(browser: httpx.Client, start_on, user: str, cluster: Cluster, callback_on=None):
    """Sign in: start on ``start_on``, deliver the IdP's callback to ``callback_on``
    (default: the next replica)."""
    replicas = cluster.replicas
    if callback_on is None:
        callback_on = replicas[(replicas.index(start_on) + 1) % len(replicas)]
    assert callback_on is not start_on
    started = browser.get(f"{start_on.url}/auth/oidc/login")
    assert started.status_code == 302, started.text
    authorize = started.headers["location"] + "&" + urlencode({"test_user": user})
    at_idp = browser.get(authorize)
    assert at_idp.status_code == 302, at_idp.text
    callback = at_idp.headers["location"]
    assert callback.startswith(PUBLIC_URL + "/auth/oidc/callback?"), callback
    finished = browser.get(callback_on.url + callback[len(PUBLIC_URL):])
    assert finished.status_code == 302, finished.text
    assert "oidc_error" not in finished.headers["location"], finished.headers["location"]


def status(browser: httpx.Client, replica) -> Tuple[int, Optional[Dict]]:
    response = browser.get(f"{replica.url}/api/auth/oidc/status")
    try:
        return response.status_code, response.json()
    except json.JSONDecodeError:
        return response.status_code, None


def cookie_header(browser: httpx.Client) -> str:
    return "; ".join(f"{c.name}={c.value}" for c in browser.cookies.jar)


def open_ws(replica, cookies: str):
    return connect(
        f"ws://127.0.0.1:{replica.port}/ws",
        additional_headers={"Cookie": cookies},
        open_timeout=15,
        max_size=None,
    )


def ping(ws, timeout: float = 15.0) -> Dict:
    """Send a liveness ping; return the first frame that answers it (or ends the session)."""
    ws.send(json.dumps({"type": "connection_ping"}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        frame = json.loads(ws.recv(timeout=max(0.1, deadline - time.monotonic())))
        if frame.get("type") in ("connection_pong", "session_ended"):
            return frame
    raise AssertionError("no answer to connection_ping")


def redis_dump(cluster: Cluster) -> bytes:
    import redis

    client = redis.Redis.from_url(cluster.infra.redis_url)
    prefix = f"{cluster.infra.redis_key_prefix}-oidc:oidc:"
    out = b""
    try:
        for key in client.scan_iter(match=prefix + "*"):
            out += key
            kind = client.type(key)
            if kind == b"hash":
                out += b"".join(k + v for k, v in client.hgetall(key).items())
            elif kind == b"set":
                out += b"".join(client.smembers(key))
            elif kind == b"string":
                out += client.get(key) or b""
    finally:
        client.close()
    return out


# -- tests -------------------------------------------------------------------


def test_login_api_and_websocket_spread_across_three_replicas(oidc_cluster, idp):
    a, b, c = oidc_cluster.replicas
    user = oidc_cluster.new_user()
    browser = _browser()

    # Unauthenticated: a 401 everywhere, never a silent identity.
    assert status(browser, c)[0] == 401

    login(browser, a, user, oidc_cluster, callback_on=b)

    for replica in (a, b, c):
        code, body = status(browser, replica)
        assert code == 200, (replica.name, code, body)
        assert body["authenticated"] is True and body["session"]["user"] == user
        # Token material never reaches the browser.
        assert "mr-access-" not in json.dumps(body) and "mr-refresh-" not in json.dumps(body)

    # The same login authenticates WebSockets on any replica, and every frame
    # is re-checked against the shared session.
    cookies = cookie_header(browser)
    for replica in (c, a):
        with open_ws(replica, cookies) as ws:
            assert ping(ws)["type"] == "connection_pong"

    # A WebSocket without the login is refused on every replica.
    with pytest.raises(Exception):
        with open_ws(c, "session=not-a-valid-cookie") as ws:
            ping(ws)

    # Shared storage holds sessions encrypted: no token the IdP issued and no
    # user email is readable in Redis.
    raw = redis_dump(oidc_cluster)
    assert raw, "the OIDC session store wrote nothing to Redis"
    for token in idp.stats()["issued_tokens"]:
        assert token.encode() not in raw
    assert user.encode() not in raw


def test_restarting_a_replica_keeps_sessions_valid(oidc_cluster):
    a, b, c = oidc_cluster.replicas
    browser = _browser()
    login(browser, c, oidc_cluster.new_user(), oidc_cluster)  # callback on A
    assert status(browser, b)[0] == 200

    b.kill()
    b.start()
    a.stop()
    a.start()
    for replica in (a, b, c):
        assert status(browser, replica)[0] == 200, replica.name


def test_concurrent_refresh_across_replicas_reaches_the_idp_once(oidc_cluster, idp):
    a, b, c = oidc_cluster.replicas
    browser = _browser()
    # The login's access token needs a refresh 2 s after issue (60 s margin);
    # the refreshed one lasts an hour.
    idp.access_expires_in = 62
    idp.refresh_access_expires_in = 3600
    # A slow token endpoint widens the window in which replicas race.
    idp.refresh_delay_seconds = 1.0
    try:
        login(browser, b, oidc_cluster.new_user(), oidc_cluster)
        before = idp.stats()
        time.sleep(3)
        cookies = dict(browser.cookies)

        def call(i):
            replica = (a, b, c)[i % 3]
            return httpx.get(f"{replica.url}/api/auth/oidc/status", cookies=cookies, timeout=30).status_code

        with ThreadPoolExecutor(max_workers=15) as pool:
            codes = list(pool.map(call, range(30)))
    finally:
        idp.access_expires_in = 3600
        idp.refresh_delay_seconds = 0.0
    after = idp.stats()

    assert codes == [200] * 30, codes
    assert after["refresh_grants"] - before["refresh_grants"] == 1
    assert after["refresh_replays"] == before["refresh_replays"] == 0
    # The session survived the burst on every replica.
    for replica in (a, b, c):
        assert status(browser, replica)[0] == 200


def test_logout_on_one_replica_ends_the_session_everywhere(oidc_cluster):
    a, b, c = oidc_cluster.replicas
    browser = _browser()
    login(browser, b, oidc_cluster.new_user(), oidc_cluster)  # callback on C
    stolen = dict(browser.cookies)  # a copy of the cookie, as another tab holds it

    with open_ws(c, cookie_header(browser)) as ws:
        assert ping(ws)["type"] == "connection_pong"

        # Logout is a CSRF-protected POST. The confirmation form comes from
        # one replica and the POST goes to another: the token lives in the
        # signed session cookie, so any replica can check it.
        assert browser.post(f"{b.url}/auth/oidc/logout").status_code == 403
        form = browser.get(f"{b.url}/auth/oidc/logout")
        assert form.status_code == 200
        token = re.search(r'name="csrf_token" value="([^"]+)"', form.text).group(1)
        out = browser.post(f"{a.url}/auth/oidc/logout", data={"csrf_token": token})
        assert out.status_code == 303

        # The open socket on another replica learns on its next frame.
        ended = ping(ws)
        assert ended["type"] == "session_ended"
        with pytest.raises(ConnectionClosed) as closed:
            ws.recv(timeout=10)
        assert closed.value.rcvd.code == 4401

    # The old cookie no longer authenticates anywhere.
    for replica in (a, b, c):
        response = httpx.get(f"{replica.url}/api/auth/oidc/status", cookies=stolen, timeout=10)
        assert response.status_code == 401, replica.name


def test_repeated_unfinished_logins_stop_redirecting(oidc_cluster):
    """Sign-ins that never complete, spread over replicas, end in a retry
    page instead of an endless redirect loop."""
    a, b, c = oidc_cluster.replicas
    browser = _browser()
    for replica in (a, b, c, a, b, c):
        assert browser.get(f"{replica.url}/auth/oidc/login").status_code == 302
    paused = browser.get(f"{b.url}/auth/oidc/login")
    assert paused.status_code == 429
    assert "location" not in paused.headers
    retried = browser.get(f"{c.url}/auth/oidc/login?retry=1")
    assert retried.status_code == 302


def test_redis_outage_fails_closed_without_a_login_loop(oidc_cluster):
    container = oidc_cluster.infra.redis_container
    if not container:
        pytest.skip("needs the harness's own Redis container to freeze")
    a, b, c = oidc_cluster.replicas
    browser = _browser()
    login(browser, a, oidc_cluster.new_user(), oidc_cluster)
    cookie_before = dict(browser.cookies)

    freeze_container(container)
    try:
        api = browser.get(f"{c.url}/api/auth/oidc/status", timeout=30)
        page = browser.get(
            f"{b.url}/",
            headers={"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"},
            timeout=30,
        )
        ws_close = None
        with open_ws(a, cookie_header(browser)) as ws:
            try:
                ws.recv(timeout=30)
            except ConnectionClosed as exc:
                ws_close = exc.rcvd.code if exc.rcvd else None
    finally:
        thaw_container(container)

    assert api.status_code == 503, api.text
    assert page.status_code == 503, page.text
    # Never sent to the identity provider, and the login was not thrown away.
    assert "location" not in page.headers
    assert dict(browser.cookies) == cookie_before
    # The socket is told "try again later", not "signed out" (4401) or refused.
    assert ws_close == 1013, ws_close

    deadline = time.monotonic() + 30
    while status(browser, c)[0] != 200:
        assert time.monotonic() < deadline, "session did not recover after Redis came back"
        time.sleep(0.5)
