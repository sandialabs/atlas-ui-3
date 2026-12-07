"""The conversation-store lookup a resume makes runs on its own bounded pool (#1249)."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import main
import pytest


@pytest.fixture
def lookup_pool(monkeypatch):
    """A lookup pool of the test's own, so another test's parked lookup is not counted."""
    executor = ThreadPoolExecutor(max_workers=main._STORE_LOOKUP_MAX_THREADS)
    monkeypatch.setattr(main, "_STORE_LOOKUP_EXECUTOR", executor)
    yield executor
    executor.shutdown(wait=True)


class _Service:
    def __init__(self, store):
        self.conversation_repository = store


async def _lookups(store, count):
    return await asyncio.gather(
        *(main._conversation_may_be_stored(_Service(store), f"conv-{i}") for i in range(count))
    )


def test_a_hung_store_parks_only_the_lookup_pool(monkeypatch, lookup_pool):
    """Lookups that outlive their wait used to run on the loop's default
    executor, where a store that hangs while clients keep reconnecting took
    every thread and stalled all other ``to_thread`` work."""
    pool = main._STORE_LOOKUP_MAX_THREADS
    release = threading.Event()
    started = []

    class _Hung:
        def get_conversation_owner(self, conversation_id):
            started.append(conversation_id)
            release.wait(20)

    monkeypatch.setattr(main, "_STORE_LOOKUP_TIMEOUT_SECONDS", 0.2)

    async def keep_reconnecting():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=pool * 2))
        try:
            answers = []
            for _ in range(3):
                answers += await _lookups(_Hung(), pool * 3)
            other_work = await asyncio.wait_for(asyncio.to_thread(lambda: "ran"), 1.0)
            return answers, other_work, len(started)
        finally:
            release.set()

    answers, other_work, started_while_hung = asyncio.run(keep_reconnecting())

    assert answers == [True] * (pool * 9)
    assert other_work == "ran"
    assert started_while_hung == pool

    lookup_pool.shutdown(wait=True)
    assert len(started) == pool, "a lookup whose caller had timed out ran once the store was released"


def test_a_burst_against_a_store_that_answers_is_answered_in_turn(lookup_pool):
    pool = main._STORE_LOOKUP_MAX_THREADS
    lock = threading.Lock()
    running = []
    most_at_once = []

    class _Answering:
        def get_conversation_owner(self, conversation_id):
            with lock:
                running.append(conversation_id)
                most_at_once.append(len(running))
            time.sleep(0.01)
            with lock:
                running.remove(conversation_id)

    answers = asyncio.run(_lookups(_Answering(), pool * 5))

    assert answers == [False] * (pool * 5)
    assert max(most_at_once) <= pool
