from __future__ import annotations

import asyncio
from typing import cast

from redis.exceptions import ConnectionError as RedisConnectionError

from base.agents.observation.harness_background import (
    AgentHarnessBackground,
    read_harness_background,
)
from base.api_contracts.agent_contract import Harness
from base.clock import SYSTEM_TIMERS
from base.clock.tests.fakes import clock_over
from base.clock.tests.manual_timers import ManualTimers
from base.clock.tests.seeded_rng import seeded_rng
from base.events.live.bus import EventBus, event_bus_config_from_settings
from base.events.live.tests.fakes import async_redis_factory
from base.events.live.tests.live_capture import recorded_events
from base.lm.harness.engine import TurnEngine
from base.lm.harness.session import BackgroundItem, BackgroundKind, BackgroundWork
from services.agent_runner.agent_host.host_beat import HarnessBackgroundSync
from services.agent_runner.agent_host.lifecycle.release import (
    clear_closed_background,
    collect_harness_background,
    sync_retired_background,
)
from services.agent_runner.agent_host.runtime import AgentRuntime


async def test_harness_background_sync_publishes_changes_and_refreshes_ttl(
    event_bus: EventBus,
) -> None:
    timers = ManualTimers()
    current: dict[int, AgentHarnessBackground] = {}
    sync = HarnessBackgroundSync(
        bus=event_bus,
        machine="runner-bg-sync",
        clock=clock_over(timers),
        read_snapshot=lambda _now: dict(current),
        refresh_interval_s=15.0,
    )

    cmd = BackgroundItem(
        BackgroundKind.COMMAND,
        "tail -f build.log",
        item_id="task-7128",
        started_at=1700000000.0,
    )

    with recorded_events(event_bus) as received:
        assert await sync.sync_once() is True
        assert await read_harness_background(event_bus, ["runner-bg-sync"]) == {
            "runner-bg-sync": {}
        }
        assert await sync.sync_once() is False

        current[41] = AgentHarnessBackground(harness="antigravity", items=(cmd,))
        assert await sync.sync_once() is True
        assert await read_harness_background(event_bus, ["runner-bg-sync"]) == {
            "runner-bg-sync": {41: AgentHarnessBackground(harness="antigravity", items=(cmd,))}
        }
        assert await sync.sync_once() is False

        current.clear()
        assert await sync.sync_once() is True
        assert await read_harness_background(event_bus, ["runner-bg-sync"]) == {
            "runner-bg-sync": {}
        }

        timers.advance(15.0)
        assert await sync.sync_once() is True
        await asyncio.sleep(0.05)

    updated_ids = [event["agent_id"] for event in received if event["role"] == "agent_updated"]
    assert updated_ids == [41, 41]


async def test_harness_background_sync_backs_off_after_redis_failure() -> None:
    timers = ManualTimers()
    calls = 0

    class _FlakyRedis:
        async def set(self, key: str, value: str, *, ex: int) -> None:
            nonlocal calls
            del key, value, ex
            calls += 1
            if calls == 1:
                raise RedisConnectionError("transient")

    bus = EventBus(
        event_bus_config_from_settings(),
        rng=seeded_rng(),
        timers=SYSTEM_TIMERS,
        open_async_redis=async_redis_factory(_FlakyRedis),
    )
    entry = AgentHarnessBackground(
        harness="codex",
        items=(BackgroundItem(BackgroundKind.AGENT, "sub-agent"),),
    )
    sync = HarnessBackgroundSync(
        bus=bus,
        machine="runner-bg-backoff",
        clock=clock_over(timers),
        read_snapshot=lambda _now: {7: entry},
        retry_backoff_s=5.0,
    )

    assert await sync.sync_once() is False
    assert calls == 1
    timers.advance(2.0)
    assert await sync.sync_once() is False
    assert calls == 1
    timers.advance(3.0)
    assert await sync.sync_once() is True
    assert calls == 2


async def test_collect_and_clear_harness_background_on_retire_and_shutdown(
    event_bus: EventBus,
) -> None:
    class _ReportingBridge:
        def __init__(self, items: tuple[BackgroundItem, ...]) -> None:
            self._items = items

        def background_work(self) -> BackgroundWork:
            return BackgroundWork(self._items)

    now = 2000.0
    active_cmd = BackgroundItem(BackgroundKind.COMMAND, "pytest -q", item_id="cmd-1")
    expired_sched = BackgroundItem(BackgroundKind.SCHEDULE, "old", until=1000.0, item_id="s-old")
    rt_active = AgentRuntime(
        fingerprint="fp-1",
        llm=None,
        harness=Harness.ANTIGRAVITY,
        harness_bridge=cast(TurnEngine, _ReportingBridge((active_cmd, expired_sched))),
    )
    rt_native = AgentRuntime(fingerprint="fp-2", llm=None, harness=Harness.MEIVA)

    collected = collect_harness_background({10: rt_active, 11: rt_native}, now=now)
    assert collected == {10: AgentHarnessBackground(harness="antigravity", items=(active_cmd,))}

    with recorded_events(event_bus) as received:
        await sync_retired_background(
            10,
            had_background=True,
            sync_background=None,
            bus=event_bus,
            machine="runner-retire",
            runtimes={11: rt_native},
            now=now,
        )
        assert await read_harness_background(event_bus, ["runner-retire"]) == {"runner-retire": {}}
        await clear_closed_background(
            event_bus, "runner-retire", [(10, rt_active), (11, rt_native)]
        )
        assert await read_harness_background(event_bus, ["runner-retire"]) == {"runner-retire": {}}
        await asyncio.sleep(0.05)

    updated_ids = [event["agent_id"] for event in received if event["role"] == "agent_updated"]
    assert updated_ids == [10, 10]
