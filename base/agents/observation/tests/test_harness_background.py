from __future__ import annotations

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from base.agents.observation.harness_background import (
    AgentHarnessBackground,
    changed_background_agent_ids,
    combine_runtime_activity,
    encode_harness_background,
    harness_background_key,
    parse_harness_background,
    read_harness_background,
    write_harness_background,
    write_harness_background_sync,
)
from base.clock import SYSTEM_TIMERS
from base.clock.tests.seeded_rng import seeded_rng
from base.events.live.bus import EventBus, event_bus_config_from_settings
from base.events.live.tests.fakes import async_redis_factory
from base.lm.harness.session import BackgroundItem, BackgroundKind


def test_encode_parse_diff_and_combine_harness_background() -> None:
    assert harness_background_key("runner-a") == "meiva:harness_background:runner-a"
    cmd = BackgroundItem(
        BackgroundKind.COMMAND,
        "pytest -q",
        item_id="task-7128",
        started_at=1000.0,
    )
    sub = BackgroundItem(
        BackgroundKind.AGENT,
        "reviewing diff",
        item_id="conv-abc",
        started_at=1005.0,
        active_workers_count=2,
    )
    sched = BackgroundItem(BackgroundKind.SCHEDULE, "check CI", until=2000.0, item_id="sched-1")
    expired = BackgroundItem(BackgroundKind.WAKEUP, "stale wakeup", until=900.0, item_id="wake-1")
    turn = BackgroundItem(BackgroundKind.TURN, "self turn")

    payload = encode_harness_background(
        {
            0: AgentHarnessBackground(harness="codex", items=(cmd,)),
            5: AgentHarnessBackground(harness="antigravity", items=()),
            12: AgentHarnessBackground(
                harness="antigravity", items=(cmd, sub, sched, expired, turn)
            ),
        }
    )
    parsed = parse_harness_background(payload)
    assert parsed == {
        12: AgentHarnessBackground(harness="antigravity", items=(cmd, sub, sched, expired, turn)),
    }
    assert parsed[12].counts(now=1500.0) == (1, 1, 1)
    assert parse_harness_background(payload.encode("utf-8")) == parsed
    assert parse_harness_background(None) == {}
    assert parse_harness_background("not-json") == {}
    assert parse_harness_background("[]") == {}
    assert parse_harness_background(
        '{"bad":{"harness":"codex","items":[]},"7":{"harness":"codex","items":"oops"},'
        '"8":{"harness":"codex","items":[{"kind":"command","description":"ok","until":null}]}}'
    ) == {
        8: AgentHarnessBackground(
            harness="codex",
            items=(BackgroundItem(BackgroundKind.COMMAND, "ok"),),
        )
    }

    assert changed_background_agent_ids(
        {1: AgentHarnessBackground("codex", (cmd,))},
        {1: AgentHarnessBackground("codex", (cmd,)), 2: AgentHarnessBackground("codex", (sub,))},
    ) == (2,)
    assert (
        changed_background_agent_ids(
            {1: AgentHarnessBackground("codex", (cmd,))},
            {1: AgentHarnessBackground("codex", (cmd,))},
        )
        == ()
    )

    combined = combine_runtime_activity(
        {"runner-a": {12: 2, 99: 1}},
        {"runner-a": parsed},
        now=1500.0,
    )
    assert combined.shells == {"runner-a": {12: 3, 99: 1}}
    assert combined.workers == {"runner-a": {12: 1}}
    assert combined.schedules == {"runner-a": {12: 1}}


def test_changed_background_agent_ids_detects_active_workers_count_change() -> None:
    before = BackgroundItem(
        BackgroundKind.AGENT,
        "reviewing diff",
        item_id="conv-abc",
        started_at=1005.0,
        active_workers_count=2,
    )
    after = BackgroundItem(
        BackgroundKind.AGENT,
        "reviewing diff",
        item_id="conv-abc",
        started_at=1005.0,
        active_workers_count=1,
    )
    assert changed_background_agent_ids(
        {1: AgentHarnessBackground("antigravity", (before,))},
        {1: AgentHarnessBackground("antigravity", (after,))},
    ) == (1,)


async def test_write_and_read_harness_background_against_real_redis(
    event_bus: EventBus,
) -> None:
    entry_a = AgentHarnessBackground(
        harness="antigravity",
        items=(
            BackgroundItem(
                BackgroundKind.COMMAND,
                "npm test",
                item_id="cmd-1",
                started_at=1700000000.0,
            ),
        ),
    )
    entry_b = AgentHarnessBackground(
        harness="claude_code",
        items=(
            BackgroundItem(
                BackgroundKind.CRON,
                "recurring cron `*/5 * * * *`",
                until=1800000000.0,
                item_id="cron-1",
            ),
        ),
    )
    assert await write_harness_background(event_bus, "runner-a", {11: entry_a}, ttl_s=45) is True
    assert write_harness_background_sync(event_bus, "runner-b", {20: entry_b}, ttl_s=45) is True

    observed = await read_harness_background(event_bus, ["runner-a", "runner-b", "runner-offline"])
    assert observed == {"runner-a": {11: entry_a}, "runner-b": {20: entry_b}}

    with event_bus.sync_redis(decode_responses=True) as client:
        ttl = client.ttl(harness_background_key("runner-a"))
    assert isinstance(ttl, int) and 0 < ttl <= 45

    assert await read_harness_background(event_bus, []) == {}


async def test_harness_background_degrades_cleanly_when_redis_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _BrokenRedis:
        async def set(self, key: str, value: str, *, ex: int) -> None:
            del key, value, ex
            raise RedisConnectionError("redis down")

        async def mget(self, keys: list[str]) -> list[str | None]:
            del keys
            raise RedisConnectionError("redis down")

    bus = EventBus(
        event_bus_config_from_settings(),
        rng=seeded_rng(),
        timers=SYSTEM_TIMERS,
        open_async_redis=async_redis_factory(_BrokenRedis),
    )
    entry = AgentHarnessBackground(
        harness="codex",
        items=(BackgroundItem(BackgroundKind.COMMAND, "sleep 30"),),
    )
    with caplog.at_level("WARNING"):
        assert await write_harness_background(bus, "runner-a", {1: entry}) is False
        assert await read_harness_background(bus, ["runner-a"]) == {}
