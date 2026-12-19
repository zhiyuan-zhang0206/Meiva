from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Final

from pydantic import TypeAdapter

from base.api_contracts.user_delivery import (
    MAX_AGENT_STEPS,
    AgentStepsSnapshot,
    StepItem,
    StepItemIn,
    parse_step_goal,
)
from base.host.boundary.untyped import object_of

from .model import EMPTY_STEPS, AgentStep, AgentSteps, merge_step_timestamps

_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS host_agent_steps (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    goal TEXT NOT NULL,
    steps_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT
"""
_STEP_LIST_ADAPTER: TypeAdapter[list[StepItem]] = TypeAdapter(list[StepItem])


def _table_exists(conn: sqlite3.Connection) -> bool:
    return (
        object_of(
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_agent_steps'"
            ).fetchone
        )
        is not None
    )


def _parse_steps(steps_json: str) -> tuple[AgentStep, ...]:
    items = _STEP_LIST_ADAPTER.validate_json(steps_json)
    return tuple(
        AgentStep(
            title=item.title,
            status=item.status,
            status_changed_at=item.status_changed_at,
        )
        for item in items
    )


def read_agent_steps(conn: sqlite3.Connection) -> AgentSteps:
    if not _table_exists(conn):
        return EMPTY_STEPS
    row = object_of(
        conn.execute(
            "SELECT goal, steps_json, updated_at FROM host_agent_steps WHERE id = 1"
        ).fetchone
    )
    if row is None:
        return EMPTY_STEPS
    match row:
        case (str() as goal, str() as steps_json, str() as updated_at):
            steps = _parse_steps(steps_json)
            if not steps:
                raise ValueError("Invalid persisted host_agent_steps row")
            return AgentSteps(
                goal=parse_step_goal(goal),
                steps=steps,
                updated_at=datetime.fromisoformat(updated_at),
            )
        case _:
            raise ValueError("Invalid persisted host_agent_steps row")


def write_agent_steps(
    conn: sqlite3.Connection,
    items: Sequence[StepItemIn],
    *,
    goal: str | None = None,
    now: datetime,
    max_visible_items: int = 6,
) -> AgentStepsSnapshot:
    if now.utcoffset() is None:
        raise ValueError("write_agent_steps requires a timezone-aware timestamp")
    if len(items) > MAX_AGENT_STEPS:
        raise ValueError(f"steps must contain at most {MAX_AGENT_STEPS} items")
    utc_now = now.astimezone(UTC)
    _ = conn.execute(_SCHEMA)
    if not items:
        if goal is not None:
            raise ValueError("clearing steps takes no goal")
        _ = conn.execute("DELETE FROM host_agent_steps WHERE id = 1")
        return EMPTY_STEPS.to_snapshot(max_visible_items=max_visible_items)
    if goal is None:
        raise ValueError("steps require a non-empty goal; pass goal with the steps")
    normalized_goal = parse_step_goal(goal)
    previous = read_agent_steps(conn)
    merged = merge_step_timestamps(previous.steps, items, now=utc_now)
    snapshot = AgentSteps(goal=normalized_goal, steps=merged, updated_at=utc_now).to_snapshot(
        max_visible_items=max_visible_items
    )
    steps_json = json.dumps([item.model_dump(mode="json") for item in snapshot.steps])
    _ = conn.execute(
        "INSERT INTO host_agent_steps (id, goal, steps_json, updated_at) "
        "VALUES (1, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET goal = excluded.goal, "
        "steps_json = excluded.steps_json, updated_at = excluded.updated_at",
        (normalized_goal, steps_json, utc_now.isoformat()),
    )
    return snapshot
