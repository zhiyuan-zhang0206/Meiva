# meiva:link gateway/inspect/docs/inspect.md

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import NoPermissionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from base.agents.observation.activity import ShellCounts
from base.events.live.bus import EventBus
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

_log = logging.getLogger(__name__)

SHELL_COUNTS_KEY_PREFIX = "meiva:shell_counts:"
SHELL_COUNTS_TTL_S = 60
SHELL_COUNTS_WRITE_TIMEOUT_S = 3.0
SHELL_COUNTS_READ_TIMEOUT_S = 2.0

AGENT_SHELL_SESSION_RE = re.compile(r"-agent-(\d+)-shell-(\d+)(?:-(.+))?$")


def shell_counts_key(machine: str) -> str:
    return f"{SHELL_COUNTS_KEY_PREFIX}{machine}"


def count_agent_shell_names(names: Iterable[str], *, prefix: str = "") -> dict[int, int]:
    counts: Counter[int] = Counter()
    for name in names:
        if prefix and not name.startswith(prefix):
            continue
        match = AGENT_SHELL_SESSION_RE.search(name)
        if match is not None:
            counts[int(match.group(1))] += 1
    return dict(counts)


def encode_shell_counts(counts: Mapping[int, int]) -> str:
    normalized = {
        str(agent_id): count
        for agent_id, count in sorted(counts.items())
        if agent_id > 0 and count > 0
    }
    return json.dumps(normalized, separators=(",", ":"))


def parse_shell_counts(raw: object) -> dict[int, int]:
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
    result: dict[int, int] = {}
    for key, value in decoded.items():
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            continue
        try:
            agent_id = int(key)
        except ValueError:
            continue
        if agent_id > 0:
            result[agent_id] = value
    return result


def changed_agent_ids(previous: Mapping[int, int], current: Mapping[int, int]) -> tuple[int, ...]:
    return tuple(
        sorted(
            agent_id
            for agent_id in (previous.keys() | current.keys())
            if previous.get(agent_id, 0) != current.get(agent_id, 0)
        )
    )


async def write_shell_counts(
    bus: EventBus,
    machine: str,
    counts: Mapping[int, int],
    *,
    ttl_s: int = SHELL_COUNTS_TTL_S,
    timeout_s: float = SHELL_COUNTS_WRITE_TIMEOUT_S,
) -> bool:
    payload = encode_shell_counts(counts)
    key = shell_counts_key(machine)
    try:
        async with asyncio.timeout(timeout_s):
            _ = await bus.async_redis().set(key, payload, ex=ttl_s)
    except TimeoutError:
        _log.warning("shell counts publish for %s exceeded %.1fs", machine, timeout_s)
        return False
    except (RedisConnectionError, RedisTimeoutError, NoPermissionError, OSError):
        _log.warning("shell counts publish for %s failed", machine, exc_info=True)
        return False
    return True


def write_shell_counts_sync(
    bus: EventBus,
    machine: str,
    counts: Mapping[int, int],
    *,
    ttl_s: int = SHELL_COUNTS_TTL_S,
) -> bool:
    payload = encode_shell_counts(counts)
    key = shell_counts_key(machine)
    try:
        with bus.sync_redis(decode_responses=True) as client:
            _ = client.set(key, payload, ex=ttl_s)
    except (RedisConnectionError, RedisTimeoutError, NoPermissionError, OSError):
        _log.warning("shell counts sync publish for %s failed", machine, exc_info=True)
        return False
    return True


async def read_shell_counts(
    bus: EventBus,
    machines: Sequence[str],
    *,
    timeout_s: float = SHELL_COUNTS_READ_TIMEOUT_S,
) -> ShellCounts:
    if not machines:
        return {}
    keys = [shell_counts_key(machine) for machine in machines]
    try:
        async with asyncio.timeout(timeout_s):
            values = await bus.async_redis().mget(keys)
    except TimeoutError:
        _log.warning("shell counts read exceeded %.1fs", timeout_s)
        return {}
    except (RedisConnectionError, RedisTimeoutError, NoPermissionError, OSError):
        _log.warning("shell counts read failed", exc_info=True)
        return {}
    if not isinstance(values, list):
        return {}
    observed: ShellCounts = {}
    for machine, raw in zip(machines, values, strict=False):
        if raw is None:
            continue
        observed[machine] = parse_shell_counts(raw)
    return observed
