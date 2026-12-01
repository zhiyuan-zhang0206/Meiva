"""Fresh database projections for the agent inspector endpoint."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import NamedTuple

from fastapi import HTTPException
from psycopg import sql
from psycopg_pool import ConnectionPool

from base.agents.observation.evidence import AgentObservation, observation
from base.agents.observation.roster import ACTIVE_SCHEDULE_PREDICATE
from base.api_contracts.agent_contract import AgentStatus, Harness, LivenessState
from base.db.rows import query_all, query_one
from base.host.boundary.json_values import is_object_dict
from gateway.inspect.schemas import InspectorScheduleInfo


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


def db_rows_blocking(pool: ConnectionPool, agent_id: int) -> InspectDbRows:
    """Read the current agent state and its schedules in one DB borrow."""
    with pool.connection() as conn:
        row = query_one(
            conn,
            _AgentLiveRow,
            "SELECT birth_config, config_overlay, machine, harness, status, "
            "       spawned_at, "
            "       liveness_state, last_probe_at, "
            "       (SELECT mp.last_probe_at FROM machine_probe mp "
            "        WHERE mp.machine_name = agents_meta.machine) AS machine_probed_at "
            "FROM agents_meta WHERE id = %s",
            (agent_id,),
        )
        if row is None:
            raise HTTPException(status_code=404, detail=f"agent {agent_id} not found")
        schedules = query_all(
            conn,
            InspectorScheduleInfo,
            sql.SQL("""
                SELECT id, name, enabled, status, trigger_kind, cron_expr, interval_seconds,
                       run_at, next_launch_at, owner_agent_id, created_by_agent_id, machine
                FROM schedules
                WHERE owner_agent_id = %s AND {active}
                ORDER BY CASE status
                             WHEN 'running' THEN 0
                             WHEN 'error' THEN 1
                             WHEN 'scheduled' THEN 2
                             WHEN 'stopped' THEN 3
                             ELSE 4
                         END,
                         next_launch_at ASC NULLS LAST,
                         id DESC
            """).format(active=ACTIVE_SCHEDULE_PREDICATE),
            (agent_id,),
        )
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
