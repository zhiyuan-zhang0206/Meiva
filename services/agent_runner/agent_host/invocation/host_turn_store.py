import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from sqlite3 import Connection

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.sqlite_store import HostInboundFact, read_inbound_received_times
from base.db.sqlite.agent_migration import migrate_agent_db
from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.host_turn_failure_detail import (
    record_failure_detail,
    with_failure_detail,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    LEGACY_HARNESS_TURN_KIND,
    HostTurnFailure,
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_turns (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox (id),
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
    "result_json, publication_id, failure_reason FROM host_turns"
)


_WORK_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_turn_work_items (
    inbox_id INTEGER NOT NULL REFERENCES host_turns(inbox_id),
    generation INTEGER NOT NULL,
    item_id TEXT NOT NULL,
    item_json TEXT NOT NULL,
    ordinal INTEGER,
    UNIQUE (generation, inbox_id, item_id)
) STRICT
"""
_TIMING_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_turn_timing (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_turns(inbox_id),
    started_at TEXT NOT NULL,
    ended_at TEXT
) STRICT
"""


def _has_column(conn: Connection, table: str, column: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM pragma_table_info(?) WHERE name = ?", (table, column)
        ).fetchone()
        is not None
    )


def _ensure_work_schema(conn: Connection) -> None:
    if not _table_exists(conn, "host_turn_work_items"):
        _ = migrate_agent_db(conn)
        _ = conn.execute(_WORK_SCHEMA)
    if not _has_column(conn, "host_turn_work_items", "ordinal"):
        _ = conn.execute("ALTER TABLE host_turn_work_items ADD COLUMN ordinal INTEGER")


def write_work_step(
    conn: Connection,
    generation: int,
    inbox_id: int,
    item: TimelineItem,
    *,
    ordinal: int | None = None,
) -> bool:
    if not conn.in_transaction:
        raise ValueError("A Chat work item requires the current turn transaction")
    _ensure_work_schema(conn)
    cursor = conn.execute(
        """
        INSERT INTO host_turn_work_items (inbox_id, generation, item_id, item_json, ordinal)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (generation, inbox_id, item_id) DO UPDATE SET
            item_json = excluded.item_json,
            ordinal = COALESCE(host_turn_work_items.ordinal, excluded.ordinal)
        WHERE host_turn_work_items.item_json <> excluded.item_json
           OR (host_turn_work_items.ordinal IS NULL AND excluded.ordinal IS NOT NULL)
        """,
        (inbox_id, generation, item.item_id, item.model_dump_json(exclude_none=True), ordinal),
    )
    return cursor.rowcount == 1


def read_work_steps(
    conn: Connection, generation: int, inbox_ids: Sequence[int]
) -> dict[int, tuple[TimelineItem, ...]]:
    if not inbox_ids or not _table_exists(conn, "host_turn_work_items"):
        return {}
    order_clause = (
        "ORDER BY inbox_id, COALESCE(ordinal, rowid), rowid"
        if _has_column(conn, "host_turn_work_items", "ordinal")
        else "ORDER BY inbox_id, rowid"
    )
    rows = object_sequence(
        conn.execute(
            f"""
        SELECT inbox_id, item_json FROM host_turn_work_items
        WHERE generation = ? AND inbox_id IN (SELECT value FROM json_each(?))
        {order_clause}
        """,  # noqa: S608
            (generation, json.dumps(tuple(inbox_ids))),
        ).fetchall()
    )
    grouped: dict[int, list[TimelineItem]] = {}
    for row in rows:
        match row:
            case (int() as inbox_id, str() as item_json):
                grouped.setdefault(inbox_id, []).append(TimelineItem.model_validate_json(item_json))
            case _:
                raise ValueError("Invalid Chat work item row")
    return {inbox: tuple(items) for inbox, items in grouped.items()}


def _table_exists(conn: Connection, name: str) -> bool:
    query = "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?"
    return conn.execute(query, (name,)).fetchone() is not None


def start_turn_timing(conn: Connection, inbox_id: int, now: datetime) -> None:
    _ = migrate_agent_db(conn)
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


def record_directory_activity(conn: Connection, happened_at: datetime) -> None:
    if not conn.in_transaction or happened_at.utcoffset() is None:
        raise ValueError("directory activity requires a committed turn transaction and aware clock")
    _ = migrate_agent_db(conn)
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS host_directory_activity (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            revision INTEGER NOT NULL CHECK (revision > 0),
            last_active_at TEXT NOT NULL
        ) STRICT
        """)
    _ = conn.execute(
        """
        INSERT INTO host_directory_activity (singleton, revision, last_active_at) VALUES (1, 1, ?)
        ON CONFLICT(singleton) DO UPDATE SET
            revision = revision + 1, last_active_at = max(last_active_at, excluded.last_active_at)
        """,
        (happened_at.astimezone(UTC).isoformat(timespec="microseconds"),),
    )


def read_directory_activity(conn: Connection) -> tuple[int, datetime] | None:
    table = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_directory_activity'"
    )
    if table.fetchone() is None:
        return None
    found = conn.execute("SELECT revision, last_active_at FROM host_directory_activity")
    match object_of(found.fetchall):
        case [(int() as revision, str() as timestamp)] if revision > 0:
            parsed = datetime.fromisoformat(timestamp)
            if parsed.utcoffset() is not None:
                return revision, parsed
        case _:
            pass
    raise ValueError("directory activity projection is malformed")


def ensure_turn_schema(conn: Connection) -> None:
    _ = migrate_agent_db(conn)
    _ = conn.execute(_SCHEMA)


def upgrade_turn_schema_for_interruption(conn: Connection) -> None:
    if not conn.in_transaction:
        raise ValueError("turn journal upgrade requires a Host write transaction")
    _ = migrate_agent_db(conn)
    actual = object_of(
        conn.execute(
            "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = 'host_turns'"
        ).fetchone
    )
    match actual:
        case (str() as sql,):
            schema = (
                sql.strip()
                .replace('CREATE TABLE "host_turns"', "CREATE TABLE host_turns", 1)
                .replace('REFERENCES "host_inbox"', "REFERENCES host_inbox", 1)
            )
        case _:
            raise ValueError("turn journal does not have a valid table definition")
    if schema == _stored_turn_schema(_SCHEMA):
        return
    if schema != _stored_turn_schema(_PRE_INTERRUPTION_SCHEMA):
        raise ValueError("turn journal does not match the supported legacy schema")
    if object_of(conn.execute("PRAGMA foreign_keys").fetchone) != (0,):
        raise ValueError(
            "turn journal upgrade requires a Host connection with foreign keys disabled"
        )
    _rebuild_turn_journal(conn)
    if object_of(conn.execute("PRAGMA foreign_key_check").fetchone) is not None or object_of(
        conn.execute("PRAGMA integrity_check").fetchall
    ) != [("ok",)]:
        raise ValueError("turn journal upgrade failed SQLite integrity checks")


def _stored_turn_schema(statement: str) -> str:
    return statement.strip().replace("IF NOT EXISTS host_turns", "host_turns", 1)


def _rebuild_turn_journal(conn: Connection) -> None:
    objects = object_sequence(
        conn.execute(
            "SELECT sql FROM sqlite_schema WHERE tbl_name = 'host_turns' "
            "AND type IN ('index', 'trigger') AND sql IS NOT NULL ORDER BY type, name"
        ).fetchall()
    )
    _ = conn.execute(_SCHEMA.replace("IF NOT EXISTS host_turns", "host_turns_upgrade", 1))
    _ = conn.execute(
        f"INSERT INTO host_turns_upgrade ({_COLUMNS}) SELECT {_COLUMNS} FROM host_turns"  # noqa: S608
    )
    if (
        object_of(
            conn.execute(
                f"SELECT {_COLUMNS} FROM host_turns EXCEPT SELECT {_COLUMNS} FROM host_turns_upgrade"  # noqa: S608
            ).fetchone
        )
        is not None
    ):
        raise ValueError("turn journal upgrade changed existing turn rows")
    _ = conn.execute("DROP TABLE host_turns")
    _ = conn.execute("ALTER TABLE host_turns_upgrade RENAME TO host_turns")
    for row in objects:
        match row:
            case (str() as sql,):
                _ = conn.execute(sql)
            case _:
                raise ValueError("turn journal has an invalid schema object")


def has_turn_schema(conn: Connection) -> bool:
    return object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_turns'"
        ).fetchone
    ) == (1,)


def read_turn(conn: Connection, inbox_id: int) -> HostTurnRecord | None:
    record = _read(conn, "WHERE inbox_id = ?", (inbox_id,))
    return None if record is None else _with_cancel_request(conn, record)


def record_cancel_request(conn: Connection, record: HostTurnRecord) -> HostTurnRecord:
    if record.status is not HostTurnStatus.RUNNING:
        return record
    _ = migrate_agent_db(conn)
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS host_turn_cancel_requests (
            inbox_id INTEGER PRIMARY KEY REFERENCES host_turns(inbox_id)
        ) STRICT
        """)
    _ = conn.execute(
        "INSERT INTO host_turn_cancel_requests (inbox_id) VALUES (?) "
        "ON CONFLICT(inbox_id) DO NOTHING",
        (record.inbox_id,),
    )
    return replace(record, cancel_requested=True)


def _with_cancel_request(conn: Connection, record: HostTurnRecord) -> HostTurnRecord:
    record = with_failure_detail(conn, record)
    if not _table_exists(conn, "host_turn_cancel_requests"):
        return record
    found = object_of(
        conn.execute(
            "SELECT 1 FROM host_turn_cancel_requests WHERE inbox_id = ?", (record.inbox_id,)
        ).fetchone
    )
    return replace(record, cancel_requested=found == (1,))


def latest_turn(conn: Connection) -> HostTurnRecord | None:
    if _table_exists(conn, "host_turn_steering"):
        root = _read(
            conn,
            """WHERE status IN ('running', 'reconciliation_required')
               AND inbox_id IN (
                   SELECT foreground_id FROM host_turn_steering
                   UNION SELECT inbox_id FROM host_turn_steering
               )
               ORDER BY CASE WHEN inbox_id IN (
                   SELECT foreground_id FROM host_turn_steering
               ) THEN 0 ELSE 1 END, inbox_id ASC LIMIT 1""",
        )
        if root is not None:
            return root
    return _read(conn, "ORDER BY inbox_id DESC LIMIT 1")


def latest_turn_with_reply(conn: Connection) -> HostTurnRecord | None:
    return _read(conn, "WHERE publication_id IS NOT NULL ORDER BY publication_id DESC LIMIT 1")


def latest_completed(conn: Connection) -> HostTurnRecord | None:
    return _read(
        conn, "WHERE status = ? ORDER BY inbox_id DESC LIMIT 1", (HostTurnStatus.COMPLETED,)
    )


def set_running(conn: Connection, inbound: HostInboundFact, *, generation: int) -> HostTurnRecord:
    receipt = inbound.receipt
    record = HostTurnRecord(
        receipt.inbox_id,
        receipt.inbox_operation_id,
        receipt.digest,
        generation,
        HostTurnStatus.RUNNING,
    )
    _ = conn.execute(
        """
        INSERT INTO host_turns (inbox_id, inbox_operation_id, receipt_digest, generation, status)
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


# domain-owner-ok: agent_publications stores this prefix; renaming it re-publishes replies
_REPLY_PUBLICATION_DOMAIN = "meiva.owner-turn.reply.v1"


def publication_key(record: HostTurnRecord) -> bytes:
    return sha256(
        _REPLY_PUBLICATION_DOMAIN.encode() + b"\0" + bytes.fromhex(record.inbox_operation_id)
    ).digest()


def publication_source_key(record: HostTurnRecord) -> str:
    return f"{_REPLY_PUBLICATION_DOMAIN}:{record.inbox_operation_id}"


def has_published_reply(conn: Connection, fact: HostInboundFact, generation: int) -> bool:
    record = read_turn(conn, fact.receipt.inbox_id) if has_turn_schema(conn) else None
    return (
        record is not None
        and record.generation == generation
        and record.matches(fact.receipt)
        and reply_publication_timestamp(conn, record) is not None
    )


def reply_publication_timestamp(conn: Connection, record: HostTurnRecord) -> str | None:
    if (
        record.status is not HostTurnStatus.COMPLETED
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
    conn: Connection, expected: HostTurnRecord, terminal: HostTurnRecord
) -> HostTurnRecord:
    cursor = conn.execute(
        """
        UPDATE host_turns SET status = ?, result_json = ?, publication_id = ?,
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
        raise RuntimeError("host turn claim no longer matches the journal")
    record_failure_detail(conn, terminal)
    return _with_cancel_request(conn, terminal)


def _read(
    conn: Connection, predicate: str, values: tuple[object, ...] = ()
) -> HostTurnRecord | None:
    row = object_of(conn.execute(f"{_SELECT} {predicate}", values).fetchone)
    return None if row is None else _record(row)


def _record(row: object) -> HostTurnRecord:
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
                None if result_json is None else HostTurnResult.model_validate_json(result_json)
            )
            if (publication_id is not None) != (
                result is not None and result.reply_ref is not None
            ):
                raise ValueError("stored host turn publication does not match its reply reference")
            return HostTurnRecord(
                inbox_id,
                operation_id,
                digest,
                generation,
                HostTurnStatus(raw_status),
                result,
                publication_id,
                None if raw_failure is None else HostTurnFailure(raw_failure),
            )
        case _:
            raise ValueError("malformed host turn journal row")


def reserve_steered_turn(
    conn: Connection, foreground: HostTurnRecord, turn: HostTurnRecord
) -> None:
    _ = migrate_agent_db(conn)
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS host_turn_steering (
            inbox_id INTEGER PRIMARY KEY REFERENCES host_turns(inbox_id),
            foreground_id INTEGER NOT NULL REFERENCES host_turns(inbox_id),
            in_context INTEGER NOT NULL DEFAULT 0 CHECK (in_context IN (0, 1))
        ) STRICT
        """)
    _ = conn.execute(
        "INSERT INTO host_turn_steering (inbox_id, foreground_id) VALUES (?, ?)",
        (turn.inbox_id, foreground.inbox_id),
    )


def steered_turns(conn: Connection, foreground_id: int) -> tuple[HostTurnRecord, ...]:
    if not _table_exists(conn, "host_turn_steering"):
        return ()
    rows = object_sequence(
        conn.execute(
            f"""{_SELECT} WHERE inbox_id IN (
            SELECT inbox_id FROM host_turn_steering WHERE foreground_id = ?
        ) ORDER BY inbox_id""",  # noqa: S608
            (foreground_id,),
        ).fetchall()
    )
    return tuple(_with_cancel_request(conn, _record(row)) for row in rows)


def steered_foreground(conn: Connection, inbox_id: int) -> tuple[int, bool] | None:
    if not _table_exists(conn, "host_turn_steering"):
        return None
    match object_of(
        conn.execute(
            "SELECT foreground_id, in_context FROM host_turn_steering WHERE inbox_id = ?",
            (inbox_id,),
        ).fetchone
    ):
        case (int() as foreground, int() as in_context):
            return foreground, bool(in_context)
        case _:
            return None


def accept_steered_turn(conn: Connection, turn: HostTurnRecord) -> None:
    _ = conn.execute(
        "UPDATE host_turn_steering SET in_context = 1 WHERE inbox_id = ?", (turn.inbox_id,)
    )


def release_steered_turn(conn: Connection, turn: HostTurnRecord) -> None:
    removed = conn.execute(
        "DELETE FROM host_turn_steering WHERE inbox_id = ? AND in_context = 0",
        (turn.inbox_id,),
    )
    if removed.rowcount != 1:
        raise ValueError("Only a steering reservation without context evidence can be released")
    _ = conn.execute("DELETE FROM host_turns WHERE inbox_id = ?", (turn.inbox_id,))


def finish_steered_group(
    conn: Connection,
    root: HostTurnRecord,
    terminal: HostTurnRecord,
    finish: Callable[[Connection, HostTurnRecord, HostTurnRecord], HostTurnRecord],
    results: dict[str, HostTurnResult] | None = None,
    *,
    settle_unconfirmed_interrupted: bool = False,
) -> HostTurnRecord:
    children = steered_turns(conn, root.inbox_id)
    if not children:
        return finish(conn, root, terminal)
    if terminal.failure_reason is HostTurnFailure.NOT_SUBMITTED:
        raise ValueError("An active steering cohort may already have entered provider context")
    verified = results or {}
    if terminal.result is not None and results is None:
        keys = (root.inbox_operation_id, *(turn.inbox_operation_id for turn in children))
        verified = reconciled_outcomes(terminal.result, keys)
    if (proven := verified.get(root.inbox_operation_id)) is not None:
        terminal = replace(
            root, status=HostTurnStatus.COMPLETED, failure_reason=None, result=proven
        )
    settled = finish(conn, root, terminal)
    for child in children:
        if child.status in (HostTurnStatus.RUNNING, HostTurnStatus.RECONCILIATION_REQUIRED):
            binding = steered_foreground(conn, child.inbox_id)
            failure = _steered_failure(
                settled.failure_reason,
                binding,
                settle_unconfirmed_interrupted=settle_unconfirmed_interrupted,
            )
            record = _steered_outcome(child, verified.get(child.inbox_operation_id), failure)
            _ = finish(conn, child, record)
    return settled


def _steered_failure(
    failure: HostTurnFailure | None,
    binding: tuple[int, bool] | None,
    *,
    settle_unconfirmed_interrupted: bool = False,
) -> HostTurnFailure | None:
    if (
        not settle_unconfirmed_interrupted
        and failure is HostTurnFailure.INTERRUPTED
        and (binding is None or not binding[1])
    ):
        return HostTurnFailure.EXECUTION_UNCERTAIN
    return failure


def _steered_outcome(
    child: HostTurnRecord, result: HostTurnResult | None, failure: HostTurnFailure | None
) -> HostTurnRecord:
    if result is not None:
        return replace(child, status=HostTurnStatus.COMPLETED, failure_reason=None, result=result)
    if failure is HostTurnFailure.INTERRUPTED:
        return replace(child, status=HostTurnStatus.FAILED, failure_reason=failure)
    reason = (
        HostTurnFailure.DAEMON_RESTART
        if failure is HostTurnFailure.DAEMON_RESTART
        else HostTurnFailure.EXECUTION_UNCERTAIN
    )
    return replace(child, status=HostTurnStatus.RECONCILIATION_REQUIRED, failure_reason=reason)


def reconciled_outcomes(result: HostTurnResult, keys: tuple[str, ...]) -> dict[str, HostTurnResult]:
    if result.input_keys != keys:
        raise ValueError("Reconciliation must prove every submitted steering receipt")
    outcomes = dict.fromkeys(keys, result.model_copy(update={"reply_ref": None}))
    outcomes[keys[-1]] = result
    return outcomes


@dataclass(frozen=True, slots=True)
class HostTimelineEntry:
    turn: HostTurnRecord | None
    fact: HostInboundFact
    work_steps: tuple[TimelineItem, ...]
    may_replay_work: bool
    received_at: str | None = None
    reply_created_at: str | None = None
    timing: tuple[str, str | None] | None = None
    foreground_inbox_id: int | None = None


def read_steered_foregrounds(conn: Connection, inbox_ids: Sequence[int]) -> dict[int, int]:
    if not inbox_ids or not _table_exists(conn, "host_turn_steering"):
        return {}
    rows = object_sequence(
        conn.execute(
            """
        SELECT inbox_id, foreground_id FROM host_turn_steering
        WHERE inbox_id IN (SELECT value FROM json_each(?))
        """,
            (json.dumps(tuple(inbox_ids)),),
        ).fetchall()
    )
    result: dict[int, int] = {}
    for row in rows:
        match row:
            case (int() as inbox_id, int() as foreground_id):
                result[inbox_id] = foreground_id
            case _:
                raise ValueError("Invalid Chat steering row")
    return result


def _turn_for_fact(
    conn: Connection, fact: HostInboundFact, *, exists: bool, generation: int
) -> HostTurnRecord | None:
    record = read_turn(conn, fact.receipt.inbox_id) if exists else None
    if fact.receipt.generation > generation or (
        record is not None and record.generation > generation
    ):
        raise ValueError("inbox or turn receipt belongs to an uncommitted generation")
    if record is not None and not record.matches(fact.receipt):
        raise ValueError("host turn no longer matches its accepted inbox receipt")
    if record is not None and record.status is HostTurnStatus.RUNNING:
        steering = steered_foreground(conn, record.inbox_id)
        if steering is not None and not steering[1]:
            return None
    return record


def _orphan_steered_carriers(
    claimed: Sequence[tuple[HostTurnRecord | None, HostInboundFact]],
    steered: dict[int, int],
    page_ids: set[int],
    generation: int,
) -> dict[int, int]:
    carriers: dict[int, int] = {}
    for turn, fact in claimed:
        if turn is None or turn.generation != generation:
            continue
        fg_id = steered.get(fact.receipt.inbox_id)
        if fg_id is None or fg_id in page_ids:
            continue
        prior = carriers.get(fg_id)
        if prior is None or fact.receipt.inbox_id < prior:
            carriers[fg_id] = fact.receipt.inbox_id
    return carriers


def _entry_work_steps(
    inbox_id: int,
    fg_id: int | None,
    steps: dict[int, tuple[TimelineItem, ...]],
    orphan_carriers: dict[int, int],
) -> tuple[TimelineItem, ...]:
    work = steps.get(inbox_id, ())
    if work or fg_id is None or orphan_carriers.get(fg_id) != inbox_id:
        return work
    return steps.get(fg_id, ())


def _without_unclaimed_legacy(
    claimed: Iterable[tuple[HostTurnRecord | None, HostInboundFact]],
) -> tuple[tuple[HostTurnRecord | None, HostInboundFact], ...]:
    return tuple(
        pair for pair in claimed if pair[0] is not None or pair[1].kind != LEGACY_HARNESS_TURN_KIND
    )


def timeline_entries(
    conn: Connection,
    facts: Sequence[HostInboundFact],
    generation: int,
    *,
    may_replay_work: bool,
) -> tuple[HostTimelineEntry, ...]:
    exists = has_turn_schema(conn)
    claimed = _without_unclaimed_legacy(
        (_turn_for_fact(conn, fact, exists=exists, generation=generation), fact) for fact in facts
    )
    page_ids = {fact.receipt.inbox_id for _, fact in claimed}
    steered = read_steered_foregrounds(conn, tuple(page_ids))
    orphan_carriers = _orphan_steered_carriers(claimed, steered, page_ids, generation)
    owned_ids = [
        turn.inbox_id for turn, _ in claimed if turn is not None and turn.generation == generation
    ]
    steps = read_work_steps(conn, generation, tuple(dict.fromkeys((*owned_ids, *orphan_carriers))))
    received = read_inbound_received_times(conn, tuple(fact.receipt.inbox_id for fact in facts))
    timings = read_turn_timings(conn, tuple(fact.receipt.inbox_id for fact in facts))
    entries: list[HostTimelineEntry] = []
    for turn, fact in claimed:
        inbox_id = fact.receipt.inbox_id
        fg_id = None if turn is None else steered.get(inbox_id)
        work = _entry_work_steps(inbox_id, fg_id, steps, orphan_carriers)
        published = None if turn is None else reply_publication_timestamp(conn, turn)
        replay = (
            may_replay_work
            and turn is not None
            and turn.generation == generation
            and turn.result is not None
        )
        entries.append(
            HostTimelineEntry(
                turn,
                fact,
                work,
                replay,
                received.get(inbox_id),
                published,
                timings.get(inbox_id),
                fg_id,
            )
        )
    return tuple(entries)
