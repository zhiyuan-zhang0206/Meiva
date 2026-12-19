from __future__ import annotations

import sqlite3
import stat
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from base.agents.inbox.host_write import OperationKey, OriginPrincipal
from base.cluster.authority.peer_contract.agent_numbers import AgentNumberStore
from base.cluster.authority.peer_contract.trust import AgentNumbering
from base.db.sqlite.schema import SchemaVersionError
from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.agent_message_delivery import (
    AgentMessage,
    enqueue_message,
)
from services.agent_runner.agent_host.invocation.host_local import HOST_DB_BUSY_TIMEOUT_MS
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    AgentSummaryInput,
    append_sync_event,
    ensure_host_db,
    host_db_connection,
    mcp_subscriptions,
    record_attention_focus,
    upsert_local_agent_summary,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry_store import (
    read_stored_registry,
)
from services.agent_runner.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from services.agent_runner.agent_host.invocation.host_schedules.store import (
    NewSchedule,
    insert_schedule,
)
from services.agent_runner.host_deploy import read_active_agent_ids

EXPECTED_HOST_TABLES = frozenset(
    {
        "local_agent_summary",
        "peer_agent_summary_cache",
        "host_sync_outbox",
        "peer_sync_cursors",
        "local_usage_hourly",
        "peer_usage_hourly_cache",
        "local_turn_activity_hourly",
        "peer_turn_activity_hourly_cache",
        "subscription_balances",
        "user_attention_spans",
        "mcp_oauth_clients",
        "mcp_oauth_codes",
        "mcp_oauth_tokens",
        "host_agent_registry",
        "host_registry_documents",
        "schedules",
        "schedule_runs",
        "host_agent_number_head",
        "host_agent_numbers",
        "host_remote_agent_numbers",
        "agent_message_outbox",
        "agent_message_dead_letter",
        "mcp_event_subscriptions",
        "host_interrupt_intents",
    }
)
EXPECTED_HOST_INDEXES = frozenset(
    {
        "idx_peer_agent_summary_host",
        "idx_host_sync_outbox_kind_key",
        "idx_peer_usage_hourly_hour",
        "idx_peer_turn_activity_hourly_hour",
        "idx_user_attention_started",
        "idx_host_agent_registry_kind",
        "agent_message_outbox_pending",
    }
)


def _schema_objects(conn: sqlite3.Connection) -> tuple[frozenset[str], frozenset[str]]:
    rows = object_sequence(
        conn.execute(
            "SELECT type, name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall()
    )
    tables: set[str] = set()
    indexes: set[str] = set()
    for row in rows:
        match row:
            case ("table", str() as name):
                tables.add(name)
            case ("index", str() as name):
                indexes.add(name)
            case _:
                raise AssertionError(f"unexpected sqlite_schema row: {row!r}")
    return frozenset(tables), frozenset(indexes)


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
        assert conn.execute("PRAGMA user_version").fetchone() == (1,)
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        tables, indexes = _schema_objects(conn)
        assert tables == EXPECTED_HOST_TABLES
        assert indexes == EXPECTED_HOST_INDEXES


def test_host_writes_do_not_create_tables_after_ensure(tmp_path: Path) -> None:
    host_db = ensure_host_db(tmp_path / "state")
    with host_db_connection(host_db, read_only=True) as conn:
        before = _schema_objects(conn)

    now = datetime(2026, 1, 1, tzinfo=UTC)
    now_text = now.isoformat()
    target = UUID("0190a000-0000-7000-8000-000000000001")
    numbering = AgentNumbering("a" * 64, 1000, (("mini", 0),))
    with host_db_connection(host_db) as conn:
        _ = append_sync_event(
            conn,
            kind="agent_summary",
            entity_key=str(target),
            payload={},
            updated_at=now_text,
        )
        record_attention_focus(
            conn,
            host="mini",
            client_id="browser-fixture",
            agent_id=1,
            at=now,
            span_id="span-fixture",
        )
        _ = mcp_subscriptions.create_subscription(
            conn,
            subscription_id="sub-fixture",
            agent_uuid=str(target),
            event_types=("inbox_message",),
            delivery_mode="webhook",
            webhook_url="https://example.invalid/hook",
            hmac_secret="fixture-secret",  # noqa: S106
            now=now_text,
        )
        _ = upsert_local_agent_summary(
            conn,
            AgentSummaryInput(
                agent_id=1,
                agent_uuid=str(target),
                host="mini",
                updated_at=now_text,
            ),
        )
        _ = insert_schedule(
            conn,
            NewSchedule(
                name="ping",
                description=None,
                trigger=ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=60),
                action="message",
                timeout_seconds=60,
                next_fire_at=now,
                created_by=None,
                target_agent_uuid=str(target),
                message="hi",
            ),
            now=now,
        )
        numbers = AgentNumberStore("mini", numbering)
        numbers.initialize(conn)
        assert numbers.allocate(conn, target) > 0
        _ = enqueue_message(
            conn,
            AgentMessage(
                None,
                target,
                OperationKey("outbox-fixture"),
                "chat",
                "hello",
                None,
                OriginPrincipal("user:mini"),
            ),
        )

    with host_db_connection(host_db, read_only=True) as conn:
        assert _schema_objects(conn) == before
        assert conn.execute("PRAGMA user_version").fetchone() == (1,)
        assert conn.execute("SELECT COUNT(*) FROM local_agent_summary").fetchone() == (1,)
        assert conn.execute("SELECT COUNT(*) FROM agent_message_outbox").fetchone() == (1,)


@pytest.mark.parametrize("version", [0, 7])
def test_wrong_version_host_db_fails_owner_readers_without_modification(
    tmp_path: Path, version: int
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    host_db = state_dir / "host.db"
    with sqlite3.connect(host_db) as conn:
        _ = conn.execute("CREATE TABLE legacy (id INTEGER PRIMARY KEY)")
        _ = conn.execute(f"PRAGMA user_version = {version}")
    before = host_db.read_bytes()

    with pytest.raises(SchemaVersionError):
        _ = ensure_host_db(state_dir)
    with (
        pytest.raises(SchemaVersionError),
        host_db_connection(host_db, read_only=True),
    ):
        pytest.fail("read accepted a mismatched host.db version")
    with pytest.raises(SchemaVersionError), host_db_connection(host_db):
        pytest.fail("write accepted a mismatched host.db version")
    with pytest.raises(SchemaVersionError):
        _ = read_stored_registry(host_db)
    with pytest.raises(SchemaVersionError):
        _ = read_active_agent_ids(tmp_path)

    assert host_db.read_bytes() == before
