from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from base.api_contracts.usage import (
    UsageLedgerConflictError,
    UsageLedgerEntry,
    UsageLedgerWriteError,
)
from base.db import Database
from base.db.usage_ledger import (
    UsageLedgerConnections,
    bind_usage_ledger,
    sealed_usage_writer,
    usage_writer,
)
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records


def _entry() -> UsageLedgerEntry:
    return UsageLedgerEntry(
        call_id="api:test",
        occurred_at=datetime(2026, 11, 1, tzinfo=UTC),
        agent_id=None,
        machine="test",
        cluster="test",
        source="test",
        billing="api",
        usage_kind="decision",
        model="test",
        requested_model=None,
        provider=None,
        provider_request_id=None,
        calls=1,
        complete=True,
        tokens_in=100,
        tokens_out=0,
        tokens_reasoning=None,
        cache_read=None,
        cache_write_5m=None,
        cache_write_1h=None,
        cache_write_30m=None,
        cost_usd=Decimal("0.000067"),
        price_snapshot={"price_miss": 0.67},
        price_source="live",
    )


def test_usage_replays_once_and_conflicts_fail(
    database: Database, loguru_records: LogRecords
) -> None:
    write = usage_writer(database.connect)
    entry = _entry()
    write(entry)
    write(entry)
    with pytest.raises(UsageLedgerConflictError):
        write(replace(entry, tokens_in=101))
    with database.connect() as conn:
        rows = conn.execute("SELECT tokens_in, cost_usd FROM llm_usage_ledger").fetchall()
    assert rows == [(100, Decimal("0.000067"))]
    [record] = loguru_records.events("llm_usage_ledger_write_failed")
    assert record["extra"]["reason"] == "conflict"
    assert record["extra"]["failures"] == 1


def test_usage_write_failure_is_reported_and_propagates(loguru_records: LogRecords) -> None:
    def disconnected() -> psycopg.Connection:
        raise ConnectionError("unreachable")

    with pytest.raises(UsageLedgerWriteError, match="commit failed"):
        usage_writer(disconnected)(_entry())
    [record] = loguru_records.events("llm_usage_ledger_write_failed")
    assert record["extra"]["reason"] == "database"
    assert record["extra"]["failures"] == 1


def test_resident_writer_reuses_working_connection_and_closes_it(
    database: Database,
    db_conn: psycopg.Connection,
    tmp_path: Path,
) -> None:
    connections = UsageLedgerConnections(lambda: database)
    first = _entry()
    write = bind_usage_ledger(
        lambda: database, lambda: "test", tmp_path, connect=connections.connection
    ).write_usage_row
    try:
        assert write(first)
        with connections.connection() as conn:
            pid = conn.info.backend_pid
        assert write(replace(first, call_id="api:second"))
        assert not write(first)
        with connections.connection() as conn:
            assert conn.info.backend_pid == pid
        assert db_conn.execute("SELECT count(*) FROM llm_usage_ledger").fetchone() == (2,)
    finally:
        connections.close()
    db_conn.commit()
    assert (
        db_conn.execute("SELECT pid FROM pg_stat_activity WHERE pid=%s", (pid,)).fetchone() is None
    )


def test_sealed_replay_validates_price_in_the_write_transaction(database: Database) -> None:
    entry = _entry()
    regular = usage_writer(database.connect)
    sealed = sealed_usage_writer(database.connect)
    assert sealed(entry)
    assert not sealed(entry)
    assert not regular(replace(entry, cost_usd=Decimal("0.000068")))
    with pytest.raises(UsageLedgerConflictError):
        sealed(replace(entry, cost_usd=Decimal("0.000068")))
