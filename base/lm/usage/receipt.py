# meiva:link base/lm/usage/README.md

from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection, connect
from sqlite3 import Error as SQLiteError

from loguru import logger
from pydantic import TypeAdapter

from base.api_contracts.usage import (
    ReceiptFallbackReporter,
    ReceiptSubmission,
    UsageLedgerEntry,
)
from base.host.boundary.untyped import object_of
from base.native_process.os_platform import LockTimeoutError, bounded_file_lock

_ENTRY = TypeAdapter(UsageLedgerEntry)
_COUNT = TypeAdapter(tuple[int])
_JOURNAL_MODE = TypeAdapter(tuple[str])
_PENDING = TypeAdapter(list[tuple[int, bytes]])
_BACKLOG = TypeAdapter(tuple[int, int, str | None])
_SCHEMA = """
CREATE TABLE IF NOT EXISTS receipts (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    payload BLOB NOT NULL UNIQUE,
    occurred_at TEXT NOT NULL,
    rejected INTEGER NOT NULL DEFAULT 0
)
"""


def encode_receipt(entry: UsageLedgerEntry) -> bytes:
    return _ENTRY.dump_json(entry)


def decode_receipt(payload: bytes) -> UsageLedgerEntry:
    return _ENTRY.validate_json(payload, strict=True)


def _limit_sqlite_wait(conn: Connection, time_left: Callable[[], float]) -> None:
    remaining_ms = int(time_left() * 1000)
    _ = conn.execute(f"PRAGMA busy_timeout={remaining_ms}")


class ReceiptCapacityError(OSError):
    pass


@dataclass(frozen=True, slots=True)
class ReceiptBacklog:
    total: int
    pending: int
    oldest_pending: str | None
    available: int


@dataclass(frozen=True, slots=True)
class UsageReceiptStore:
    home: Path
    cluster: str
    max_receipts: int = 4096
    max_payload_bytes: int = 8192
    busy_seconds: float = 20.0

    @property
    def path(self) -> Path:
        return self.home / "usage-receipts.v1.sqlite3"

    @contextmanager
    def _open(self) -> Generator[tuple[Connection, Callable[[], float]]]:
        if not self.home.is_dir():
            raise FileNotFoundError(self.home)
        try:
            with (
                bounded_file_lock(
                    self.path.with_suffix(".lock"), timeout_s=self.busy_seconds
                ) as time_left,
                closing(connect(self.path, timeout=0)) as conn,
                conn,
            ):
                _limit_sqlite_wait(conn, time_left)
                journal_mode = conn.execute("PRAGMA journal_mode")
                (mode,) = _JOURNAL_MODE.validate_python(
                    object_of(journal_mode.fetchone), strict=True
                )
                if mode != "wal":
                    _limit_sqlite_wait(conn, time_left)
                    changed = conn.execute("PRAGMA journal_mode=WAL")
                    (mode,) = _JOURNAL_MODE.validate_python(
                        object_of(changed.fetchone), strict=True
                    )
                    if mode != "wal":
                        raise OSError("usage receipt spool requires SQLite WAL mode")
                _ = conn.execute("PRAGMA synchronous=FULL")
                _limit_sqlite_wait(conn, time_left)
                _ = conn.execute("PRAGMA max_page_count=32768")
                _limit_sqlite_wait(conn, time_left)
                _ = conn.execute(_SCHEMA)
                _limit_sqlite_wait(conn, time_left)
                yield conn, time_left
                if conn.in_transaction:
                    _limit_sqlite_wait(conn, time_left)
        except LockTimeoutError as exc:
            raise OSError("timed out accessing the usage receipt spool") from exc

    def stage(self, entry: UsageLedgerEntry) -> None:
        payload = encode_receipt(entry)
        if len(payload) > self.max_payload_bytes:
            raise ReceiptCapacityError("usage receipt exceeds the automatic payload limit")
        self._stage(entry, payload)

    def recover(self, payload: bytes) -> None:
        self._stage(decode_receipt(payload), payload)

    def _stage(self, entry: UsageLedgerEntry, payload: bytes) -> None:
        if entry.cluster != self.cluster:
            raise ValueError("usage receipt belongs to another cluster")
        with self._open() as (conn, time_left):
            _ = conn.execute("BEGIN IMMEDIATE")
            _limit_sqlite_wait(conn, time_left)
            if conn.execute("SELECT 1 FROM receipts WHERE payload = ?", (payload,)).fetchone():
                return
            row = object_of(conn.execute("SELECT count(*) FROM receipts").fetchone)
            (total,) = _COUNT.validate_python(row, strict=True)
            if total >= self.max_receipts:
                raise ReceiptCapacityError("usage receipt spool is full")
            _ = conn.execute(
                "INSERT INTO receipts (payload, occurred_at) VALUES (?, ?)",
                (payload, entry.occurred_at.isoformat()),
            )

    def pending(self, *, after: int, limit: int) -> list[tuple[int, bytes]]:
        if not self.path.exists():
            return []
        with self._open() as (conn, _):
            rows = conn.execute(
                "SELECT seq, payload FROM receipts WHERE seq > ? AND rejected = 0 "
                "ORDER BY seq LIMIT ?",
                (after, limit),
            )
            return _PENDING.validate_python(object_of(rows.fetchall), strict=True)

    def acknowledge(self, seq: int) -> None:
        with self._open() as (conn, _):
            _ = conn.execute("DELETE FROM receipts WHERE seq = ?", (seq,))

    def reject(self, seq: int) -> None:
        with self._open() as (conn, _):
            _ = conn.execute("UPDATE receipts SET rejected = 1 WHERE seq = ?", (seq,))

    def backlog(self) -> ReceiptBacklog:
        with self._open() as (conn, _):
            row = conn.execute(
                "SELECT count(*), count(*) FILTER (WHERE rejected = 0), "
                "min(occurred_at) FILTER (WHERE rejected = 0) FROM receipts"
            )
            total, pending, oldest = _BACKLOG.validate_python(object_of(row.fetchone), strict=True)
        return ReceiptBacklog(total, pending, oldest, self.max_receipts - total)


def _submit(
    store: UsageReceiptStore,
    entry: UsageLedgerEntry,
    *,
    report_fallback: ReceiptFallbackReporter | None,
) -> ReceiptSubmission:
    try:
        store.stage(entry)
    except (OSError, SQLiteError) as exc:
        _log_fallback(store, entry, exc, report_fallback=report_fallback)
        return ReceiptSubmission.FALLBACK_LOGGED
    return ReceiptSubmission.STAGED


def _log_fallback(
    store: UsageReceiptStore,
    entry: UsageLedgerEntry,
    exc: OSError | SQLiteError,
    *,
    report_fallback: ReceiptFallbackReporter | None,
) -> None:
    def emit() -> None:
        logger.error(
            "Usage receipt staging failed for {call_id} at {spool} ({error_type}); recover receipt_json",
            call_id=entry.call_id,
            spool=str(store.path),
            stage="local_spool",
            receipt_status=ReceiptSubmission.FALLBACK_LOGGED.value,
            error_type=type(exc).__name__,
            errno=exc.errno if isinstance(exc, OSError) else getattr(exc, "sqlite_errorcode", None),
            receipt_json=encode_receipt(entry).decode(),
        )

    if report_fallback is None:
        emit()
    else:
        _ = report_fallback(emit)
