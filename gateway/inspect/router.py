"""Independent current-state, statistics, and extension reads for one agent."""

from __future__ import annotations

import asyncio
import logging
import time as time_mod
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from opentelemetry import metrics
from psycopg import Error as DatabaseError
from psycopg.errors import QueryCanceled
from psycopg_pool import ConnectionPool, PoolTimeout

from base.agents.observation.roster import MeivaWorker, read_meiva_workers
from base.api_contracts.agent_contract import AgentNotFound
from base.clock import Clock
from base.db import Database
from base.db.rows import query_one
from base.host.boundary.json_values import is_object_list
from gateway.http.config import (
    GatewayAppState,
    gateway_clock,
    gateway_config,
    gateway_rpc,
    gateway_state,
    state_as,
)
from gateway.inspect import _metrics, neighbors
from gateway.inspect._cache import InspectCacheFullError, InspectQueryCache
from gateway.inspect._heartbeat import HeartbeatCadence, HeartbeatState
from gateway.inspect._live import db_rows_blocking, project_heartbeat
from gateway.inspect.background_tasks import (
    SubagentInspection,
    list_subagents,
    project_background_work,
    shell_task,
)
from gateway.inspect.schemas import (
    AgentCost,
    AgentInspectLive,
    AgentInspectStatistics,
    BackgroundTaskUnavailable,
    HeartbeatLastPause,
    NeighborRow,
    NeighborsResponse,
    ShellTaskDetail,
    SubagentOutputPage,
)
from gateway.inspect.shell_activity import read_shell_activity
from gateway.schemas.stats import StatsWindowHours
from ops.cluster import rpc as cluster_rpc
from ops.cluster.rpc import RpcClient
from ops.rpc_schemas import ShellInfo
from services.wake.heartbeat import JITTER_SPAN_S

router = APIRouter()
_log = logging.getLogger(__name__)
_shell_probe_failures = metrics.get_meter(__name__).create_counter(
    "meiva.inspect.shell_probe.failures", unit="{failure}"
)

_HEARTBEAT_PAUSE_LOOKBACK = timedelta(hours=24)


def _heartbeat_last_pause(
    pool: ConnectionPool, agent_id: int, *, now: datetime
) -> HeartbeatLastPause | None:
    """Read the newest recent committed pause from the indexed durable trail.

    ``meiva.self.pause_heartbeat`` inserts this row in the same transaction as
    the pause deadline. The fixed 24-hour display horizon is unchanged;
    current-state reads never depend on telemetry delivery or Loki health.
    """
    with pool.connection() as conn:
        return query_one(
            conn,
            HeartbeatLastPause,
            "SELECT created_at AS at, duration_s FROM heartbeat_pause_log "
            "WHERE agent_id = %s AND created_at >= %s "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (agent_id, now - _HEARTBEAT_PAUSE_LOOKBACK),
        )


# Per-op probe deadline for the inspector's shell list. The panel polls every
# 5s; a reachable runner answers a shell_probe in milliseconds, and an
# unreachable one fails the connect within this bound (same budget as the
# roster's status_probe). On failure the inspector shows an empty shell list
# rather than failing the whole panel — a down runner is a liveness problem the
# roster reports, not something the inspector should 503 on.
_SHELL_PROBE_TIMEOUT_S = 3.0


def _shell_ttls_blocking(pool: ConnectionPool, agent_id: int) -> dict[int, datetime]:
    """The agent's TTL deadlines from `agent_shell_ttls` — session_id -> expires_at.

    The table lives in the gateway's own Postgres, so the TTL merge happens
    HERE (the runner probe answers session identity + uptime only; the ops
    server on a split runner has no DB access). A session without a row has
    no shell TTL; page and schedule sessions have their own lifecycle.
    """
    with pool.connection() as conn, conn.cursor() as cur:
        _ = cur.execute(
            "SELECT session_id, expires_at FROM agent_shell_ttls WHERE agent_id = %s",
            (agent_id,),
        )
        return {row[0]: row[1] for row in cur.fetchall()}


async def _probe_agent_shells(
    database: Database, agent_id: int, machine: str, pool: ConnectionPool, *, rpc: RpcClient
) -> tuple[list[ShellInfo], bool]:
    """The agent's live persistent shells, probed on the machine it runs on.

    One uniform path for every machine — the gateway never probes sessions itself.
    `machine` is `agents_meta.machine` (the physical host the agent was spawned
    on; 'unknown' only for legacy rows), resolved through the `machines` table
    to that host's ops server URL and asked via the `shell_probe` op; the
    gateway's own box is just another row (its localhost URL), so a
    single-box deployment dials itself exactly like a split deployment dials a
    runner.

    Each probed shell is enriched with its `agent_shell_ttls` deadline (the
    gateway-owned half of the row; see `_shell_ttls_blocking`) — sessions
    without a row keep `expires_at=None` (no TTL).

    Known RPC failures return an unavailable observation, not a successful
    empty set. Malformed successful responses fail rather than invent data.
    """
    try:
        result = await rpc.dispatch_to_machine(
            database,
            machine,
            "shell_probe",
            {"agent_id": agent_id},
            timeout_s=_SHELL_PROBE_TIMEOUT_S,
        )
    except (cluster_rpc.ClusterOpUnreachable, cluster_rpc.ClusterOpFailed) as exc:
        _shell_probe_failures.add(1, {"reason": type(exc).__name__})
        _log.warning(
            "shell observation unavailable agent_id=%s reason=%s", agent_id, type(exc).__name__
        )
        return [], False
    if "shells" not in result:
        raise KeyError("shells")
    raw_shells = result.get("shells")
    if not is_object_list(raw_shells):
        raise TypeError("the shell op answered a `shells` that is not a list")
    shells = [ShellInfo.model_validate(s) for s in raw_shells]
    if shells:
        ttls = await asyncio.to_thread(_shell_ttls_blocking, pool, agent_id)
        shells = [s.model_copy(update={"expires_at": ttls.get(s.id)}) for s in shells]
    return shells, True


# SQL work is bounded by database timeouts and at most four leaders. Identical
# in-flight requests share a read; completed values are not kept behind a TTL.
_INSPECT_RESPONSE_TIMEOUT_S = 15.0
_InspectKey = tuple[int, int | None]
InspectCache = InspectQueryCache[_InspectKey, AgentCost]


# meiva:note
# The statistics query cache the app root builds; the inspector routes are its only readers, so this
# module declares it.
class InspectAppState(GatewayAppState):
    inspect_query_cache: InspectCache


def build_query_cache() -> InspectCache:
    """The inspector's query admission cache; the app lifespan builds one per process."""
    return InspectCache(max_entries=32, max_inflight=32, max_concurrent_loads=4)


async def _inspect_rows_cached_async(
    cache: InspectCache,
    pool: ConnectionPool,
    agent_id: int,
    hours: StatsWindowHours | None,
    *,
    spawned_at: datetime,
    clock: Clock,
) -> AgentCost:
    key = (agent_id, None if hours is None else int(hours))
    try:
        return await cache.get_or_load_async(
            key,
            lambda: _metrics.inspect_cost(
                pool,
                agent_id,
                hours,
                spawned_at=spawned_at,
                clock=clock,
            ),
            ttl_s=0,
            now=time_mod.monotonic(),
        )
    except InspectCacheFullError as exc:
        raise HTTPException(status_code=503, detail="inspect query queue is full") from exc


def subagent_inspection() -> SubagentInspection | None:
    return None


_SubagentOwner = Annotated[SubagentInspection | None, Depends(subagent_inspection)]


@dataclass(frozen=True)
class _TaskPlacement:
    machine: str


def _task_placement(pool: ConnectionPool, agent_id: int) -> _TaskPlacement:
    with pool.connection() as conn:
        row = query_one(
            conn, _TaskPlacement, "SELECT machine FROM agents_meta WHERE id = %s", (agent_id,)
        )
    if row is None:
        raise HTTPException(status_code=404, detail="agent not found")
    return row


async def _shell_task_detail(
    request: Request, agent_id: int, machine: str, task_id: str
) -> ShellTaskDetail | BackgroundTaskUnavailable:
    state = gateway_state(request)
    shells, reachable = await _probe_agent_shells(
        state.db, agent_id, machine, state.db_pool, rpc=gateway_rpc(request)
    )
    if not reachable:
        return BackgroundTaskUnavailable(reason="offline")
    shell = next((shell for shell in shells if f"shell:{shell.id}" == task_id), None)
    if shell is None:
        raise HTTPException(status_code=404, detail="background task not found")
    if shell.expires_at is not None and shell.expires_at <= gateway_clock(request).now():
        return BackgroundTaskUnavailable(reason="expired")
    return ShellTaskDetail(task=shell_task(shell), shell_session_id=shell.id)


@router.get("/api/agents/{agent_id}/inspect/background-tasks/{task_id}")
async def get_background_task(
    agent_id: int,
    task_id: Annotated[str, Path(pattern=r"^(shell:[0-9]{1,19}|subagent:[A-Za-z0-9_-]{1,128})$")],
    request: Request,
    response: Response,
    owner: _SubagentOwner,
    cursor: Annotated[str | None, Query(pattern=r"^[A-Za-z0-9_-]{1,128}$")] = None,
) -> ShellTaskDetail | SubagentOutputPage | BackgroundTaskUnavailable:
    response.headers["Cache-Control"] = "no-store"
    state = gateway_state(request)
    placement = await asyncio.to_thread(_task_placement, state.db_pool, agent_id)
    if task_id.startswith("shell:"):
        if cursor is not None:
            raise HTTPException(status_code=422, detail="shell details do not use a cursor")
        return await _shell_task_detail(request, agent_id, placement.machine, task_id)

    snapshot = await list_subagents(
        owner, agent_id, placement.machine, timeout_s=_SHELL_PROBE_TIMEOUT_S
    )
    if snapshot.state != "available":
        return BackgroundTaskUnavailable(reason=snapshot.state)
    task = next((task for task in snapshot.tasks if task.task_id == task_id), None)
    if task is None:
        raise HTTPException(status_code=404, detail="background task not found")
    if not task.inspectable or owner is None:
        return BackgroundTaskUnavailable(reason="unsupported")
    try:
        return await asyncio.wait_for(
            owner.read_task(agent_id, placement.machine, task_id, cursor),
            timeout=_INSPECT_RESPONSE_TIMEOUT_S,
        )
    except TimeoutError:
        return BackgroundTaskUnavailable(reason="offline")


# meiva:note
# Cheap current-state half of the inspector panel.
#
# Reads the current projection and recent committed heartbeat pause
# from Postgres and probes shells on the owning runner. It performs no log
# queries. Unknown agents return 404; shell probe failures report
# shells_available=False. No part of this response is cached.
async def _meiva_workers(request: Request, agent_id: int) -> list[MeivaWorker]:
    state = gateway_state(request)
    shells = await read_shell_activity(
        state.db,
        rpc=gateway_rpc(request),
        timeout_s=state.gateway_config.status_probe_timeout_seconds,
    )

    def read() -> list[MeivaWorker]:
        with state.db_pool.connection() as conn:
            return read_meiva_workers(
                conn,
                agent_id,
                shell_counts=shells,
                recent_idle_limit=state.gateway_config.inspector_recent_idle_workers_limit,
            )

    return await asyncio.to_thread(read)


@router.get("/api/agents/{agent_id}/inspect/live", response_model=AgentInspectLive)
async def get_agent_inspect_live(
    agent_id: int, request: Request, owner: _SubagentOwner
) -> AgentInspectLive:
    pool = gateway_state(request).db_pool
    heartbeat = gateway_config(request).heartbeat
    db = await asyncio.to_thread(db_rows_blocking, pool, agent_id)
    shells, last_pause, subagents, workers = await asyncio.gather(
        _probe_agent_shells(
            gateway_state(request).db, agent_id, db.machine, pool, rpc=gateway_rpc(request)
        ),
        asyncio.to_thread(_heartbeat_last_pause, pool, agent_id, now=gateway_clock(request).now()),
        list_subagents(owner, agent_id, db.machine, timeout_s=_SHELL_PROBE_TIMEOUT_S),
        _meiva_workers(request, agent_id),
    )
    return AgentInspectLive(
        agent_id=agent_id,
        machine=db.machine,
        status=db.status,
        liveness_state=db.liveness_state,
        last_probe_at=db.last_probe_at,
        spawned_at=db.spawned_at,
        shells=shells[0],
        shells_available=shells[1],
        background_work=project_background_work(shells, subagents, workers),
        schedules=db.schedules,
        observation=db.observation,
        config_overlay=db.config_overlay,
        heartbeat=project_heartbeat(
            HeartbeatState(
                agent_id=agent_id,
                status=db.status,
                last_active_at=db.last_active_at,
                last_heartbeat_at=db.last_heartbeat_at,
                paused_until=db.paused_until,
                pending_inbound=db.pending_inbound,
                backoff_level=db.backoff_level,
            ),
            HeartbeatCadence(
                idle_threshold_s=int(heartbeat.idle_threshold_seconds),
                interval_s=int(heartbeat.interval_seconds),
                jitter_span_s=JITTER_SPAN_S,
                backoff_max_interval_s=int(heartbeat.backoff_max_interval_seconds),
            ),
            last_pause,
        ),
    )


# meiva:note
# Read only the selected agent's window-dependent statistics.
#
# Current state, runner shells, and heartbeat history are owned by
# ``/inspect/live`` and are never fetched here. Persisted reads share only
# in-flight work and have database and admission deadlines. The requested
# window is preserved; unavailable historical coverage is explicit.
@router.get("/api/agents/{agent_id}/inspect/statistics", response_model=AgentInspectStatistics)
async def get_agent_inspect_statistics(
    agent_id: int,
    request: Request,
    hours: Annotated[StatsWindowHours | None, Query()] = None,
) -> AgentInspectStatistics:
    pool = gateway_state(request).db_pool
    applied_window_hours = None if hours is None else int(hours)
    try:
        spawned_at = await asyncio.to_thread(_statistics_spawned_at, pool, agent_id)
        cost = await asyncio.wait_for(
            _inspect_rows_cached_async(
                state_as(request, InspectAppState).inspect_query_cache,
                pool,
                agent_id,
                hours,
                spawned_at=spawned_at,
                clock=gateway_clock(request),
            ),
            timeout=_INSPECT_RESPONSE_TIMEOUT_S,
        )
    except TimeoutError as exc:
        raise HTTPException(
            status_code=503,
            detail="inspector history query timed out; retry",
            headers={"Retry-After": "1"},
        ) from exc
    except (DatabaseError, PoolTimeout) as exc:
        raise HTTPException(
            status_code=503,
            detail="inspector metrics database unavailable; retry",
            headers={"Retry-After": "1"},
        ) from exc
    return AgentInspectStatistics(
        agent_id=agent_id,
        window_hours=hours,
        applied_window_hours=applied_window_hours,
        cost=cost,
    )


# meiva:note
# When an agent was spawned.
@dataclass(frozen=True)
class _SpawnedRow:
    spawned_at: datetime


def _statistics_spawned_at(pool: ConnectionPool, agent_id: int) -> datetime:
    """Read the immutable lifecycle origin without loading a live snapshot."""
    with pool.connection(timeout=1.0) as conn:
        _ = conn.execute("SET LOCAL statement_timeout = '2s'")
        row = query_one(
            conn, _SpawnedRow, "SELECT spawned_at FROM agents_meta WHERE id = %s", (agent_id,)
        )
    if row is None:
        raise HTTPException(status_code=404, detail=f"agent {agent_id} not found")
    return row.spawned_at


@router.get("/api/agents/{agent_id}/neighbors")
def get_agent_neighbors(
    agent_id: int,
    request: Request,
    # `depth`/`limit` ranges stay protective constants (import-time Query
    # bounds; an earlier task exception inventory); the default *walk* is
    # display.neighbors_default_depth/limit.
    depth: Annotated[int | None, Query(ge=1, le=5)] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> NeighborsResponse:
    """The agents most strongly tied to `agent_id`, ranked by recency-weighted
    interaction strength (spawn / fork / resurrect / message, all equal weight),
    plus `ancestors` — the immutable birth chain above `agent_id`, nearest ancestor first.

    Omitted ``depth``/``limit`` return the configured defaults
    (``display.neighbors_default_depth`` / ``display.neighbors_default_limit``
    - 1 / 20 out of the box). `depth=1` returns direct ties only; a higher
    `depth` follows ties outward,
    discounting each extra hop. `ancestors` ignores `depth`/`limit`: it walks
    the immutable born_spawner chain to the top (message ties never form
    ancestors), each row's `depth` = hops up (1 = the direct birth parent).
    Terminated agents are included (each row carries `status`); `limit` caps
    the neighbor count, strongest first. The tie graph reads the audit
    record: edge events are aggregated from `audit_events` and the walks run in
    Python (gateway/inspect/neighbors.py).

    404: agent_id does not exist (AgentNotFound -> handler returns 404 + reason).
    """
    with gateway_state(request).db_pool.connection() as conn, conn.cursor() as cur:
        _ = cur.execute("SELECT 1 FROM agents_meta WHERE id = %s", (agent_id,))
        if cur.fetchone() is None:
            raise AgentNotFound(f"agent {agent_id} does not exist")
    display = gateway_config(request).display
    if depth is None:
        depth = display.neighbors_default_depth
    if limit is None:
        limit = display.neighbors_default_limit
    try:
        ranked, ancestors_ranked = neighbors.compute(
            root=agent_id,
            max_depth=depth,
            limit=limit,
            db_pool=gateway_state(request).db_pool,
            now=gateway_clock(request).now(),
        )
    except QueryCanceled as exc:
        raise HTTPException(status_code=503, detail="neighbor tie read timed out") from exc
    ids = list({r[0] for r in ranked} | {r[0] for r in ancestors_ranked})
    label_status: dict[int, tuple[str | None, str]] = {}
    if ids:
        with gateway_state(request).db_pool.connection() as conn, conn.cursor() as cur:
            _ = cur.execute(
                """
                SELECT t.id, t.label, m.status
                FROM agents t
                JOIN agents_meta m ON m.id = t.id
                WHERE t.id = ANY(%s)
                """,
                (ids,),
            )
            label_status = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
    neighbors_rows = [
        NeighborRow(
            agent_id=agent,
            label=label_status.get(agent, (None, "terminated"))[0],
            status=label_status.get(agent, (None, "terminated"))[1],
            depth=depth_found,
            score=round(score, 4),
        )
        for agent, depth_found, score in ranked
    ]
    ancestors_rows = [
        NeighborRow(
            agent_id=agent,
            label=label_status.get(agent, (None, "terminated"))[0],
            status=label_status.get(agent, (None, "terminated"))[1],
            depth=depth_found,
            score=round(score, 4),
        )
        for agent, depth_found, score in ancestors_ranked
    ]
    return NeighborsResponse(neighbors=neighbors_rows, ancestors=ancestors_rows)
