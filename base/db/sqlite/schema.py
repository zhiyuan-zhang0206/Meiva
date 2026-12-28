"""One exact schema version and DDL script per SQLite database file."""

from __future__ import annotations

import os
import sqlite3
from collections import OrderedDict
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection, complete_statement
from threading import Condition, Lock

from base.db.sqlite.commit_signal import committed
from base.db.sqlite.write import (
    WriteConnectionRejectedError,
    required_pragmas,
    verify_sqlite_version,
    verify_write_connection,
)
from base.host.boundary.untyped import object_of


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
    if action != "none":
        # SQLite counts no row for a statement that changes the schema.
        committed(database)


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
    what is still in its WAL. The source's schema and version are copied as they are. Raises when
    the source stays locked for longer than `timeout_s`."""
    verify_sqlite_version(sqlite3.sqlite_version_info)
    origin = f"{source.absolute().as_uri()}?mode=rw"
    with (
        closing(sqlite3.connect(origin, uri=True, timeout=timeout_s, autocommit=True)) as read,
        closing(sqlite3.connect(target, timeout=timeout_s, autocommit=True)) as write,
    ):
        # `backup` retries a locked source without end. A read waits `timeout_s`, and the lock it
        # takes lasts until the copy is done.
        _ = read.execute("BEGIN")
        _ = object_of(read.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone)
        read.backup(write)


def _await_wal_switch(conn: sqlite3.Connection) -> None:
    """Wait while another connection makes this new database a WAL database.

    `PRAGMA journal_mode` then fails at once, whatever the timeout. A transaction does wait."""
    try:
        _ = conn.execute("PRAGMA journal_mode=wal")
    except sqlite3.OperationalError as error:
        if error.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY:
            raise
        _ = conn.execute("BEGIN IMMEDIATE")
        _ = conn.execute("COMMIT")


def _verify_write_pragmas(conn: sqlite3.Connection, *, darwin: bool) -> None:
    _await_wal_switch(conn)
    readback: dict[str, object] = {}
    for name, wanted in required_pragmas(darwin=darwin).items():
        _ = conn.execute(f"PRAGMA {name}={wanted}")
        match object_of(conn.execute(f"PRAGMA {name}").fetchone):
            case (str() | int() as value,):
                readback[name] = value
            case _:
                raise WriteConnectionRejectedError(f"PRAGMA {name} returned an invalid readback")
    verify_write_connection(readback, darwin=darwin)


def _open_write_connection(
    database: Path, *, darwin: bool, timeout_s: float, check_same_thread: bool = True
) -> sqlite3.Connection:
    verify_sqlite_version(sqlite3.sqlite_version_info)
    uri = f"{database.absolute().as_uri()}?mode=rw"
    conn = sqlite3.connect(
        uri,
        uri=True,
        timeout=timeout_s,
        autocommit=True,
        check_same_thread=check_same_thread,
    )
    try:
        _verify_write_pragmas(conn, darwin=darwin)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def _write_connection(
    database: Path, *, darwin: bool, timeout_s: float
) -> Generator[sqlite3.Connection]:
    with closing(_open_write_connection(database, darwin=darwin, timeout_s=timeout_s)) as conn:
        yield conn


@dataclass(frozen=True, slots=True)
class _PooledWrite:
    conn: sqlite3.Connection
    dev: int
    ino: int
    darwin: bool
    timeout_s: float


# Why 256: once more databases are written to at the same time than the pool may hold, nearly every
# write closes one connection and opens another, and closing the last connection of a database
# checkpoints and fsyncs its WAL. With a limit of 128, 200 busy Agents got about half the
# throughput they get with 256. A connection holds up to 3 files (the database, `-wal` and `-shm`):
# 200 busy Agents peaked near 850 open files, under 9% of the Host's `DAEMON_FD_LIMIT` (10240).
DEFAULT_POOL_MAX_CONNECTIONS = 256


class SqliteWritePool:
    """Bounded LRU pool of verified WAL write connections for one `SqliteSchema`.

    Keeps `-wal`/`-shm` open across consecutive transactions so SQLite does not trigger
    `sqlite3_wal_close` checkpoint fullfsyncs on every single commit, while keeping every
    durability pragma (`journal_mode=wal`, `synchronous=FULL`, and `fullfsync=1` /
    `checkpoint_fullfsync=1` on darwin) strictly enforced. Connections are checked out exclusively
    by popping them from `_idle`, so two concurrent callers never share an active transaction.
    Total live connections (`checked_out + len(_idle)`) never exceed `max_connections`.
    """

    def __init__(
        self,
        schema: SqliteSchema,
        *,
        max_connections: int = DEFAULT_POOL_MAX_CONNECTIONS,
        cache_kib: int = 128,
    ) -> None:
        if max_connections < 1:
            raise ValueError("max_connections must be at least 1")
        if cache_kib < 1:
            raise ValueError("cache_kib must be at least 1")
        self._schema = schema
        self._max_connections = max_connections
        self._cache_kib = cache_kib
        self._lock = Lock()
        self._cond = Condition(self._lock)
        self._checked_out = 0
        self._closing_slots = 0
        self._closing_paths: dict[Path, int] = {}
        self._idle: OrderedDict[Path, _PooledWrite] = OrderedDict()

    @contextmanager
    def write(
        self, database: Path, *, darwin: bool, timeout_s: float
    ) -> Generator[sqlite3.Connection]:
        try:
            st = database.stat()
        except FileNotFoundError as exc:
            self.evict(database)
            raise FileNotFoundError(f"SQLite database does not exist: {database}") from exc
        dev, ino = st.st_dev, st.st_ino
        conn = self._checkout(database, dev=dev, ino=ino, darwin=darwin, timeout_s=timeout_s)
        checked_in = False
        try:
            before_changes = conn.total_changes
            changed = False
            body_ok = False
            try:
                _ = conn.execute("BEGIN IMMEDIATE")
                _verify_version(conn, database, self._schema)
                yield conn
                # Read here: a COMMIT that raises closes the connection, which then has no count.
                changed = conn.total_changes != before_changes
                body_ok = True
            except BaseException:
                if conn.in_transaction:
                    with suppress(sqlite3.Error):
                        _ = conn.execute("ROLLBACK")
                self._close_active(database, conn)
                raise
            if body_ok:
                commit_ok = False
                try:
                    _ = conn.execute("COMMIT")
                    commit_ok = True
                except BaseException:
                    if conn.in_transaction:
                        with suppress(sqlite3.Error):
                            _ = conn.execute("ROLLBACK")
                    self._close_active(database, conn)
                    raise
                finally:
                    # Match `_write_transaction`: a COMMIT that raises may still have reached disk.
                    if changed:
                        committed(database)
                if commit_ok:
                    self._checkin(
                        database,
                        _PooledWrite(conn, dev, ino, darwin, timeout_s),
                    )
                    checked_in = True
        finally:
            if not checked_in:
                self._release_slot()

    def _mark_closing_locked(self, path: Path) -> None:
        self._closing_paths[path] = self._closing_paths.get(path, 0) + 1

    def _finish_closing(self, paths: list[Path], *, release_slots: int = 0) -> None:
        if not paths and not release_slots:
            return
        with self._cond:
            for path in paths:
                remaining = self._closing_paths[path] - 1
                if remaining == 0:
                    del self._closing_paths[path]
                else:
                    self._closing_paths[path] = remaining
            self._closing_slots -= release_slots
            self._cond.notify_all()

    def _close_active(self, path: Path, conn: sqlite3.Connection) -> None:
        with self._cond:
            self._mark_closing_locked(path)
        try:
            conn.close()
        finally:
            self._finish_closing([path])

    def _close_victims(
        self, victims: list[tuple[Path, sqlite3.Connection]], *, release_slots: int = 0
    ) -> None:
        if not victims:
            return
        try:
            for _, victim in victims:
                with suppress(sqlite3.Error):
                    victim.close()
        finally:
            self._finish_closing([path for path, _ in victims], release_slots=release_slots)

    def _checkout(
        self, database: Path, *, dev: int, ino: int, darwin: bool, timeout_s: float
    ) -> sqlite3.Connection:
        victims: list[tuple[Path, sqlite3.Connection]] = []
        with self._cond:
            while (
                database in self._closing_paths
                or self._checked_out >= self._max_connections
                or (
                    database not in self._idle
                    and not self._idle
                    and self._checked_out + self._closing_slots >= self._max_connections
                )
            ):
                _ = self._cond.wait()
            entry = self._idle.pop(database, None)
            if entry is not None:
                if (
                    entry.dev == dev
                    and entry.ino == ino
                    and entry.darwin == darwin
                    and entry.timeout_s == timeout_s
                ):
                    self._checked_out += 1
                    return entry.conn
                victims.append((database, entry.conn))
                self._mark_closing_locked(database)
            else:
                # Reserve a slot and evict LRU idle handles before opening a replacement so
                # total open FDs stay within `max_connections` even transiently.
                while (
                    self._checked_out + len(self._idle) + self._closing_slots
                    >= self._max_connections
                ):
                    evicted_path, evicted = self._idle.popitem(last=False)
                    victims.append((evicted_path, evicted.conn))
                    self._mark_closing_locked(evicted_path)
            self._checked_out += 1
        try:
            # Close evicted/stale handles before opening any replacement so SQLite's POSIX
            # deferred-close (`pInode->pUnused`) cannot pin an old FD alongside a reopened inode.
            self._close_victims(victims)
            conn = _open_write_connection(
                database, darwin=darwin, timeout_s=timeout_s, check_same_thread=False
            )
            # Bound per-connection page cache so holding 100+ active WAL handles stays slim in RSS.
            try:
                _ = conn.execute(f"PRAGMA cache_size={-self._cache_kib}")
            except BaseException:
                self._close_active(database, conn)
                raise
            return conn
        except BaseException:
            self._release_slot()
            raise

    def _release_slot(self) -> None:
        with self._cond:
            self._checked_out -= 1
            self._cond.notify_all()

    def _checkin(self, database: Path, entry: _PooledWrite) -> None:
        victims: list[tuple[Path, sqlite3.Connection]] = []
        with self._cond:
            replaced = self._idle.pop(database, None)
            if replaced is not None:
                victims.append((database, replaced.conn))
                self._mark_closing_locked(database)
            self._idle[database] = entry
            self._checked_out -= 1
            while len(self._idle) + self._checked_out + self._closing_slots > self._max_connections:
                evicted_path, evicted = self._idle.popitem(last=False)
                victims.append((evicted_path, evicted.conn))
                self._mark_closing_locked(evicted_path)
            self._closing_slots += len(victims)
            if not victims:
                self._cond.notify_all()
        self._close_victims(victims, release_slots=len(victims))

    def evict(self, database: Path) -> None:
        victims: list[tuple[Path, sqlite3.Connection]] = []
        with self._cond:
            entry = self._idle.pop(database, None)
            if entry is not None:
                victims.append((database, entry.conn))
                self._mark_closing_locked(database)
                self._closing_slots += 1
        self._close_victims(victims, release_slots=len(victims))

    def close(self) -> None:
        victims: list[tuple[Path, sqlite3.Connection]] = []
        with self._cond:
            for path, entry in self._idle.items():
                victims.append((path, entry.conn))
                self._mark_closing_locked(path)
            self._idle.clear()
            self._closing_slots += len(victims)
        self._close_victims(victims, release_slots=len(victims))


@contextmanager
def _write_transaction(
    database: Path, *, darwin: bool, timeout_s: float
) -> Generator[sqlite3.Connection]:
    with _write_connection(database, darwin=darwin, timeout_s=timeout_s) as conn:
        _ = conn.execute("BEGIN IMMEDIATE")
        yield conn
        try:
            _ = conn.execute("COMMIT")
        finally:
            # Also when it raises: whether the change is in the file is then unknown.
            if conn.total_changes:
                committed(database)


def _roll_back_killed_install(database: Path, *, timeout_s: float) -> None:
    """Undo what an install wrote before it was killed on its way to WAL mode.

    Until then SQLite keeps a rollback journal, and it refuses every read-only connection to a file
    whose journal was left behind. The journal of an install that still runs is left alone."""
    try:
        _ = Path(f"{database}-journal").stat()
    except OSError:
        return  # None is there, or the open that follows says why the database cannot be read.
    uri = f"{database.absolute().as_uri()}?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout_s, autocommit=True)) as conn:
        _ = object_of(conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone)


@contextmanager
def _read_transaction(database: Path, *, timeout_s: float) -> Generator[sqlite3.Connection]:
    verify_sqlite_version(sqlite3.sqlite_version_info)
    _roll_back_killed_install(database, timeout_s=timeout_s)
    uri = f"{database.absolute().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout_s, autocommit=True)) as conn:
        _ = conn.execute("PRAGMA query_only=ON")
        _ = conn.execute("BEGIN")
        yield conn
        _ = conn.execute("COMMIT")
