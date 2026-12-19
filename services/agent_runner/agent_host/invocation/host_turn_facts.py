# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-local.md
"""Facts kept beside a host turn's journal row, in tables of their own keyed by its inbox id.

- The turn's stage times (`host_turn_timing`): claim and settlement.
- The operator-facing detail of a failed turn (`host_turn_failure_details`). `failure_reason` is a
  closed vocabulary the journal's CHECK constraint and the web view branch on. The detail is free
  text that says what to fix (for example which model credential is missing), so it never widens
  that vocabulary.
"""

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from sqlite3 import Connection
from uuid import UUID

from base.agents.inbox.sqlite_store import HostInboundFact, read_inbound_fact
from base.agents.to_user.delivery.timeline_row import TimelineRow, TimelineRowKind
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HARNESS_HANDOFF_DELIVERED_KIND,
    LEGACY_HARNESS_TURN_KIND,
    HostTurnRecord,
)

_TIMING_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_turn_timing (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_turns(inbox_id),
    started_at TEXT NOT NULL,
    ended_at TEXT
) STRICT
"""


def _table_exists(conn: Connection, name: str) -> bool:
    query = "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?"
    return conn.execute(query, (name,)).fetchone() is not None


def start_turn_timing(conn: Connection, inbox_id: int, now: datetime) -> None:
    _ = conn.execute(_TIMING_SCHEMA)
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


def record_failure_detail(conn: Connection, record: HostTurnRecord) -> None:
    if record.failure_detail is None:
        return
    _ = conn.execute(_FAILURE_DETAIL_SCHEMA)
    _ = conn.execute(
        "INSERT INTO host_turn_failure_details (inbox_id, detail) VALUES (?, ?) "
        "ON CONFLICT(inbox_id) DO UPDATE SET detail = excluded.detail",
        (record.inbox_id, record.failure_detail),
    )


def with_failure_detail(conn: Connection, record: HostTurnRecord) -> HostTurnRecord:
    if object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='host_turn_failure_details'"
        ).fetchone
    ) != (1,):
        return record
    match object_of(
        conn.execute(
            "SELECT detail FROM host_turn_failure_details WHERE inbox_id = ?", (record.inbox_id,)
        ).fetchone
    ):
        case (str() as detail,):
            return replace(record, failure_detail=detail)
        case _:
            return replace(record, failure_detail=None)


def read_timeline_rows(
    conn: Connection,
    *,
    cursor: int | None,
    descending: bool,
    limit: int,
    include_cli: bool = True,
) -> tuple[TimelineRow, ...]:
    """At most `limit` visible timeline rows on one side of `cursor` by stored sequence."""
    if type(limit) is not int or not 0 < limit <= MAX_SEQ:
        raise ValueError("invalid timeline rows page")
    if cursor is not None and (type(cursor) is not int or not 0 <= cursor <= MAX_SEQ):
        raise ValueError("invalid timeline rows cursor")
    kinds = "r.kind IN ('inbox', 'cli_turn')" if include_cli else "r.kind = 'inbox'"
    hidden = (
        """
        AND (
            r.kind = 'cli_turn'
            OR EXISTS (
                SELECT 1 FROM host_inbox AS input
                WHERE input.id = r.inbox_id
                  AND input.kind <> ?
                  AND (input.kind <> ? OR EXISTS (
                      SELECT 1 FROM host_turns AS turns WHERE turns.inbox_id = input.id
                  ))
            )
        )
        """
        if _table_exists(conn, "host_turns")
        else """
        AND (
            r.kind = 'cli_turn'
            OR EXISTS (
                SELECT 1 FROM host_inbox AS input
                WHERE input.id = r.inbox_id
                  AND input.kind <> ?
                  AND input.kind <> ?
            )
        )
        """
    )
    cursor_clause = ""
    params: list[int | str] = [HARNESS_HANDOFF_DELIVERED_KIND, LEGACY_HARNESS_TURN_KIND]
    if cursor is not None:
        cursor_clause = f"AND r.seq {'<' if descending else '>'} ?"
        params.append(cursor)
    params.append(limit)
    order = "DESC" if descending else "ASC"
    query = (
        "SELECT r.seq, r.kind, r.inbox_id, r.publication_id "  # noqa: S608
        "FROM agent_timeline_row AS r "
        f"WHERE {kinds} {hidden} {cursor_clause} "
        f"ORDER BY r.seq {order} LIMIT ?"
    )
    rows = object_sequence(conn.execute(query, tuple(params)).fetchall())
    result: list[TimelineRow] = []
    for row in rows:
        match row:
            case (
                int() as seq,
                str() as kind,
                (int() | None) as inbox_id,
                (int() | None) as publication_id,
            ):
                result.append(TimelineRow(seq, _timeline_row_kind(kind), inbox_id, publication_id))
            case _:
                raise ValueError("Malformed timeline row")
    return tuple(result)


def _timeline_row_kind(value: str) -> TimelineRowKind:
    match value:
        case "inbox" | "cli_turn":
            return value
        case _:
            raise ValueError("Malformed timeline row kind")


def read_timeline_facts(
    conn: Connection,
    agent: UUID,
    *,
    cursor: int | None,
    descending: bool,
    limit: int,
) -> tuple[HostInboundFact, ...]:
    """At most `limit` visible inbox facts on one side of `cursor` in sequence order.

    Hidden legacy `harness_turn` rows are filtered in SQL before the limit is applied, so they
    never consume a page slot.
    """
    rows = read_timeline_rows(
        conn,
        cursor=cursor,
        descending=descending,
        limit=limit,
        include_cli=False,
    )
    facts: list[HostInboundFact] = []
    for row in rows:
        if row.inbox_id is None:
            raise ValueError("Malformed timeline inbox candidate")
        fact = read_inbound_fact(conn, agent, row.inbox_id)
        if fact is None:
            raise ValueError("Timeline inbox candidate disappeared in its snapshot")
        facts.append(fact)
    return tuple(facts)


def timeline_sequences(
    conn: Connection, column: str, identities: tuple[int, ...]
) -> dict[int, int]:
    if not identities:
        return {}
    if column not in ("inbox_id", "publication_id"):
        raise ValueError("Unknown timeline sequence reference")
    rows = object_sequence(
        conn.execute(
            f"SELECT {column}, seq FROM agent_timeline_row "  # noqa: S608
            f"WHERE {column} IN (SELECT value FROM json_each(?))",
            (json.dumps(identities),),
        ).fetchall()
    )
    result: dict[int, int] = {}
    for row in rows:
        match row:
            case (int() as identity, int() as seq):
                result[identity] = seq
            case _:
                raise ValueError("Malformed timeline sequence row")
    return result
