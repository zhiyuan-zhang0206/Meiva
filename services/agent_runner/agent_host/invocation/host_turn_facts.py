# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-local.md
"""Facts kept beside a host turn's journal row, in tables of their own keyed by its inbox id.

- The turn's stage times (`host_turn_timing`): claim, first and last output, settlement.
- The operator-facing detail of a failed turn (`host_turn_failure_details`). `failure_reason` is a
  closed vocabulary the journal's CHECK constraint and the web view branch on. The detail is free
  text that says what to fix (for example which model credential is missing), so it never widens
  that vocabulary.
- What the host saw end a turn that did not complete (`host_turn_failure_causes`): a provider
  error its adapter recognised, or its own stop. The failure class is derived from it and the
  journal at read time (`turn_failure_class`), never stored.
"""

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from sqlite3 import Connection

from base.db.sqlite.agent_migration import migrate_agent_db
from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailureCause,
    HostTurnRecord,
)

_TIMING_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_turn_timing (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_turns(inbox_id),
    started_at TEXT NOT NULL,
    ended_at TEXT,
    first_output_at TEXT,
    last_output_at TEXT
) STRICT
"""
# meiva:note
# Columns a timing table created before they existed gains in place. A row that predates them
# keeps NULL there, which reads as "unknown", never as a guessed time; an older release ignores
# the columns, so a rollback needs no migration.
_TIMING_ADDED_COLUMNS = ("first_output_at", "last_output_at")


def _table_exists(conn: Connection, name: str) -> bool:
    query = "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?"
    return conn.execute(query, (name,)).fetchone() is not None


def _has_column(conn: Connection, table: str, column: str) -> bool:
    query = "SELECT 1 FROM pragma_table_info(?) WHERE name = ?"
    return conn.execute(query, (table, column)).fetchone() is not None


def _ensure_timing_schema(conn: Connection) -> None:
    _ = conn.execute(_TIMING_SCHEMA)
    for column in _TIMING_ADDED_COLUMNS:
        if not _has_column(conn, "host_turn_timing", column):
            _ = conn.execute(f"ALTER TABLE host_turn_timing ADD COLUMN {column} TEXT")


def start_turn_timing(conn: Connection, inbox_id: int, now: datetime) -> None:
    _ = migrate_agent_db(conn)
    _ensure_timing_schema(conn)
    _ = conn.execute(
        "INSERT INTO host_turn_timing (inbox_id, started_at) VALUES (?, ?)",
        (inbox_id, now.astimezone(UTC).isoformat()),
    )


def end_turn_timing(conn: Connection, inbox_id: int, now: datetime) -> None:
    if _table_exists(conn, "host_turn_timing"):
        _ = conn.execute(
            "UPDATE host_turn_timing SET ended_at = ? WHERE inbox_id = ? AND started_at <= ?",
            (now.astimezone(UTC).isoformat(), inbox_id, now.astimezone(UTC).isoformat()),
        )


# meiva:note
# Turn output is what the host projects for a running turn: a work item that changed, or the
# reply's publication. The first write sets `first_output_at` once and every write moves
# `last_output_at`, by the host clock and in the transaction that projects the output, so claim
# wait, time to first output and time without progress read straight from the journal. A turn
# without a timing row (claimed before timing existed) records nothing.
def record_turn_output(conn: Connection, inbox_id: int, now: datetime) -> None:
    if not conn.in_transaction or now.utcoffset() is None:
        raise ValueError("turn output time requires the turn transaction and an aware clock")
    if not _table_exists(conn, "host_turn_timing"):
        return
    _ensure_timing_schema(conn)
    _ = conn.execute(
        "UPDATE host_turn_timing SET first_output_at = COALESCE(first_output_at, ?), "
        "last_output_at = ? WHERE inbox_id = ?",
        (now.astimezone(UTC).isoformat(), now.astimezone(UTC).isoformat(), inbox_id),
    )


def read_turn_timings(
    conn: Connection, inbox_ids: Sequence[int]
) -> dict[int, tuple[str, str | None]]:
    if not inbox_ids or not _table_exists(conn, "host_turn_timing"):
        return {}
    rows = object_sequence(
        conn.execute(
            """
        SELECT inbox_id, started_at, ended_at FROM host_turn_timing
        WHERE inbox_id IN (SELECT value FROM json_each(?))
        """,
            (json.dumps(tuple(inbox_ids)),),
        ).fetchall()
    )
    result: dict[int, tuple[str, str | None]] = {}
    for row in rows:
        match row:
            case (int() as inbox_id, str() as start, (str() | None) as end):
                result[inbox_id] = (start, end)
            case _:
                raise ValueError("Invalid Chat work timing row")
    return result


def record_interrupt_result(
    conn: Connection, reason_inbox_id: int, stopped_inbox_id: int | None
) -> None:
    """Keep which turn, if any, an interrupt input stopped, so its replay answers the same."""
    _ = migrate_agent_db(conn)
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS host_interrupt_results (
            reason_inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox(id),
            stopped_inbox_id INTEGER REFERENCES host_turns(inbox_id)
        ) STRICT
        """)
    _ = conn.execute(
        "INSERT INTO host_interrupt_results (reason_inbox_id, stopped_inbox_id) VALUES (?, ?)",
        (reason_inbox_id, stopped_inbox_id),
    )


def read_interrupt_result(conn: Connection, reason_inbox_id: int) -> int | None:
    prior = object_of(
        conn.execute(
            "SELECT stopped_inbox_id FROM host_interrupt_results WHERE reason_inbox_id = ?",
            (reason_inbox_id,),
        ).fetchone
    )
    match prior:
        case (None,):
            return None
        case (int() as stopped_inbox_id,):
            return stopped_inbox_id
        case _:
            raise ValueError("host interrupt receipt has no original outcome")


_FAILURE_DETAIL_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_turn_failure_details (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_turns(inbox_id),
    detail TEXT NOT NULL CHECK (length(detail) > 0)
) STRICT
"""


_FAILURE_CAUSE_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS host_turn_failure_causes (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_turns(inbox_id),
    cause TEXT NOT NULL CHECK (cause IN ({", ".join(f"'{cause}'" for cause in HostTurnFailureCause)}))
) STRICT
"""


def record_failure_facts(conn: Connection, record: HostTurnRecord) -> None:
    """Keep a settling turn's failure detail and cause, each in its own table, when it has one."""
    if record.failure_detail is not None:
        _ = conn.execute(_FAILURE_DETAIL_SCHEMA)
        _ = conn.execute(
            "INSERT INTO host_turn_failure_details (inbox_id, detail) VALUES (?, ?) "
            "ON CONFLICT(inbox_id) DO UPDATE SET detail = excluded.detail",
            (record.inbox_id, record.failure_detail),
        )
    if record.failure_cause is not None:
        _ = conn.execute(_FAILURE_CAUSE_SCHEMA)
        _ = conn.execute(
            "INSERT INTO host_turn_failure_causes (inbox_id, cause) VALUES (?, ?) "
            "ON CONFLICT(inbox_id) DO UPDATE SET cause = excluded.cause",
            (record.inbox_id, record.failure_cause),
        )


def with_failure_facts(conn: Connection, record: HostTurnRecord) -> HostTurnRecord:
    """The record with the failure detail and cause its settlement kept, or None for each."""
    detail = cause = None
    if _table_exists(conn, "host_turn_failure_details"):
        found = conn.execute(
            "SELECT detail FROM host_turn_failure_details WHERE inbox_id = ?", (record.inbox_id,)
        )
        match object_of(found.fetchone):
            case (str() as stored,):
                detail = stored
            case None:
                pass
            case _:
                raise ValueError("malformed host turn failure detail")
    if _table_exists(conn, "host_turn_failure_causes"):
        found = conn.execute(
            "SELECT cause FROM host_turn_failure_causes WHERE inbox_id = ?", (record.inbox_id,)
        )
        match object_of(found.fetchone):
            case (str() as stored,):
                cause = HostTurnFailureCause(stored)
            case None:
                pass
            case _:
                raise ValueError("malformed host turn failure cause")
    return replace(record, failure_detail=detail, failure_cause=cause)
