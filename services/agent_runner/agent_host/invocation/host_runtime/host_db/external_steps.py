from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime

from pydantic import TypeAdapter

from base.agents.to_user.steps.model import (
    EMPTY_STEPS,
    AgentStep,
    AgentSteps,
    merge_step_timestamps,
)
from base.api_contracts.user_delivery import (
    MAX_AGENT_STEPS,
    AgentStepsSnapshot,
    StepItem,
    StepItemIn,
)
from base.host.boundary.untyped import object_of

from .outbox import append_sync_event

_STEP_LIST_ADAPTER: TypeAdapter[list[StepItem]] = TypeAdapter(list[StepItem])


def _table_exists(conn: sqlite3.Connection) -> bool:
    return (
        object_of(
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'external_agent_steps'"
            ).fetchone
        )
        is not None
    )


def parse_step_items_json(steps_json: str) -> tuple[AgentStep, ...]:
    items = _STEP_LIST_ADAPTER.validate_json(steps_json)
    return tuple(
        AgentStep(
            title=item.title,
            status=item.status,
            blocked_reason=item.blocked_reason,
            status_changed_at=item.status_changed_at,
        )
        for item in items
    )


def read_external_steps(conn: sqlite3.Connection, agent_uuid: str) -> AgentSteps:
    if not _table_exists(conn):
        return EMPTY_STEPS
    row = object_of(
        conn.execute(
            "SELECT steps_json, updated_at FROM external_agent_steps WHERE agent_uuid = ?",
            (agent_uuid,),
        ).fetchone
    )
    if row is None:
        return EMPTY_STEPS
    match row:
        case (str() as steps_json, str() as updated_at):
            return AgentSteps(
                steps=parse_step_items_json(steps_json),
                updated_at=datetime.fromisoformat(updated_at.replace("Z", "+00:00")),
            )
        case _:
            raise ValueError("Invalid persisted external_agent_steps row")


def write_external_steps(
    conn: sqlite3.Connection,
    *,
    agent_uuid: str,
    items: Sequence[StepItemIn],
    now: datetime,
    max_visible_items: int = 6,
) -> AgentStepsSnapshot:
    if now.utcoffset() is None:
        raise ValueError("write_external_steps requires a timezone-aware timestamp")
    if len(items) > MAX_AGENT_STEPS:
        raise ValueError(f"steps must contain at most {MAX_AGENT_STEPS} items")
    utc_now = now.astimezone(UTC)
    now_iso = utc_now.isoformat().replace("+00:00", "Z")
    previous = read_external_steps(conn, agent_uuid)
    merged = merge_step_timestamps(previous.steps, items, now=utc_now)
    snapshot = AgentSteps(steps=merged, updated_at=utc_now).to_snapshot(
        max_visible_items=max_visible_items
    )
    steps_json = json.dumps(
        [item.model_dump(mode="json") for item in snapshot.steps], separators=(",", ":")
    )
    _ = conn.execute(
        """
        INSERT INTO external_agent_steps (agent_uuid, steps_json, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(agent_uuid) DO UPDATE SET
            steps_json = excluded.steps_json,
            updated_at = excluded.updated_at
        """,
        (agent_uuid, steps_json, now_iso),
    )
    _ = append_sync_event(
        conn,
        kind="external_steps",
        entity_key=agent_uuid,
        payload={
            "agent_uuid": agent_uuid,
            "steps_json": steps_json,
            "updated_at": now_iso,
        },
        updated_at=now_iso,
        compact_entity=True,
    )
    return snapshot
