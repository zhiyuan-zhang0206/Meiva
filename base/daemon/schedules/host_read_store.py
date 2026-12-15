from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from sqlite3 import Connection

from base.db.sqlite.agent_migration import migrate_agent_db
from base.host.boundary.untyped import object_of, object_sequence

from .occurrence import OccurrenceKey, canonical_nominal_fire_at


class ScheduleReadUnavailableError(RuntimeError): ...


class ScheduleError(StrEnum):
    IMPORTED = "Schedule error from the previous host (details withheld)"
    FAILED = "Schedule script exited unsuccessfully"
    TIMEOUT = "Schedule execution timed out"
    UNKNOWN = "Schedule execution outcome is unknown"
    CONFIGURATION = "Schedule launch configuration is unavailable"


class ScheduleOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"
    TIMEOUT = "timeout"


@dataclass(frozen=True, slots=True)
class RuntimeEvidence:
    started_at: datetime
    finished_at: datetime | None
    outcome: ScheduleOutcome | None


@dataclass(frozen=True, slots=True)
class ScheduleRuntimeRun:
    schedule_id: str
    nominal_fire_at: datetime
    generation: int
    admitted_at: datetime
    finished_at: datetime | None
    outcome: ScheduleOutcome | None


_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS host_schedule_read_scope (
        singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
        machine TEXT NOT NULL,
        host_agent_id INTEGER,
        generation INTEGER NOT NULL CHECK(generation >= 0),
        revision INTEGER NOT NULL CHECK(revision > 0)
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS host_schedule_read_entries (
        schedule_id INTEGER PRIMARY KEY,
        payload TEXT NOT NULL CHECK(json_valid(payload))
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS host_schedule_read_runtime (
        schedule_id TEXT NOT NULL,
        nominal_fire_at TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK(generation >= 0),
        admitted_at TEXT NOT NULL,
        finished_at TEXT,
        outcome TEXT,
        CHECK((finished_at IS NULL) = (outcome IS NULL)),
        PRIMARY KEY(schedule_id,nominal_fire_at,generation)
    ) STRICT, WITHOUT ROWID
    """,
)
_READ_ENTRIES = "host_schedule_read_entries"
_READ_RUNTIME = "host_schedule_read_runtime"
_READ_TABLES = ("host_schedule_read_scope", _READ_ENTRIES, _READ_RUNTIME)
_TRACKED = ("host_schedule_definitions", "schedule_occurrences", _READ_ENTRIES, _READ_RUNTIME)
_REVISION_TRIGGERS = tuple(
    (table, event, f"{table}_revision_{event.lower()}")
    for table in _TRACKED
    for event in ("INSERT", "UPDATE", "DELETE")
)
_SEAL_SCHEMA = {
    *(("table", table) for table in _READ_TABLES),
    *(("trigger", name) for _, _, name in _REVISION_TRIGGERS),
}
_SEAL_NAMES = frozenset(name for _, name in _SEAL_SCHEMA)


def install_read_store(conn: Connection) -> None:
    if not conn.in_transaction:
        raise ValueError("schedule read store must be initialized in its host transaction")
    _ = migrate_agent_db(conn)
    for statement in _TABLES:
        _ = conn.execute(statement)
    for table, event, name in _REVISION_TRIGGERS:
        _ = conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS {name}
            AFTER {event} ON {table}
            BEGIN
              UPDATE host_schedule_read_scope SET revision=revision+1 WHERE singleton=1;
            END
        """)  # noqa: S608


def read_scope(conn: Connection) -> tuple[str, int | None, int, int] | None:
    schema = object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='host_schedule_read_scope'"
        ).fetchone
    )
    if schema is None:
        return None
    row = object_of(
        conn.execute(
            "SELECT machine,host_agent_id,generation,revision FROM host_schedule_read_scope"
        ).fetchone
    )
    match row:
        case None:
            return None
        case str() as machine, (int() | None) as agent, int() as generation, int() as revision:
            return machine, agent, generation, revision
        case _:
            raise ScheduleReadUnavailableError("invalid schedule read scope")


def require_schedule_read_seal(
    conn: Connection,
) -> tuple[str, int | None, int, int] | None:
    rows = object_sequence(conn.execute("SELECT type, name FROM sqlite_schema").fetchall())
    footprint: set[tuple[str, str]] = set()
    for row in rows:
        match row:
            case (str() as kind, str() as name):
                if name in _SEAL_NAMES:
                    footprint.add((kind, name))
            case _:
                raise ScheduleReadUnavailableError("invalid schedule read schema evidence")
    if not footprint:
        return None
    scope = read_scope(conn) if footprint == _SEAL_SCHEMA else None
    if scope is None:
        raise ScheduleReadUnavailableError("schedule read store has incomplete coverage sealing")
    if scope[1] is None or scope[1] < 1:
        raise ScheduleReadUnavailableError("schedule read handoff requires an Agent scope")
    return scope


def rebind_schedule_reads(
    conn: Connection,
    *,
    source: str,
    target: str,
    generation: int,
    already_active: bool,
) -> None:
    if not conn.in_transaction:
        raise ScheduleReadUnavailableError("schedule read handoff requires a write transaction")
    scope = require_schedule_read_seal(conn)
    if scope is None:
        return
    machine, alias, held_generation, revision = scope
    if already_active and (machine, held_generation) == (target, generation + 1):
        return
    if (machine, held_generation) != (source, generation):
        raise ScheduleReadUnavailableError("schedule read scope differs from the signed transfer")
    updated = conn.execute(
        """
        UPDATE host_schedule_read_scope SET machine=?,generation=?,revision=revision+1
        WHERE singleton=1 AND machine=? AND host_agent_id=? AND generation=? AND revision=?
        """,
        (target, generation + 1, source, alias, generation, revision),
    )
    if updated.rowcount != 1:
        raise ScheduleReadUnavailableError("schedule read scope was not rebound")


def record_schedule_admission(
    conn: Connection, key: OccurrenceKey, generation: int, *, admitted_at: datetime | None
) -> None:
    if admitted_at is None:
        return
    scope = read_scope(conn)
    if scope is None:
        return
    if not conn.in_transaction or scope[2] != generation:
        raise ScheduleReadUnavailableError("schedule read scope differs from admitted generation")
    admitted = canonical_nominal_fire_at(admitted_at)
    _ = conn.execute(
        "INSERT INTO host_schedule_read_runtime "
        "(schedule_id, nominal_fire_at, generation, admitted_at, finished_at, outcome) "
        "VALUES (?, ?, ?, ?, NULL, NULL)",
        (*key.as_tuple(), generation, admitted.isoformat()),
    )


def read_runtime_evidence(
    conn: Connection, key: OccurrenceKey, generation: int
) -> RuntimeEvidence | None:
    row = object_of(
        conn.execute(
            "SELECT admitted_at,finished_at,outcome FROM host_schedule_read_runtime "
            "WHERE schedule_id=? AND nominal_fire_at=? AND generation=?",
            (*key.as_tuple(), generation),
        ).fetchone
    )
    match row:
        case None:
            return None
        case str() as admitted, None, None:
            return RuntimeEvidence(datetime.fromisoformat(admitted), None, None)
        case str() as admitted, str() as finished, str() as outcome:
            return RuntimeEvidence(
                datetime.fromisoformat(admitted),
                datetime.fromisoformat(finished),
                ScheduleOutcome(outcome),
            )
        case _:
            raise ScheduleReadUnavailableError("invalid schedule run evidence")


def record_schedule_outcome(
    conn: Connection,
    key: OccurrenceKey,
    generation: int,
    *,
    finished_at: datetime,
    outcome: ScheduleOutcome,
) -> None:
    scope = read_scope(conn)
    if scope is None:
        return
    if not conn.in_transaction or scope[2] != generation:
        raise ScheduleReadUnavailableError("schedule outcome belongs to another read scope")
    evidence = read_runtime_evidence(conn, key, generation)
    if evidence is None:
        raise ScheduleReadUnavailableError("schedule outcome has no admitted read evidence")
    if evidence.outcome is outcome:
        return
    if evidence.outcome is not None and evidence.outcome not in {
        ScheduleOutcome.UNKNOWN,
        ScheduleOutcome.TIMEOUT,
    }:
        raise ScheduleReadUnavailableError("schedule outcome conflicts with durable evidence")
    finished = max(evidence.started_at, canonical_nominal_fire_at(finished_at))
    _ = conn.execute(
        "UPDATE host_schedule_read_runtime SET finished_at=?,outcome=? "
        "WHERE schedule_id=? AND nominal_fire_at=? AND generation=?",
        (finished.isoformat(), outcome.value, *key.as_tuple(), generation),
    )


def read_recent_schedule_runs(
    conn: Connection, schedule_id: int, *, limit: int = 50
) -> tuple[ScheduleRuntimeRun, ...]:
    if limit < 1:
        raise ValueError("schedule run limit must be positive")
    table = object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='host_schedule_read_runtime'"
        ).fetchone
    )
    if table is None:
        return ()
    rows = object_sequence(
        conn.execute(
            "SELECT schedule_id, nominal_fire_at, generation, admitted_at, finished_at, outcome "
            "FROM host_schedule_read_runtime "
            "WHERE schedule_id = ? "
            "ORDER BY admitted_at DESC, nominal_fire_at DESC, generation DESC "
            "LIMIT ?",
            (str(schedule_id), limit),
        ).fetchall()
    )
    runs: list[ScheduleRuntimeRun] = []
    for row in rows:
        match row:
            case (
                str() as sid,
                str() as nominal,
                int() as generation,
                str() as admitted,
                None,
                None,
            ):
                runs.append(
                    ScheduleRuntimeRun(
                        schedule_id=sid,
                        nominal_fire_at=datetime.fromisoformat(nominal),
                        generation=generation,
                        admitted_at=datetime.fromisoformat(admitted),
                        finished_at=None,
                        outcome=None,
                    )
                )
            case (
                str() as sid,
                str() as nominal,
                int() as generation,
                str() as admitted,
                str() as finished,
                str() as outcome,
            ):
                runs.append(
                    ScheduleRuntimeRun(
                        schedule_id=sid,
                        nominal_fire_at=datetime.fromisoformat(nominal),
                        generation=generation,
                        admitted_at=datetime.fromisoformat(admitted),
                        finished_at=datetime.fromisoformat(finished),
                        outcome=ScheduleOutcome(outcome),
                    )
                )
            case _:
                raise ScheduleReadUnavailableError("invalid schedule run evidence")
    return tuple(runs)
