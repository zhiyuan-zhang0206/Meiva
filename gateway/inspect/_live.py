"""Fresh database projections for the agent inspector endpoint."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, NamedTuple

from fastapi import HTTPException
from psycopg import sql
from psycopg_pool import ConnectionPool

from base.agents.observation.evidence import LIVENESS_PROBE_AT_SQL, AgentObservation, observation
from base.agents.observation.roster import ACTIVE_SCHEDULE_PREDICATE
from base.api_contracts.agent_contract import AgentStatus, Harness, LivenessState
from base.db.rows import query_all, query_one
from base.host.boundary.json_values import is_object_dict
from gateway.inspect.schemas import InspectorScheduleInfo
from gateway.schemas.placement import MachineSnapshot, judge_placement


class InspectDbRows(NamedTuple):
    """Live agents_meta fields that must never ride the aggregate TTL."""

    machine: str
    harness: Harness
    status: AgentStatus
    spawned_at: datetime
    config_overlay: dict[str, object]
    liveness_state: LivenessState
    last_probe_at: datetime | None
    observation: AgentObservation
    schedules: list[InspectorScheduleInfo]


# meiva:note
# One `agents_meta` row with the live facts the inspector needs; `config_overlay` and
# `birth_config` are the stored jsonb maps.
@dataclass(frozen=True)
class _AgentLiveRow:
    birth_config: Mapping[str, object] | None
    config_overlay: Mapping[str, object] | None
    machine: str
    harness: str
    status: str
    spawned_at: datetime
    liveness_state: str
    last_probe_at: datetime | None
    machine_probed_at: datetime | None


# meiva:note
# Build the live overlay dictionary, falling back to birth_config for llm_model and reasoning_effort.
def _resolve_live_overlay(row: _AgentLiveRow) -> dict[str, object]:
    overlay: dict[str, object] = (
        dict(row.config_overlay) if is_object_dict(row.config_overlay) else {}
    )
    birth: dict[str, object] = dict(row.birth_config) if is_object_dict(row.birth_config) else {}
    model = overlay.get("llm_model")
    if not (isinstance(model, str) and model.strip()):
        birth_model = birth.get("llm_model")
        if isinstance(birth_model, str) and birth_model.strip():
            overlay["llm_model"] = birth_model
    if "reasoning_effort" not in overlay and "reasoning_effort" in birth:
        overlay["reasoning_effort"] = birth["reasoning_effort"]
    return overlay


@dataclass(frozen=True)
class _SchedulePlacementRow:
    id: int
    name: str
    enabled: bool
    status: str
    trigger_kind: Literal["at", "cron", "every"]
    cron_expr: str | None
    interval_seconds: int | None
    run_at: datetime | None
    next_launch_at: datetime | None
    owner_agent_id: int | None
    created_by_agent_id: int | None
    machine: str
    machine_registered: bool
    paused_at: datetime | None
    pause_reason: str | None
    stopped_at: datetime | None
    maintenance_reason: str | None
    online: bool | None
    consecutive_failures: int | None


def _project_inspector_schedule(row: _SchedulePlacementRow) -> InspectorScheduleInfo:
    verdict = judge_placement(
        machine=row.machine,
        snapshot=MachineSnapshot(
            registered=row.machine_registered,
            paused_at=row.paused_at,
            pause_reason=row.pause_reason,
            stopped_at=row.stopped_at,
            maintenance_reason=row.maintenance_reason,
            online=row.online,
            consecutive_failures=row.consecutive_failures or 0,
        ),
    )
    return InspectorScheduleInfo(
        id=row.id,
        name=row.name,
        enabled=row.enabled,
        status=row.status,
        trigger_kind=row.trigger_kind,
        cron_expr=row.cron_expr,
        interval_seconds=row.interval_seconds,
        run_at=row.run_at,
        next_launch_at=row.next_launch_at,
        owner_agent_id=row.owner_agent_id,
        created_by_agent_id=row.created_by_agent_id,
        machine=row.machine,
        placement_status=verdict.status,
        placement_reason=verdict.reason,
    )


def db_rows_blocking(pool: ConnectionPool, agent_id: int) -> InspectDbRows:
    """Read the current agent state and its schedules in one DB borrow."""
    with pool.connection() as conn:
        row = query_one(
            conn,
            _AgentLiveRow,
            "SELECT a.birth_config, a.config_overlay, a.machine, a.harness, a.status, "
            "       spawned_at, "
            "       a.liveness_state, "
            + LIVENESS_PROBE_AT_SQL
            + ", mp.last_probe_at AS machine_probed_at "
            "FROM agents_meta a LEFT JOIN machine_probe mp ON mp.machine_name = a.machine "
            "WHERE a.id = %s",
            (agent_id,),
        )
        if row is None:
            raise HTTPException(status_code=404, detail=f"agent {agent_id} not found")
        schedule_rows = query_all(
            conn,
            _SchedulePlacementRow,
            sql.SQL("""
                SELECT schedules.id, schedules.name, schedules.enabled, schedules.status,
                       schedules.trigger_kind, schedules.cron_expr, schedules.interval_seconds,
                       schedules.run_at, schedules.next_launch_at, schedules.owner_agent_id,
                       schedules.created_by_agent_id, schedules.machine,
                       m.name IS NOT NULL AS machine_registered, m.paused_at, m.pause_reason,
                       m.stopped_at, m.maintenance_reason, mp.online, mp.consecutive_failures
                FROM schedules
                LEFT JOIN machines m ON m.name = schedules.machine
                LEFT JOIN machine_probe mp ON mp.machine_name = schedules.machine
                WHERE schedules.owner_agent_id = %s AND {active}
                ORDER BY CASE schedules.status
                             WHEN 'running' THEN 0
                             WHEN 'error' THEN 1
                             WHEN 'scheduled' THEN 2
                             WHEN 'stopped' THEN 3
                             ELSE 4
                         END,
                         schedules.next_launch_at ASC NULLS LAST,
                         schedules.id DESC
            """).format(active=ACTIVE_SCHEDULE_PREDICATE),
            (agent_id,),
        )
        schedules = [_project_inspector_schedule(srow) for srow in schedule_rows]
        overlay = _resolve_live_overlay(row)
        return InspectDbRows(
            machine=row.machine,
            harness=Harness(row.harness),
            status=AgentStatus(row.status),
            spawned_at=row.spawned_at,
            config_overlay=overlay,
            liveness_state=LivenessState(row.liveness_state),
            last_probe_at=row.last_probe_at,
            observation=observation(row.machine_probed_at),
            schedules=schedules,
        )
