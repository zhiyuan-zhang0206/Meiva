import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from base.agents.to_user.delivery.read_state import (
    AdvanceSeen,
    ClearManualUnread,
    MarkManualUnread,
    PublicationReadState,
    ReadStateCommand,
    ReadStateOperationConflictError,
    apply_read_state,
    initialize_read_state,
    read_state,
)


def apply(
    conn: sqlite3.Connection, command: ReadStateCommand, key: str, *, newest: int = 0
) -> PublicationReadState:
    return apply_read_state(
        conn, command, principal="reader", operation_key=key, newest_delivery=newest
    )


def test_mark_and_clear_leave_delivery_cursor_monotonic(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    with closing(sqlite3.connect(database, autocommit=False)) as conn, conn:
        initialize_read_state(conn)
        assert read_state(conn) == PublicationReadState(seen_id=0, manual_unread_revision=None)
        assert apply(conn, AdvanceSeen(14), "seen-14", newest=14).seen_id == 14
        marked = apply(conn, MarkManualUnread(), "manual")
        assert marked == PublicationReadState(seen_id=14, manual_unread_revision=1)
        assert apply(conn, AdvanceSeen(3), "seen-3", newest=14) == marked
        assert apply(conn, AdvanceSeen(17), "seen-17", newest=17) == PublicationReadState(17, 1)
        with pytest.raises(ValueError, match="newest delivery"):
            _ = apply(conn, AdvanceSeen(18), "seen-18", newest=17)

    with closing(sqlite3.connect(database, autocommit=False)) as conn, conn:
        initialize_read_state(conn)
        assert read_state(conn) == PublicationReadState(17, 1)
        assert apply(conn, ClearManualUnread(1), "open") == PublicationReadState(17, None)
        assert apply(conn, MarkManualUnread(), "manual-again") == PublicationReadState(17, 2)


def test_explicit_open_clears_only_its_observed_generation(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    with closing(sqlite3.connect(database, autocommit=False)) as conn, conn:
        initialize_read_state(conn)
        assert apply(conn, MarkManualUnread(), "from-first-tab") == PublicationReadState(0, 1)
    with closing(sqlite3.connect(database, autocommit=False)) as conn, conn:
        assert apply(conn, MarkManualUnread(), "from-other-tab") == PublicationReadState(0, 2)
    with closing(sqlite3.connect(database, autocommit=False)) as conn, conn:
        assert apply(conn, ClearManualUnread(1), "late-open") == PublicationReadState(0, 2)
        assert apply(conn, ClearManualUnread(2), "fresh-open") == PublicationReadState(0, None)
        assert apply(conn, ClearManualUnread(2), "fresh-open") == PublicationReadState(0, None)
        assert apply(conn, MarkManualUnread(), "from-first-tab") == PublicationReadState(0, 1)
        assert read_state(conn) == PublicationReadState(0, None)
        with pytest.raises(ReadStateOperationConflictError):
            _ = apply(conn, ClearManualUnread(1), "from-first-tab")


def test_failed_outer_transaction_discards_state_and_receipt(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    with closing(sqlite3.connect(database, autocommit=False)) as conn, conn:
        initialize_read_state(conn)
        _ = apply(conn, AdvanceSeen(2), "seen-2", newest=4)

    with (
        pytest.raises(RuntimeError, match="failure after mutation"),
        closing(sqlite3.connect(database, autocommit=False)) as conn,
        conn,
    ):
        _ = apply(conn, AdvanceSeen(4), "seen-4", newest=4)
        _ = apply(conn, MarkManualUnread(), "mark")
        raise RuntimeError("failure after mutation")

    with closing(sqlite3.connect(database, autocommit=False)) as conn, conn:
        assert read_state(conn) == PublicationReadState(2, None)
        assert apply(conn, MarkManualUnread(), "mark") == PublicationReadState(2, 1)


def test_automatic_and_manual_operations_require_the_owner_transaction() -> None:
    with closing(sqlite3.connect(":memory:", autocommit=True)) as conn:
        initialize_read_state(conn)
        for command in (AdvanceSeen(2), MarkManualUnread(), ClearManualUnread(1)):
            with pytest.raises(RuntimeError, match="owner transaction"):
                _ = apply(conn, command, "mark", newest=4)
        assert read_state(conn) == PublicationReadState(0, None)
