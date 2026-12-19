"""SQLite cache for the step 9 projected-turn projection.

One row per closed input-bearing turn in `agent.db`, keyed by record identity, plus input
attribution, work steps and projection gaps. An interrupted row is provisional: when the record
later closes its turn, the row is replaced in place. The store is rebuilt from the record; resume,
runtime switch and handoff verification read it. Reply publications go through
`append_publication_reference`, the stored timeline sequence hook.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from sqlite3 import Connection

from base.agents.history.timeline_item import TimelineItem
from base.agents.to_user.delivery.sqlite_store import (
    PublicationMode,
    StoredPublication,
    append_publication_reference,
    ensure_publication_schema,
)
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.host_turn_store import REPLY_PUBLICATION_DOMAIN
from services.agent_runner.agent_host.invocation.host_turn_types import (
    ProjectedHarness,
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProjectionFollow,
    ProjectionGap,
    RecordScan,
    TurnObservation,
    normalize_projected_timestamp,
    projection_gap,
)
from services.agent_runner.agent_host.invocation.settlement.delivery_store import (
    expand_members,
    read_delivery_batches,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_projected_turns (
    turn_key TEXT PRIMARY KEY CHECK (length(turn_key) > 0),
    status TEXT NOT NULL CHECK (status IN ('completed', 'failed', 'interrupted')),
    result_json TEXT NOT NULL,
    publication_id INTEGER UNIQUE REFERENCES agent_publications (id),
    failure_reason TEXT,
    failure_detail TEXT,
    started_at TEXT,
    ended_at TEXT,
    projection_version INTEGER NOT NULL CHECK (projection_version > 0),
    CHECK (publication_id IS NULL OR status = 'completed'),
    CHECK (failure_reason IS NULL OR failure_reason IN ('interrupted', 'provider_failed')),
    CHECK (status <> 'completed' OR (failure_reason IS NULL AND failure_detail IS NULL)),
    CHECK (status <> 'failed' OR failure_reason IS NOT NULL),
    CHECK (failure_detail IS NULL OR failure_reason IS NOT NULL),
    CHECK (failure_detail IS NULL OR length(failure_detail) > 0)
) STRICT
"""
_SCHEMA_STATEMENTS = (
    _SCHEMA,
    """CREATE TABLE IF NOT EXISTS host_projected_turn_inputs (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox (id),
    turn_key TEXT NOT NULL REFERENCES host_projected_turns (turn_key),
    ordinal INTEGER NOT NULL DEFAULT 0 CHECK (ordinal >= 0)
) STRICT""",
    """CREATE INDEX IF NOT EXISTS idx_host_projected_turn_inputs_turn
    ON host_projected_turn_inputs (turn_key, ordinal)""",
    """CREATE TABLE IF NOT EXISTS host_projected_work_steps (
    turn_key TEXT NOT NULL REFERENCES host_projected_turns (turn_key),
    item_id TEXT NOT NULL,
    item_json TEXT NOT NULL,
    ordinal INTEGER,
    UNIQUE (turn_key, item_id)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS host_projection_gaps (
    gap_key TEXT PRIMARY KEY CHECK (length(gap_key) = 64),
    harness TEXT NOT NULL,
    session_id TEXT,
    source_ref TEXT NOT NULL CHECK (length(source_ref) > 0),
    detail TEXT NOT NULL CHECK (length(detail) > 0),
    observed_at TEXT NOT NULL
) STRICT""",
)
_PROJECTION_TABLES = (
    "host_projected_turns",
    "host_projected_turn_inputs",
    "host_projected_work_steps",
    "host_projection_gaps",
)


def _table_exists(conn: Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def _require_transaction(conn: Connection, operation: str) -> None:
    if not conn.in_transaction:
        raise ValueError(f"{operation} requires the current transaction")


def ensure_projection_schema(conn: Connection) -> None:
    ensure_publication_schema(conn)
    for statement in _SCHEMA_STATEMENTS:
        _ = conn.execute(statement)


def has_projection_schema(conn: Connection) -> bool:
    return all(_table_exists(conn, name) for name in _PROJECTION_TABLES)


def _normalized_turn(turn: ProjectedTurn) -> ProjectedTurn:
    return replace(
        turn,
        started_at=normalize_projected_timestamp(turn.started_at, "started_at"),
        ended_at=normalize_projected_timestamp(turn.ended_at, "ended_at"),
    )


def _validate_inputs(conn: Connection, turn_key: str, inbox_ids: Sequence[int]) -> None:
    if len(set(inbox_ids)) != len(inbox_ids):
        raise ValueError("A projected turn cannot list the same inbox input twice")
    if any(type(inbox_id) is not int or not 0 < inbox_id <= MAX_SEQ for inbox_id in inbox_ids):
        raise ValueError("Invalid projected turn inbox id")
    conflict = object_of(
        conn.execute(
            """
            SELECT 1 FROM host_projected_turn_inputs
            WHERE turn_key <> ? AND inbox_id IN (SELECT value FROM json_each(?))
            """,
            (turn_key, json.dumps(list(inbox_ids))),
        ).fetchone
    )
    if conflict is not None:
        raise ValueError("An inbox input cannot belong to two projected turns")


def _insert_turn(conn: Connection, stored: ProjectedTurn) -> None:
    _ = conn.execute(
        """INSERT INTO host_projected_turns (
            turn_key, status, result_json, publication_id, failure_reason,
            failure_detail, started_at, ended_at, projection_version
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            stored.turn_key,
            stored.status.value,
            stored.result.model_dump_json(),
            stored.publication_id,
            stored.failure_reason,
            stored.failure_detail,
            stored.started_at,
            stored.ended_at,
            stored.projection_version,
        ),
    )


def _replace_interrupted(
    conn: Connection, stored: ProjectedTurn, existing: ProjectedTurn
) -> ProjectedTurn:
    publication_id = existing.publication_id or stored.publication_id
    if existing.publication_id not in (None, stored.publication_id) or (
        publication_id is not None and stored.status is not ProjectedTurnStatus.COMPLETED
    ):
        raise ValueError("A projected turn's publication is immutable")
    _ = conn.execute(
        """
        UPDATE host_projected_turns
        SET status = ?, result_json = ?, publication_id = ?, failure_reason = ?,
            failure_detail = ?, started_at = ?, ended_at = ?, projection_version = ?
        WHERE turn_key = ?
        """,
        (
            stored.status.value,
            stored.result.model_dump_json(),
            publication_id,
            stored.failure_reason,
            stored.failure_detail,
            stored.started_at,
            stored.ended_at,
            stored.projection_version,
            stored.turn_key,
        ),
    )
    _ = conn.execute(
        "DELETE FROM host_projection_gaps WHERE source_ref IN (?, ?)",
        (f"input:{stored.turn_key}", f"work:{stored.turn_key}"),
    )
    return replace(stored, publication_id=publication_id)


def _accept_closed(
    conn: Connection, stored: ProjectedTurn, existing: ProjectedTurn
) -> ProjectedTurn:
    if replace(existing, publication_id=None) != replace(stored, publication_id=None):
        raise ValueError("A projected turn is immutable")
    if stored.publication_id not in (None, existing.publication_id):
        raise ValueError("A projected turn's publication is immutable")
    if existing.publication_id is None and stored.publication_id is not None:
        _ = conn.execute(
            "UPDATE host_projected_turns SET publication_id = ? WHERE turn_key = ?",
            (stored.publication_id, stored.turn_key),
        )
    return replace(stored, publication_id=existing.publication_id or stored.publication_id)


def write_projected_turn(
    conn: Connection,
    turn: ProjectedTurn,
    *,
    inbox_ids: Sequence[int] = (),
    work_steps: Sequence[TimelineItem] = (),
) -> ProjectedTurn:
    """Insert a projected turn and its cache rows in the caller's transaction.

    An `interrupted` row is provisional and is replaced in place when the record closes it.
    """
    _require_transaction(conn, "A projected turn")
    stored = _normalized_turn(turn)
    ensure_projection_schema(conn)
    _validate_inputs(conn, stored.turn_key, inbox_ids)
    existing = read_projected_turn(conn, stored.turn_key)
    if existing is None:
        _insert_turn(conn, stored)
    elif existing.status is ProjectedTurnStatus.INTERRUPTED:
        stored = _replace_interrupted(conn, stored, existing)
    else:
        stored = _accept_closed(conn, stored, existing)
    for ordinal, inbox_id in enumerate(inbox_ids):
        _ = conn.execute(
            "INSERT INTO host_projected_turn_inputs (inbox_id, turn_key, ordinal) VALUES (?, ?, ?) "
            "ON CONFLICT (inbox_id) DO NOTHING",
            (inbox_id, stored.turn_key, ordinal),
        )
    for ordinal, item in enumerate(work_steps):
        _ = write_projected_work_step(conn, stored.turn_key, item, ordinal=ordinal)
    if (
        stored.publication_id is None
        and stored.status is ProjectedTurnStatus.COMPLETED
        and inbox_ids
    ):
        stored = _bind_existing_reply_publication(conn, stored, inbox_ids[0])
    return stored


def _bind_existing_reply_publication(
    conn: Connection, turn: ProjectedTurn, primary_inbox_id: int
) -> ProjectedTurn:
    row = object_of(
        conn.execute(
            "SELECT inbox_operation_id FROM host_inbox WHERE id = ?", (primary_inbox_id,)
        ).fetchone
    )
    if not isinstance(row, tuple) or not isinstance(row[0], str):
        return turn
    publication_id = object_of(
        conn.execute(
            """
            SELECT id FROM agent_publications
            WHERE source_key = ? AND runtime_source_key = ? AND content IS NULL
            """,
            (
                projected_publication_source_key(row[0]),
                projected_publication_key(row[0]),
            ),
        ).fetchone
    )
    if publication_id is None:
        return turn
    if not isinstance(publication_id, tuple) or not isinstance(publication_id[0], int):
        raise TypeError("Malformed publication row")
    updated = conn.execute(
        "UPDATE host_projected_turns SET publication_id = ? "
        "WHERE turn_key = ? AND publication_id IS NULL",
        (publication_id[0], turn.turn_key),
    )
    if updated.rowcount != 1:
        raise ValueError("A projected turn's publication is immutable")
    return replace(turn, publication_id=publication_id[0])


def write_projected_work_step(
    conn: Connection, turn_key: str, item: TimelineItem, *, ordinal: int | None = None
) -> bool:
    if not conn.in_transaction:
        raise ValueError("A projected Chat work item requires the current turn transaction")
    ensure_projection_schema(conn)
    cursor = conn.execute(
        """
        INSERT INTO host_projected_work_steps (turn_key, item_id, item_json, ordinal)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (turn_key, item_id) DO UPDATE SET
            item_json = excluded.item_json,
            ordinal = COALESCE(host_projected_work_steps.ordinal, excluded.ordinal)
        WHERE host_projected_work_steps.item_json <> excluded.item_json
           OR (host_projected_work_steps.ordinal IS NULL AND excluded.ordinal IS NOT NULL)
        """,
        (turn_key, item.item_id, item.model_dump_json(exclude_none=True), ordinal),
    )
    return cursor.rowcount == 1


def projected_publication_key(inbox_operation_id: str) -> bytes:
    return sha256(
        REPLY_PUBLICATION_DOMAIN.encode() + b"\0" + bytes.fromhex(inbox_operation_id)
    ).digest()


def projected_publication_source_key(inbox_operation_id: str) -> str:
    return f"{REPLY_PUBLICATION_DOMAIN}:{inbox_operation_id}"


def write_projected_reply_publication(
    conn: Connection,
    *,
    inbox_operation_id: str,
    mode: PublicationMode,
    created_at: datetime,
) -> StoredPublication:
    """Create or replay an automatic reply publication and its stored sequence row."""
    _require_transaction(conn, "A projected reply publication")
    ensure_projection_schema(conn)
    return append_publication_reference(
        conn,
        projected_publication_source_key(inbox_operation_id),
        projected_publication_key(inbox_operation_id),
        mode=mode,
        created_at=created_at,
    )


def attach_projected_reply_publication(
    conn: Connection,
    turn_key: str,
    *,
    inbox_operation_id: str,
    mode: PublicationMode,
    created_at: datetime,
) -> StoredPublication:
    """Create or replay a completed turn's automatic reply publication and bind it once."""
    _require_transaction(conn, "A projected reply publication")
    ensure_projection_schema(conn)
    turn = read_projected_turn(conn, turn_key)
    if turn is None:
        raise ValueError("A projected reply needs its projected turn")
    if turn.status is not ProjectedTurnStatus.COMPLETED:
        raise ValueError("Only a completed projected turn can publish a reply")
    primary = primary_projected_input(conn, turn_key)
    if primary is None:
        raise ValueError("A projected reply needs its turn's primary inbox input")
    if inbox_operation_id != primary[1]:
        raise ValueError("A projected reply publication must name the turn's primary input")
    source_key = projected_publication_source_key(inbox_operation_id)
    if turn.publication_id is not None:
        existing = object_of(
            conn.execute(
                "SELECT source_key FROM agent_publications WHERE id = ?",
                (turn.publication_id,),
            ).fetchone
        )
        if existing != (source_key,):
            raise ValueError("A projected turn's publication is immutable")
    publication = write_projected_reply_publication(
        conn, inbox_operation_id=inbox_operation_id, mode=mode, created_at=created_at
    )
    updated = conn.execute(
        "UPDATE host_projected_turns SET publication_id = ? "
        "WHERE turn_key = ? AND (publication_id IS NULL OR publication_id = ?)",
        (publication.id, turn_key, publication.id),
    )
    if updated.rowcount != 1:
        raise ValueError("A projected turn's publication is immutable")
    return publication


def record_projection_gap(conn: Connection, gap: ProjectionGap) -> None:
    _require_transaction(conn, "A projection gap")
    ensure_projection_schema(conn)
    _ = conn.execute(
        """
        INSERT INTO host_projection_gaps (
            gap_key, harness, session_id, source_ref, detail, observed_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (gap_key) DO NOTHING
        """,
        (
            gap.gap_key,
            gap.harness,
            gap.session_id,
            gap.source_ref,
            gap.detail,
            normalize_projected_timestamp(gap.observed_at, "observed_at"),
        ),
    )


def _projected_turn(row: object) -> ProjectedTurn:
    match row:
        case (
            str() as turn_key,
            str() as raw_status,
            str() as result_json,
            (int() | None) as publication_id,
            (str() | None) as failure_reason,
            (str() | None) as failure_detail,
            (str() | None) as started_at,
            (str() | None) as ended_at,
            int() as version,
        ):
            return ProjectedTurn(
                turn_key,
                ProjectedTurnStatus(raw_status),
                ProjectedTurnResult.model_validate_json(result_json),
                publication_id,
                None if failure_reason is None else ProjectedTurnFailure(failure_reason),
                failure_detail,
                started_at,
                ended_at,
                version,
            )
        case _:
            raise ValueError("Malformed projected turn row")


def read_projected_turn(conn: Connection, turn_key: str) -> ProjectedTurn | None:
    if not _table_exists(conn, "host_projected_turns"):
        return None
    row = object_of(
        conn.execute(
            """SELECT turn_key, status, result_json, publication_id, failure_reason,
                      failure_detail, started_at, ended_at, projection_version
               FROM host_projected_turns WHERE turn_key = ?""",
            (turn_key,),
        ).fetchone
    )
    return None if row is None else _projected_turn(row)


def read_projected_turn_for_inbox(conn: Connection, inbox_id: int) -> ProjectedTurn | None:
    if not inbox_id or not has_projection_schema(conn):
        return None
    row = object_of(
        conn.execute(
            """SELECT t.turn_key, t.status, t.result_json, t.publication_id, t.failure_reason,
                      t.failure_detail, t.started_at, t.ended_at, t.projection_version
               FROM host_projected_turn_inputs AS i
               JOIN host_projected_turns AS t ON t.turn_key = i.turn_key
               WHERE i.inbox_id = ?""",
            (inbox_id,),
        ).fetchone
    )
    return None if row is None else _projected_turn(row)


def read_projected_turn_for_publication(
    conn: Connection, publication_id: int
) -> ProjectedTurn | None:
    if not has_projection_schema(conn):
        return None
    row = object_of(
        conn.execute(
            """SELECT turn_key, status, result_json, publication_id, failure_reason,
                      failure_detail, started_at, ended_at, projection_version
               FROM host_projected_turns WHERE publication_id = ?""",
            (publication_id,),
        ).fetchone
    )
    return None if row is None else _projected_turn(row)


def read_projected_turns_for_inboxes(
    conn: Connection, inbox_ids: Sequence[int]
) -> dict[int, ProjectedTurn]:
    turns: dict[int, ProjectedTurn] = {}
    for inbox_id in inbox_ids:
        turn = read_projected_turn_for_inbox(conn, inbox_id)
        if turn is not None:
            turns[inbox_id] = turn
    return turns


def latest_projected_turn(conn: Connection, *, harness: str | None = None) -> ProjectedTurn | None:
    """The latest completed projected turn, skipping failed or interrupted attempts."""
    if not has_projection_schema(conn):
        return None
    match object_of(
        conn.execute(
            """
            SELECT t.turn_key
            FROM host_projected_turns AS t
            JOIN host_projected_turn_inputs AS i ON i.turn_key = t.turn_key
            WHERE t.status = 'completed'
              AND (? IS NULL OR json_extract(t.result_json, '$.harness') = ?)
            GROUP BY t.turn_key
            ORDER BY MAX(i.inbox_id) DESC
            LIMIT 1
            """,
            (harness, harness),
        ).fetchone
    ):
        case (str() as turn_key,):
            return read_projected_turn(conn, turn_key)
        case None:
            return None
        case _:
            raise ValueError("Malformed projected turn row")


def read_projected_sessions(conn: Connection, harness: ProjectedHarness) -> tuple[str, ...]:
    """The session ids present in the projected-turn cache for one harness."""
    if not _table_exists(conn, "host_projected_turns"):
        return ()
    rows = object_sequence(
        conn.execute(
            """
            SELECT DISTINCT json_extract(result_json, '$.session_id')
            FROM host_projected_turns
            WHERE json_extract(result_json, '$.harness') = ?
            ORDER BY 1
            """,
            (harness,),
        ).fetchall()
    )
    sessions: list[str] = []
    for row in rows:
        match row:
            case (str() as session_id,):
                sessions.append(session_id)
            case _:
                raise ValueError("Malformed projected session row")
    return tuple(sessions)


def read_projected_turn_inputs(conn: Connection, turn_key: str) -> tuple[int, ...]:
    if not _table_exists(conn, "host_projected_turn_inputs"):
        return ()
    rows = object_sequence(
        conn.execute(
            "SELECT inbox_id FROM host_projected_turn_inputs WHERE turn_key = ? "
            "ORDER BY ordinal, inbox_id",
            (turn_key,),
        ).fetchall()
    )
    return tuple(_inbox_id(row) for row in rows)


def _inbox_id(row: object) -> int:
    match row:
        case (int() as inbox_id,):
            return inbox_id
        case _:
            raise ValueError("Malformed projected turn input row")


def primary_projected_input(conn: Connection, turn_key: str) -> tuple[int, str] | None:
    inputs = read_projected_turn_inputs(conn, turn_key)
    if not inputs:
        return None
    match object_of(
        conn.execute(
            "SELECT inbox_operation_id FROM host_inbox WHERE id = ?", (inputs[0],)
        ).fetchone
    ):
        case (str() as operation,):
            return inputs[0], operation
        case _:
            return None


def read_projected_work_steps(
    conn: Connection, turn_keys: Sequence[str]
) -> dict[str, tuple[TimelineItem, ...]]:
    if not turn_keys or not _table_exists(conn, "host_projected_work_steps"):
        return {}
    rows = object_sequence(
        conn.execute(
            """
            SELECT turn_key, item_json FROM host_projected_work_steps
            WHERE turn_key IN (SELECT value FROM json_each(?))
            ORDER BY turn_key, COALESCE(ordinal, rowid), rowid
            """,
            (json.dumps(tuple(turn_keys)),),
        ).fetchall()
    )
    grouped: dict[str, list[TimelineItem]] = {}
    for row in rows:
        match row:
            case (str() as turn_key, str() as item_json):
                grouped.setdefault(turn_key, []).append(TimelineItem.model_validate_json(item_json))
            case _:
                raise ValueError("Invalid projected Chat work item row")
    return {key: tuple(items) for key, items in grouped.items()}


def read_projection_gaps(
    conn: Connection, *, harness: ProjectedHarness | None = None, session_id: str | None = None
) -> tuple[ProjectionGap, ...]:
    if not _table_exists(conn, "host_projection_gaps"):
        return ()
    clauses: list[str] = []
    params: list[object] = []
    if harness is not None:
        clauses.append("harness = ?")
        params.append(harness)
    if session_id is not None:
        clauses.append("session_id = ?")
        params.append(session_id)
    where = "" if not clauses else " WHERE " + " AND ".join(clauses)
    rows = object_sequence(
        conn.execute(
            "SELECT harness, session_id, source_ref, detail, observed_at "  # noqa: S608
            f"FROM host_projection_gaps{where} ORDER BY observed_at, gap_key",
            tuple(params),
        ).fetchall()
    )
    return tuple(_projection_gap(row) for row in rows)


def projected_reply_created_at(conn: Connection, turn: ProjectedTurn) -> str | None:
    if turn.status is not ProjectedTurnStatus.COMPLETED or turn.publication_id is None:
        return None
    primary = primary_projected_input(conn, turn.turn_key)
    if primary is None:
        return None
    operation = primary[1]
    row = object_of(
        conn.execute(
            """
            SELECT created_at FROM agent_publications
            WHERE id = ? AND source_key = ? AND runtime_source_key = ? AND content IS NULL
            """,
            (
                turn.publication_id,
                projected_publication_source_key(operation),
                projected_publication_key(operation),
            ),
        ).fetchone
    )
    return row[0] if isinstance(row, tuple) and isinstance(row[0], str) else None


def has_projected_reply(conn: Connection, inbox_id: int) -> bool:
    turn = read_projected_turn_for_inbox(conn, inbox_id)
    return turn is not None and projected_reply_created_at(conn, turn) is not None


def read_inbox_operation_ids(conn: Connection) -> dict[str, int]:
    if not _table_exists(conn, "host_inbox"):
        return {}
    rows = object_sequence(conn.execute("SELECT id, inbox_operation_id FROM host_inbox").fetchall())
    result: dict[str, int] = {}
    for row in rows:
        match row:
            case (int() as inbox_id, str() as operation_id):
                result[operation_id] = inbox_id
            case _:
                raise ValueError("Malformed inbox operation row")
    return result


def clear_projected_session(conn: Connection, harness: ProjectedHarness, session_id: str) -> None:
    """Drop a session's cached projections before a rebuild from its record."""
    _require_transaction(conn, "Clearing projected turns")
    ensure_projection_schema(conn)
    rows = object_sequence(
        conn.execute(
            """
            SELECT turn_key FROM host_projected_turns
            WHERE json_extract(result_json, '$.harness') = ?
              AND json_extract(result_json, '$.session_id') = ?
            """,
            (harness, session_id),
        ).fetchall()
    )
    keys = json.dumps([_turn_key(row) for row in rows])
    for statement in (
        "DELETE FROM host_projected_work_steps WHERE turn_key IN (SELECT value FROM json_each(?))",
        "DELETE FROM host_projected_turn_inputs WHERE turn_key IN (SELECT value FROM json_each(?))",
        "DELETE FROM host_projected_turns WHERE turn_key IN (SELECT value FROM json_each(?))",
    ):
        _ = conn.execute(statement, (keys,))
    _ = conn.execute(
        "DELETE FROM host_projection_gaps WHERE harness = ? AND session_id = ?",
        (harness, session_id),
    )


def _turn_key(row: object) -> str:
    match row:
        case (str() as key,):
            return key
        case _:
            raise ValueError("Malformed projected turn key")


def _mapped_inputs(
    observed: TurnObservation,
    operations: Mapping[str, int],
    batches: Mapping[str, tuple[int, ...]],
) -> tuple[int, ...]:
    if any(key not in operations and key not in batches for key in observed.input_keys):
        raise ValueError("Projected record input is missing from host_inbox")
    mapped = expand_members(observed, batches, operations)
    if not mapped:
        raise ValueError("Projected record input is missing from host_inbox")
    return mapped


def _clear_rebuild_sessions(
    conn: Connection, scan: RecordScan, session: tuple[ProjectedHarness, str] | None
) -> None:
    sessions: set[tuple[ProjectedHarness, str]] = set()
    for gap in scan.gaps:
        if gap.session_id is not None:
            sessions.add((gap.harness, gap.session_id))
    for turn in scan.turns:
        sessions.add((turn.result.harness, turn.result.session_id))
    if session is not None:
        sessions.add(session)
    for harness, session_id in sessions:
        clear_projected_session(conn, harness, session_id)


def _persist_observed(
    conn: Connection,
    observed: TurnObservation,
    operations: Mapping[str, int],
    batches: Mapping[str, tuple[int, ...]],
    work: Mapping[str, tuple[TimelineItem, ...]],
    now: datetime | None,
) -> tuple[str | None, ProjectionGap | None]:
    turn = ProjectedTurn(
        observed.turn_key,
        observed.status,
        observed.result,
        None,
        observed.failure_reason,
        observed.failure_detail,
        observed.started_at,
        observed.ended_at,
    )
    try:
        mapped = _mapped_inputs(observed, operations, batches)
        previous = read_projected_turn(conn, turn.turn_key)
        updated = write_projected_turn(
            conn, turn, inbox_ids=mapped, work_steps=work.get(turn.turn_key, ())
        )
    except ValueError as error:
        if now is None:
            raise
        gap = projection_gap(
            observed.result.harness,
            observed.result.session_id,
            f"input:{observed.turn_key}",
            f"{type(error).__name__}: {error}",
            now,
        )
        return None, gap
    return turn.turn_key if previous is None or previous != updated else None, None


def persist_record_scan(
    conn: Connection,
    scan: RecordScan,
    *,
    work_steps: Mapping[str, tuple[TimelineItem, ...]] | None = None,
    inbox_ids: Mapping[str, int] | None = None,
    rebuild: bool = False,
    session: tuple[ProjectedHarness, str] | None = None,
    now: datetime | None = None,
) -> ProjectionFollow:
    """Write a scanned record into the projected-turn store in the caller's transaction."""
    _require_transaction(conn, "Persisting a record scan")
    ensure_projection_schema(conn)
    if rebuild:
        _clear_rebuild_sessions(conn, scan, session)
    operations = read_inbox_operation_ids(conn) if inbox_ids is None else dict(inbox_ids)
    batches = read_delivery_batches(conn)
    work: Mapping[str, tuple[TimelineItem, ...]] = {} if work_steps is None else work_steps
    written: list[str] = []
    gaps: list[ProjectionGap] = []
    for observed in scan.turns:
        if observed.origin == "cli" and not observed.input_keys:
            continue
        key, gap = _persist_observed(conn, observed, operations, batches, work, now)
        if key is not None:
            written.append(key)
        if gap is not None:
            gaps.append(gap)
    for gap in (*scan.gaps, *gaps):
        record_projection_gap(conn, gap)
    return ProjectionFollow(tuple(written), (*scan.gaps, *gaps))


def _projection_gap(row: object) -> ProjectionGap:
    match row:
        case (
            str() as harness,
            (str() | None) as session_id,
            str() as source_ref,
            str() as detail,
            str() as observed_at,
        ):
            match harness:
                case "claude_code" | "codex" | "antigravity" | "meiva":
                    target: ProjectedHarness = harness
                case _:
                    raise ValueError("Malformed projection gap harness")
            return ProjectionGap(target, session_id, source_ref, detail, observed_at)
        case _:
            raise ValueError("Malformed projection gap row")
