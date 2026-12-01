from __future__ import annotations

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from base.agents.observation.shell_counts import (
    changed_agent_ids,
    count_agent_shell_names,
    encode_shell_counts,
    parse_shell_counts,
    read_shell_counts,
    shell_counts_key,
    write_shell_counts,
    write_shell_counts_sync,
)
from base.clock import SYSTEM_TIMERS
from base.clock.tests.seeded_rng import seeded_rng
from base.events.live.bus import EventBus, event_bus_config_from_settings
from base.events.live.tests.fakes import async_redis_factory


def test_encode_parse_count_and_diff_shell_counts() -> None:
    assert shell_counts_key("runner-a") == "meiva:shell_counts:runner-a"
    assert encode_shell_counts({2: 1, 1: 3, 0: 5, 4: 0}) == '{"1":3,"2":1}'
    assert parse_shell_counts('{"1": 2, "bad": 1, "3": true, "4": 0, "-1": 2, "5": 1}') == {
        1: 2,
        5: 1,
    }
    assert parse_shell_counts(b'{"7": 4}') == {7: 4}
    assert parse_shell_counts(None) == {}
    assert parse_shell_counts("not-json") == {}
    assert parse_shell_counts("[1, 2]") == {}
    assert count_agent_shell_names(
        [
            "meiva-agent-12-shell-0-build",
            "meiva-agent-12-shell-1",
            "meiva-agent-9-shell-0",
            "meiva-agent-12",
            "other-agent-12-shell-2",
        ],
        prefix="meiva-",
    ) == {12: 2, 9: 1}
    assert changed_agent_ids({1: 1, 2: 2}, {1: 1, 2: 1, 3: 1}) == (2, 3)
    assert changed_agent_ids({1: 1}, {1: 1}) == ()


async def test_write_and_read_shell_counts_against_real_redis(event_bus: EventBus) -> None:
    assert await write_shell_counts(event_bus, "runner-a", {11: 2, 12: 1}, ttl_s=45) is True
    assert write_shell_counts_sync(event_bus, "runner-b", {20: 1}, ttl_s=45) is True

    observed = await read_shell_counts(event_bus, ["runner-a", "runner-b", "runner-offline"])
    assert observed == {"runner-a": {11: 2, 12: 1}, "runner-b": {20: 1}}

    with event_bus.sync_redis(decode_responses=True) as client:
        ttl = client.ttl(shell_counts_key("runner-a"))
    assert isinstance(ttl, int) and 0 < ttl <= 45

    assert await read_shell_counts(event_bus, []) == {}


async def test_shell_counts_degrade_cleanly_when_redis_fails(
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
    with caplog.at_level("WARNING"):
        assert await write_shell_counts(bus, "runner-a", {1: 1}) is False
        assert await read_shell_counts(bus, ["runner-a"]) == {}
