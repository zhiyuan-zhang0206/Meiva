# meiva:link gateway/inspect/docs/inspect.md

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from base.agents.observation.activity import RuntimeActivityCounts
from base.agents.observation.harness_background import (
    HarnessBackgroundByMachine,
    combine_runtime_activity,
    read_harness_background,
)
from base.agents.observation.shell_counts import SHELL_COUNTS_READ_TIMEOUT_S, read_shell_counts
from base.cluster.machines import list_roster_agent_runners
from base.db import Database
from base.events.live.bus import EventBus


async def read_runtime_activity(
    db: Database,
    *,
    bus: EventBus,
    now: float,
    extra_machines: Sequence[str] = (),
    timeout_s: float = SHELL_COUNTS_READ_TIMEOUT_S,
) -> tuple[RuntimeActivityCounts, HarnessBackgroundByMachine]:
    runners = await asyncio.to_thread(list_roster_agent_runners, db)
    machines = list(dict.fromkeys([*(machine for machine, _url in runners), *extra_machines]))
    shells, harness_bg = await asyncio.gather(
        read_shell_counts(bus, machines, timeout_s=timeout_s),
        read_harness_background(bus, machines, timeout_s=timeout_s),
    )
    return combine_runtime_activity(shells, harness_bg, now=now), harness_bg
