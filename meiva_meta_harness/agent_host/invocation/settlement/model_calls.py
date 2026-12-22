"""Book the model calls the Meiva Harness reports, each as soon as the Host hears of it.

A call can reach the Host more than once: from the live session, then from the harness's journal when
a record is read again. The ledger keeps one row per call id.
"""

import asyncio
from collections.abc import Sequence
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.api_contracts.harness.arp.jsonl import CallUsage
from base.log import logger
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.provider.usage_record import HostUsageRow

from .usage_rows import upsert_usage_rows


# meiva:note
# The harness priced the call when it finished. Its own log line carries the same quote.
def _row(call: CallUsage) -> HostUsageRow:
    return HostUsageRow(
        call_id=call.call_id,
        turn_inbox_id=call.inbox_id or 0,
        occurred_at=call.occurred_at,
        billing_mode="api",
        model=call.model,
        calls=1,
        tokens_in=call.tokens_in,
        tokens_out=call.tokens_out,
        tokens_reasoning=call.tokens_reasoning,
        cache_read=call.cache_read,
        cache_write_5m=call.cache_write_5m,
        cache_write_1h=call.cache_write_1h,
        cache_write_30m=call.cache_write_30m,
        cost_usd=call.cost_usd,
        priced=call.cost_usd is not None,
    )


def book_model_calls(writes: HostLocalWrites, agent: UUID, calls: Sequence[CallUsage]) -> None:
    if not calls:
        return
    with writes.local_turn_transaction(agent, write=True) as (conn, _authority):
        _ = upsert_usage_rows(conn, tuple(map(_row, calls)))


async def book_reported_calls(
    writes: HostLocalWrites, agent: UUID, calls: Sequence[CallUsage]
) -> None:
    """Book `calls` without letting a failure stop the delivery that reported them."""
    try:
        await asyncio.to_thread(book_model_calls, writes, agent, calls)
    except (OSError, RuntimeError, ValueError, SQLiteError) as error:
        logger.error("{} model calls of agent {} were not booked: {}", len(calls), agent, error)
