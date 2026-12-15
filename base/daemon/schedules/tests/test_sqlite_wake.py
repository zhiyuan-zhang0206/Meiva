import sqlite3
from contextlib import closing
from datetime import UTC, datetime

from base.daemon.schedules.occurrence import (
    CustodyGate,
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceState,
)
from base.daemon.schedules.sqlite_store import (
    insert_occurrence,
    install_occurrence_schema,
    read_occurrence,
)
from base.daemon.schedules.sqlite_wake import prepare_wake_intent


def test_wake_retries_require_a_matching_intent_and_never_adopt_legacy_claims() -> None:
    when = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    known, legacy = OccurrenceKey("1", when), OccurrenceKey("2", when)
    original = CustodyGate(is_owner=True, frozen=False, owner_generation=0)
    successor = CustodyGate(is_owner=True, frozen=False, owner_generation=1)
    with closing(sqlite3.connect(":memory:", autocommit=True)) as conn:
        _ = conn.execute("BEGIN")
        install_occurrence_schema(conn)
        insert_occurrence(conn, OccurrenceRecord(legacy, OccurrenceState.CLAIMED, 0))
        assert prepare_wake_intent(conn, legacy, original, approval_digest="0" * 64) is None
        assert prepare_wake_intent(conn, known, original, approval_digest="0" * 64) == 0
        _ = conn.execute("COMMIT")

        _ = conn.execute("BEGIN")
        assert prepare_wake_intent(conn, known, original, approval_digest="1" * 64) is None
        assert prepare_wake_intent(conn, known, successor, approval_digest="0" * 64) is None
        assert prepare_wake_intent(conn, known, original, approval_digest="0" * 64) == 0
        assert read_occurrence(conn, legacy) == OccurrenceRecord(legacy, OccurrenceState.CLAIMED, 0)
        _ = conn.execute("COMMIT")


def test_wake_claim_and_intent_roll_back_together() -> None:
    key = OccurrenceKey("4", datetime(2026, 1, 2, 3, 4, tzinfo=UTC))
    custody = CustodyGate(is_owner=True, frozen=False, owner_generation=0)
    with closing(sqlite3.connect(":memory:", autocommit=True)) as conn:
        _ = conn.execute("BEGIN")
        install_occurrence_schema(conn)
        _ = conn.execute("COMMIT")

        _ = conn.execute("BEGIN")
        assert prepare_wake_intent(conn, key, custody, approval_digest="0" * 64) == 0
        _ = conn.execute("ROLLBACK")

        assert read_occurrence(conn, key) is None
        _ = conn.execute("BEGIN")
        assert prepare_wake_intent(conn, key, custody, approval_digest="1" * 64) == 0
        _ = conn.execute("COMMIT")
