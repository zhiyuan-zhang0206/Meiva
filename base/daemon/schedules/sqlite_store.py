from __future__ import annotations

from sqlite3 import Connection

from base.daemon.schedules.occurrence import OccurrenceKey, OccurrenceRecord, OccurrenceState
from base.host.boundary.untyped import object_of

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schedule_occurrences (
    schedule_id TEXT NOT NULL,
    nominal_fire_at TEXT NOT NULL,
    state TEXT NOT NULL,
    owner_generation INTEGER NOT NULL CHECK (owner_generation >= 0),
    PRIMARY KEY (schedule_id, nominal_fire_at)
) STRICT, WITHOUT ROWID
"""


def install_occurrence_schema(conn: Connection) -> None:
    _ = conn.execute(_SCHEMA)


def read_occurrence(conn: Connection, key: OccurrenceKey) -> OccurrenceRecord | None:
    query = conn.execute(
        """
        SELECT state, owner_generation
        FROM schedule_occurrences
        WHERE schedule_id = ? AND nominal_fire_at = ?
        """,
        key.as_tuple(),
    )
    match object_of(query.fetchone):
        case None:
            return None
        case (str() as state, int() as owner_generation):
            return OccurrenceRecord(key, OccurrenceState(state), owner_generation)
        case _:
            raise ValueError("invalid schedule occurrence row")


def insert_occurrence(conn: Connection, record: OccurrenceRecord) -> None:
    _ = conn.execute(
        """
        INSERT INTO schedule_occurrences (schedule_id, nominal_fire_at, state, owner_generation)
        VALUES (?, ?, ?, ?)
        """,
        (*record.key.as_tuple(), record.state.value, record.owner_generation),
    )


def update_occurrence(conn: Connection, record: OccurrenceRecord) -> None:
    changed = conn.execute(
        """
        UPDATE schedule_occurrences
        SET state = ?
        WHERE schedule_id = ? AND nominal_fire_at = ? AND owner_generation = ? AND state <> ?
        """,
        (
            record.state.value,
            *record.key.as_tuple(),
            record.owner_generation,
            OccurrenceState.COMPLETED.value,
        ),
    )
    if changed.rowcount != 1:
        raise RuntimeError("schedule occurrence is absent, terminal, or held by another generation")
