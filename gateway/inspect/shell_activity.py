# meiva:link gateway/inspect/docs/inspect.md

import asyncio

from base.agents.observation.activity import ShellCounts
from base.agents.observation.shell_counts import SHELL_COUNTS_READ_TIMEOUT_S, read_shell_counts
from base.cluster.machines import list_roster_agent_runners
from base.db import Database
from base.events.live.bus import EventBus


async def read_shell_activity(
    db: Database,
    *,
    bus: EventBus,
    timeout_s: float = SHELL_COUNTS_READ_TIMEOUT_S,
) -> ShellCounts:
    runners = await asyncio.to_thread(list_roster_agent_runners, db)
    machines = [machine for machine, _url in runners]
    return await read_shell_counts(bus, machines, timeout_s=timeout_s)
