# meiva:link base/lm/harness/docs/fork.md

import asyncio

from psycopg_pool import ConnectionPool

from base.agents.birth.fork_source import ExternalForkSource, ForkPlacement, fork_placement
from base.api_contracts.agent_contract import (
    ForkHarnessMismatch,
    ForkSourceEmpty,
    Harness,
    parse_spawner_agent_id,
)
from base.db import Database
from ops.cluster.rpc import ClusterOpFailed, ClusterOpUnreachable, RpcClient
from ops.rpc_schemas import ForkLocatorRequest, ForkLocatorResult, SpawnAgentRequest


def _placement(pool: ConnectionPool, source_id: int) -> ForkPlacement | None:
    with pool.connection() as conn:
        return fork_placement(conn, source_id)


async def prepare_external_fork(
    source_id: int,
    *,
    harness: Harness,
    target: str,
    pool: ConnectionPool,
    db: Database,
    rpc: RpcClient,
) -> ExternalForkSource:
    placement = await asyncio.to_thread(_placement, pool, source_id)
    if placement is None or (placement.machine, placement.harness) != (target, harness.value):
        raise ForkHarnessMismatch(f"fork source agent {source_id} changed placement or harness")
    if harness not in (Harness.CLAUDE_CODE, Harness.CODEX):
        raise ForkHarnessMismatch(f"{harness.value} has no provider fork locator")
    request = ForkLocatorRequest(agent_id=source_id, harness=harness)
    try:
        result = await rpc.dispatch_to_machine(
            db,
            target_machine=target,
            kind="harness_fork_locator",
            payload=request.model_dump(mode="json"),
            retries=0,
        )
    except (ClusterOpFailed, ClusterOpUnreachable) as exc:
        raise ForkSourceEmpty(
            f"could not verify the {harness.value} session for agent {source_id} on {target}"
        ) from exc
    locator = ForkLocatorResult.model_validate(result).locator
    if locator is None:
        raise ForkSourceEmpty(f"agent {source_id} has no readable {harness.value} session to fork")
    return ExternalForkSource(placement, locator)


# meiva:link base/lm/harness/docs/fork.md
def default_spawn_target(
    pool: ConnectionPool, body: SpawnAgentRequest, gateway_machine: str
) -> str:
    if body.machine is not None:
        return body.machine
    if body.fork_from is None:
        return gateway_machine
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT harness, machine FROM agents_meta WHERE id = %s", (body.fork_from,))
        source = cur.fetchone()
        if source is not None and source[0] != Harness.MEIVA.value and isinstance(source[1], str):
            return source[1]
        spawner = parse_spawner_agent_id(body.spawner)
        if spawner is not None:
            cur.execute("SELECT machine FROM agents_meta WHERE id = %s", (spawner,))
            row = cur.fetchone()
            if row is not None and isinstance(row[0], str):
                return row[0]
    return gateway_machine
