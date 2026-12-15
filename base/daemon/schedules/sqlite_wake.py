from datetime import datetime
from sqlite3 import Connection

from base.daemon.schedules.occurrence import CustodyGate, OccurrenceKey, OccurrenceState
from base.daemon.schedules.sqlite_store import claim_occurrence, read_occurrence
from base.db.sqlite.agent_migration import migrate_schedule_generation_columns
from base.host.boundary.untyped import object_of


def prepare_wake_intent(
    conn: Connection,
    key: OccurrenceKey,
    custody: CustodyGate,
    *,
    approval_digest: str,
    admitted_at: datetime | None = None,
) -> int | None:
    if not conn.in_transaction:
        raise ValueError("schedule wake intent must share the occurrence transaction")
    if not custody.is_host or custody.frozen:
        return None
    _ = migrate_schedule_generation_columns(conn)
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS schedule_wake_intents (
            schedule_id TEXT NOT NULL,
            nominal_fire_at TEXT NOT NULL,
            host_generation INTEGER NOT NULL CHECK(host_generation >= 0),
            approval_digest TEXT NOT NULL,
            PRIMARY KEY(schedule_id, nominal_fire_at)
        ) STRICT, WITHOUT ROWID
        """)
    current = read_occurrence(conn, key)
    if current is not None:
        if (
            current.state is OccurrenceState.COMPLETED
            or current.host_generation != custody.host_generation
        ):
            return None
        held = conn.execute(
            "SELECT host_generation, approval_digest FROM schedule_wake_intents "
            "WHERE schedule_id = ? AND nominal_fire_at = ?",
            key.as_tuple(),
        )
        if object_of(held.fetchone) == (current.host_generation, approval_digest):
            return current.host_generation
        return None
    claim = claim_occurrence(conn, key, custody, admitted_at=admitted_at)
    if not claim.inserted or claim.record is None:
        return None
    _ = conn.execute(
        "INSERT INTO schedule_wake_intents "
        "(schedule_id, nominal_fire_at, host_generation, approval_digest) VALUES (?, ?, ?, ?)",
        (*key.as_tuple(), claim.record.host_generation, approval_digest),
    )
    return claim.record.host_generation
