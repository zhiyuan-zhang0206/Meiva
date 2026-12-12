import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from base.agents.to_user.delivery.read_state import (
    AdvanceSeen,
    ClearManualUnread,
    MarkManualUnread,
    PublicationAttention,
    PublicationReadState,
    ReadStateCommand,
    ReadStateOperationConflictError,
    apply_read_state,
    decode_read_state_command,
    import_seen_position,
    initialize_read_state,
    read_publication_attention,
    read_publication_feed_page,
    read_state,
)
from base.agents.to_user.delivery.sqlite_store import (
    StoredPublication,
    ensure_publication_schema,
    import_publications,
    latest_publication_id,
)
from base.db.sqlite.write import MIN_SQLITE_VERSION, write_transaction

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires the platform SQLite writer"
)


def apply(
    conn: sqlite3.Connection, command: ReadStateCommand, key: str, *, newest: int = 0
) -> PublicationReadState:
    return apply_read_state(
        conn,
        command,
        principal="reader",
        operation_key=key,
        latest_delivery_id=lambda _conn: newest,
    )


def test_mark_and_clear_leave_delivery_cursor_monotonic(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        initialize_read_state(conn)
        assert read_state(conn) == PublicationReadState(seen_id=0, manual_unread_revision=None)
        assert apply(conn, AdvanceSeen(14), "seen-14", newest=14).seen_id == 14
        assert apply(conn, AdvanceSeen(14), "seen-14") == PublicationReadState(14, None)
        marked = apply(conn, MarkManualUnread(), "manual")
        assert marked == PublicationReadState(seen_id=14, manual_unread_revision=1)
        assert apply(conn, AdvanceSeen(3), "seen-3", newest=14) == marked
        assert apply(conn, AdvanceSeen(17), "seen-17", newest=17) == PublicationReadState(17, 1)
        with pytest.raises(ValueError, match="newest delivery"):
            _ = apply(conn, AdvanceSeen(18), "seen-18", newest=17)

    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        initialize_read_state(conn)
        assert read_state(conn) == PublicationReadState(17, 1)
        assert apply(conn, ClearManualUnread(1), "open") == PublicationReadState(17, None)
        assert apply(conn, MarkManualUnread(), "manual-again") == PublicationReadState(17, 2)


def test_explicit_open_clears_only_its_observed_generation(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        initialize_read_state(conn)
        assert apply(conn, MarkManualUnread(), "from-first-tab") == PublicationReadState(0, 1)
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        assert apply(conn, MarkManualUnread(), "from-other-tab") == PublicationReadState(0, 2)
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        assert apply(conn, ClearManualUnread(1), "late-open") == PublicationReadState(0, 2)
        assert apply(conn, ClearManualUnread(2), "fresh-open") == PublicationReadState(0, None)
        assert apply(conn, ClearManualUnread(2), "fresh-open") == PublicationReadState(0, None)
        assert apply(conn, MarkManualUnread(), "from-first-tab") == PublicationReadState(0, 1)
        assert read_state(conn) == PublicationReadState(0, None)
        with pytest.raises(ReadStateOperationConflictError):
            _ = apply(conn, ClearManualUnread(1), "from-first-tab")


def test_failed_outer_transaction_discards_state_and_receipt(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        initialize_read_state(conn)
        _ = apply(conn, AdvanceSeen(2), "seen-2", newest=4)

    with (
        pytest.raises(RuntimeError, match="failure after mutation"),
        write_transaction(database, darwin=False, timeout_s=1) as conn,
    ):
        _ = apply(conn, AdvanceSeen(4), "seen-4", newest=4)
        _ = apply(conn, MarkManualUnread(), "mark")
        raise RuntimeError("failure after mutation")

    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        assert read_state(conn) == PublicationReadState(2, None)
        assert apply(conn, MarkManualUnread(), "mark") == PublicationReadState(2, 1)


def test_rejected_receipt_rolls_back_even_if_outer_transaction_commits(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        initialize_read_state(conn)
        _ = conn.execute(
            "CREATE TRIGGER fail_receipt BEFORE INSERT ON publication_read_receipts "
            "BEGIN SELECT RAISE(ABORT, 'receipt refused'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="receipt refused"):
            _ = apply(conn, MarkManualUnread(), "mark")
        assert read_state(conn) == PublicationReadState(0, None)

    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        assert read_state(conn) == PublicationReadState(0, None)
        assert conn.execute("SELECT COUNT(*) FROM publication_read_receipts").fetchone() == (0,)
        _ = conn.execute("DROP TRIGGER fail_receipt")
        assert apply(conn, MarkManualUnread(), "mark") == PublicationReadState(0, 1)
        assert apply(conn, MarkManualUnread(), "mark") == PublicationReadState(0, 1)


def test_publication_attention_projects_visible_deliveries_and_manual_marker(
    tmp_path: Path,
) -> None:
    database = tmp_path / "agent.db"
    created_at = datetime(2026, 12, 12, tzinfo=UTC)
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        ensure_publication_schema(conn)
        initialize_read_state(conn)
        _ = import_publications(conn, [StoredPublication(2, "absent", "prefix", created_at)])
        assert latest_publication_id(conn) == 2
        assert read_publication_attention(conn) == PublicationAttention(False, None)
        _ = apply(conn, MarkManualUnread(), "manual")
        _ = import_publications(
            conn, [StoredPublication(4, "visible", "sdk", created_at, content="Ready")]
        )
        assert read_publication_attention(conn) == PublicationAttention(True, "1")
        _ = apply_read_state(
            conn,
            AdvanceSeen(4),
            principal="reader",
            operation_key="advance",
            latest_delivery_id=latest_publication_id,
        )

    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        assert read_publication_attention(conn) == PublicationAttention(False, "1")
        _ = apply(conn, ClearManualUnread(1), "explicit-open")
        assert read_publication_attention(conn) == PublicationAttention(False, None)


def test_publication_feed_uses_snapshot_cursor_and_chronological_selection(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    created_at = datetime(2026, 12, 12, tzinfo=UTC)
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        ensure_publication_schema(conn)
        initialize_read_state(conn)
        _ = import_publications(
            conn,
            [
                StoredPublication(2, "absent", "prefix", created_at),
                StoredPublication(
                    4, "reference", "prefix", created_at, runtime_source_key=b"r" * 32
                ),
                StoredPublication(6, "visible", "sdk", created_at, content="Ready"),
                StoredPublication(8, "later-absent", "prefix", created_at),
            ],
        )
        assert latest_publication_id(conn) == 8
        _ = apply_read_state(
            conn,
            AdvanceSeen(4),
            principal="reader",
            operation_key="advance",
            latest_delivery_id=latest_publication_id,
        )
        pending = read_publication_feed_page(conn, pending=True, after_id=2, limit=2, newest=True)
        assert pending.seen_id == 4
        assert [row.id for row in pending.items] == [6]

        newest = read_publication_feed_page(conn, pending=False, after_id=0, limit=2, newest=True)
        assert [row.id for row in newest.items] == [4, 6]

        older = read_publication_feed_page(conn, pending=False, after_id=0, limit=1, newest=False)
        assert [row.id for row in older.items] == [4]


@pytest.mark.parametrize("old_seen_id", [0, 4])
def test_import_preserves_an_old_cursor_and_checks_its_durable_upper_bound(
    tmp_path: Path, old_seen_id: int
) -> None:
    database = tmp_path / "agent.db"

    def latest(conn: sqlite3.Connection) -> int:
        assert conn.in_transaction
        return 5

    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        with pytest.raises(ValueError, match="newest delivery"):
            import_seen_position(conn, seen_id=6, latest_delivery_id=latest)
        import_seen_position(conn, seen_id=old_seen_id, latest_delivery_id=latest)
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        import_seen_position(conn, seen_id=old_seen_id, latest_delivery_id=latest)
        with pytest.raises(ReadStateOperationConflictError, match="conflicts"):
            import_seen_position(conn, seen_id=1, latest_delivery_id=latest)
        assert read_state(conn) == PublicationReadState(old_seen_id, None)
        assert apply(conn, MarkManualUnread(), "first-mark") == PublicationReadState(old_seen_id, 1)
        assert apply(conn, ClearManualUnread(1), "open") == PublicationReadState(old_seen_id, None)
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        with pytest.raises(ReadStateOperationConflictError, match="owner operation receipts"):
            import_seen_position(conn, seen_id=old_seen_id, latest_delivery_id=latest)
        assert read_state(conn) == PublicationReadState(old_seen_id, None)


@pytest.mark.parametrize("refused_step", ["ROLLBACK", "RELEASE"])
def test_savepoint_cleanup_failure_prevents_an_outer_commit(
    tmp_path: Path, refused_step: str
) -> None:
    database = tmp_path / "agent.db"
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        initialize_read_state(conn)
        if refused_step == "ROLLBACK":
            _ = conn.execute(
                "CREATE TRIGGER fail_receipt BEFORE INSERT ON publication_read_receipts "
                "BEGIN SELECT RAISE(ABORT, 'receipt refused'); END"
            )

    def authorize(
        action: int, step: str | None, name: str | None, _schema: str | None, _source: str | None
    ) -> int:
        if action == sqlite3.SQLITE_SAVEPOINT and (step, name) == (
            refused_step,
            "publication_read_command",
        ):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with (
        pytest.raises(sqlite3.ProgrammingError, match="closed database"),
        write_transaction(database, darwin=False, timeout_s=1) as conn,
    ):
        conn.set_authorizer(authorize)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            _ = apply(conn, MarkManualUnread(), "mark")

    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        assert read_state(conn) == PublicationReadState(0, None)
        assert conn.execute("SELECT COUNT(*) FROM publication_read_receipts").fetchone() == (0,)
        _ = conn.execute("DROP TRIGGER IF EXISTS fail_receipt")
        assert apply(conn, MarkManualUnread(), "mark") == PublicationReadState(0, 1)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"action":"advance_seen","up_to_id":1}', AdvanceSeen(1)),
        (b'{"action":"mark"}', MarkManualUnread()),
        (
            b'{"action":"clear","observed_revision":"9007199254740993"}',
            ClearManualUnread(9007199254740993),
        ),
    ],
)
def test_decode_read_state_command(body: bytes, expected: ReadStateCommand) -> None:
    assert decode_read_state_command(body) == expected


@pytest.mark.parametrize(
    "body",
    [
        b'{"action":"clear","observed_revision":"0"}',
        b'{"action":"clear","observed_revision":"9223372036854775808"}',
        b'{"action":"advance_seen","up_to_id":true}',
        b'{"action":"advance_seen","up_to_id":9223372036854775808}',
    ],
)
def test_decode_rejects_unsupported_read_operands(body: bytes) -> None:
    with pytest.raises(ValidationError):
        _ = decode_read_state_command(body)
