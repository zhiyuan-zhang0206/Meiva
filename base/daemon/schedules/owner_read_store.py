from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from sqlite3 import Connection

from base.host.boundary.untyped import object_of

from .occurrence import OccurrenceKey, canonical_nominal_fire_at


class ScheduleReadUnavailableError(RuntimeError): ...


class ScheduleError(StrEnum):
    IMPORTED = "Schedule error from the previous owner (details withheld)"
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


_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS owner_schedule_read_scope (
        singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
        machine TEXT NOT NULL,
        owner_agent_id INTEGER,
        generation INTEGER NOT NULL CHECK(generation >= 0),
        revision INTEGER NOT NULL CHECK(revision > 0)
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS owner_schedule_read_entries (
        schedule_id INTEGER PRIMARY KEY,
        payload TEXT NOT NULL CHECK(json_valid(payload))
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS owner_schedule_read_runtime (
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
_TRACKED = (
    "owner_schedule_definitions",
    "schedule_occurrences",
    "owner_schedule_read_entries",
    "owner_schedule_read_runtime",
)


def install_read_store(conn: Connection) -> None:
    if not conn.in_transaction:
        raise ValueError("schedule read store must be initialized in its owner transaction")
    for statement in _TABLES:
        _ = conn.execute(statement)
    for table in _TRACKED:
        for event in ("INSERT", "UPDATE", "DELETE"):
            _ = conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {table}_revision_{event.lower()}
                AFTER {event} ON {table}
                BEGIN
                  UPDATE owner_schedule_read_scope SET revision=revision+1 WHERE singleton=1;
                END
            """)  # noqa: S608


def read_scope(conn: Connection) -> tuple[str, int | None, int, int] | None:
    schema = object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='owner_schedule_read_scope'"
        ).fetchone
    )
    if schema is None:
        return None
    row = object_of(
        conn.execute(
            "SELECT machine,owner_agent_id,generation,revision FROM owner_schedule_read_scope"
        ).fetchone
    )
    match row:
        case None:
            return None
        case str() as machine, (int() | None) as agent, int() as generation, int() as revision:
            return machine, agent, generation, revision
        case _:
            raise ScheduleReadUnavailableError("invalid schedule read scope")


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
    scope = read_scope(conn)
    if scope is None:
        return
    machine, alias, held_generation, revision = scope
    if alias is None or alias < 1:
        raise ScheduleReadUnavailableError("schedule read handoff requires an Agent scope")
    if already_active and (machine, held_generation) == (target, generation + 1):
        return
    if (machine, held_generation) != (source, generation):
        raise ScheduleReadUnavailableError("schedule read scope differs from the signed transfer")
    updated = conn.execute(
        """
        UPDATE owner_schedule_read_scope SET machine=?,generation=?,revision=revision+1
        WHERE singleton=1 AND machine=? AND owner_agent_id=? AND generation=? AND revision=?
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
        "INSERT INTO owner_schedule_read_runtime VALUES (?, ?, ?, ?, NULL, NULL)",
        (*key.as_tuple(), generation, admitted.isoformat()),
    )


def read_runtime_evidence(
    conn: Connection, key: OccurrenceKey, generation: int
) -> RuntimeEvidence | None:
    row = object_of(
        conn.execute(
            "SELECT admitted_at,finished_at,outcome FROM owner_schedule_read_runtime "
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
        "UPDATE owner_schedule_read_runtime SET finished_at=?,outcome=? "
        "WHERE schedule_id=? AND nominal_fire_at=? AND generation=?",
        (finished.isoformat(), outcome.value, *key.as_tuple(), generation),
    )
