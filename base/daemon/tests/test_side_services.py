from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from itertools import pairwise

import pytest

from base.daemon.side_services import (
    SideService,
    SideServices,
    always,
)
from base.db.sqlite.schema import SchemaVersionError


async def test_a_side_service_that_fails_is_reported_and_comes_back_while_the_rest_goes_on() -> (
    None
):
    attempts = 0
    repaired = asyncio.Event()
    back = asyncio.Event()

    async def serve(service: SideService) -> None:
        nonlocal attempts
        attempts += 1
        if not repaired.is_set():
            raise OSError("no such device")
        service.up()
        back.set()
        _ = await stop.wait()

    stop = asyncio.Event()
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        side = SideServices(tasks, stop, 0.01, longest_retry_s=0.02)
        _ = side.start("shells", serve)
        _ = side.start("balances", always(_until(stop)))
        while attempts < 3:
            await asyncio.sleep(0.005)
        shells, balances = side.health()
        assert (shells.name, shells.state) == ("shells", "degraded")
        assert shells.reason == "OSError: no such device"
        assert (balances.name, balances.state) == ("balances", "up")
        repaired.set()
        _ = await back.wait()
        assert [one.state for one in side.health()] == ["up", "up"]
        assert side.health()[0].reason is None
        stop.set()


def _until(stop: asyncio.Event) -> Callable[[], Awaitable[None]]:
    async def run() -> None:
        _ = await stop.wait()

    return run


async def test_a_database_of_another_release_does_not_end_the_host() -> None:
    """`SchemaVersionError` is no `Exception`: uncaught, it would cancel every task of the Host."""

    async def serve(_service: SideService) -> None:
        raise SchemaVersionError("attention.sqlite3 is version 9, this release knows 3")

    stop = asyncio.Event()
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        side = SideServices(tasks, stop, 60.0)
        task = side.start("attention", serve)
        while side.health()[0].state == "starting":
            await asyncio.sleep(0)
        assert "version 9" in (side.health()[0].reason or "")
        assert not task.done()
        # The Host does not wait out the retry to stop.
        stop.set()


async def test_a_service_that_fails_after_it_worked_for_long_is_tried_again_soon() -> None:
    loop = asyncio.get_running_loop()
    started: list[float] = []

    async def serve(service: SideService) -> None:
        started.append(loop.time())
        if len(started) == 5:
            stop.set()
            return
        if len(started) == 4:
            service.up()
            await asyncio.sleep(0.25)
        raise OSError("gone")

    stop = asyncio.Event()
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        _ = SideServices(tasks, stop, 0.05, longest_retry_s=0.2).start("browser", serve)
    waits = [later - earlier for earlier, later in pairwise(started)]
    # 0.05, 0.1, 0.2 while it never worked; then it ran for 0.25 and its wait starts over.
    assert waits[0] < waits[1] < waits[2]
    assert waits[3] - 0.25 < 0.15


async def test_the_core_still_fails_loudly_beside_side_services() -> None:
    stop = asyncio.Event()

    async def core() -> None:
        raise RuntimeError("host.db is gone")

    with pytest.raises(ExceptionGroup) as failed:
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            _ = SideServices(tasks, stop, 0.01).start("shells", always(_until(stop)))
            _ = tasks.create_task(core())
    assert failed.group_contains(RuntimeError, match=r"host\.db is gone")


async def _state(side: SideServices, state: str) -> str | None:
    while (found := side.health()[0]).state != state:
        await asyncio.sleep(0.005)
    return found.reason


async def test_a_service_that_was_opened_and_breaks_later_is_seen_and_opened_again() -> None:
    broken: list[OSError] = []

    def check() -> None:
        if broken:
            raise broken[0]

    stop = asyncio.Event()
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        side = SideServices(tasks, stop, 0.01, longest_retry_s=0.02, check_s=0.01)
        await side.keep_open("attention", check)
        # Whoever asks from here on finds it checked.
        assert side.health()[0].state == "up"
        broken.append(OSError("the file is gone"))
        assert await _state(side, "degraded") == "OSError: the file is gone"
        broken.clear()
        assert await _state(side, "up") is None
        stop.set()


async def test_what_a_service_holds_outlives_its_failures_and_ends_with_the_host() -> None:
    attempts, closed = 0, 0

    async def serve(_service: SideService) -> None:
        nonlocal attempts
        attempts += 1
        raise OSError("host.db is locked")

    def close() -> None:
        nonlocal closed
        closed += 1

    stop = asyncio.Event()
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        side = SideServices(tasks, stop, 0.001, longest_retry_s=0.002)
        _ = side.start("schedules", serve, close=close)
        while attempts < 3:
            await asyncio.sleep(0.001)
        assert closed == 0
        stop.set()
    assert closed == 1
