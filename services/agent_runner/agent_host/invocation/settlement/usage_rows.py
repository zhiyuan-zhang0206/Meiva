from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from sqlite3 import Connection

from services.agent_runner.agent_host.invocation.provider.usage_record import HostUsageRow

# The agent's LLM usage ledger: one row per model call (`call_id`), so writing a call twice writes
# it once. Written in the transaction that records the turn the calls belong to.
_UPSERT_SQL = """
INSERT INTO host_llm_usage_ledger (
    call_id, turn_inbox_id, occurred_at, billing_mode, model, calls,
    tokens_in, tokens_out, tokens_reasoning, cache_read,
    cache_write_5m, cache_write_1h, cache_write_30m, cost_usd, priced
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (call_id) DO NOTHING
"""


def iso_utc(dt: datetime) -> str:
    utc = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return utc.isoformat(timespec="microseconds")


def upsert_usage_rows(conn: Connection, rows: Sequence[HostUsageRow]) -> int:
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
