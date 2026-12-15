from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection

from base.daemon.schedules.occurrence import (
    ClaimStoreResult,
    CustodyGate,
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceState,
    OccurrenceTransition,
    TransitionStoreResult,
    evaluate_claim,
    evaluate_transition,
)
from base.db.sqlite.agent_migration import migrate_schedule_generation_columns
from base.host.boundary.untyped import object_of

from .host_read_store import record_schedule_admission

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schedule_occurrences (
    schedule_id TEXT NOT NULL,
    nominal_fire_at TEXT NOT NULL,
    state TEXT NOT NULL,
    host_generation INTEGER NOT NULL CHECK (host_generation >= 0),
    PRIMARY KEY (schedule_id, nominal_fire_at)
) STRICT, WITHOUT ROWID
"""


@dataclass(frozen=True, slots=True)
class MachineScheduleScope:
    cluster_id: str
    node_id: str
    paused: bool = False

    def bind(self, conn: Connection) -> None:
        if not conn.in_transaction:
            raise ValueError("machine schedule scope must be bound in a staging transaction")
        _ = conn.execute("""
            CREATE TABLE IF NOT EXISTS machine_schedule_scope (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                cluster_id TEXT NOT NULL,
                node_id TEXT NOT NULL,
                paused INTEGER NOT NULL CHECK(paused IN (0, 1))
            ) STRICT
            """)
        _ = conn.execute(
            "INSERT OR IGNORE INTO machine_schedule_scope VALUES (1, ?, ?, ?)",
            (self.cluster_id, self.node_id, int(self.paused)),
        )
        self.require(conn)

    def require(self, conn: Connection) -> None:
        row = conn.execute(
            "SELECT cluster_id, node_id, paused FROM machine_schedule_scope WHERE singleton = 1"
        )
        match object_of(row.fetchone):
            case (str() as cluster, str() as node, int() as paused):
                if (cluster, node) != (self.cluster_id, self.node_id):
                    raise ValueError(
                        "machine schedule database belongs to a different node or cluster"
                    )
                if paused != int(self.paused):
                    raise ValueError(
                        "machine schedule database has a different persisted pause state"
                    )
            case _:
                raise ValueError("machine schedule database scope is absent or malformed")


def install_occurrence_schema(conn: Connection) -> None:
    _ = migrate_schedule_generation_columns(conn)
    _ = conn.execute(_SCHEMA)


def read_occurrence(conn: Connection, key: OccurrenceKey) -> OccurrenceRecord | None:
    query = conn.execute(
        """
        SELECT state, host_generation
        FROM schedule_occurrences
        WHERE schedule_id = ? AND nominal_fire_at = ?
        """,
        key.as_tuple(),
    )
    match object_of(query.fetchone):
        case None:
            return None
        case (str() as state, int() as host_generation):
            return OccurrenceRecord(key, OccurrenceState(state), host_generation)
        case _:
            raise ValueError("invalid schedule occurrence row")


def insert_occurrence(conn: Connection, record: OccurrenceRecord) -> None:
    _ = conn.execute(
        """
        INSERT INTO schedule_occurrences (schedule_id, nominal_fire_at, state, host_generation)
        VALUES (?, ?, ?, ?)
        """,
        (*record.key.as_tuple(), record.state.value, record.host_generation),
    )


def update_occurrence(conn: Connection, record: OccurrenceRecord) -> None:
    changed = conn.execute(
        """
        UPDATE schedule_occurrences
        SET state = ?
        WHERE schedule_id = ? AND nominal_fire_at = ? AND host_generation = ? AND state <> ?
        """,
        (
            record.state.value,
            *record.key.as_tuple(),
            record.host_generation,
            OccurrenceState.COMPLETED.value,
        ),
    )
    if changed.rowcount != 1:
        raise RuntimeError("schedule occurrence is absent, terminal, or held by another generation")


def claim_occurrence(
    conn: Connection,
    key: OccurrenceKey,
    custody: CustodyGate,
    *,
    admitted_at: datetime | None = None,
) -> ClaimStoreResult:
    if not custody.is_host or custody.frozen:
        return ClaimStoreResult(evaluate_claim(key, None, custody), None, inserted=False)
    current = read_occurrence(conn, key)
    decision = evaluate_claim(key, current, custody)
    if decision.next_record is None:
        return ClaimStoreResult(decision, current, inserted=False)
    insert_occurrence(conn, decision.next_record)
    record_schedule_admission(conn, key, custody.host_generation, admitted_at=admitted_at)
    return ClaimStoreResult(decision, decision.next_record, inserted=True)


def transition_occurrence(
    conn: Connection,
    current: OccurrenceRecord,
    transition: OccurrenceTransition,
    custody: CustodyGate,
    *,
    expected_generation: int,
) -> TransitionStoreResult:
    decision = evaluate_transition(
        current,
        transition,
        custody,
        expected_generation=expected_generation,
    )
    if decision.next_record is None:
        return TransitionStoreResult(decision, current, transitioned=False)
    update_occurrence(conn, decision.next_record)
    return TransitionStoreResult(decision, decision.next_record, transitioned=True)
