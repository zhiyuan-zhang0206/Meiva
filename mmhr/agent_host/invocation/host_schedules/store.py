from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal

from pydantic import AwareDatetime, TypeAdapter

from base.host.boundary.untyped import object_of, object_sequence

from .plan import RunState, ScheduleTrigger

# meiva:note
# The HostScheduleEngine tables (docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md).
# One `schedules` shape lives in two databases: an AgentSchedule in its owner's `agent.db`
# and a NodeSchedule in `host.db`. The script runs of the node's schedules are rows of `host.db`,
# where `state/host.db`'s schema owner creates it; those of an agent's are a file in the
# schedule's directory (`run_files.py`). The host is the only writer of both databases.
# meiva:link docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md

# The runs kept per schedule; older ones are pruned when a run starts.
RUNS_KEPT: Final[int] = 50

type Action = Literal["message", "script"]

_COLUMNS: Final = (
    "id, name, description, trigger_kind, run_at, cron_expr, interval_seconds, timezone, action, "
    "target_agent_uuid, message, script_ref, script_text, created_by, "
    "timeout_seconds, enabled, next_fire_at, last_fired_at, last_error, created_at, updated_at"
)


# meiva:note
# Stored instants are text, and one on a full second has no fraction, so `10:00:00Z` sorts after
# `10:00:00.5Z`. SQL compares and orders them without the `Z`.
_BY_NEXT_FIRE: Final = "rtrim(next_fire_at, 'Z')"
_BY_NOMINAL: Final = "rtrim(nominal_fire_at, 'Z')"


def format_instant(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError(f"stored instant has no offset: {value!r}")
    return parsed.astimezone(UTC)


# meiva:note
# A schedule as stored. A script schedule runs either release code (`script_ref`,
# `builtin:<name>`) or its own `script_text` (an imported or user-created script).
@dataclass(frozen=True, slots=True)
class ScheduleRow:
    id: int
    name: str
    description: str | None
    trigger: ScheduleTrigger
    action: Action
    target_agent_uuid: str | None
    message: str | None
    script_ref: str | None
    script_text: str | None
    created_by: str | None
    timeout_seconds: int
    enabled: bool
    next_fire_at: datetime | None
    last_fired_at: datetime | None
    last_error: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class NewSchedule:
    name: str
    description: str | None
    trigger: ScheduleTrigger
    action: Action
    timeout_seconds: int
    next_fire_at: datetime | None
    created_by: str | None
    target_agent_uuid: str | None = None
    message: str | None = None
    script_ref: str | None = None
    script_text: str | None = None
    last_error: str | None = None


@dataclass(frozen=True, slots=True)
class RunRow:
    schedule_id: int
    nominal_fire_at: AwareDatetime
    state: RunState
    pgid: int
    started_at: AwareDatetime
    finished_at: AwareDatetime | None
    error: str | None


def _text(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"expected TEXT, got {type(value).__name__}")
    return value


def _int(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"expected INTEGER, got {type(value).__name__}")
    return value


def _required(value: object) -> str:
    text = _text(value)
    if text is None:
        raise TypeError("expected non-null TEXT")
    return text


def _instant(value: object) -> datetime | None:
    text = _text(value)
    return None if text is None else parse_instant(text)


def _row(values: Sequence[object]) -> ScheduleRow:
    interval = values[6]
    trigger_kind = _required(values[3])
    if trigger_kind not in ("at", "cron", "every"):
        raise ValueError(f"unknown trigger kind: {trigger_kind!r}")
    action = _required(values[8])
    if action not in ("message", "script"):
        raise ValueError(f"unknown schedule action: {action!r}")
    return ScheduleRow(
        id=_int(values[0]),
        name=_required(values[1]),
        description=_text(values[2]),
        trigger=ScheduleTrigger(
            kind=trigger_kind,
            timezone=_required(values[7]),
            run_at=_instant(values[4]),
            cron_expr=_text(values[5]),
            interval_seconds=None if interval is None else _int(interval),
        ),
        action=action,
        target_agent_uuid=_text(values[9]),
        message=_text(values[10]),
        script_ref=_text(values[11]),
        script_text=_text(values[12]),
        created_by=_text(values[13]),
        timeout_seconds=_int(values[14]),
        enabled=bool(_int(values[15])),
        next_fire_at=_instant(values[16]),
        last_fired_at=_instant(values[17]),
        last_error=_text(values[18]),
        created_at=parse_instant(_required(values[19])),
        updated_at=parse_instant(_required(values[20])),
    )


def creator_uuid_of(row: ScheduleRow) -> str | None:
    """The UUID of the Agent or `/mcp` caller that created the schedule; else None."""
    kind, _, uuid = (row.created_by or "").partition(":")
    return uuid if kind in {"agent", "external"} and uuid else None


# meiva:note
# One fetched row as its column values; anything but a tuple is a fault of the query.
_ROW: Final = TypeAdapter(tuple[object, ...])


def row_values(row: object) -> tuple[object, ...]:
    return _ROW.validate_python(row, strict=True)


def _rows(cursor: sqlite3.Cursor) -> tuple[ScheduleRow, ...]:
    return tuple(_row(row_values(row)) for row in object_sequence(cursor.fetchall()))


def read_schedules(conn: sqlite3.Connection) -> tuple[ScheduleRow, ...]:
    return _rows(conn.execute(f"SELECT {_COLUMNS} FROM schedules ORDER BY id"))  # noqa: S608


def read_schedule(conn: sqlite3.Connection, schedule_id: int) -> ScheduleRow | None:
    rows = _rows(
        conn.execute(f"SELECT {_COLUMNS} FROM schedules WHERE id = ?", (schedule_id,))  # noqa: S608
    )
    return rows[0] if rows else None


# The earliest armed fire in this database, or None.
def next_due(conn: sqlite3.Connection) -> datetime | None:
    row = object_of(
        conn.execute(
            "SELECT next_fire_at FROM schedules WHERE enabled = 1 "  # noqa: S608
            f"ORDER BY {_BY_NEXT_FIRE} LIMIT 1"
        ).fetchone
    )
    return None if row is None else _instant(row_values(row)[0])


def due_schedules(conn: sqlite3.Connection, now: datetime) -> tuple[ScheduleRow, ...]:
    return _rows(
        conn.execute(
            f"SELECT {_COLUMNS} FROM schedules WHERE enabled = 1 "  # noqa: S608
            f"AND {_BY_NEXT_FIRE} <= rtrim(?, 'Z') ORDER BY {_BY_NEXT_FIRE}, id",
            (format_instant(now),),
        )
    )


# meiva:note
# The one-shots that ended in a failure since `since`. A one-shot is stopped with a `last_error`
# only by its own failure: stopping one by hand while it is being tried clears the error.
def failed_one_shots(conn: sqlite3.Connection, since: datetime) -> tuple[ScheduleRow, ...]:
    return _rows(
        conn.execute(
            f"SELECT {_COLUMNS} FROM schedules WHERE trigger_kind = 'at' AND enabled = 0 "  # noqa: S608
            "AND last_error IS NOT NULL AND updated_at >= ? ORDER BY id",
            (format_instant(since),),
        )
    )


def insert_schedule(
    conn: sqlite3.Connection,
    new: NewSchedule,
    *,
    now: datetime,
    schedule_id: int | None = None,
    created_at: datetime | None = None,
) -> int:
    trigger = new.trigger
    stamp = format_instant(now)
    cursor = conn.execute(
        "INSERT INTO schedules (id, name, description, trigger_kind, run_at, cron_expr, "
        "interval_seconds, timezone, action, target_agent_uuid, message, script_ref, script_text, "
        "created_by, timeout_seconds, enabled, next_fire_at, last_error, "
        "created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            schedule_id,
            new.name,
            new.description,
            trigger.kind,
            None if trigger.run_at is None else format_instant(trigger.run_at),
            trigger.cron_expr,
            trigger.interval_seconds,
            trigger.timezone,
            new.action,
            new.target_agent_uuid,
            new.message,
            new.script_ref,
            new.script_text,
            new.created_by,
            new.timeout_seconds,
            int(new.next_fire_at is not None),
            None if new.next_fire_at is None else format_instant(new.next_fire_at),
            new.last_error,
            stamp if created_at is None else format_instant(created_at),
            stamp,
        ),
    )
    if cursor.lastrowid is None:
        raise RuntimeError("schedule insert returned no id")
    return cursor.lastrowid


# meiva:note
# After a slot was handled (fired, refused or skipped): the next fire, or None to stop the
# schedule (an `at` that fired or was given up). An `at` that is tried again keeps `run_at`. `error` replaces `last_error`; None clears it.
def advance_schedule(
    conn: sqlite3.Connection,
    schedule_id: int,
    *,
    next_fire_at: datetime | None,
    fired_at: datetime | None,
    error: str | None,
    now: datetime,
) -> None:
    _ = conn.execute(
        "UPDATE schedules SET enabled = ?, next_fire_at = ?, "
        "last_fired_at = coalesce(?, last_fired_at), last_error = ?, updated_at = ? WHERE id = ?",
        (
            int(next_fire_at is not None),
            None if next_fire_at is None else format_instant(next_fire_at),
            None if fired_at is None else format_instant(fired_at),
            error,
            format_instant(now),
            schedule_id,
        ),
    )


def set_last_error(
    conn: sqlite3.Connection, schedule_id: int, *, error: str | None, now: datetime
) -> None:
    _ = conn.execute(
        "UPDATE schedules SET last_error = ?, updated_at = ? WHERE id = ?",
        (error, format_instant(now), schedule_id),
    )


# `run_at`, when given, is the new instant of an `at` schedule.
def set_schedule_enabled(
    conn: sqlite3.Connection,
    schedule_id: int,
    *,
    next_fire_at: datetime | None,
    now: datetime,
    run_at: datetime | None = None,
    clear_error: bool = False,
) -> None:
    _ = conn.execute(
        "UPDATE schedules SET enabled = ?, next_fire_at = ?, run_at = coalesce(?, run_at), "
        "last_error = iif(?, NULL, last_error), updated_at = ? WHERE id = ?",
        (
            int(next_fire_at is not None),
            None if next_fire_at is None else format_instant(next_fire_at),
            None if run_at is None else format_instant(run_at),
            int(clear_error),
            format_instant(now),
            schedule_id,
        ),
    )


# meiva:note
# Rewrite what a release owns of a built-in: its description, trigger and timeout. Enabled state
# stays the user's; `next_fire_at` is recomputed by the caller for an enabled row.
def resync_schedule(
    conn: sqlite3.Connection,
    schedule_id: int,
    *,
    description: str | None,
    trigger: ScheduleTrigger,
    timeout_seconds: int,
    next_fire_at: datetime | None,
    now: datetime,
) -> None:
    _ = conn.execute(
        "UPDATE schedules SET description = ?, trigger_kind = ?, run_at = ?, cron_expr = ?, "
        "interval_seconds = ?, timezone = ?, timeout_seconds = ?, next_fire_at = ?, "
        "updated_at = ? WHERE id = ?",
        (
            description,
            trigger.kind,
            None if trigger.run_at is None else format_instant(trigger.run_at),
            trigger.cron_expr,
            trigger.interval_seconds,
            trigger.timezone,
            timeout_seconds,
            None if next_fire_at is None else format_instant(next_fire_at),
            format_instant(now),
            schedule_id,
        ),
    )


def delete_schedule(conn: sqlite3.Connection, schedule_id: int, *, host: bool) -> bool:
    deleted = conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,)).rowcount > 0
    if deleted and host:
        _ = conn.execute("DELETE FROM schedule_runs WHERE schedule_id = ?", (schedule_id,))
    return deleted


_RUN_COLUMNS: Final = "schedule_id, nominal_fire_at, state, pgid, started_at, finished_at, error"


def _run(values: Sequence[object]) -> RunRow:
    return RunRow(
        schedule_id=_int(values[0]),
        nominal_fire_at=parse_instant(_required(values[1])),
        state=RunState(_required(values[2])),
        pgid=_int(values[3]),
        started_at=parse_instant(_required(values[4])),
        finished_at=_instant(values[5]),
        error=_text(values[6]),
    )


# meiva:note
# Older runs than the kept ones are dropped, but never the last success: it names the outage that
# lasts since then (`failure_notices.outage_of`).
def start_run(
    conn: sqlite3.Connection, schedule_id: int, nominal: datetime, *, pgid: int, now: datetime
) -> None:
    _ = conn.execute(
        "INSERT INTO schedule_runs (schedule_id, nominal_fire_at, state, pgid, started_at) "
        "VALUES (?, ?, 'running', ?, ?)",
        (schedule_id, format_instant(nominal), pgid, format_instant(now)),
    )
    _ = conn.execute(
        "DELETE FROM schedule_runs WHERE schedule_id = ?1 AND state != 'running' AND "  # noqa: S608
        "nominal_fire_at NOT IN (SELECT nominal_fire_at FROM schedule_runs WHERE schedule_id = ?1 "
        "ORDER BY nominal_fire_at IS (SELECT nominal_fire_at FROM schedule_runs "
        f"WHERE schedule_id = ?1 AND state = 'succeeded' ORDER BY {_BY_NOMINAL} DESC LIMIT 1) DESC, "
        f"{_BY_NOMINAL} DESC LIMIT ?2)",
        (schedule_id, RUNS_KEPT),
    )


def set_run_process(
    conn: sqlite3.Connection, schedule_id: int, nominal: datetime, *, pgid: int
) -> None:
    _ = conn.execute(
        "UPDATE schedule_runs SET pgid = ? WHERE schedule_id = ? AND nominal_fire_at = ?",
        (pgid, schedule_id, format_instant(nominal)),
    )


def delete_run(conn: sqlite3.Connection, schedule_id: int, nominal: datetime) -> None:
    _ = conn.execute(
        "DELETE FROM schedule_runs WHERE schedule_id = ? AND nominal_fire_at = ?",
        (schedule_id, format_instant(nominal)),
    )


def finish_run(
    conn: sqlite3.Connection,
    schedule_id: int,
    nominal: datetime,
    *,
    state: RunState,
    error: str | None,
    now: datetime,
) -> None:
    if state is RunState.RUNNING:
        raise ValueError("a finished run cannot be running")
    _ = conn.execute(
        "UPDATE schedule_runs SET state = ?, finished_at = ?, error = ? "
        "WHERE schedule_id = ? AND nominal_fire_at = ? AND state = 'running'",
        (state.value, format_instant(now), error, schedule_id, format_instant(nominal)),
    )


def running_runs(conn: sqlite3.Connection) -> tuple[RunRow, ...]:
    rows = conn.execute(
        f"SELECT {_RUN_COLUMNS} FROM schedule_runs WHERE state = 'running'"  # noqa: S608
    ).fetchall()
    return tuple(_run(row_values(row)) for row in object_sequence(rows))


def run_states(conn: sqlite3.Connection) -> tuple[tuple[object, ...], ...]:
    """Which runs are kept and how each stands: differs when one starts or ends."""
    rows = conn.execute(
        "SELECT schedule_id, nominal_fire_at, state FROM schedule_runs "
        "ORDER BY schedule_id, nominal_fire_at"
    ).fetchall()
    return tuple(row_values(row) for row in object_sequence(rows))


def recent_runs(conn: sqlite3.Connection, schedule_id: int, *, limit: int) -> tuple[RunRow, ...]:
    rows = conn.execute(
        f"SELECT {_RUN_COLUMNS} FROM schedule_runs WHERE schedule_id = ? "  # noqa: S608
        f"ORDER BY {_BY_NOMINAL} DESC LIMIT ?",
        (schedule_id, limit),
    ).fetchall()
    return tuple(_run(row_values(row)) for row in object_sequence(rows))
