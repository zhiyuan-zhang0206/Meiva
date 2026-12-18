from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from sqlite3 import Connection

from base.db.sqlite.agent_migration import migrate_agent_db
from services.agent_runner.agent_host.invocation.provider.usage_record import HostUsageRow

# The agent's LLM usage ledger: one row per model call (`call_id`), so writing a call twice writes
# it once. Written in the transaction that records the turn the calls belong to.
_LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_llm_usage_ledger (
    call_id TEXT PRIMARY KEY,
    turn_inbox_id INTEGER NOT NULL,
    occurred_at TEXT NOT NULL,
    billing_mode TEXT NOT NULL CHECK (billing_mode IN ('subscription', 'api')),
    model TEXT NOT NULL,
    calls INTEGER NOT NULL CHECK (calls >= 1),
    tokens_in INTEGER NOT NULL CHECK (tokens_in >= 0),
    tokens_out INTEGER NOT NULL CHECK (tokens_out >= 0),
    tokens_reasoning INTEGER NOT NULL CHECK (tokens_reasoning >= 0),
    cache_read INTEGER,
    cache_write_5m INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_5m >= 0),
    cache_write_1h INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_1h >= 0),
    cache_write_30m INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_30m >= 0),
    cost_usd REAL,
    priced INTEGER NOT NULL CHECK (priced IN (0, 1))
) STRICT
"""
_LEDGER_INDEX = """
CREATE INDEX IF NOT EXISTS idx_host_llm_usage_ledger_occurred_at
    ON host_llm_usage_ledger (occurred_at)
"""
_UPSERT_SQL = """
INSERT INTO host_llm_usage_ledger (
    call_id, turn_inbox_id, occurred_at, billing_mode, model, calls,
    tokens_in, tokens_out, tokens_reasoning, cache_read,
    cache_write_5m, cache_write_1h, cache_write_30m, cost_usd, priced
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (call_id) DO NOTHING
"""


def ensure_ledger_schema(conn: Connection) -> None:
    _ = migrate_agent_db(conn)
    _ = conn.execute(_LEDGER_SCHEMA)
    _ = conn.execute(_LEDGER_INDEX)


def iso_utc(dt: datetime) -> str:
    utc = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return utc.isoformat(timespec="microseconds")


def upsert_usage_rows(conn: Connection, rows: Sequence[HostUsageRow]) -> int:
    ensure_ledger_schema(conn)
    inserted = 0
    for row in rows:
        cursor = conn.execute(
            _UPSERT_SQL,
            (
                row.call_id,
                row.turn_inbox_id,
                iso_utc(row.occurred_at),
                row.billing_mode,
                row.model,
                row.calls,
                row.tokens_in,
                row.tokens_out,
                row.tokens_reasoning,
                row.cache_read,
                row.cache_write_5m,
                row.cache_write_1h,
                row.cache_write_30m,
                row.cost_usd,
                1 if row.priced else 0,
            ),
        )
        if cursor.rowcount == 1:
            inserted += 1
    return inserted
