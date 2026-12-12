import sqlite3
from collections.abc import Callable, Generator, Mapping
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
def _open_connection(
    database: Path, *, timeout_s: float, read_only: bool, verify_path: Callable[[Path], None] | None
) -> Generator[sqlite3.Connection]:
    target: str | Path = database
    uri = read_only or verify_path is not None
    if verify_path is not None:
        verify_path(database)
    if uri:
        mode = "ro" if read_only else "rw"
        target = f"{database.absolute().as_uri()}?mode={mode}"
    with closing(sqlite3.connect(target, uri=uri, timeout=timeout_s, autocommit=True)) as conn:
        if verify_path is not None:
            match object_of(conn.execute("PRAGMA database_list").fetchone):
                case (0, "main", str() as connected) if connected:
                    verify_path(Path(connected))
                case _:
                    raise WriteConnectionRejectedError("SQLite did not identify its main database")
        yield conn


@contextmanager
def write_transaction(
    database: Path,
    *,
    darwin: bool,
    timeout_s: float,
    verify_path: Callable[[Path], None] | None = None,
) -> Generator[sqlite3.Connection]:
    verify_sqlite_version(sqlite3.sqlite_version_info)
    with _open_connection(
        database, timeout_s=timeout_s, read_only=False, verify_path=verify_path
    ) as conn:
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
        _ = conn.execute("BEGIN IMMEDIATE")
        yield conn
        if verify_path is not None:
            verify_path(database)
        _ = conn.execute("COMMIT")


@contextmanager
def read_transaction(
    database: Path, *, timeout_s: float, verify_path: Callable[[Path], None] | None = None
) -> Generator[sqlite3.Connection]:
    verify_sqlite_version(sqlite3.sqlite_version_info)
    with _open_connection(
        database, timeout_s=timeout_s, read_only=True, verify_path=verify_path
    ) as conn:
        _ = conn.execute("PRAGMA query_only=ON")
        _ = conn.execute("BEGIN")
        yield conn
        if verify_path is not None:
            verify_path(database)
        _ = conn.execute("COMMIT")
