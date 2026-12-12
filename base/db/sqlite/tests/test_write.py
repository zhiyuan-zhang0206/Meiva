import sqlite3
from pathlib import Path

import pytest

from base.db.sqlite.write import (
    MIN_SQLITE_VERSION,
    WriteConnectionRejectedError,
    read_transaction,
    verify_sqlite_version,
    verify_write_connection,
    write_transaction,
)


def test_sqlite_version_floor() -> None:
    verify_sqlite_version((3, 51, 3))
    verify_sqlite_version((3, 55, 0))
    with pytest.raises(WriteConnectionRejectedError):
        verify_sqlite_version((3, 50, 4))


def test_write_connection_readback_is_enforced_per_platform() -> None:
    linux = {"journal_mode": "wal", "synchronous": 2}
    verify_write_connection(linux, darwin=False)
    with pytest.raises(WriteConnectionRejectedError):
        verify_write_connection(linux, darwin=True)
    verify_write_connection({**linux, "fullfsync": 1, "checkpoint_fullfsync": 1}, darwin=True)
    with pytest.raises(WriteConnectionRejectedError):
        verify_write_connection({"journal_mode": "delete", "synchronous": 2}, darwin=False)
    with pytest.raises(WriteConnectionRejectedError):
        verify_write_connection({"journal_mode": "wal", "synchronous": 1}, darwin=False)


def test_unsupported_sqlite_rejects_before_creating_database(tmp_path: Path) -> None:
    if sqlite3.sqlite_version_info >= MIN_SQLITE_VERSION:
        pytest.skip("requires an older SQLite build")
    database = tmp_path / "agent.db"
    with (
        pytest.raises(WriteConnectionRejectedError),
        write_transaction(database, darwin=False, timeout_s=0),
    ):
        pytest.fail("unsupported connection admitted")
    assert not database.exists()


def test_write_transaction_serializes_and_rolls_back(tmp_path: Path) -> None:
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        pytest.skip("requires a supported SQLite build")
    database = tmp_path / "agent.db"
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        _ = conn.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY)")
        _ = conn.execute("INSERT INTO entries VALUES (1)")
        with (
            pytest.raises(sqlite3.OperationalError, match="locked"),
            write_transaction(database, darwin=False, timeout_s=0),
        ):
            pytest.fail("second writer admitted")
    with (
        pytest.raises(ValueError, match="abort"),
        write_transaction(database, darwin=False, timeout_s=0) as conn,
    ):
        _ = conn.execute("INSERT INTO entries VALUES (2)")
        raise ValueError("abort")
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        assert conn.execute("SELECT id FROM entries ORDER BY id").fetchall() == [(1,)]


def test_read_transaction_cannot_create_or_change_an_agent_database(tmp_path: Path) -> None:
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        pytest.skip("requires a supported SQLite build")
    database = tmp_path / "agent #1?.db"
    with (
        pytest.raises(sqlite3.OperationalError, match="unable to open"),
        read_transaction(database, timeout_s=0),
    ):
        pytest.fail("read-only snapshot created an absent database")
    assert not database.exists()

    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        _ = conn.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY)")
    with read_transaction(database, timeout_s=0) as conn:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            _ = conn.execute("INSERT INTO entries (id) VALUES (1)")
        _ = conn.execute("PRAGMA query_only=OFF")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            _ = conn.execute("INSERT INTO entries (id) VALUES (1)")


def test_read_transaction_keeps_one_generation_of_the_wal_snapshot(tmp_path: Path) -> None:
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        pytest.skip("requires a supported SQLite build")
    database = tmp_path / "agent.db"
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        _ = conn.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY)")
        _ = conn.execute("INSERT INTO entries (id) VALUES (1)")

    with read_transaction(database, timeout_s=0) as snapshot:
        assert snapshot.execute("SELECT id FROM entries").fetchall() == [(1,)]
        with write_transaction(database, darwin=False, timeout_s=0) as conn:
            _ = conn.execute("INSERT INTO entries (id) VALUES (2)")
        assert snapshot.execute("SELECT id FROM entries ORDER BY id").fetchall() == [(1,)]

    with read_transaction(database, timeout_s=0) as snapshot:
        assert snapshot.execute("SELECT id FROM entries ORDER BY id").fetchall() == [(1,), (2,)]
