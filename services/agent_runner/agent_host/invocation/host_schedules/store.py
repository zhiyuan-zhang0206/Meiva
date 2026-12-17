from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal

from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of, object_sequence

from .plan import RunState, ScheduleTrigger

# meiva:note
# The HostScheduleEngine tables (docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md).
# One `schedules` shape lives in two databases: an AgentSchedule in its owner's `agent.db`
# (message only) and a NodeSchedule in `host.db` (message or script). Script runs exist only in
# `host.db`. Every statement is `IF NOT EXISTS`, so installing is idempotent and `agent.db` needs
# no version marker. The host is the only writer of both.
# meiva:link docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md
_SCHEDULES: Final = """
    CREATE TABLE IF NOT EXISTS schedules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        description TEXT,
        trigger_kind TEXT NOT NULL CHECK (trigger_kind IN ('at', 'cron', 'every')),
        run_at TEXT,
        cron_expr TEXT,
        interval_seconds INTEGER CHECK (interval_seconds IS NULL OR interval_seconds >= 30),
        timezone TEXT NOT NULL CHECK (length(timezone) > 0),
        action TEXT NOT NULL CHECK (action IN ('message', 'script')),
        target_agent_uuid TEXT,
        message TEXT,
        script_ref TEXT,
        script_text TEXT,
        created_by TEXT,
        timeout_seconds INTEGER NOT NULL CHECK (timeout_seconds > 0),
        enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
        next_fire_at TEXT,
        last_fired_at TEXT,
        last_error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        CHECK ((trigger_kind = 'at') = (run_at IS NOT NULL)),
        CHECK ((trigger_kind = 'cron') = (cron_expr IS NOT NULL)),
        CHECK ((trigger_kind = 'every') = (interval_seconds IS NOT NULL)),
        CHECK ((action = 'message') = (message IS NOT NULL AND target_agent_uuid IS NOT NULL)),
        CHECK ((action = 'script') = (script_ref IS NOT NULL OR script_text IS NOT NULL)),
        CHECK (script_ref IS NULL OR (script_text IS NULL AND script_ref LIKE 'builtin:%')),
        CHECK (enabled = (next_fire_at IS NOT NULL))
    ) STRICT
"""

_SCHEDULE_RUNS: Final = """
    CREATE TABLE IF NOT EXISTS schedule_runs (
        schedule_id INTEGER NOT NULL,
        nominal_fire_at TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('running', 'succeeded', 'failed', 'interrupted')),
        pgid INTEGER NOT NULL CHECK (pgid > 1),
        started_at TEXT NOT NULL,
        finished_at TEXT,
        error TEXT,
        CHECK ((state = 'running') = (finished_at IS NULL)),
        PRIMARY KEY (schedule_id, nominal_fire_at)
    ) STRICT, WITHOUT ROWID
"""

# The runs kept per schedule; older ones are pruned when a run starts.
RUNS_KEPT: Final[int] = 50

type Action = Literal["message", "script"]

_COLUMNS: Final = (
    "id, name, description, trigger_kind, run_at, cron_expr, interval_seconds, timezone, action, "
    "target_agent_uuid, message, script_ref, script_text, created_by, "
    "timeout_seconds, enabled, next_fire_at, last_fired_at, last_error, created_at, updated_at"
)


def install_schedule_schema(conn: sqlite3.Connection) -> None:
    _ = conn.execute(_SCHEDULES)


def install_node_schedule_schema(conn: sqlite3.Connection) -> None:
    _ = conn.execute(_SCHEDULES)
    _ = conn.execute(_SCHEDULE_RUNS)


def has_schedule_table(conn: sqlite3.Connection) -> bool:
    row = object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'schedules'"
        ).fetchone
    )
    return row is not None


def format_instant(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError(f"stored instant has no offset: {value!r}")
    return parsed.astimezone(UTC)


# meiva:note
# A schedule as stored. A script schedule runs either release code (`script_ref`,
# `builtin:<name>`) or its own `script_text` (an imported or operator-created script).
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
    nominal_fire_at: datetime
    state: RunState
    pgid: int
    started_at: datetime
    finished_at: datetime | None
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


# meiva:note
# One fetched row as its column values; anything but a tuple is a fault of the query.
_ROW: Final = TypeAdapter(tuple[object, ...])


def row_values(row: object) -> tuple[object, ...]:
    return _ROW.validate_python(row, strict=True)


def _rows(cursor: sqlite3.Cursor) -> tuple[ScheduleRow, ...]:
    return tuple(_row(row_values(row)) for row in object_sequence(cursor.fetchall()))


def read_schedules(conn: sqlite3.Connection) -> tuple[ScheduleRow, ...]:
    if not has_schedule_table(conn):
        return ()
    return _rows(conn.execute(f"SELECT {_COLUMNS} FROM schedules ORDER BY id"))  # noqa: S608


def read_schedule(conn: sqlite3.Connection, schedule_id: int) -> ScheduleRow | None:
    if not has_schedule_table(conn):
        return None
    rows = _rows(
        conn.execute(f"SELECT {_COLUMNS} FROM schedules WHERE id = ?", (schedule_id,))  # noqa: S608
    )
    return rows[0] if rows else None


# The earliest armed fire in this database, or None.
def next_due(conn: sqlite3.Connection) -> datetime | None:
    if not has_schedule_table(conn):
        return None
    row = object_of(
        conn.execute("SELECT min(next_fire_at) FROM schedules WHERE enabled = 1").fetchone
    )
    return None if row is None else _instant(row_values(row)[0])


def due_schedules(conn: sqlite3.Connection, now: datetime) -> tuple[ScheduleRow, ...]:
    if not has_schedule_table(conn):
        return ()
    return _rows(
        conn.execute(
            f"SELECT {_COLUMNS} FROM schedules WHERE enabled = 1 AND next_fire_at <= ? "  # noqa: S608
            "ORDER BY next_fire_at, id",
            (format_instant(now),),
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
# schedule (an `at` that fired). `error` replaces `last_error`; None clears it.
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
    conn: sqlite3.Connection, schedule_id: int, *, error: str, now: datetime
) -> None:
    _ = conn.execute(
        "UPDATE schedules SET last_error = ?, updated_at = ? WHERE id = ?",
        (error, format_instant(now), schedule_id),
    )


def set_schedule_enabled(
    conn: sqlite3.Connection, schedule_id: int, *, next_fire_at: datetime | None, now: datetime
) -> None:
    _ = conn.execute(
        "UPDATE schedules SET enabled = ?, next_fire_at = ?, updated_at = ? WHERE id = ?",
        (
            int(next_fire_at is not None),
            None if next_fire_at is None else format_instant(next_fire_at),
            format_instant(now),
            schedule_id,
        ),
    )


# meiva:note
# Rewrite what a release owns of a built-in: its description, trigger and timeout. Enabled state
# stays the operator's; `next_fire_at` is recomputed by the caller for an enabled row.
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


def delete_schedule(conn: sqlite3.Connection, schedule_id: int) -> bool:
    deleted = conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,)).rowcount > 0
    if deleted and _has_runs_table(conn):
        _ = conn.execute("DELETE FROM schedule_runs WHERE schedule_id = ?", (schedule_id,))
    return deleted


def _has_runs_table(conn: sqlite3.Connection) -> bool:
    row = object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'schedule_runs'"
        ).fetchone
    )
    return row is not None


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


def start_run(
    conn: sqlite3.Connection, schedule_id: int, nominal: datetime, *, pgid: int, now: datetime
) -> None:
    _ = conn.execute(
        "INSERT INTO schedule_runs (schedule_id, nominal_fire_at, state, pgid, started_at) "
        "VALUES (?, ?, 'running', ?, ?)",
        (schedule_id, format_instant(nominal), pgid, format_instant(now)),
    )
    _ = conn.execute(
        "DELETE FROM schedule_runs WHERE schedule_id = ? AND state != 'running' AND "
        "nominal_fire_at NOT IN (SELECT nominal_fire_at FROM schedule_runs WHERE schedule_id = ? "
        "ORDER BY nominal_fire_at DESC LIMIT ?)",
        (schedule_id, schedule_id, RUNS_KEPT),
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
    if not _has_runs_table(conn):
        return ()
    rows = conn.execute(
        f"SELECT {_RUN_COLUMNS} FROM schedule_runs WHERE state = 'running'"  # noqa: S608
    ).fetchall()
    return tuple(_run(row_values(row)) for row in object_sequence(rows))


def recent_runs(conn: sqlite3.Connection, schedule_id: int, *, limit: int) -> tuple[RunRow, ...]:
    if not _has_runs_table(conn):
        return ()
    rows = conn.execute(
        f"SELECT {_RUN_COLUMNS} FROM schedule_runs WHERE schedule_id = ? "  # noqa: S608
        "ORDER BY nominal_fire_at DESC LIMIT ?",
        (schedule_id, limit),
    ).fetchall()
    return tuple(_run(row_values(row)) for row in object_sequence(rows))
