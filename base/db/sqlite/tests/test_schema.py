from __future__ import annotations

import sqlite3
import stat
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import AbstractContextManager, closing
from pathlib import Path

import pytest

from base.db.sqlite.commit_signal import on_commit
from base.db.sqlite.schema import (
    SchemaVersionError,
    SqliteSchema,
    SqliteWritePool,
    copy_database,
    discard_uninstalled,
    ensure_database,
)

_DDL = """
CREATE TABLE items (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL
) STRICT;
CREATE INDEX idx_items_name ON items (name);
"""
_SCHEMA = SqliteSchema(version=1, ddl=_DDL)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _seed_legacy(database: Path, *, table: bool, version: int) -> bytes:
    with sqlite3.connect(database) as conn:
        if table:
            _ = conn.execute("CREATE TABLE legacy (id INTEGER PRIMARY KEY)")
        _ = conn.execute(f"PRAGMA user_version = {version}")
    return database.read_bytes()


def test_ensure_installs_exact_schema_and_private_modes(tmp_path: Path) -> None:
    database = tmp_path / "owner.db"

    ensure_database(database, _SCHEMA, darwin=False, timeout_s=0)

    assert _mode(database) == 0o600
    with _SCHEMA.read(database, timeout_s=0) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (1,)
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert conn.execute(
            "SELECT type, name FROM sqlite_schema ORDER BY type, name"
        ).fetchall() == [("index", "idx_items_name"), ("table", "items")]

    with _SCHEMA.write(database, darwin=False, timeout_s=0):
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{database}{suffix}")
            assert sidecar.exists()
            assert _mode(sidecar) == 0o600


type _Write = Callable[[Path], AbstractContextManager[sqlite3.Connection]]


def _plain_write(database: Path) -> AbstractContextManager[sqlite3.Connection]:
    return _SCHEMA.write(database, darwin=False, timeout_s=0)


def _pooled_write(database: Path) -> AbstractContextManager[sqlite3.Connection]:
    return SqliteWritePool(_SCHEMA).write(database, darwin=False, timeout_s=0)


@pytest.mark.parametrize("write", [_plain_write, _pooled_write])
def test_a_change_is_reported_though_the_commit_raises(tmp_path: Path, write: _Write) -> None:
    database = tmp_path / "owner.db"
    _SCHEMA.ensure(database, darwin=False, timeout_s=0)
    heard: list[Path] = []
    with (
        on_commit(heard.append),
        pytest.raises(sqlite3.OperationalError, match="cannot commit"),
        write(database) as conn,
    ):
        _ = conn.execute("INSERT INTO items (name) VALUES ('kept')")
        _ = conn.execute("COMMIT")  # so that the one after this block raises
    with _SCHEMA.read(database, timeout_s=0) as conn:
        assert conn.execute("SELECT name FROM items").fetchall() == [("kept",)]
    assert heard == [database]


def test_ensure_repairs_existing_database_and_sidecar_modes(tmp_path: Path) -> None:
    database = tmp_path / "owner.db"
    _SCHEMA.ensure(database, darwin=False, timeout_s=0)
    database.chmod(0o644)

    _SCHEMA.ensure(database, darwin=False, timeout_s=0)

    assert _mode(database) == 0o600
    with _SCHEMA.write(database, darwin=False, timeout_s=0):
        for suffix in ("-wal", "-shm"):
            assert _mode(Path(f"{database}{suffix}")) == 0o600


def test_ensure_keeps_rows_and_does_not_rerun_verified_ddl(tmp_path: Path) -> None:
    database = tmp_path / "owner.db"
    _SCHEMA.ensure(database, darwin=False, timeout_s=0)
    with _SCHEMA.write(database, darwin=False, timeout_s=0) as conn:
        _ = conn.execute("INSERT INTO items (name) VALUES ('kept')")

    _SCHEMA.ensure(database, darwin=False, timeout_s=0)

    with _SCHEMA.read(database, timeout_s=0) as conn:
        assert conn.execute("SELECT name FROM items").fetchall() == [("kept",)]


def test_missing_database_is_not_created_by_read_or_write(tmp_path: Path) -> None:
    database = tmp_path / "missing.db"

    with (
        pytest.raises(sqlite3.OperationalError, match="unable to open"),
        _SCHEMA.read(database, timeout_s=0),
    ):
        pytest.fail("opened an absent database read-only")
    assert not database.exists()

    with pytest.raises(FileNotFoundError), _SCHEMA.write(database, darwin=False, timeout_s=0):
        pytest.fail("opened an absent database for writing")
    assert not database.exists()


@pytest.mark.parametrize(("version", "table"), [(0, True), (7, False)])
def test_mismatched_version_raises_without_modifying_the_file(
    tmp_path: Path, version: int, table: bool
) -> None:
    database = tmp_path / "legacy.db"
    before = _seed_legacy(database, table=table, version=version)

    with pytest.raises(SchemaVersionError), _SCHEMA.read(database, timeout_s=0):
        pytest.fail("read accepted a mismatched schema version")
    assert database.read_bytes() == before

    with pytest.raises(SchemaVersionError), _SCHEMA.write(database, darwin=False, timeout_s=0):
        pytest.fail("write accepted a mismatched schema version")
    assert database.read_bytes() == before

    with pytest.raises(SchemaVersionError):
        _SCHEMA.ensure(database, darwin=False, timeout_s=0)
    assert database.read_bytes() == before
    assert not Path(f"{database}-wal").exists()
    assert not Path(f"{database}-shm").exists()


def test_read_if_installed_has_nothing_to_read_until_the_install_commits(tmp_path: Path) -> None:
    database = tmp_path / "owner.db"

    def installed() -> bool:
        with _SCHEMA.read_if_installed(database, timeout_s=0) as conn:
            return conn is not None

    assert not installed()
    assert not database.exists()
    database.touch()
    assert not installed()
    during: list[bool] = []
    ensure_database(
        database,
        _SCHEMA,
        darwin=False,
        timeout_s=0,
        initialize=lambda _conn: during.append(installed()),
    )
    assert during == [False]
    assert installed()


@pytest.mark.parametrize(("version", "table"), [(0, True), (7, False)])
def test_discard_uninstalled_keeps_every_file_that_holds_something(
    tmp_path: Path, version: int, table: bool
) -> None:
    database = tmp_path / "legacy.db"
    before = _seed_legacy(database, table=table, version=version)
    assert not discard_uninstalled(database, timeout_s=0)
    assert database.read_bytes() == before


def _seed_commit_in_wal(origin: Path, database: Path, *, main_file: bool) -> bytes:
    """A database whose tables are committed, but only in the WAL a killed owner left."""
    source = origin / "source.db"
    with closing(sqlite3.connect(source, autocommit=True)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchall() == [("wal",)]
        before = source.read_bytes()
        _ = conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
        assert source.read_bytes() == before
        wal = Path(f"{source}-wal").read_bytes()
    _ = database.write_bytes(before if main_file else b"")
    _ = Path(f"{database}-wal").write_bytes(wal)
    return wal


def test_discard_uninstalled_keeps_tables_that_are_only_in_the_wal(tmp_path: Path) -> None:
    database = tmp_path / "owner.db"
    wal = _seed_commit_in_wal(tmp_path, database, main_file=True)
    assert not discard_uninstalled(database, timeout_s=0)
    assert Path(f"{database}-wal").read_bytes() == wal
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT name FROM sqlite_schema").fetchall() == [("items",)]


def test_discard_uninstalled_refuses_an_emptied_file_beside_its_wal(tmp_path: Path) -> None:
    """SQLite deletes the WAL of a file without bytes, even when it opens it read-only."""
    database = tmp_path / "owner.db"
    wal = _seed_commit_in_wal(tmp_path, database, main_file=False)
    with pytest.raises(SchemaVersionError, match="its write-ahead log is not"):
        _ = discard_uninstalled(database, timeout_s=0)
    assert database.read_bytes() == b""
    assert Path(f"{database}-wal").read_bytes() == wal


def test_discard_uninstalled_removes_what_a_killed_install_left(tmp_path: Path) -> None:
    database = tmp_path / "owner.db"
    assert not discard_uninstalled(database, timeout_s=0)
    left = tmp_path / "left"
    left.mkdir()

    def copy_uncommitted(_conn: sqlite3.Connection) -> None:
        for path in tmp_path.glob("owner.db*"):
            _ = (left / path.name).write_bytes(path.read_bytes())

    ensure_database(database, _SCHEMA, darwin=False, timeout_s=0, initialize=copy_uncommitted)
    assert (left / "owner.db").stat().st_size > 0
    assert discard_uninstalled(left / "owner.db", timeout_s=0)
    assert list(left.iterdir()) == []

    with _SCHEMA.write(database, darwin=False, timeout_s=0):
        assert not discard_uninstalled(database, timeout_s=0)
    assert database.exists()


@pytest.mark.parametrize(("version", "table"), [(0, True), (7, False)])
def test_read_if_installed_refuses_a_mismatched_version(
    tmp_path: Path, version: int, table: bool
) -> None:
    database = tmp_path / "legacy.db"
    before = _seed_legacy(database, table=table, version=version)
    with (
        pytest.raises(SchemaVersionError),
        _SCHEMA.read_if_installed(database, timeout_s=0),
    ):
        pytest.fail("read accepted a mismatched schema version")
    assert database.read_bytes() == before


def test_read_if_installed_refuses_a_damaged_file(tmp_path: Path) -> None:
    database = tmp_path / "damaged.db"
    _ = database.write_bytes(b"not a database" * 512)
    with (
        pytest.raises(sqlite3.DatabaseError, match="not a database"),
        _SCHEMA.read_if_installed(database, timeout_s=0),
    ):
        pytest.fail("read accepted a damaged file")


def test_schema_version_error_is_not_swallowed_by_broad_exception_handlers(
    tmp_path: Path,
) -> None:
    database = tmp_path / "legacy.db"
    _ = _seed_legacy(database, table=True, version=7)
    assert not issubclass(SchemaVersionError, Exception)
    escaped = False
    try:
        with _SCHEMA.read(database, timeout_s=0):
            pytest.fail("read accepted a mismatched schema version")
    except Exception:
        pytest.fail("broad handler swallowed SchemaVersionError")
    except SchemaVersionError:
        escaped = True
    assert escaped


def test_install_rolls_back_when_a_statement_fails(tmp_path: Path) -> None:
    database = tmp_path / "broken.db"
    broken = SqliteSchema(
        version=1,
        ddl="CREATE TABLE first (id INTEGER);\nTHIS IS NOT SQL;\n",
    )

    with pytest.raises(sqlite3.OperationalError):
        broken.ensure(database, darwin=False, timeout_s=0)

    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
        assert conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None


def test_migrate_existing_upgrades_declared_source_and_skips_current_writes(
    tmp_path: Path,
) -> None:
    database = tmp_path / "migrate.db"
    v1 = SqliteSchema(version=1, ddl=_DDL)
    heard: list[Path] = []
    with on_commit(heard.append):
        v1.ensure(database, darwin=False, timeout_s=0)
        assert heard == [database]  # though it wrote no row
        v1.ensure(database, darwin=False, timeout_s=0)
        assert heard == [database]
    with v1.write(database, darwin=False, timeout_s=0) as conn:
        _ = conn.execute("INSERT INTO items (name) VALUES ('kept')")

    def upgrade_v1_to_v2(conn: sqlite3.Connection) -> None:
        _ = conn.execute("ALTER TABLE items ADD COLUMN extra TEXT NOT NULL DEFAULT ''")

    v2 = SqliteSchema(
        version=2,
        ddl="""
CREATE TABLE items (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    extra TEXT NOT NULL DEFAULT ''
) STRICT;
CREATE INDEX idx_items_name ON items (name);
""",
        migrations=((1, 2, upgrade_v1_to_v2),),
    )
    with pytest.raises(SchemaVersionError), v2.read(database, timeout_s=0):
        pytest.fail("read must stay fail-closed before migration")

    heard.clear()
    with on_commit(heard.append):
        assert v2.migrate_existing(database, darwin=False, timeout_s=0) is True
    assert heard == [database]
    with v2.read(database, timeout_s=0) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (2,)
        assert conn.execute("SELECT name, extra FROM items").fetchall() == [("kept", "")]

    wal = Path(f"{database}-wal")
    before = (database.read_bytes(), wal.stat().st_size if wal.exists() else 0)
    assert v2.migrate_existing(database, darwin=False, timeout_s=0) is False
    assert (database.read_bytes(), wal.stat().st_size if wal.exists() else 0) == before


@pytest.mark.parametrize(("version", "table"), [(0, False), (0, True), (7, True)])
def test_migrate_existing_rejects_undeclared_or_empty_versions_without_modifying(
    tmp_path: Path, version: int, table: bool
) -> None:
    database = tmp_path / "unsupported.db"
    if version == 0 and not table:
        database.touch()
        before = database.read_bytes()
    else:
        before = _seed_legacy(database, table=table, version=version)

    migrated_schema = SqliteSchema(
        version=2,
        ddl=_DDL,
        migrations=((1, 2, lambda _conn: None),),
    )
    with pytest.raises(SchemaVersionError):
        _ = migrated_schema.migrate_existing(database, darwin=False, timeout_s=0)
    assert database.read_bytes() == before
    assert not Path(f"{database}-wal").exists()
    assert not Path(f"{database}-shm").exists()


def _seed_killed_install(origin: Path, database: Path) -> None:
    """The files of an install that was killed while a rollback journal still covered them."""
    source = origin / "source.db"
    with closing(sqlite3.connect(source, autocommit=True)) as conn:
        _ = conn.execute("PRAGMA cache_size=1")  # so that pages reach the file before the COMMIT
        _ = conn.execute("BEGIN")
        _ = conn.execute("CREATE TABLE items (body BLOB)")
        _ = conn.executemany("INSERT INTO items VALUES (zeroblob(4000))", [()] * 20)
        _ = database.write_bytes(source.read_bytes())
        _ = Path(f"{database}-journal").write_bytes(Path(f"{source}-journal").read_bytes())
    assert database.stat().st_size > 0


def test_ensure_installs_over_what_an_install_killed_before_wal_left(tmp_path: Path) -> None:
    database = tmp_path / "owner.db"
    _seed_killed_install(tmp_path, database)
    _SCHEMA.ensure(database, darwin=False, timeout_s=0)
    with _SCHEMA.read(database, timeout_s=0) as conn:
        assert conn.execute("SELECT name FROM items").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert not Path(f"{database}-journal").exists()


def test_an_install_killed_before_wal_reads_as_absent_and_is_discarded(tmp_path: Path) -> None:
    database = tmp_path / "owner.db"
    _seed_killed_install(tmp_path, database)
    with _SCHEMA.read_if_installed(database, timeout_s=0) as conn:
        assert conn is None
    _seed_killed_install(tmp_path, database)
    assert discard_uninstalled(database, timeout_s=0)
    assert list(tmp_path.glob("owner.db*")) == []


def test_a_database_in_a_closed_directory_raises_the_error_of_sqlite(tmp_path: Path) -> None:
    folder = tmp_path / "closed"
    folder.mkdir()
    _SCHEMA.ensure(folder / "owner.db", darwin=False, timeout_s=0)
    folder.chmod(0)
    try:
        with (
            pytest.raises(sqlite3.OperationalError, match="unable to open"),
            _SCHEMA.read(folder / "owner.db", timeout_s=0),
        ):
            pytest.fail("read a database in a directory that cannot be entered")
    finally:
        folder.chmod(0o700)


def test_ensure_waits_for_another_install_of_the_same_new_database(tmp_path: Path) -> None:
    database = tmp_path / "owner.db"
    with (
        closing(sqlite3.connect(database, autocommit=True)) as other,
        ThreadPoolExecutor(1) as threads,
    ):
        _ = other.execute("BEGIN IMMEDIATE")
        install = threads.submit(_SCHEMA.ensure, database, darwin=False, timeout_s=60)
        # Without the wait it has failed by now. The pause decides nothing when it does wait.
        _ = wait([install], timeout=0.5)
        _ = other.execute("COMMIT")
        install.result()
    with _SCHEMA.read(database, timeout_s=0) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_copy_database_gives_up_on_a_source_that_stays_locked(tmp_path: Path) -> None:
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source, autocommit=True)) as conn:
        _ = conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
        _ = conn.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            copy_database(source, tmp_path / "locked.db", timeout_s=0)
        _ = conn.execute("ROLLBACK")
    copy_database(source, tmp_path / "copy.db", timeout_s=0)
    with closing(sqlite3.connect(tmp_path / "copy.db")) as conn:
        assert conn.execute("SELECT name FROM sqlite_schema").fetchall() == [("items",)]
