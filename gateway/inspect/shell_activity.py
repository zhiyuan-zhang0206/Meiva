# meiva:link gateway/inspect/docs/inspect.md

import asyncio
import logging

from base.agents.observation.activity import ShellCounts
from base.cluster.machines import list_roster_agent_runners
from base.db import Database
from ops.cluster.rpc import ClusterOpFailed, ClusterOpUnreachable, RpcClient
from ops.rpc_schemas import ShellCountsResult

_log = logging.getLogger(__name__)


async def read_shell_activity(db: Database, *, rpc: RpcClient, timeout_s: float) -> ShellCounts:
    runners = await asyncio.to_thread(list_roster_agent_runners, db)
    observed = await asyncio.gather(
        *(
            _probe(machine, url, rpc=rpc, timeout_s=timeout_s)
            for machine, url in runners
            if url is not None
        )
    )
    return {result.machine: result.counts for result in observed if result is not None}


async def _probe(
    machine: str, url: str, *, rpc: RpcClient, timeout_s: float
) -> ShellCountsResult | None:
    try:
        async with asyncio.timeout(timeout_s):
            payload = await rpc.dispatch_to_url(
                machine, "shell_counts", {}, ops_url=url, timeout_s=timeout_s, retries=0
            )
    except (ClusterOpUnreachable, TimeoutError):
        return None
    except ClusterOpFailed as exc:
        _log.debug("shell counts unavailable on %s: %s", machine, exc)
        return None
    result = ShellCountsResult.model_validate(payload)
    return result if result.machine == machine else None
