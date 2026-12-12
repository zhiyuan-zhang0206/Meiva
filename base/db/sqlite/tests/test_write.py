import sqlite3
from contextlib import closing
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


@pytest.mark.parametrize("read_only", [False, True])
def test_guard_checks_sqlite_resolved_path_before_using_connection(
    tmp_path: Path, *, read_only: bool
) -> None:
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        pytest.skip("requires a supported SQLite build")
    directory = tmp_path / "staging"
    directory.mkdir()
    alias = directory / "agent.db"
    outside = tmp_path / "outside"
    outside.mkdir()
    database = outside / "agent.db"
    with closing(sqlite3.connect(database, autocommit=True)) as conn:
        _ = conn.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY)")
    before = database.read_bytes()

    def verify_path(path: Path) -> None:
        if path != alias:
            raise ValueError("SQLite resolved a different path")
        if directory.is_symlink():
            pytest.fail("expected SQLite's resolved filename at the second check")
        _ = directory.rename(tmp_path / "original")
        directory.symlink_to(outside, target_is_directory=True)

    transaction = (
        read_transaction(alias, timeout_s=0, verify_path=verify_path)
        if read_only
        else write_transaction(alias, darwin=False, timeout_s=0, verify_path=verify_path)
    )
    with pytest.raises(ValueError, match="resolved a different path"), transaction:
        pytest.fail("SQLite transaction reached its caller after the path changed")
    assert database.read_bytes() == before


def test_guarded_writer_cannot_create_the_database_by_filename(tmp_path: Path) -> None:
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        pytest.skip("requires a supported SQLite build")
    database = tmp_path / "absent.db"

    def verify_path(path: Path) -> None:
        assert path == database

    with (
        pytest.raises(sqlite3.OperationalError, match="unable to open"),
        write_transaction(database, darwin=False, timeout_s=0, verify_path=verify_path),
    ):
        pytest.fail("guarded SQLite writer created the database by filename")
    assert not database.exists()
