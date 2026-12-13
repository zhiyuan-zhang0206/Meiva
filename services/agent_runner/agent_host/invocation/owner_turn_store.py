from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from sqlite3 import Connection

from base.agents.inbox.sqlite_store import OwnerInboundFact
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnFailure,
    OwnerTurnRecord,
    OwnerTurnResult,
    OwnerTurnStatus,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_turns (
    inbox_id INTEGER PRIMARY KEY REFERENCES owner_inbox (id),
    inbox_operation_id TEXT NOT NULL UNIQUE CHECK (length(inbox_operation_id) = 64),
    receipt_digest TEXT NOT NULL CHECK (length(receipt_digest) = 64),
    generation INTEGER NOT NULL CHECK (generation >= 0),
    status TEXT NOT NULL,
    result_json TEXT,
    publication_id INTEGER UNIQUE REFERENCES agent_publications (id),
    publication_key BLOB UNIQUE CHECK (publication_key IS NULL OR length(publication_key) = 32),
    failure_reason TEXT,
    CHECK (inbox_id > 0),
    CHECK ((publication_id IS NULL) = (publication_key IS NULL)),
    CHECK (publication_id IS NULL OR status = 'completed'),
    CHECK (
        (status = 'running' AND result_json IS NULL AND failure_reason IS NULL)
        OR (status = 'completed' AND result_json IS NOT NULL AND failure_reason IS NULL)
        OR (status = 'failed' AND result_json IS NULL AND failure_reason IS 'not_submitted')
        OR (
            status = 'reconciliation_required' AND result_json IS NULL
            AND (failure_reason IS 'execution_uncertain' OR failure_reason IS 'daemon_restart')
        )
    )
) STRICT
"""
_SELECT = (
    "SELECT inbox_id, inbox_operation_id, receipt_digest, generation, status, "
    "result_json, publication_id, failure_reason FROM owner_turns"
)


def record_directory_activity(conn: Connection, happened_at: datetime) -> None:
    if not conn.in_transaction or happened_at.utcoffset() is None:
        raise ValueError("directory activity requires a committed turn transaction and aware clock")
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS owner_directory_activity (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            revision INTEGER NOT NULL CHECK (revision > 0),
            last_active_at TEXT NOT NULL
        ) STRICT
        """)
    _ = conn.execute(
        """
        INSERT INTO owner_directory_activity VALUES (1, 1, ?)
        ON CONFLICT(singleton) DO UPDATE SET
            revision = revision + 1, last_active_at = max(last_active_at, excluded.last_active_at)
        """,
        (happened_at.astimezone(UTC).isoformat(timespec="microseconds"),),
    )


def read_directory_activity(conn: Connection) -> tuple[int, datetime] | None:
    table = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'owner_directory_activity'"
    )
    if table.fetchone() is None:
        return None
    found = conn.execute("SELECT revision, last_active_at FROM owner_directory_activity")
    match object_of(found.fetchall):
        case [(int() as revision, str() as timestamp)] if revision > 0:
            parsed = datetime.fromisoformat(timestamp)
            if parsed.utcoffset() is not None:
                return revision, parsed
        case _:
            pass
    raise ValueError("directory activity projection is malformed")


def ensure_turn_schema(conn: Connection) -> None:
    _ = conn.execute(_SCHEMA)


def has_turn_schema(conn: Connection) -> bool:
    return object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'owner_turns'"
        ).fetchone
    ) == (1,)


def read_turn(conn: Connection, inbox_id: int) -> OwnerTurnRecord | None:
    record = _read(conn, "WHERE inbox_id = ?", (inbox_id,))
    return None if record is None else _with_cancel_request(conn, record)


def record_cancel_request(conn: Connection, record: OwnerTurnRecord) -> OwnerTurnRecord:
    if record.status is not OwnerTurnStatus.RUNNING:
        return record
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS owner_turn_cancel_requests (
            inbox_id INTEGER PRIMARY KEY REFERENCES owner_turns(inbox_id)
        ) STRICT
        """)
    _ = conn.execute(
        "INSERT INTO owner_turn_cancel_requests (inbox_id) VALUES (?) "
        "ON CONFLICT(inbox_id) DO NOTHING",
        (record.inbox_id,),
    )
    return replace(record, cancel_requested=True)


def _with_cancel_request(conn: Connection, record: OwnerTurnRecord) -> OwnerTurnRecord:
    if object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='owner_turn_cancel_requests'"
        ).fetchone
    ) != (1,):
        return record
    found = object_of(
        conn.execute(
            "SELECT 1 FROM owner_turn_cancel_requests WHERE inbox_id = ?", (record.inbox_id,)
        ).fetchone
    )
    return replace(record, cancel_requested=found == (1,))


def read_by_publication(conn: Connection, key: bytes) -> OwnerTurnRecord | None:
    return _read(conn, "WHERE publication_key = ?", (key,))


def latest_turn(conn: Connection) -> OwnerTurnRecord | None:
    return _read(conn, "ORDER BY inbox_id DESC LIMIT 1")


def latest_completed(conn: Connection) -> OwnerTurnRecord | None:
    return _read(
        conn, "WHERE status = ? ORDER BY inbox_id DESC LIMIT 1", (OwnerTurnStatus.COMPLETED,)
    )


def set_running(conn: Connection, inbound: OwnerInboundFact, *, generation: int) -> OwnerTurnRecord:
    receipt = inbound.receipt
    record = OwnerTurnRecord(
        receipt.inbox_id,
        receipt.inbox_operation_id,
        receipt.digest,
        generation,
        OwnerTurnStatus.RUNNING,
    )
    _ = conn.execute(
        """
        INSERT INTO owner_turns (inbox_id, inbox_operation_id, receipt_digest, generation, status)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            record.inbox_id,
            record.inbox_operation_id,
            record.receipt_digest,
            generation,
            record.status,
        ),
    )
    return record


def publication_key(record: OwnerTurnRecord) -> bytes:
    return sha256(
        b"meiva.owner-turn.reply.v1\0" + bytes.fromhex(record.inbox_operation_id)
    ).digest()


def settle_turn(
    conn: Connection, expected: OwnerTurnRecord, terminal: OwnerTurnRecord
) -> OwnerTurnRecord:
    cursor = conn.execute(
        """
        UPDATE owner_turns SET status = ?, result_json = ?, publication_id = ?,
                               publication_key = ?, failure_reason = ?
        WHERE inbox_id = ? AND generation = ? AND status = ?
          AND inbox_operation_id = ? AND receipt_digest = ?
        """,
        (
            terminal.status,
            None if terminal.result is None else terminal.result.model_dump_json(),
            terminal.publication_id,
            None if terminal.publication_id is None else publication_key(expected),
            terminal.failure_reason,
            expected.inbox_id,
            expected.generation,
            expected.status,
            expected.inbox_operation_id,
            expected.receipt_digest,
        ),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("owner turn claim no longer matches the journal")
    return _with_cancel_request(conn, terminal)


def _read(
    conn: Connection, predicate: str, values: tuple[object, ...] = ()
) -> OwnerTurnRecord | None:
    row = object_of(conn.execute(f"{_SELECT} {predicate}", values).fetchone)
    return None if row is None else _record(row)


def _record(row: object) -> OwnerTurnRecord:
    match row:
        case (
            int() as inbox_id,
            str() as operation_id,
            str() as digest,
            int() as generation,
            str() as raw_status,
            (str() | None) as result_json,
            (int() | None) as publication_id,
            (str() | None) as raw_failure,
        ):
            result = (
                None if result_json is None else OwnerTurnResult.model_validate_json(result_json)
            )
            if (publication_id is not None) != (
                result is not None and result.reply_ref is not None
            ):
                raise ValueError("stored owner turn publication does not match its reply reference")
            return OwnerTurnRecord(
                inbox_id,
                operation_id,
                digest,
                generation,
                OwnerTurnStatus(raw_status),
                result,
                publication_id,
                None if raw_failure is None else OwnerTurnFailure(raw_failure),
            )
        case _:
            raise ValueError("malformed owner turn journal row")
