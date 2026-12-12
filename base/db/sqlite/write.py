import sqlite3
from collections.abc import Generator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Final

from base.host.boundary.untyped import object_of

MIN_SQLITE_VERSION: Final = (3, 51, 3)

_WAL: Final = "wal"
_SYNCHRONOUS_FULL: Final = 2


class WriteConnectionRejectedError(RuntimeError): ...


def verify_sqlite_version(linked: tuple[int, int, int]) -> None:
    if linked < MIN_SQLITE_VERSION:
        floor = ".".join(map(str, MIN_SQLITE_VERSION))
        actual = ".".join(map(str, linked))
        raise WriteConnectionRejectedError(f"linked SQLite {actual} is older than {floor}")


def required_pragmas(*, darwin: bool) -> Mapping[str, str | int]:
    required: dict[str, str | int] = {"journal_mode": _WAL, "synchronous": _SYNCHRONOUS_FULL}
    if darwin:
        required["fullfsync"] = 1
        required["checkpoint_fullfsync"] = 1
    return required


def verify_write_connection(readback: Mapping[str, object], *, darwin: bool) -> None:
    mismatches = [
        f"{name}={readback.get(name)!r} (need {want!r})"
        for name, want in required_pragmas(darwin=darwin).items()
        if str(readback.get(name)).lower() != str(want).lower()
    ]
    if mismatches:
        raise WriteConnectionRejectedError("write connection rejected: " + ", ".join(mismatches))


@contextmanager
def _write_connection(
    database: Path, *, darwin: bool, timeout_s: float
) -> Generator[sqlite3.Connection]:
    verify_sqlite_version(sqlite3.sqlite_version_info)
    with closing(sqlite3.connect(database, timeout=timeout_s, autocommit=True)) as conn:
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
def write_transaction(
    database: Path, *, darwin: bool, timeout_s: float
) -> Generator[sqlite3.Connection]:
    with _write_connection(database, darwin=darwin, timeout_s=timeout_s) as conn:
        _ = conn.execute("BEGIN IMMEDIATE")
        yield conn
        _ = conn.execute("COMMIT")


def backup_to(
    snapshot: sqlite3.Connection, database: Path, *, darwin: bool, timeout_s: float
) -> None:
    if not snapshot.in_transaction:
        raise WriteConnectionRejectedError("a backup requires an open read transaction")
    with _write_connection(database, darwin=darwin, timeout_s=timeout_s) as destination:
        snapshot.backup(destination, progress=_reject_backup_contention)


def _reject_backup_contention(status: int, _remaining: int, _total: int) -> None:
    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        raise WriteConnectionRejectedError("SQLite backup could not obtain its transaction locks")


@contextmanager
def read_transaction(database: Path, *, timeout_s: float) -> Generator[sqlite3.Connection]:
    verify_sqlite_version(sqlite3.sqlite_version_info)
    uri = f"{database.absolute().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout_s, autocommit=True)) as conn:
        _ = conn.execute("PRAGMA query_only=ON")
        _ = conn.execute("BEGIN")
        yield conn
        _ = conn.execute("COMMIT")
