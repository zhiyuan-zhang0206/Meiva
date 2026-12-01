# meiva:link gateway/inspect/docs/inspect.md

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import NoPermissionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from base.agents.observation.activity import (
    MachineAgentCounts,
    RuntimeActivityCounts,
    ShellCounts,
)
from base.events.live.bus import EventBus
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.session import BackgroundItem, BackgroundKind, decode_items, encode_items

_log = logging.getLogger(__name__)

HARNESS_BACKGROUND_KEY_PREFIX = "meiva:harness_background:"
HARNESS_BACKGROUND_TTL_S = 60
HARNESS_BACKGROUND_WRITE_TIMEOUT_S = 3.0
HARNESS_BACKGROUND_READ_TIMEOUT_S = 2.0

SCHEDULE_BACKGROUND_KINDS = frozenset(
    {BackgroundKind.SCHEDULE, BackgroundKind.CRON, BackgroundKind.WAKEUP}
)


@dataclass(frozen=True, slots=True)
class AgentHarnessBackground:
    harness: str
    items: tuple[BackgroundItem, ...] = ()

    def pending_at(self, now: float) -> AgentHarnessBackground:
        pending = tuple(item for item in self.items if item.pending_at(now))
        return AgentHarnessBackground(harness=self.harness, items=pending)

    def counts(self, *, now: float) -> tuple[int, int, int]:
        commands = agents = schedules = 0
        for item in self.items:
            if not item.pending_at(now):
                continue
            if item.kind is BackgroundKind.COMMAND:
                commands += 1
            elif item.kind is BackgroundKind.AGENT:
                agents += 1
            elif item.kind in SCHEDULE_BACKGROUND_KINDS:
                schedules += 1
        return commands, agents, schedules


type HarnessBackgroundByMachine = dict[str, dict[int, AgentHarnessBackground]]


def harness_background_key(machine: str) -> str:
    return f"{HARNESS_BACKGROUND_KEY_PREFIX}{machine}"


def encode_harness_background(agents: Mapping[int, AgentHarnessBackground]) -> str:
    normalized: dict[str, dict[str, object]] = {}
    for agent_id, entry in sorted(agents.items()):
        if agent_id <= 0 or not entry.items:
            continue
        normalized[str(agent_id)] = {
            "harness": entry.harness,
            "items": encode_items(entry.items),
        }
    return json.dumps(normalized, separators=(",", ":"))


def parse_harness_background(raw: object) -> dict[int, AgentHarnessBackground]:
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {}
    elif isinstance(raw, str):
        text = raw
    else:
        return {}
    try:
        decoded = object_of(json.loads, text)
    except ValueError:
        return {}
    if not is_object_dict(decoded):
        return {}
    result: dict[int, AgentHarnessBackground] = {}
    for key, value in decoded.items():
        try:
            agent_id = int(key)
        except ValueError:
            continue
        if agent_id <= 0 or not is_object_dict(value):
            continue
        harness = value.get("harness")
        if not isinstance(harness, str):
            continue
        try:
            items = decode_items(value.get("items"), source=f"harness_background:{agent_id}")
        except (TypeError, ValueError):
            continue
        if items:
            result[agent_id] = AgentHarnessBackground(harness=harness, items=items)
    return result


def changed_background_agent_ids(
    previous: Mapping[int, AgentHarnessBackground],
    current: Mapping[int, AgentHarnessBackground],
) -> tuple[int, ...]:
    return tuple(
        sorted(
            agent_id
            for agent_id in (previous.keys() | current.keys())
            if previous.get(agent_id) != current.get(agent_id)
        )
    )


def combine_runtime_activity(
    shell_counts: ShellCounts,
    harness_background: HarnessBackgroundByMachine,
    *,
    now: float,
) -> RuntimeActivityCounts:
    shells: MachineAgentCounts = {
        machine: dict(counts) for machine, counts in shell_counts.items() if counts
    }
    schedules: MachineAgentCounts = {}
    workers: MachineAgentCounts = {}
    for machine, by_agent in harness_background.items():
        for agent_id, entry in by_agent.items():
            cmd_count, agent_count, sched_count = entry.counts(now=now)
            if cmd_count > 0:
                machine_shells = shells.setdefault(machine, {})
                machine_shells[agent_id] = machine_shells.get(agent_id, 0) + cmd_count
            if agent_count > 0:
                machine_workers = workers.setdefault(machine, {})
                machine_workers[agent_id] = machine_workers.get(agent_id, 0) + agent_count
            if sched_count > 0:
                machine_schedules = schedules.setdefault(machine, {})
                machine_schedules[agent_id] = machine_schedules.get(agent_id, 0) + sched_count
    return RuntimeActivityCounts(shells=shells, schedules=schedules, workers=workers)


async def write_harness_background(
    bus: EventBus,
    machine: str,
    agents: Mapping[int, AgentHarnessBackground],
    *,
    ttl_s: int = HARNESS_BACKGROUND_TTL_S,
    timeout_s: float = HARNESS_BACKGROUND_WRITE_TIMEOUT_S,
) -> bool:
    payload = encode_harness_background(agents)
    key = harness_background_key(machine)
    try:
        async with asyncio.timeout(timeout_s):
            _ = await bus.async_redis().set(key, payload, ex=ttl_s)
    except TimeoutError:
        _log.warning("harness background publish for %s exceeded %.1fs", machine, timeout_s)
        return False
    except (RedisConnectionError, RedisTimeoutError, NoPermissionError, OSError):
        _log.warning("harness background publish for %s failed", machine, exc_info=True)
        return False
    return True


def write_harness_background_sync(
    bus: EventBus,
    machine: str,
    agents: Mapping[int, AgentHarnessBackground],
    *,
    ttl_s: int = HARNESS_BACKGROUND_TTL_S,
) -> bool:
    payload = encode_harness_background(agents)
    key = harness_background_key(machine)
    try:
        with bus.sync_redis(decode_responses=True) as client:
            _ = client.set(key, payload, ex=ttl_s)
    except (RedisConnectionError, RedisTimeoutError, NoPermissionError, OSError):
        _log.warning("harness background sync publish for %s failed", machine, exc_info=True)
        return False
    return True


async def read_harness_background(
    bus: EventBus,
    machines: Sequence[str],
    *,
    timeout_s: float = HARNESS_BACKGROUND_READ_TIMEOUT_S,
) -> HarnessBackgroundByMachine:
    if not machines:
        return {}
    keys = [harness_background_key(machine) for machine in machines]
    try:
        async with asyncio.timeout(timeout_s):
            values = await bus.async_redis().mget(keys)
    except TimeoutError:
        _log.warning("harness background read exceeded %.1fs", timeout_s)
        return {}
    except (RedisConnectionError, RedisTimeoutError, NoPermissionError, OSError):
        _log.warning("harness background read failed", exc_info=True)
        return {}
    if not isinstance(values, list):
        return {}
    observed: HarnessBackgroundByMachine = {}
    for machine, raw in zip(machines, values, strict=False):
        if raw is None:
            continue
        observed[machine] = parse_harness_background(raw)
    return observed
