"""One exact schema version and DDL script per SQLite database file."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection, complete_statement

from base.db.sqlite.write import (
    WriteConnectionRejectedError,
    required_pragmas,
    verify_sqlite_version,
    verify_write_connection,
)
from base.host.boundary.untyped import object_of

type CommitListener = Callable[[Path], None]

# Module-wide on purpose. This module alone opens SQLite for writing (the `sqlite-connect-owners`
# lint), so a listener here hears every change in this process, including ones written later. A
# callback passed in at each write site would miss whichever site forgot it.
_commit_listeners: set[CommitListener] = set()


@contextmanager
def on_commit(listener: CommitListener) -> Generator[None]:
    """Call `listener` with the database path after each commit here that changed a row, on the
    thread that committed. It must return at once and not raise."""
    _commit_listeners.add(listener)
    try:
        yield
    finally:
        _commit_listeners.discard(listener)


class SchemaVersionError(BaseException):
    """A SQLite file does not have its owner's exact schema version.

    Derives from ``BaseException`` so broad ``except Exception`` handlers around
    database work cannot swallow a stale or transitional schema.
    """


type SchemaMigration = tuple[int, int, Callable[[Connection], None]]


@dataclass(frozen=True, slots=True)
class SqliteSchema:
    """The target ``PRAGMA user_version`` and complete DDL for one database file."""

    version: int
    ddl: str
    migrations: tuple[SchemaMigration, ...] = ()

    def __post_init__(self) -> None:
        if self.version < 1:
            raise ValueError("SQLite schema version must be at least 1")

    def ensure(self, database: Path, *, darwin: bool, timeout_s: float) -> None:
        ensure_database(database, self, darwin=darwin, timeout_s=timeout_s)

    def migrate_existing(self, database: Path, *, darwin: bool, timeout_s: float) -> bool:
        """Run declared migrations on an existing database without writing when current."""
        with _read_transaction(database, timeout_s=timeout_s) as conn:
            action, _ = _install_action(conn, database, self)
        if action == "none":
            return False
        if action == "install":
            raise SchemaVersionError(
                f"{database}: SQLite schema version 0, expected {self.version}; "
                "database has no initialized tables"
            )
        ensure_database(database, self, darwin=darwin, timeout_s=timeout_s)
        return True

    @contextmanager
    def read(self, database: Path, *, timeout_s: float) -> Generator[Connection]:
        with _read_transaction(database, timeout_s=timeout_s) as conn:
            _verify_version(conn, database, self)
            yield conn

    @contextmanager
    def read_if_installed(
        self, database: Path, *, timeout_s: float
    ) -> Generator[Connection | None]:
        """Like `read`, but None while its owner has not created the database.

        A creator killed or still busy between creating the file and committing the schema leaves
        version 0 without tables: nothing was ever stored in it."""
        if not database.is_file():
            yield None
            return
        with _read_transaction(database, timeout_s=timeout_s) as conn:
            if _is_empty(conn, database):
                yield None
                return
            _verify_version(conn, database, self)
            yield conn

    @contextmanager
    def write(self, database: Path, *, darwin: bool, timeout_s: float) -> Generator[Connection]:
        if not database.exists():
            raise FileNotFoundError(f"SQLite database does not exist: {database}")
        with _read_transaction(database, timeout_s=timeout_s) as conn:
            _verify_version(conn, database, self)
        with _write_transaction(database, darwin=darwin, timeout_s=timeout_s) as conn:
            _verify_version(conn, database, self)
            yield conn


def ensure_database(
    database: Path,
    schema: SqliteSchema,
    *,
    darwin: bool,
    timeout_s: float,
    initialize: Callable[[Connection], None] | None = None,
) -> None:
    """Verify or install the schema and initialize required rows in the same transaction."""
    if database.exists():
        with _read_transaction(database, timeout_s=timeout_s) as conn:
            _ = _install_action(conn, database, schema)
        _repair_private_mode(database)
    else:
        _repair_private_mode(database)
    with _write_transaction(database, darwin=darwin, timeout_s=timeout_s) as conn:
        action, steps = _install_action(conn, database, schema)
        if action == "install":
            for statement in _ddl_statements(schema.ddl):
                _ = conn.execute(statement)
            _ = conn.execute(f"PRAGMA user_version = {schema.version}")
        elif action == "migrate":
            for step in steps:
                step(conn)
            _ = conn.execute(f"PRAGMA user_version = {schema.version}")
        if initialize is not None:
            initialize(conn)
        _repair_private_mode(database)


def discard_uninstalled(database: Path, *, timeout_s: float) -> bool:
    """Delete a database whose creator was killed before it committed the schema.

    Only for the process that alone creates this file, while it is not creating it."""
    if not database.is_file():
        return False
    # An install writes the first page before its WAL has any, so this is no unfinished install.
    # SQLite would delete the WAL and the commits in it, even when it only opens to read.
    wal = Path(f"{database}-wal")
    if database.stat().st_size == 0 and wal.is_file() and wal.stat().st_size > 0:
        raise SchemaVersionError(f"{database}: the file is empty but its write-ahead log is not")
    with _read_transaction(database, timeout_s=timeout_s) as conn:
        if not _is_empty(conn, database):
            return False
    # The database goes last: until then a killed deletion leaves the same state to find again.
    for suffix in ("-wal", "-shm", ""):
        Path(f"{database}{suffix}").unlink(missing_ok=True)
    return True


def _migration_plan(
    current: int, target: int, migrations: tuple[SchemaMigration, ...]
) -> tuple[Callable[[Connection], None], ...] | None:
    by_source: dict[int, tuple[int, Callable[[Connection], None]]] = {}
    for source, dest, step in migrations:
        if source in by_source:
            raise ValueError(f"Duplicate SQLite schema migration from version {source}")
        by_source[source] = (dest, step)
    plan: list[Callable[[Connection], None]] = []
    seen: set[int] = set()
    cursor = current
    while cursor != target:
        if cursor in seen or cursor not in by_source:
            return None
        seen.add(cursor)
        dest, step = by_source[cursor]
        plan.append(step)
        cursor = dest
    return tuple(plan)


def _install_action(
    conn: Connection, database: Path, schema: SqliteSchema
) -> tuple[str, tuple[Callable[[Connection], None], ...]]:
    version = _user_version(conn, database)
    if version == schema.version:
        return "none", ()
    if _is_empty(conn, database):
        return "install", ()
    plan = _migration_plan(version, schema.version, schema.migrations)
    if plan is not None:
        return "migrate", plan
    raise SchemaVersionError(
        f"{database}: SQLite schema version {version}, expected {schema.version}; "
        "run the one final migration"
    )


def _is_empty(conn: Connection, database: Path) -> bool:
    return (
        _user_version(conn, database) == 0
        and object_of(conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone) is None
    )


def _verify_version(conn: Connection, database: Path, schema: SqliteSchema) -> None:
    version = _user_version(conn, database)
    if version != schema.version:
        raise SchemaVersionError(
            f"{database}: SQLite schema version {version}, expected {schema.version}; "
            "run the one final migration"
        )


def read_user_version(conn: Connection) -> int | None:
    """Return a SQLite connection's integer `PRAGMA user_version`, or None if malformed."""
    match object_of(conn.execute("PRAGMA user_version").fetchone):
        case (int() as version,):
            return version
        case _:
            return None


def _user_version(conn: Connection, database: Path) -> int:
    version = read_user_version(conn)
    if version is None:
        raise SchemaVersionError(f"{database}: PRAGMA user_version returned an invalid readback")
    return version


def _ddl_statements(ddl: str) -> tuple[str, ...]:
    statements: list[str] = []
    pending = ""
    for line in ddl.splitlines(keepends=True):
        pending += line
        if complete_statement(pending):
            statement = pending.strip()
            if statement:
                statements.append(statement)
            pending = ""
    if pending.strip():
        raise ValueError("SQLite schema DDL contains an incomplete statement")
    return tuple(statements)


def _repair_private_mode(database: Path) -> None:
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(database, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    for suffix in ("-wal", "-shm"):
        with suppress(OSError):
            Path(f"{database}{suffix}").chmod(0o600)


def copy_database(source: Path, target: Path, *, timeout_s: float = 5.0) -> None:
    """Copy a database into the new file `target` through SQLite's backup API, which includes
    what is still in its WAL. The source's schema and version are copied as they are."""
    verify_sqlite_version(sqlite3.sqlite_version_info)
    origin = f"{source.absolute().as_uri()}?mode=rw"
    with (
        closing(sqlite3.connect(origin, uri=True, timeout=timeout_s, autocommit=True)) as read,
        closing(sqlite3.connect(target, timeout=timeout_s, autocommit=True)) as write,
    ):
        read.backup(write)


@contextmanager
def _write_connection(
    database: Path, *, darwin: bool, timeout_s: float
) -> Generator[sqlite3.Connection]:
    verify_sqlite_version(sqlite3.sqlite_version_info)
    uri = f"{database.absolute().as_uri()}?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout_s, autocommit=True)) as conn:
        readback: dict[str, object] = {}
        for name, wanted in required_pragmas(darwin=darwin).items():
            _ = conn.execute(f"PRAGMA {name}={wanted}")
            match object_of(conn.execute(f"PRAGMA {name}").fetchone):
                case (str() | int() as value,):
                    readback[name] = value
                case _:
                    raise WriteConnectionRejectedError(
                        f"PRAGMA {name} returned an invalid readback"
                    )
        verify_write_connection(readback, darwin=darwin)
        yield conn


@contextmanager
def _write_transaction(
    database: Path, *, darwin: bool, timeout_s: float
) -> Generator[sqlite3.Connection]:
    with _write_connection(database, darwin=darwin, timeout_s=timeout_s) as conn:
        _ = conn.execute("BEGIN IMMEDIATE")
        yield conn
        _ = conn.execute("COMMIT")
        if conn.total_changes:
            for listener in tuple(_commit_listeners):
                listener(database)


@contextmanager
def _read_transaction(database: Path, *, timeout_s: float) -> Generator[sqlite3.Connection]:
    verify_sqlite_version(sqlite3.sqlite_version_info)
    uri = f"{database.absolute().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout_s, autocommit=True)) as conn:
        _ = conn.execute("PRAGMA query_only=ON")
        _ = conn.execute("BEGIN")
        yield conn
        _ = conn.execute("COMMIT")
