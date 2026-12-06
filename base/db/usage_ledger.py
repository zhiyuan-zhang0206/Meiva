from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from functools import partial
from pathlib import Path
from threading import Lock
from uuid import uuid4

import psycopg
from loguru import logger
from psycopg import sql
from psycopg.rows import class_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolClosed

from base.api_contracts.usage import (
    UsageLedger,
    UsageLedgerConflictError,
    UsageLedgerEntry,
    UsageLedgerRejectedError,
    UsageLedgerWriteError,
)
from base.db.handle import Database
from base.db.pooled_session import retryable_connection_error

_COLUMNS = sql.SQL("""
    call_id, occurred_at, agent_id, machine, cluster, source, billing, usage_kind, model,
    requested_model, provider, provider_request_id, calls, complete, tokens_in, tokens_out,
    tokens_reasoning, cache_read, cache_write_5m, cache_write_1h, cache_write_30m, cost_usd,
    price_snapshot, price_source
""")
_INSERT = sql.SQL("""
    INSERT INTO llm_usage_ledger ({})
    VALUES (
        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
    )
    ON CONFLICT (call_id) DO NOTHING
    RETURNING call_id
""").format(_COLUMNS)
_FIND = sql.SQL("SELECT {} FROM llm_usage_ledger WHERE call_id = %s").format(_COLUMNS)


# meiva:link base/lm/usage/README.md
def insert_usage[Row](
    conn: psycopg.Connection[Row],
    entry: UsageLedgerEntry,
    *,
    check_replay: bool = True,
    sealed: bool = False,
) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            _INSERT,
            (
                entry.call_id,
                entry.occurred_at,
                entry.agent_id,
                entry.machine,
                entry.cluster,
                entry.source,
                entry.billing,
                entry.usage_kind,
                entry.model,
                entry.requested_model,
                entry.provider,
                entry.provider_request_id,
                entry.calls,
                entry.complete,
                entry.tokens_in,
                entry.tokens_out,
                entry.tokens_reasoning,
                entry.cache_read,
                entry.cache_write_5m,
                entry.cache_write_1h,
                entry.cache_write_30m,
                entry.cost_usd,
                Jsonb(entry.price_snapshot),
                entry.price_source,
            ),
        )
        if cur.fetchone() is not None:
            return True
    if not check_replay:
        return False
    _verify_replay(_find_usage(conn, entry.call_id), entry, sealed=sealed)
    return False


def _find_usage[Row](conn: psycopg.Connection[Row], call_id: str) -> UsageLedgerEntry | None:
    with conn.cursor(row_factory=class_row(UsageLedgerEntry)) as cur:
        _ = cur.execute(_FIND, (call_id,))
        return cur.fetchone()


def _verify_replay(
    existing: UsageLedgerEntry | None, entry: UsageLedgerEntry, *, sealed: bool
) -> None:
    same = same_sealed_usage if sealed else _same_report
    if existing is None or not same(existing, entry):
        raise UsageLedgerConflictError(f"conflicting LLM usage report for {entry.call_id}")


def _same_report(existing: UsageLedgerEntry, incoming: UsageLedgerEntry) -> bool:
    # meiva:link base/lm/usage/README.md
    return existing == replace(
        incoming,
        occurred_at=existing.occurred_at,
        machine=existing.machine,
        cost_usd=existing.cost_usd,
        price_snapshot=existing.price_snapshot,
        price_source=existing.price_source,
    )


def read_usage_row[Row](
    connect: Callable[[], AbstractContextManager[psycopg.Connection[Row]]], call_id: str
) -> UsageLedgerEntry | None:
    with connect() as conn:
        return _find_usage(conn, call_id)


def same_sealed_usage(existing: UsageLedgerEntry, frozen: UsageLedgerEntry) -> bool:
    if not _same_report(existing, frozen):
        return False
    if frozen.cost_usd is None and existing.price_source == "historical_catalog":
        return True
    return (existing.cost_usd, existing.price_snapshot, existing.price_source) == (
        frozen.cost_usd,
        frozen.price_snapshot,
        frozen.price_source,
    )


def usage_writer(
    connect: Callable[[], AbstractContextManager[psycopg.Connection]],
) -> Callable[[UsageLedgerEntry], bool]:
    return partial(_write_usage, connect)


def sealed_usage_writer[Row](
    connect: Callable[[], AbstractContextManager[psycopg.Connection[Row]]],
) -> Callable[[UsageLedgerEntry], bool]:
    return partial(_write_usage, connect, sealed=True)


class UsageLedgerConnections:
    def __init__(self, database: Callable[[], Database]) -> None:
        self._database = database
        self._lock = Lock()
        self._pool: ConnectionPool | None = None
        self._closed = False

    def connection(self) -> AbstractContextManager[psycopg.Connection]:
        with self._lock:
            if self._closed:
                raise PoolClosed("usage ledger connections are closed")
            if self._pool is None:
                self._pool = self._database().pool(min_size=0, max_size=2, timeout=5.0)
            return self._pool.connection()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.close()


def bind_usage_ledger(
    database: Callable[[], Database],
    machine: Callable[[], str],
    home: Path,
    *,
    connect: Callable[[], AbstractContextManager[psycopg.Connection]] | None = None,
) -> UsageLedger:
    return UsageLedger(
        usage_writer(connect if connect is not None else lambda: database().connect()),
        machine,
        home.name,
        _new_call_id,
    )


def _new_call_id() -> str:
    return f"api:{uuid4()}"


def _write_usage[Row](
    connect: Callable[[], AbstractContextManager[psycopg.Connection[Row]]],
    entry: UsageLedgerEntry,
    *,
    sealed: bool = False,
) -> bool:
    try:
        try:
            return _commit_usage(connect, entry, sealed=sealed)
        except psycopg.Error as error:
            if not (
                retryable_connection_error(error)
                or isinstance(
                    error, (psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable)
                )
            ):
                raise
            # meiva:link base/lm/usage/README.md
            return _commit_usage(connect, entry, sealed=sealed)
    except Exception as exc:
        conflict = isinstance(exc, UsageLedgerConflictError)
        logger.warning(
            "LLM usage ledger {reason} for {call_id}: {error_type}",
            event="llm_usage_ledger_write_failed",
            reason="conflict" if conflict else "database",
            call_id=entry.call_id,
            error_type=type(exc).__name__,
            failures=1,
            agent_id=entry.agent_id,
        )
        if conflict:
            raise
        if isinstance(exc, (psycopg.DataError, psycopg.IntegrityError)):
            raise UsageLedgerRejectedError("LLM usage row rejected") from exc
        raise UsageLedgerWriteError("LLM usage commit failed") from exc


def _commit_usage[Row](
    connect: Callable[[], AbstractContextManager[psycopg.Connection[Row]]],
    entry: UsageLedgerEntry,
    *,
    sealed: bool,
) -> bool:
    with connect() as conn:
        if sealed:
            return _commit_sealed_usage(conn, entry)
        _ = conn.execute("SET TRANSACTION READ WRITE")
        _ = conn.execute("SET LOCAL synchronous_commit TO on")
        return insert_usage(conn, entry)


# meiva:link base/lm/usage/README.md
def _commit_sealed_usage[Row](conn: psycopg.Connection[Row], entry: UsageLedgerEntry) -> bool:
    previous = conn.read_only
    conn.read_only = False
    try:
        with conn.transaction():
            if (existing := _find_usage(conn, entry.call_id)) is not None:
                _verify_replay(existing, entry, sealed=True)
                return False
            _ = conn.execute("SET LOCAL synchronous_commit TO on")
            return insert_usage(conn, entry, sealed=True)
    finally:
        if not conn.closed:
            conn.read_only = previous
