import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from sqlite3 import SQLITE_CONSTRAINT_CHECK, Connection, Error, IntegrityError

from base.agents.inbox.sqlite_store import OwnerInboundFact
from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnFailure,
    OwnerTurnRecord,
    OwnerTurnResult,
    OwnerTurnStatus,
    OwnerWorkStep,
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
        OR (status = 'failed' AND result_json IS NULL
            AND (failure_reason IS 'not_submitted' OR failure_reason IS 'interrupted'))
        OR (
            status = 'reconciliation_required' AND result_json IS NULL
            AND (failure_reason IS 'execution_uncertain' OR failure_reason IS 'daemon_restart')
        )
    )
) STRICT
"""
_PRE_INTERRUPTION_SCHEMA = _SCHEMA.replace(
    "OR (status = 'failed' AND result_json IS NULL\n"
    "            AND (failure_reason IS 'not_submitted' OR failure_reason IS 'interrupted'))",
    "OR (status = 'failed' AND result_json IS NULL AND failure_reason IS 'not_submitted')",
    1,
)
_COLUMNS = (
    "inbox_id, inbox_operation_id, receipt_digest, generation, status, "
    "result_json, publication_id, publication_key, failure_reason"
)
_SELECT = (
    "SELECT inbox_id, inbox_operation_id, receipt_digest, generation, status, "
    "result_json, publication_id, failure_reason FROM owner_turns"
)


LEGACY_WORK_STEP_LIMIT = 64
_WORK_SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_turn_work_steps (
    inbox_id INTEGER NOT NULL REFERENCES owner_turns(inbox_id),
    generation INTEGER NOT NULL CHECK (generation >= 0),
    ordinal INTEGER NOT NULL CHECK (ordinal > 0),
    name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
    PRIMARY KEY (generation, inbox_id, ordinal)
) STRICT, WITHOUT ROWID
"""
_LEGACY_WORK_SCHEMA = (
    _WORK_SCHEMA.strip()
    .replace("CREATE TABLE IF NOT EXISTS", "CREATE TABLE", 1)
    .replace("ordinal > 0", f"ordinal BETWEEN 1 AND {LEGACY_WORK_STEP_LIMIT}", 1)
)
_WORK_UPSERT = """
INSERT INTO owner_turn_work_steps (inbox_id, generation, ordinal, name, status)
VALUES (?, ?, ?, ?, ?)
ON CONFLICT (generation, inbox_id, ordinal) DO UPDATE SET status = excluded.status
WHERE owner_turn_work_steps.name = excluded.name
  AND owner_turn_work_steps.status = 'running' AND excluded.status <> 'running'
"""


def write_work_step(conn: Connection, generation: int, inbox_id: int, step: OwnerWorkStep) -> bool:
    if not conn.in_transaction:
        raise ValueError("A Chat work step requires the current turn transaction")
    _ = conn.execute(_WORK_SCHEMA)
    ordinal = int(step.id)
    parameters = (inbox_id, generation, ordinal, step.name, step.status)
    try:
        return conn.execute(_WORK_UPSERT, parameters).rowcount == 1
    except IntegrityError as error:
        if (
            ordinal <= LEGACY_WORK_STEP_LIMIT
            or error.sqlite_errorcode != SQLITE_CONSTRAINT_CHECK
            or not _has_legacy_work_step_schema(conn)
        ):
            raise
        return _upgrade_and_write_work_step(conn, parameters)


def _upgrade_and_write_work_step(
    conn: Connection, parameters: tuple[int, int, int, str, str]
) -> bool:
    _ = conn.execute("SAVEPOINT work_steps_upgrade")
    try:
        _upgrade_work_step_schema(conn)
        changed = conn.execute(_WORK_UPSERT, parameters).rowcount == 1
        _ = conn.execute("RELEASE work_steps_upgrade")
    except BaseException:
        if conn.in_transaction:
            try:
                _ = conn.execute("ROLLBACK TO work_steps_upgrade")
                _ = conn.execute("RELEASE work_steps_upgrade")
            except Error:
                conn.close()
                raise
        raise
    return changed


def _has_legacy_work_step_schema(conn: Connection) -> bool:
    actual = object_of(
        conn.execute(
            "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = 'owner_turn_work_steps'"
        ).fetchone
    )
    match actual:
        case (str() as sql,):
            return (
                sql.strip().replace(
                    'CREATE TABLE "owner_turn_work_steps"', "CREATE TABLE owner_turn_work_steps", 1
                )
                == _LEGACY_WORK_SCHEMA
            )
        case _:
            return False


def _upgrade_work_step_schema(conn: Connection) -> None:
    objects = object_sequence(
        conn.execute(
            "SELECT sql FROM sqlite_schema WHERE tbl_name = 'owner_turn_work_steps' "
            "AND type IN ('index', 'trigger') AND sql IS NOT NULL ORDER BY type, name"
        ).fetchall()
    )
    _ = conn.execute(
        _WORK_SCHEMA.replace("IF NOT EXISTS owner_turn_work_steps", "owner_turn_work_steps_new", 1)
    )
    _ = conn.execute("""
        INSERT INTO owner_turn_work_steps_new (inbox_id, generation, ordinal, name, status)
        SELECT inbox_id, generation, ordinal, name, status FROM owner_turn_work_steps
        """)
    _ = conn.execute("DROP TABLE owner_turn_work_steps")
    _ = conn.execute("ALTER TABLE owner_turn_work_steps_new RENAME TO owner_turn_work_steps")
    for row in objects:
        match row:
            case (str() as sql,):
                _ = conn.execute(sql)
            case _:
                raise ValueError("Work steps have an invalid SQLite schema object")


def read_work_steps(
    conn: Connection, generation: int, inbox_ids: Sequence[int]
) -> dict[int, tuple[OwnerWorkStep, ...]]:
    if (
        not inbox_ids
        or conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'owner_turn_work_steps'"
        ).fetchone()
        is None
    ):
        return {}
    rows = object_sequence(
        conn.execute(
            """
        SELECT inbox_id, ordinal, name, status FROM owner_turn_work_steps
        WHERE generation = ? AND inbox_id IN (SELECT value FROM json_each(?))
        ORDER BY inbox_id, ordinal
        """,
            (generation, json.dumps(tuple(inbox_ids))),
        ).fetchall()
    )
    grouped: dict[int, list[OwnerWorkStep]] = {}
    for row in rows:
        match row:
            case (int() as inbox_id, int() as ordinal, str() as name, str() as status):
                step = OwnerWorkStep.model_validate(
                    {"id": str(ordinal), "name": name, "status": status}
                )
                grouped.setdefault(inbox_id, []).append(step)
            case _:
                raise ValueError("Invalid Chat work step row")
    return {inbox: tuple(steps) for inbox, steps in grouped.items()}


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


def upgrade_turn_schema_for_interruption(conn: Connection) -> None:
    if not conn.in_transaction:
        raise ValueError("turn journal upgrade requires an Owner write transaction")
    actual = object_of(
        conn.execute(
            "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = 'owner_turns'"
        ).fetchone
    )
    match actual:
        case (str() as sql,):
            schema = sql.strip().replace(
                'CREATE TABLE "owner_turns"', "CREATE TABLE owner_turns", 1
            )
        case _:
            raise ValueError("turn journal does not have a valid table definition")
    if schema == _stored_turn_schema(_SCHEMA):
        return
    if schema != _stored_turn_schema(_PRE_INTERRUPTION_SCHEMA):
        raise ValueError("turn journal does not match the supported legacy schema")
    if object_of(conn.execute("PRAGMA foreign_keys").fetchone) != (0,):
        raise ValueError("turn journal upgrade requires the offline Owner connection")
    _rebuild_turn_journal(conn)
    if object_of(conn.execute("PRAGMA foreign_key_check").fetchone) is not None or object_of(
        conn.execute("PRAGMA integrity_check").fetchall
    ) != [("ok",)]:
        raise ValueError("turn journal upgrade failed SQLite integrity checks")


def _stored_turn_schema(statement: str) -> str:
    return statement.strip().replace("IF NOT EXISTS owner_turns", "owner_turns", 1)


def _rebuild_turn_journal(conn: Connection) -> None:
    objects = object_sequence(
        conn.execute(
            "SELECT sql FROM sqlite_schema WHERE tbl_name = 'owner_turns' "
            "AND type IN ('index', 'trigger') AND sql IS NOT NULL ORDER BY type, name"
        ).fetchall()
    )
    _ = conn.execute(_SCHEMA.replace("IF NOT EXISTS owner_turns", "owner_turns_upgrade", 1))
    _ = conn.execute(
        f"INSERT INTO owner_turns_upgrade ({_COLUMNS}) SELECT {_COLUMNS} FROM owner_turns"  # noqa: S608
    )
    if (
        object_of(
            conn.execute(
                f"SELECT {_COLUMNS} FROM owner_turns EXCEPT SELECT {_COLUMNS} FROM owner_turns_upgrade"  # noqa: S608
            ).fetchone
        )
        is not None
    ):
        raise ValueError("turn journal upgrade changed existing turn rows")
    _ = conn.execute("DROP TABLE owner_turns")
    _ = conn.execute("ALTER TABLE owner_turns_upgrade RENAME TO owner_turns")
    for row in objects:
        match row:
            case (str() as sql,):
                _ = conn.execute(sql)
            case _:
                raise ValueError("turn journal has an invalid schema object")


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


def latest_turn_with_reply(conn: Connection) -> OwnerTurnRecord | None:
    return _read(conn, "WHERE publication_id IS NOT NULL ORDER BY inbox_id DESC LIMIT 1")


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


def publication_source_key(record: OwnerTurnRecord) -> str:
    return f"meiva.owner-turn.reply.v1:{record.inbox_operation_id}"


def has_published_reply(conn: Connection, fact: OwnerInboundFact, generation: int) -> bool:
    record = read_turn(conn, fact.receipt.inbox_id) if has_turn_schema(conn) else None
    return (
        record is not None
        and record.generation == generation
        and record.matches(fact.receipt)
        and reply_publication_timestamp(conn, record) is not None
    )


def reply_publication_timestamp(conn: Connection, record: OwnerTurnRecord) -> str | None:
    if (
        record.status is not OwnerTurnStatus.COMPLETED
        or record.publication_id is None
        or record.result is None
        or record.result.reply_ref is None
    ):
        return None
    query = conn.execute(
        "SELECT created_at FROM agent_publications "
        "WHERE id = ? AND source_key = ? AND runtime_source_key = ? AND mode = ?",
        (
            record.publication_id,
            publication_source_key(record),
            publication_key(record),
            record.result.reply_mode or "naive",
        ),
    )
    match object_of(query.fetchone):
        case (str() as created_at,):
            return created_at
        case _:
            return None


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
