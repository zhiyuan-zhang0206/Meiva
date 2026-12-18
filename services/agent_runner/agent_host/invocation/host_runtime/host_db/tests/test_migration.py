from __future__ import annotations

import sqlite3
import stat
from pathlib import Path

from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.host_local import HOST_DB_BUSY_TIMEOUT_MS
from services.agent_runner.agent_host.invocation.host_runtime.host_db.migrate import (
    ensure_host_db,
    host_db_connection,
)

EXPECTED_HOST_TABLES = frozenset(
    {
        "local_agent_summary",
        "peer_agent_summary_cache",
        "host_sync_outbox",
        "peer_sync_cursors",
        "local_usage_hourly",
        "peer_usage_hourly_cache",
        "subscription_balances",
        "schedules",
        "schedule_runs",
        "operator_attention_spans",
        "operator_settings",
        "external_agent_questions",
        "external_question_operations",
        "external_agent_work_steps",
        "external_agent_steps",
        "external_chat_view",
        "external_chat_view_ops",
        "host_lifecycle",
    }
)


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = object_sequence(
        conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    )
    names: set[str] = set()
    for row in rows:
        match row:
            case (str() as name,):
                names.add(name)
            case _:
                raise AssertionError(f"unexpected sqlite_master row: {row!r}")
    return names


def _assert_wal_and_busy_timeout(conn: sqlite3.Connection) -> None:
    match object_of(conn.execute("PRAGMA journal_mode").fetchone):
        case (str() as mode,):
            assert mode.lower() == "wal"
        case other:
            raise AssertionError(f"unexpected journal_mode: {other!r}")
    match object_of(conn.execute("PRAGMA busy_timeout").fetchone):
        case (int() as busy_val,):
            assert busy_val >= HOST_DB_BUSY_TIMEOUT_MS
        case other:
            raise AssertionError(f"unexpected busy_timeout: {other!r}")


def test_fresh_host_db_installs_target_schema_with_private_permissions(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    host_db = ensure_host_db(state_dir)

    assert host_db == state_dir / "host.db"
    assert stat.S_IMODE(host_db.stat().st_mode) == 0o600
    assert ensure_host_db(state_dir) == host_db

    with host_db_connection(host_db, read_only=True) as conn:
        _assert_wal_and_busy_timeout(conn)
        tables = _table_names(conn)
        assert tables >= EXPECTED_HOST_TABLES
        assert "schema_migrations" not in tables
        assert "host_agents" not in tables
