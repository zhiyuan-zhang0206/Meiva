# meiva:note
# The release's built-in schedules, reconciled into this node's `host.db` at host start. A built-in
# is a node script schedule whose `script_ref` is `builtin:<name>`; its code is read from the
# release at each run. Reconciling creates a missing built-in disabled in the host's system zone,
# rewrites what the release owns of an existing one (description, trigger, timeout) and deletes
# one the release no longer ships. Whether it runs stays the operator's choice
# (`meiva schedules start`).
# meiva:link docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md
from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from .plan import ScheduleTrigger
from .store import (
    NewSchedule,
    delete_schedule,
    insert_schedule,
    install_node_schedule_schema,
    read_schedules,
    resync_schedule,
)
from .triggers import first_fire, validate_trigger

__all__ = ["BUILTIN_PREFIX", "Builtin", "BuiltinsReconciled", "builtin_ref", "reconcile_builtins"]

BUILTIN_PREFIX = "builtin:"
_CREATED_BY = "release"


def builtin_ref(name: str) -> str:
    return BUILTIN_PREFIX + name


# A built-in as the release declares it. Its trigger has no zone of its own: each host reads it
# in the zone the row was created in.
@dataclass(frozen=True, slots=True)
class Builtin:
    name: str
    description: str
    trigger_kind: str
    cron_expr: str | None
    interval_seconds: int | None
    timeout_seconds: int


@dataclass(frozen=True, slots=True)
class BuiltinsReconciled:
    created: tuple[str, ...]
    resynced: tuple[str, ...]
    deleted: tuple[str, ...]


def _trigger(builtin: Builtin, timezone: str) -> ScheduleTrigger:
    trigger = ScheduleTrigger.model_validate(
        {
            "kind": builtin.trigger_kind,
            "timezone": timezone,
            "cron_expr": builtin.cron_expr,
            "interval_seconds": builtin.interval_seconds,
        }
    )
    validate_trigger(trigger)
    return trigger


def reconcile_builtins(
    conn: sqlite3.Connection, builtins: Sequence[Builtin], *, timezone: str, now: datetime
) -> BuiltinsReconciled:
    """Make `host.db`'s built-in rows match the release, in the caller's write transaction.

    `timezone` is the host's system zone, used for a built-in created now.
    """
    install_node_schedule_schema(conn)
    rows = {row.script_ref: row for row in read_schedules(conn) if row.script_ref is not None}
    wanted = {builtin_ref(builtin.name): builtin for builtin in builtins}
    deleted = tuple(
        row.name for ref, row in rows.items() if ref not in wanted and delete_schedule(conn, row.id)
    )
    created: list[str] = []
    resynced: list[str] = []
    for ref, builtin in wanted.items():
        row = rows.get(ref)
        if row is None:
            new = NewSchedule(
                name=builtin.name,
                description=builtin.description,
                trigger=_trigger(builtin, timezone),
                action="script",
                timeout_seconds=builtin.timeout_seconds,
                next_fire_at=None,
                created_by=_CREATED_BY,
                script_ref=ref,
            )
            _ = insert_schedule(conn, new, now=now)
            created.append(builtin.name)
            continue
        trigger = _trigger(builtin, row.trigger.timezone)
        if (row.description, row.trigger, row.timeout_seconds) == (
            builtin.description,
            trigger,
            builtin.timeout_seconds,
        ):
            continue
        upcoming = row.next_fire_at
        if row.enabled and trigger != row.trigger:
            upcoming = first_fire(trigger, now=now)
        resync_schedule(
            conn,
            row.id,
            description=builtin.description,
            trigger=trigger,
            timeout_seconds=builtin.timeout_seconds,
            next_fire_at=upcoming,
            now=now,
        )
        resynced.append(builtin.name)
    return BuiltinsReconciled(tuple(created), tuple(resynced), deleted)
