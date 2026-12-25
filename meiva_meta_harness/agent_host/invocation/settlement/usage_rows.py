from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from sqlite3 import Connection, Cursor, IntegrityError

from base.log import logger
from meiva_meta_harness.agent_host.invocation.provider.records.usage_record import HostUsageRow

# The agent's LLM usage ledger: one row per model call (`call_id`), so writing a call twice writes
# it once. A CLI can record a call before its reply is complete; the fuller count then replaces it.
# A row without any count is a call whose report could not be read; a readable one replaces it.
_UPSERT_SQL = """
INSERT INTO host_llm_usage_ledger (
    call_id, turn_inbox_id, occurred_at, billing_mode, model, calls,
    tokens_in, tokens_out, tokens_reasoning, cache_read,
    cache_write_5m, cache_write_1h, cache_write_30m, cost_usd, priced
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (call_id) DO UPDATE SET
    tokens_in = excluded.tokens_in, tokens_out = excluded.tokens_out,
    tokens_reasoning = excluded.tokens_reasoning, cache_read = excluded.cache_read,
    cache_write_5m = excluded.cache_write_5m, cache_write_1h = excluded.cache_write_1h,
    cache_write_30m = excluded.cache_write_30m, cost_usd = excluded.cost_usd,
    priced = excluded.priced
WHERE excluded.tokens_out > host_llm_usage_ledger.tokens_out
    OR (host_llm_usage_ledger.tokens_in = 0 AND host_llm_usage_ledger.tokens_out = 0
        AND excluded.tokens_in > 0)
"""


def iso_utc(dt: datetime) -> str:
    utc = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return utc.isoformat(timespec="microseconds")


def upsert_usage_rows(conn: Connection, rows: Sequence[HostUsageRow]) -> int:
    """Write each row on its own: one the ledger cannot hold is logged and left out."""
    written = 0
    for row in rows:
        try:
            cursor = _upsert(conn, row)
        except (OverflowError, IntegrityError) as error:
            logger.error("The usage ledger cannot hold {!r}: {}", row, error)
            continue
        if cursor.rowcount == 1:
            written += 1
    return written


def _upsert(conn: Connection, row: HostUsageRow) -> Cursor:
    return conn.execute(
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
