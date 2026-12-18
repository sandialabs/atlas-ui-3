"""Token exchanges are serialized per cache key, not across the whole process (issue #1024)."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from atlas.core.oidc.delegation import DelegatedToken, DelegationError, DelegationManager, DelegationRequest


def request_for(user_id: str, audience: str = "api://downstream") -> DelegationRequest:
    return DelegationRequest(user_id=user_id, subject_token="t", audience=audience)


def manager_with_stalled_idp_for(stalled_user: str):
    stalled, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def exchange(request):
        calls.append(request.user_id)
        if request.user_id == stalled_user:
            stalled.set()
            await release.wait()
        return DelegatedToken(access_token=f"token-{request.user_id}", expires_at=time.time() + 300)

    return DelegationManager(SimpleNamespace(name="test", exchange=exchange)), stalled, release, calls


@pytest.mark.asyncio
async def test_a_stalled_exchange_does_not_block_other_users():
    manager, stalled, release, _ = manager_with_stalled_idp_for("slow@example.gov")
    slow = asyncio.create_task(manager.get_token(request_for("slow@example.gov")))
    await stalled.wait()

    fast = await asyncio.wait_for(manager.get_token(request_for("fast@example.gov")), timeout=1)

    assert fast.access_token == "token-fast@example.gov"
    release.set()
    await slow


@pytest.mark.asyncio
async def test_a_stalled_exchange_does_not_block_the_same_user_for_another_audience():
    manager, stalled, release, _ = manager_with_stalled_idp_for("user@example.gov")
    slow = asyncio.create_task(manager.get_token(request_for("user@example.gov", "api://slow")))
    await stalled.wait()
    manager.provider.exchange = lambda request: asyncio.sleep(
        0, DelegatedToken(access_token="other", expires_at=time.time() + 300)
    )

    other = await asyncio.wait_for(
        manager.get_token(request_for("user@example.gov", "api://other")), timeout=1
    )

    assert other.access_token == "other"
    release.set()
    await slow


@pytest.mark.asyncio
async def test_concurrent_misses_for_one_key_share_a_single_exchange():
    manager, stalled, release, calls = manager_with_stalled_idp_for("user@example.gov")
    first = asyncio.create_task(manager.get_token(request_for("user@example.gov")))
    await stalled.wait()
    second = asyncio.create_task(manager.get_token(request_for("user@example.gov")))
    (slot,) = manager._locks.values()
    async with asyncio.timeout(1):
        while slot.callers < 2:
            await asyncio.sleep(0)
    assert not second.done(), "the second miss must be waiting on the lock"

    release.set()
    tokens = await asyncio.gather(first, second)

    assert calls == ["user@example.gov"], "the second miss must reuse the first exchange"
    assert tokens[0] is tokens[1]


@pytest.mark.asyncio
async def test_locks_are_dropped_once_no_exchange_needs_them():
    manager, stalled, release, _ = manager_with_stalled_idp_for("user@example.gov")
    waiting = [asyncio.create_task(manager.get_token(request_for("user@example.gov"))) for _ in range(3)]
    await stalled.wait()
    release.set()
    await asyncio.gather(*waiting)
    await manager.get_token(request_for("other@example.gov"))

    assert manager._locks == {}


@pytest.mark.asyncio
async def test_locks_are_dropped_after_a_failed_or_cancelled_exchange():
    manager, stalled, release, _ = manager_with_stalled_idp_for("user@example.gov")
    holder = asyncio.create_task(manager.get_token(request_for("user@example.gov")))
    await stalled.wait()
    waiter = asyncio.create_task(manager.get_token(request_for("user@example.gov")))
    (slot,) = manager._locks.values()
    async with asyncio.timeout(1):
        while slot.callers < 2:
            await asyncio.sleep(0)
    waiter.cancel()
    holder.cancel()
    await asyncio.gather(holder, waiter, return_exceptions=True)

    async def failing_exchange(request):
        raise DelegationError("IdP refused the exchange")

    manager.provider.exchange = failing_exchange
    with pytest.raises(DelegationError):
        await manager.get_token(request_for("user@example.gov"))

    assert manager._locks == {}
