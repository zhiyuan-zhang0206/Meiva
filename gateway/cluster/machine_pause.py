# meiva:note
# Machine pause/resume endpoints — `POST /api/cluster/machines/{name}/pause`
# and `.../resume` (an earlier Task: temporarily pull a machine out of the cluster,
# e.g. the operator is away for a week and disconnects it; the cluster then
# shows only its active members, no offline signal is emitted for the expected
# absence, rollouts and spawns skip it, and `meiva cluster resume` brings it
# back).
#
# Split out of gateway/cluster/router.py at the 800-line ceiling (same pattern
# as `roster_rows.py`): the pause contract is the operator act
# below, the roster/staging/delete endpoints stay in cluster.py.

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request
from psycopg_pool import ConnectionPool

from base.cluster import machines
from base.db.rows import IdRow, query_all, query_one
from base.db.transaction import write_transaction
from base.log import logger
from gateway.agents.launch import forward
from gateway.cluster.schemas import MachinePauseRequest, MachinePauseResponse, MachineResumeResponse
from gateway.http.config import gateway_rpc, gateway_state

router = APIRouter()


# meiva:note
# A machine's pause state: when it was paused and why, both NULL while it is not.
@dataclass(frozen=True)
class _PauseStateRow:
    paused_at: datetime | None
    pause_reason: str | None


def _read_machine_row(pool: ConnectionPool, name: str) -> tuple[bool, datetime | None, str | None]:
    """Sync row read — via to_thread: does the machine exist, and what is its
    pause state?"""
    with pool.connection() as conn:
        row = query_one(
            conn,
            _PauseStateRow,
            "SELECT paused_at, pause_reason FROM machines WHERE name = %s",
            (name,),
        )
    if row is None:
        return False, None, None
    return True, row.paused_at, row.pause_reason


def _running_agents(pool: ConnectionPool, name: str) -> list[int]:
    with pool.connection() as conn:
        rows = query_all(
            conn,
            IdRow,
            "SELECT id FROM agents_meta WHERE machine=%s AND status='running'",
            (name,),
        )
    return [row.id for row in rows]


def _fence_unreachable_turn(pool: ConnectionPool, machine: str, agent_id: int) -> None:
    with write_transaction(pool) as conn:
        _ = conn.execute(
            "UPDATE agents_meta SET status='idling', runtime_owner=NULL, runtime_generation=NULL "
            "WHERE machine=%s AND id=%s AND status='running'",
            (machine, agent_id),
        )


@router.post("/api/cluster/machines/{name}/pause", response_model=MachinePauseResponse)
async def pause_cluster_machine(
    name: str, req: MachinePauseRequest, request: Request
) -> MachinePauseResponse:
    """Pause machine admission and stop turns already running on it."""
    if name == gateway_state(request).machine.name():
        raise HTTPException(
            status_code=400,
            detail=f"refusing to pause this gateway's own machine ({name!r}); the "
            "cluster needs its gateway host online. Pause agent-runner machines only.",
        )
    pool = gateway_state(request).db_pool
    exists, paused_at, pause_reason = await asyncio.to_thread(_read_machine_row, pool, name)
    if not exists:
        raise HTTPException(status_code=404, detail=f"no machine named {name!r}")

    if paused_at is None:
        machines.pause(gateway_state(request).db, name, reason=req.reason)
        exists, paused_at, pause_reason = await asyncio.to_thread(_read_machine_row, pool, name)

    agent_ids = await asyncio.to_thread(_running_agents, pool, name)

    interrupted = force_marked = 0
    for agent_id in agent_ids:
        try:
            await forward.enqueue_lifecycle(
                gateway_state(request).db,
                name,
                f"/api/agents/{agent_id}/interrupt",
                {},
                config=gateway_state(request).gateway_config,
                rpc=gateway_rpc(request),
            )
            interrupted += 1
        except Exception:
            logger.opt(exception=True).warning(
                "machine {} pause: stopping agent {} failed; fencing its active turn",
                name,
                agent_id,
            )
            await asyncio.to_thread(
                _fence_unreachable_turn,
                pool,
                name,
                agent_id,
            )
            force_marked += 1

    return MachinePauseResponse(
        name=name,
        paused=True,
        interrupted_agents=interrupted,
        force_marked_agents=force_marked,
        paused_at=paused_at,
        pause_reason=pause_reason if pause_reason is not None else req.reason,
    )


@router.post("/api/cluster/machines/{name}/resume", response_model=MachineResumeResponse)
def resume_cluster_machine(name: str, request: Request) -> MachineResumeResponse:
    """Restore a paused machine as a normal cluster member (`meiva cluster resume`).

    Clears `paused_at`/`pause_reason`; the row's registration info (gateway_url
    / role / description) was never touched, so probing, the roster, rollout and
    spawn acceptance all resume immediately. The machine's own side needs no
    gateway action: when it is back online it re-runs `meiva start`, whose
    `register_self()` refreshes its dial URL (its reachable address may have
    changed) and clears its `stopped_at` latch. If the machine's reachable
    address changed, the gateway's pg_hba must cover the new IP — see the ops checklist in the
    CLI output (`MEIVA_TRUSTED_CIDRS`, then `meiva restart` on the gateway host).

    404 when the row does not exist; idempotent (resumed=False) when the
    machine was not paused.
    """
    pool = gateway_state(request).db_pool
    exists, _paused_at, _pause_reason = _read_machine_row(pool, name)
    if not exists:
        raise HTTPException(status_code=404, detail=f"no machine named {name!r}")
    resumed = machines.resume(gateway_state(request).db, name)
    return MachineResumeResponse(name=name, resumed=resumed)
