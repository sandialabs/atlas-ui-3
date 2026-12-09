"""Reconnect many clients to one running server while the conversation store's
owner lookup hangs, then again once it answers (issue #1249).

One uvicorn server on one event loop takes every connection, as one server
process does. The /ws endpoint, the resume and the chat service are the
application's own. The script supplies the rest: the app factory is patched to
build the chat service around a conversation store that hangs and an in-memory
session repository, and the app's lifespan is off. The server's lookup wait is
shortened to LOOKUP_WAIT so the script runs in seconds, and its default
executor is fixed at DEFAULT_THREADS so the result does not depend on the
machine's CPU count.

Usage: python reconnect_burst.py
"""
import asyncio
import json
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch
from uuid import uuid4

import main
import uvicorn
from websockets.sync.client import connect

from atlas.application.chat.runs import reset_run_registry
from atlas.application.chat.service import ChatService
from atlas.domain.sessions.models import Session
from atlas.infrastructure.sessions.in_memory_repository import InMemorySessionRepository

USER = "alice@example.com"
RECONNECTS = 24
DEFAULT_THREADS = 8
LOOKUP_POOL = 4
LOOKUP_WAIT = 1.0
HANDSHAKE_LIMIT = LOOKUP_WAIT + 5.0
failures = []


def check(ok, desc):
    print(("PASSED" if ok else "FAILED") + ": " + desc)
    if not ok:
        failures.append(desc)


class Store:
    """Conversation store whose owner lookup blocks until ``release`` is set."""

    def __init__(self):
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.started = 0
        self.running = 0

    def get_conversation_owner(self, _conversation_id):
        with self.lock:
            self.started += 1
            self.running += 1
        self.release.wait(120)
        with self.lock:
            self.running -= 1
        return None

    def get_conversation(self, _conversation_id, _user_email):
        return None


class Server:
    """The application on one uvicorn server and one event loop, in a thread."""

    def __init__(self):
        self._socket = socket.socket()
        self._socket.bind(("127.0.0.1", 0))
        self.port = self._socket.getsockname()[1]
        self.loop = None
        self._server = uvicorn.Server(uvicorn.Config(main.app, lifespan="off", log_level="warning"))
        self._thread = threading.Thread(target=lambda: asyncio.run(self._serve()), daemon=True)

    async def _serve(self):
        self.loop = asyncio.get_running_loop()
        self.loop.set_default_executor(ThreadPoolExecutor(max_workers=DEFAULT_THREADS))
        await self._server.serve(sockets=[self._socket])

    def start(self):
        self._thread.start()
        deadline = time.monotonic() + 30
        while not self._server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("the server did not start")
            time.sleep(0.05)

    def stop(self):
        self._server.should_exit = True
        self._thread.join(30)

    def call(self, coroutine, timeout):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(timeout)

    def other_background_work_runs(self):
        """Whether unrelated ``asyncio.to_thread`` work on the server's loop completes."""
        try:
            return self.call(asyncio.wait_for(asyncio.to_thread(lambda: "ran"), 1.0), 5) == "ran"
        except Exception:
            return False


def reconnect(server, session, results, index):
    began = time.monotonic()
    try:
        with connect(
            f"ws://127.0.0.1:{server.port}/ws?resume_session={session.id}",
            additional_headers={"X-User-Email": USER}, open_timeout=HANDSHAKE_LIMIT + 10,
        ) as ws:
            frame = json.loads(ws.recv(timeout=HANDSHAKE_LIMIT + 10))
            results[index] = (frame, time.monotonic() - began)
    except Exception as exc:
        results[index] = ({"error": repr(exc)}, time.monotonic() - began)


def burst(server, repo, prefix):
    """Reconnect RECONNECTS sessions at once; returns (first frames, seconds, conversation ids)."""
    sessions = []
    for i in range(RECONNECTS):
        session = Session(id=uuid4(), user_email=USER, active=False)
        session.context["conversation_id"] = f"{prefix}-{i}"
        server.call(repo.create(session), 10)
        sessions.append(session)
    results = [None] * RECONNECTS
    threads = [
        threading.Thread(target=reconnect, args=(server, session, results, i), daemon=True)
        for i, session in enumerate(sessions)
    ]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + HANDSHAKE_LIMIT + 20
    for thread in threads:
        thread.join(max(deadline - time.monotonic(), 0))
    frames = [r[0] if r else {"error": "no answer"} for r in results]
    seconds = [r[1] if r else float("inf") for r in results]
    conversations = [
        server.call(repo.get(session.id), 10).context.get("conversation_id") for session in sessions
    ]
    return sessions, frames, seconds, conversations


def resumed_all(sessions, frames):
    return all(
        frame.get("type") == "connection_session" and frame.get("resumed") is True
        and frame.get("session_id") == str(session.id)
        for session, frame in zip(sessions, frames)
    )


def run():
    reset_run_registry()
    repo = InMemorySessionRepository()
    store = Store()
    main._STORE_LOOKUP_TIMEOUT_SECONDS = LOOKUP_WAIT
    with patch("main.app_factory") as factory:
        config = MagicMock()
        config.app_settings.debug_mode = False
        config.app_settings.auth_user_header = "X-User-Email"
        config.app_settings.feature_proxy_secret_enabled = False
        config.app_settings.feature_websocket_origin_check_enabled = False
        config.app_settings.max_concurrent_runs_per_user = 3
        config.app_settings.feature_chat_history_enabled = True
        factory.get_config_manager.return_value = config
        factory.create_chat_service.side_effect = lambda _connection: ChatService(
            llm=MagicMock(), tool_manager=MagicMock(), connection=MagicMock(),
            config_manager=MagicMock(), session_repository=repo,
            conversation_repository=store,
        )
        server = Server()
        server.start()
        try:
            sessions, frames, seconds, conversations = burst(server, repo, "hung")
            check(resumed_all(sessions, frames),
                  f"all {RECONNECTS} reconnects resumed their session while the store hung")
            check(max(seconds) < HANDSHAKE_LIMIT,
                  f"the slowest reconnect took {max(seconds):.1f}s "
                  f"(lookup wait {LOOKUP_WAIT:.0f}s, limit {HANDSHAKE_LIMIT:.0f}s)")
            check(all(c and c != f"hung-{i}" for i, c in enumerate(conversations)),
                  "every session was moved to a new conversation id (fail closed)")
            check(server.other_background_work_runs(),
                  f"other to_thread work on the server ran while lookups were parked "
                  f"(default executor of {DEFAULT_THREADS} threads)")
            check(store.started == LOOKUP_POOL and store.running == LOOKUP_POOL,
                  f"{store.started} of {RECONNECTS} lookups reached the hung store "
                  f"(expected {LOOKUP_POOL})")

            store.release.set()
            deadline = time.monotonic() + 10
            while store.running and time.monotonic() < deadline:
                time.sleep(0.02)
            sessions, frames, seconds, conversations = burst(server, repo, "answering")
            check(resumed_all(sessions, frames)
                  and all(c == f"answering-{i}" for i, c in enumerate(conversations)),
                  "once the store answers, all reconnects keep their unsaved conversation")
        finally:
            store.release.set()
            server.stop()
    reset_run_registry()


run()
sys.exit(1 if failures else 0)
