from __future__ import annotations

import asyncio
from pathlib import Path

from redis.exceptions import ConnectionError as RedisConnectionError

from base.agents.observation.shell_counts import read_shell_counts
from base.clock import SYSTEM_TIMERS
from base.clock.tests.fakes import clock_over
from base.clock.tests.manual_timers import ManualTimers
from base.clock.tests.seeded_rng import seeded_rng
from base.events.live.bus import EventBus, event_bus_config_from_settings
from base.events.live.tests.fakes import async_redis_factory
from base.events.live.tests.live_capture import recorded_events
from base.paths import run_dir
from base.sessions.pty.paths import ledger_path
from services.agent_runner.agent_host.host_beat import ShellActivitySync


async def test_shell_activity_sync_writes_redis_and_announces_on_create_and_exit(
    event_bus: EventBus, tmp_path: Path
) -> None:
    timers = ManualTimers()
    ledger = ledger_path(run_dir(tmp_path))
    ledger.parent.mkdir(parents=True, exist_ok=True)
    current: dict[int, int] = {}

    sync = ShellActivitySync(
        bus=event_bus,
        machine="runner-sync",
        home=tmp_path,
        clock=clock_over(timers),
        read_counts=lambda: dict(current),
        refresh_interval_s=15.0,
    )

    with recorded_events(event_bus) as received:
        assert await sync.sync_once() is True
        assert await read_shell_counts(event_bus, ["runner-sync"]) == {"runner-sync": {}}
        assert await sync.sync_once() is False

        current[41] = 1
        ledger.write_text(
            '{"version":1,"sessions":{"meiva-agent-41-shell-0":{}}}', encoding="utf-8"
        )
        assert await sync.sync_once() is True
        assert await read_shell_counts(event_bus, ["runner-sync"]) == {"runner-sync": {41: 1}}

        current.clear()
        ledger.write_text('{"version":1,"sessions":{}}', encoding="utf-8")
        assert await sync.sync_once() is True
        assert await read_shell_counts(event_bus, ["runner-sync"]) == {"runner-sync": {}}

        timers.advance(15.0)
        assert await sync.sync_once() is True
        await asyncio.sleep(0.05)

    updated_ids = [event["agent_id"] for event in received if event["role"] == "agent_updated"]
    assert updated_ids == [41, 41]


async def test_shell_activity_sync_backs_off_after_redis_failure(tmp_path: Path) -> None:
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
    sync = ShellActivitySync(
        bus=bus,
        machine="runner-backoff",
        home=tmp_path,
        clock=clock_over(timers),
        read_counts=lambda: {7: 1},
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
