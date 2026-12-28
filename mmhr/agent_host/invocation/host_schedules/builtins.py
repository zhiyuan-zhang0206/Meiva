# meiva:note
# The release's built-in schedules, reconciled into this node's `host.db` at host start. A built-in
# is a node script schedule whose `script_ref` is `builtin:<name>`; its code is read from the
# release at each run. Reconciling creates a missing built-in disabled in the host's system zone,
# rewrites what the release owns of an existing one (description, trigger, timeout) and deletes
# one the release no longer ships, if the release created it, it is disabled and it never ran.
# A dropped built-in a user enabled, or one that ran, is kept with the reason in
# `last_error` (the engine refuses its fires) for the user to stop and delete. Whether a
# built-in runs stays the user's choice (`meiva schedules start`).
# meiva:link docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md
from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from .plan import ScheduleTrigger
from .store import (
    NewSchedule,
    ScheduleRow,
    delete_schedule,
    insert_schedule,
    read_schedules,
    recent_runs,
    resync_schedule,
    set_last_error,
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
    kept: tuple[str, ...] = ()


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
    rows = {
        row.script_ref: row
        for row in read_schedules(conn)
        if row.script_ref is not None and row.script_ref.startswith(BUILTIN_PREFIX)
    }
    wanted = {builtin_ref(builtin.name): builtin for builtin in builtins}
    deleted, kept = _settle_dropped(
        conn, [row for ref, row in rows.items() if ref not in wanted], now=now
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
        if row.last_error == _dropped_reason(row):
            set_last_error(conn, row.id, error=None, now=now)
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
    return BuiltinsReconciled(tuple(created), tuple(resynced), deleted, kept)


def _settle_dropped(
    conn: sqlite3.Connection, dropped: Sequence[ScheduleRow], *, now: datetime
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    deleted: list[str] = []
    kept: list[str] = []
    for row in dropped:
        if _unused(conn, row) and delete_schedule(conn, row.id, host=True):
            deleted.append(row.name)
            continue
        set_last_error(conn, row.id, error=_dropped_reason(row), now=now)
        kept.append(row.name)
    return tuple(deleted), tuple(kept)


# A dropped built-in is deleted only while nothing says a user relied on it: the release
# created it, it is disabled, and it never ran.
def _unused(conn: sqlite3.Connection, row: ScheduleRow) -> bool:
    return (
        row.created_by == _CREATED_BY
        and not row.enabled
        and row.last_fired_at is None
        and not recent_runs(conn, row.id, limit=1)
    )


def _dropped_reason(row: ScheduleRow) -> str:
    return (
        f"built-in {row.name!r} is no longer shipped by the running release; it was kept because "
        "it is enabled or has run: stop it and delete it (`meiva schedules delete`)"
    )
