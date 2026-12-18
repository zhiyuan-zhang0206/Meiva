from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from base.api_contracts.status import SubscriptionBalance, SubscriptionWindow
from base.host.private_storage import write_private_bytes
from services.agent_runner.agent_host.invocation.host_runtime.host_db.attention import (
    read_attention_focus_events,
    read_attention_quiet_hours,
    record_attention_focus,
    summarize_host_attention,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.migrate import (
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.outbox import (
    apply_peer_sync_batch,
    read_outbox_since,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.schema import (
    HOST_SCHEMA_VERSION,
    ensure_host_schema,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.summaries import (
    AgentSummaryInput,
    upsert_local_agent_summary,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.usage_balances import (
    TurnActivityHourlyInput,
    UsageHourlyInput,
    format_utc_us,
    hour_utc_str,
    read_cluster_usage_summary,
    read_peer_running_count,
    read_peer_turn_activity,
    read_subscription_balances,
    seed_subscription_balances_from_dir,
    sync_local_usage_hours,
    upsert_local_turn_activity_hour,
    upsert_subscription_balance,
)


def test_subscription_balance_lww_sync_and_dir_seeding(tmp_path: Path) -> None:
    db_mini = ensure_host_db(tmp_path / "mini" / "state")
    db_air = ensure_host_db(tmp_path / "air" / "state")
    now = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)
    older = SubscriptionBalance(
        node="laptop-air",
        provider="antigravity",
        account="antigravity-388",
        observed_at=now - timedelta(hours=2),
        expires_at=now - timedelta(hours=1, minutes=30),
        windows=(SubscriptionWindow(group="gemini", name="session", remaining_percent=95.0),),
    )
    newer = SubscriptionBalance(
        node="main-mini",
        provider="antigravity",
        account="antigravity-388",
        observed_at=now - timedelta(minutes=10),
        expires_at=now + timedelta(minutes=20),
        windows=(SubscriptionWindow(group="gemini", name="session", remaining_percent=72.5),),
    )
    with host_db_connection(db_mini) as conn_mini:
        assert upsert_subscription_balance(conn_mini, newer)
        assert not upsert_subscription_balance(conn_mini, older)
        events, head = read_outbox_since(conn_mini, since_seq=0)
        assert len(events) == 1 and events[0].kind == "subscription_balance"
    with host_db_connection(db_air) as conn_air:
        assert upsert_subscription_balance(conn_air, older)
        _ = apply_peer_sync_batch(
            conn_air,
            peer_host="main-mini",
            events=events,
            latest_seq=head,
            observed_at=format_utc_us(now),
        )
        bal_dir = tmp_path / "air" / "subscription-balances"
        write_private_bytes(
            bal_dir / "antigravity-antigravity-388.json", older.model_dump_json().encode()
        )
        assert (
            seed_subscription_balances_from_dir(
                conn_air, bal_dir, local_node="laptop-air", uid=bal_dir.stat().st_uid, now=now
            )
            == 0
        )
        rows = read_subscription_balances(conn_air)
        assert (
            len(rows) == 1
            and rows[0].node == "main-mini"
            and rows[0].windows[0].remaining_percent == 72.5
        )


def test_subscription_balance_precision_lww(tmp_path: Path) -> None:
    db_mini = ensure_host_db(tmp_path / "mini" / "state")
    now = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)
    exact_s = SubscriptionBalance(
        node="laptop-air",
        provider="codex",
        account="codex-52",
        observed_at=now,
        expires_at=now + timedelta(minutes=30),
        windows=(SubscriptionWindow(group="default", name="primary", remaining_percent=80.0),),
    )
    subsec = SubscriptionBalance(
        node="main-mini",
        provider="codex",
        account="codex-52",
        observed_at=now + timedelta(microseconds=500_000),
        expires_at=now + timedelta(minutes=30),
        windows=(SubscriptionWindow(group="default", name="primary", remaining_percent=79.0),),
    )
    with host_db_connection(db_mini) as conn_mini:
        assert upsert_subscription_balance(conn_mini, exact_s)
        assert upsert_subscription_balance(conn_mini, subsec)
        assert not upsert_subscription_balance(conn_mini, exact_s)
        by_key = {(b.provider, b.account): b for b in read_subscription_balances(conn_mini)}
        assert by_key[("codex", "codex-52")].node == "main-mini"


def test_cluster_usage_and_turn_activity_sync_and_aggregate(tmp_path: Path) -> None:
    db_mini = ensure_host_db(tmp_path / "mini" / "state")
    db_air = ensure_host_db(tmp_path / "air" / "state")
    now = datetime(2026, 12, 15, 18, 30, tzinfo=UTC)
    hour_str = hour_utc_str(now)
    now_str = format_utc_us(now)
    mini_row = UsageHourlyInput(
        host="main-mini",
        hour_utc=hour_str,
        provider="anthropic",
        model="claude-sonnet-4-5",
        input_tokens=1000,
        output_tokens=200,
        cache_read_tokens=800,
        cache_write_tokens=100,
        cache_metered_input_tokens=1000,
        cost_usd=0.0,
        subscription_cost_usd=1.25,
        request_count=3,
        updated_at=now_str,
    )
    with host_db_connection(db_mini) as conn_mini:
        assert (
            sync_local_usage_hours(
                conn_mini, host="main-mini", hours=(hour_str,), rows=(mini_row,), updated_at=now_str
            )
            == 1
        )
        assert (
            sync_local_usage_hours(
                conn_mini, host="main-mini", hours=(hour_str,), rows=(mini_row,), updated_at=now_str
            )
            == 0
        )
        assert upsert_local_turn_activity_hour(
            conn_mini,
            TurnActivityHourlyInput(
                host="main-mini",
                hour_utc=hour_str,
                agent_ids=("uuid-1",),
                started_count=4,
                completed_count=3,
                failed_count=1,
                reconciliation_required_count=0,
                updated_at=now_str,
            ),
        )
        _ = upsert_local_agent_summary(
            conn_mini,
            AgentSummaryInput(
                agent_id=1,
                agent_uuid="uuid-1",
                host="main-mini",
                status="running",
                updated_at=now_str,
            ),
        )
        mini_events, mini_head = read_outbox_since(conn_mini, since_seq=0)

    air_row = UsageHourlyInput(
        host="laptop-air",
        hour_utc=hour_str,
        provider="openai",
        model="gpt-5",
        input_tokens=2000,
        output_tokens=500,
        cache_read_tokens=1000,
        cache_write_tokens=0,
        cache_metered_input_tokens=2000,
        cost_usd=0.75,
        subscription_cost_usd=0.0,
        request_count=2,
        updated_at=now_str,
    )
    with host_db_connection(db_air) as conn_air:
        _ = sync_local_usage_hours(
            conn_air, host="laptop-air", hours=(hour_str,), rows=(air_row,), updated_at=now_str
        )
        _ = apply_peer_sync_batch(
            conn_air,
            peer_host="main-mini",
            events=mini_events,
            latest_seq=mini_head,
            observed_at=now_str,
        )
        summary = read_cluster_usage_summary(
            conn_air, local_host="laptop-air", cutoff_hour_utc=hour_str, end_hour_utc=hour_str
        )
        assert (
            summary.has_usage_data,
            summary.tokens.input,
            summary.tokens.output,
            summary.tokens.cache_read,
            summary.tokens.cache_hit_pct,
        ) == (True, 3000, 700, 1800, 60.0)
        assert (
            summary.cost_usd,
            summary.subscription_cost_usd,
            summary.openai_cost_usd,
            summary.anthropic_cost_usd,
            summary.google_cost_usd,
        ) == (0.75, 1.25, 0.75, 0.0, 0.0)
        peer_turns = read_peer_turn_activity(
            conn_air, local_host="laptop-air", cutoff_hour_utc=hour_str, end_hour_utc=hour_str
        )
        assert peer_turns.agent_ids == frozenset({"uuid-1"})
        assert (peer_turns.started, peer_turns.completed, peer_turns.failed) == (4, 3, 1)
        assert read_peer_running_count(conn_air, local_host="laptop-air") == 1


def test_v8_to_v9_migration_adds_usage_columns_and_turn_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "v8_host.db"
    with closing(sqlite3.connect(db_path)) as conn:
        _ = conn.execute(
            """
            CREATE TABLE local_usage_hourly (
                host TEXT NOT NULL,
                hour_utc TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL NOT NULL DEFAULT 0.0,
                request_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (host, hour_utc, provider, model)
            ) STRICT
            """
        )
        _ = conn.execute(
            """
            CREATE TABLE peer_usage_hourly_cache (
                host TEXT NOT NULL,
                hour_utc TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL NOT NULL DEFAULT 0.0,
                request_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                synced_at TEXT NOT NULL,
                PRIMARY KEY (host, hour_utc, provider, model)
            ) STRICT
            """
        )
        _ = conn.execute(
            """
            INSERT INTO local_usage_hourly VALUES (
                'mini', '2026-12-15T10:00:00Z', 'openai', 'gpt-5',
                100, 50, 25, 0, 0.05, 1, '2026-12-15T10:05:00Z'
            )
            """
        )
        version = ensure_host_schema(conn, applied_at="2026-12-15T18:00:00Z")
        assert version == HOST_SCHEMA_VERSION == 15
        summary = read_cluster_usage_summary(
            conn,
            local_host="mini",
            cutoff_hour_utc="2026-12-15T10:00:00Z",
            end_hour_utc="2026-12-15T10:00:00Z",
        )
        assert summary.has_usage_data is True
        assert summary.tokens.input == 100
        assert summary.cost_usd == 0.05
        assert summary.subscription_cost_usd == 0.0


def test_attention_spans_record_sync_and_read_quiet_hours(tmp_path: Path) -> None:
    db_mini = ensure_host_db(tmp_path / "mini" / "state")
    db_air = ensure_host_db(tmp_path / "air" / "state")
    t0 = datetime(2026, 12, 16, 1, 0, tzinfo=UTC)
    with host_db_connection(db_mini) as conn_mini:
        record_attention_focus(
            conn_mini,
            host="main-mini",
            client_id="tab-1",
            agent_id=101,
            at=t0,
            span_id="span-1",
        )
        record_attention_focus(
            conn_mini,
            host="main-mini",
            client_id="tab-1",
            agent_id=102,
            at=t0 + timedelta(minutes=2),
            span_id="span-2",
        )
        _ = conn_mini.execute(
            "INSERT INTO operator_settings (key, value_json, updated_at) "
            "VALUES ('timezone', '\"Asia/Shanghai\"', ?), ('quiet_hours', '{\"start\":23,\"end\":8}', ?)",
            (format_utc_us(t0), format_utc_us(t0)),
        )
        events, head = read_outbox_since(conn_mini, since_seq=0)
        assert [e.kind for e in events] == ["attention_span", "attention_span"]
    with host_db_connection(db_air) as conn_air:
        assert read_attention_quiet_hours(conn_air).timezone is None
        assert (
            read_attention_quiet_hours(conn_air, default_timezone="America/Los_Angeles").timezone
            == "America/Los_Angeles"
        )
        fixed_tz = timezone(timedelta(hours=8))
        assert read_attention_quiet_hours(conn_air, default_timezone=fixed_tz).timezone == fixed_tz
        _ = apply_peer_sync_batch(
            conn_air,
            peer_host="main-mini",
            events=events,
            latest_seq=head,
            observed_at=format_utc_us(t0 + timedelta(minutes=3)),
        )
        focus_events = read_attention_focus_events(
            conn_air, since=t0 - timedelta(minutes=5), until=t0 + timedelta(minutes=5)
        )
        assert [(e.client_id, e.agent_id) for e in focus_events] == [
            ("tab-1", 101),
            ("tab-1", 102),
        ]
        summary = summarize_host_attention(
            conn_air,
            sends=(),
            since=t0 - timedelta(minutes=5),
            until=t0 + timedelta(minutes=10),
            default_timezone="Europe/London",
        )
        assert summary.quiet_seconds == 480.0
        shanghai_summary = summarize_host_attention(
            conn_air,
            sends=(),
            since=t0 - timedelta(minutes=5),
            until=t0 + timedelta(minutes=10),
            default_timezone="Asia/Shanghai",
        )
        assert shanghai_summary.quiet_seconds == 0.0
    with host_db_connection(db_mini, read_only=True) as conn_mini:
        quiet = read_attention_quiet_hours(conn_mini, default_timezone="America/Los_Angeles")
        assert (quiet.start_hour, quiet.end_hour, quiet.timezone) == (23, 8, "Asia/Shanghai")
