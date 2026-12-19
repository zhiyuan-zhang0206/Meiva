from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from sqlite3 import Connection

from base.agents.history.live_cursor import TimelineKey
from base.agents.to_user.delivery.sqlite_store import append_publication_reference
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.host_turn_store import (
    has_turn_schema,
    latest_turn,
    record_directory_activity,
)
from services.agent_runner.agent_host.invocation.host_turn_types import HostTurnResult
from services.agent_runner.agent_host.invocation.provider.usage_record import HostUsageRow

from .usage_rows import upsert_usage_rows

# meiva:note
# A turn an external CLI ran by itself (over a finished background task or a fired timer) is no inbox
# row and no host turn: the CLI's record is its truth (decision 2026-12-18, rule 2). The host keeps the
# one fact the CLI cannot know: where the turn sits on the agent's timeline (after the inbox row of the
# latest host turn when it was written) and which publication carries its answer. One immutable row per
# closed turn, keyed by the turn's opening identity in the record, so a repeated write is a no-op.
# meiva:link docs/decisions/2026-12-18-external-cli-owns-its-truth.md
_CREATE = """
CREATE TABLE IF NOT EXISTS host_cli_turns (
    source_key BLOB PRIMARY KEY CHECK (length(source_key) = 32),
    after_inbox_id INTEGER NOT NULL CHECK (after_inbox_id >= 0),
    result TEXT NOT NULL,
    publication_id INTEGER UNIQUE REFERENCES agent_publications (id)
) STRICT
"""
_INDEX = """
CREATE INDEX IF NOT EXISTS idx_host_cli_turns_after ON host_cli_turns (after_inbox_id)
"""
_SELECT = """
SELECT t.after_inbox_id, t.result, t.publication_id, p.created_at
FROM host_cli_turns AS t JOIN agent_publications AS p ON p.id = t.publication_id
"""


@dataclass(frozen=True, slots=True)
class CliTurn:
    after_inbox_id: int
    result: HostTurnResult
    publication_id: int
    created_at: str


def _has_table(conn: Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_cli_turns'"
        ).fetchone()
        is not None
    )


def record_cli_turn(
    conn: Connection,
    business_key: str,
    result: HostTurnResult,
    *,
    now: datetime,
    usage: Sequence[HostUsageRow] = (),
) -> int | None:
    """Put a closed turn of the CLI's own on the timeline: the inbox id it follows, or None if known.

    A turn whose answer has no public part is recorded without a publication and shows nothing.
    The turn's model calls (`usage`) go into the usage ledger in this same write, under the inbox
    id the turn follows, so a recorded turn always has its usage.
    """
    source = sha256(business_key.encode()).digest()
    _ = conn.execute(_CREATE)
    _ = conn.execute(_INDEX)
    stored = object_of(
        conn.execute("SELECT result FROM host_cli_turns WHERE source_key = ?", (source,)).fetchone
    )
    if stored is not None:
        if stored != (result.model_dump_json(),):
            raise ValueError("The CLI turn differs from its committed record")
        return None
    current = latest_turn(conn) if has_turn_schema(conn) else None
    after = 0 if current is None else current.inbox_id
    publication = (
        None
        if result.reply_ref is None
        else append_publication_reference(
            conn, business_key, source, mode=result.reply_mode or "naive", created_at=now
        )
    )
    _ = conn.execute(
        "INSERT INTO host_cli_turns (source_key, after_inbox_id, result, publication_id) "
        "VALUES (?, ?, ?, ?)",
        (source, after, result.model_dump_json(), None if publication is None else publication.id),
    )
    _ = upsert_usage_rows(conn, [replace(row, turn_inbox_id=after) for row in usage])
    record_directory_activity(conn, now)
    return after


def read_cli_turns(conn: Connection, *, low: int, high: int) -> tuple[CliTurn, ...]:
    """The published CLI turns placed after an inbox row in `low..high`, in timeline order."""
    if not _has_table(conn):
        return ()
    rows = object_sequence(
        conn.execute(
            _SELECT + "WHERE t.after_inbox_id BETWEEN ? AND ? "
            "ORDER BY t.after_inbox_id, t.publication_id",
            (low, high),
        ).fetchall()
    )
    return tuple(_cli_turn(row) for row in rows)


def read_cli_turns_page(
    conn: Connection,
    *,
    cursor: TimelineKey | None,
    descending: bool,
    limit: int,
) -> tuple[CliTurn, ...]:
    """At most `limit` published CLI turns on one side of `cursor` in timeline order."""
    if type(limit) is not int or not 0 < limit <= MAX_SEQ:
        raise ValueError("invalid CLI turn page")
    if not _has_table(conn):
        return ()
    order = "DESC" if descending else "ASC"
    where = ""
    params: tuple[int, ...] = ()
    if cursor is not None:
        if descending:
            if cursor.is_inbox:
                where = "WHERE t.after_inbox_id < ?"
                params = (cursor.anchor,)
            else:
                where = (
                    "WHERE (t.after_inbox_id < ? "
                    "OR (t.after_inbox_id = ? AND t.publication_id < ?))"
                )
                params = (cursor.anchor, cursor.anchor, cursor.publication_id)
        elif cursor.is_inbox:
            where = "WHERE t.after_inbox_id >= ?"
            params = (cursor.anchor,)
        else:
            where = (
                "WHERE (t.after_inbox_id > ? OR (t.after_inbox_id = ? AND t.publication_id > ?))"
            )
            params = (cursor.anchor, cursor.anchor, cursor.publication_id)
    query = (
        _SELECT + where + f" ORDER BY t.after_inbox_id {order}, t.publication_id {order} LIMIT ?"
    )
    rows = object_sequence(conn.execute(query, (*params, limit)).fetchall())
    return tuple(_cli_turn(row) for row in rows)


def latest_cli_turn(conn: Connection) -> CliTurn | None:
    """The CLI turn with the newest publication."""
    if not _has_table(conn):
        return None
    row = object_of(conn.execute(_SELECT + "ORDER BY t.publication_id DESC LIMIT 1").fetchone)
    return None if row is None else _cli_turn(row)


def _cli_turn(row: object) -> CliTurn:
    match row:
        case (int() as after, str() as raw, int() as publication, str() as created_at):
            return CliTurn(after, HostTurnResult.model_validate_json(raw), publication, created_at)
        case _:
            raise ValueError("Malformed CLI turn row")
