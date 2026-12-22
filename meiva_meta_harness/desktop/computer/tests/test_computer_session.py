from __future__ import annotations

import asyncio
from uuid import UUID

import pytest

from base.clock import SYSTEM_TIMERS
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.computer.session import ScreenSession


async def test_idle_screen_implicitly_acquired() -> None:
    s = ScreenSession(timers=SYSTEM_TIMERS)
    assert await s.acquire(agent_uuid(7)) is True
    assert s.holder == agent_uuid(7)


async def test_holder_pass_through() -> None:
    s = ScreenSession(timers=SYSTEM_TIMERS)
    await s.acquire(agent_uuid(7))
    assert await s.acquire(agent_uuid(7)) is True
    assert s.holder == agent_uuid(7)


async def test_waiter_takes_over_after_release() -> None:
    s = ScreenSession(timers=SYSTEM_TIMERS)
    await s.acquire(agent_uuid(7))

    async def waiter() -> bool:
        return await s.acquire(agent_uuid(8))

    task = asyncio.create_task(waiter())
    await asyncio.sleep(0.05)
    assert s.holder == agent_uuid(7)
    assert await s.release(agent_uuid(7)) == agent_uuid(7)
    assert await task is True
    assert s.holder == agent_uuid(8)


async def test_queue_timeout_fails_with_busy() -> None:
    s = ScreenSession(queue_timeout_s=0.05, timers=SYSTEM_TIMERS)
    await s.acquire(agent_uuid(7))
    assert await s.acquire(agent_uuid(8)) is False
    assert s.holder == agent_uuid(7)


async def test_fifo_order() -> None:
    s = ScreenSession(timers=SYSTEM_TIMERS)
    await s.acquire(agent_uuid(7))
    order: list[UUID] = []

    async def waiter(aid: UUID) -> None:
        assert await s.acquire(aid) is True
        order.append(aid)
        await s.release(aid)

    t8 = asyncio.create_task(waiter(agent_uuid(8)))
    t9 = asyncio.create_task(waiter(agent_uuid(9)))
    await asyncio.sleep(0.05)
    await s.release(agent_uuid(7))
    await asyncio.gather(t8, t9)
    assert order == [agent_uuid(8), agent_uuid(9)]


async def test_lease_expiry_frees_the_screen() -> None:
    s = ScreenSession(lease_s=0.05, timers=SYSTEM_TIMERS)
    await s.acquire(agent_uuid(7))
    assert s.holder == agent_uuid(7)
    await asyncio.sleep(0.1)
    assert await s.acquire(agent_uuid(8)) is True
    assert s.holder == agent_uuid(8)


async def test_touch_renews_lease() -> None:
    s = ScreenSession(lease_s=0.2, queue_timeout_s=0.05, timers=SYSTEM_TIMERS)
    await s.acquire(agent_uuid(7))
    await asyncio.sleep(0.06)
    await s.touch(agent_uuid(7))
    await asyncio.sleep(0.06)
    assert await s.acquire(agent_uuid(8)) is False
    assert s.holder == agent_uuid(7)


async def test_release_by_non_holder_is_noop() -> None:
    s = ScreenSession(timers=SYSTEM_TIMERS)
    await s.acquire(agent_uuid(7))
    assert await s.release(agent_uuid(8)) is None
    assert s.holder == agent_uuid(7)


async def test_user_kick_releases_any_holder() -> None:
    s = ScreenSession(timers=SYSTEM_TIMERS)
    await s.acquire(agent_uuid(7))
    assert await s.release(None) == agent_uuid(7)
    assert s.holder is None
    assert await s.release(None) is None


async def test_expired_holder_is_replaced_by_first_waiter() -> None:
    s = ScreenSession(lease_s=0.05, timers=SYSTEM_TIMERS)
    await s.acquire(agent_uuid(7))
    t8 = asyncio.create_task(s.acquire(agent_uuid(8)))
    await asyncio.sleep(0.1)
    assert await t8 is True
    assert s.holder == agent_uuid(8)


async def test_cancelled_waiter_cleans_its_queue_slot() -> None:
    s = ScreenSession(timers=SYSTEM_TIMERS)
    await s.acquire(agent_uuid(7))
    t8 = asyncio.create_task(s.acquire(agent_uuid(8)))
    await asyncio.sleep(0.05)
    t8.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t8
    t9 = asyncio.create_task(s.acquire(agent_uuid(9)))
    await asyncio.sleep(0.05)
    await s.release(agent_uuid(7))
    assert await t9 is True
    assert s.holder == agent_uuid(9)


async def test_high_priority_jumps_normal_waiters() -> None:
    s = ScreenSession(timers=SYSTEM_TIMERS)
    await s.acquire(agent_uuid(7))
    order: list[UUID] = []

    async def waiter(aid: UUID, priority: str = "normal") -> None:
        assert await s.acquire(aid, priority=priority) is True
        order.append(aid)
        await s.release(aid)

    t8 = asyncio.create_task(waiter(agent_uuid(8)))
    t9 = asyncio.create_task(waiter(agent_uuid(9), "high"))
    await asyncio.sleep(0.05)
    await s.release(agent_uuid(7))
    await asyncio.gather(t8, t9)
    assert order == [agent_uuid(9), agent_uuid(8)]


async def test_high_priority_fifo_among_highs() -> None:
    s = ScreenSession(timers=SYSTEM_TIMERS)
    await s.acquire(agent_uuid(7))
    order: list[UUID] = []

    async def waiter(aid: UUID) -> None:
        assert await s.acquire(aid, priority="high") is True
        order.append(aid)
        await s.release(aid)

    t8 = asyncio.create_task(waiter(agent_uuid(8)))
    t9 = asyncio.create_task(waiter(agent_uuid(9)))
    await asyncio.sleep(0.05)
    await s.release(agent_uuid(7))
    await asyncio.gather(t8, t9)
    assert order == [agent_uuid(8), agent_uuid(9)]


async def test_high_waiter_timeout_still_fails() -> None:
    s = ScreenSession(queue_timeout_s=0.05, timers=SYSTEM_TIMERS)
    await s.acquire(agent_uuid(7))
    assert await s.acquire(agent_uuid(8), priority="high") is False
    assert s.holder == agent_uuid(7)
