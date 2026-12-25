"""Book each model call once, as soon as the Host hears of it, whatever its turn ends in.

The Meiva Harness reports its calls; an external CLI writes them to its session record, where the Host
reads them. Either way a call can come up again, and the ledger keeps one row per call id.
"""

import asyncio
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import Final
from uuid import UUID

from base.api_contracts.harness.arp.jsonl import CallUsage
from base.host.boundary.untyped import object_sequence
from base.lm.pricing import PriceBook
from base.lm.usage.reading import UsageReading
from base.lm.usage.unpriced import warn_unpriced
from base.log import logger
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.provider.records.recorded_calls import (
    CallReader,
    RecordedCall,
    RecordHome,
)
from meiva_meta_harness.agent_host.invocation.provider.records.usage_record import (
    HostUsageRow,
    price_recorded_call,
)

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
    )


def book_model_calls(writes: HostLocalWrites, agent: UUID, calls: Sequence[CallUsage]) -> None:
    if not calls:
        return
    with writes.local_turn_transaction(agent, write=True) as (conn, _):
        _ = upsert_usage_rows(conn, tuple(map(_row, calls)))


async def book_reported_calls(
    writes: HostLocalWrites, agent: UUID, calls: Sequence[CallUsage]
) -> None:
    """Book `calls` without letting a failure stop the delivery that reported them."""
    try:
        await asyncio.to_thread(book_model_calls, writes, agent, calls)
    except (OSError, RuntimeError, ValueError, SQLiteError) as error:
        logger.error("{} model calls of agent {} were not booked: {}", len(calls), agent, error)


# Until this time the Host booked an external CLI's calls by completed turn. The calls that rule missed
# stay out of the ledger: past figures are not changed.
# meiva:link docs/decisions/llm/2026-12-23-external-calls-are-booked-from-the-record.md
BOOKED_PER_CALL_FROM: Final = datetime(2026, 12, 23, tzinfo=UTC)

_LEDGER_IDS: Final = {
    "claude_code": ("claude:", "claude;"),
    "codex": ("codex:", "codex;"),
    "antigravity": ("agy:", "agy;"),
}


def call_key(call_id: str) -> str:
    """What makes a call one call. A resumed or forked Claude Code session can hold a copy of an
    earlier session's messages, so there it is the message, whichever session has it."""
    match call_id.split(":", 2):
        case ["claude", _session, message] if message.startswith("msg_"):
            return f"claude:{message}"
        case _:
            return call_id


def unbooked_calls(
    conn: Connection, home: RecordHome, calls: Iterable[RecordedCall]
) -> tuple[RecordedCall, ...]:
    """The calls the ledger lacks, holds with a smaller reply than the record has now, or holds
    without a count although the record can be read now."""
    booked: dict[str, tuple[str, int, int]] = {}
    for row in object_sequence(
        conn.execute(
            "SELECT call_id, tokens_in, tokens_out FROM host_llm_usage_ledger "
            "WHERE call_id >= ? AND call_id < ?",
            _LEDGER_IDS[home.harness],
        ).fetchall()
    ):
        match row:
            case (str() as call_id, int() as tokens_in, int() as tokens_out):
                booked[call_key(call_id)] = (call_id, tokens_in, tokens_out)
            case _:
                raise ValueError("Malformed usage ledger row")
    wanted: list[RecordedCall] = []
    for call in calls:
        known = booked.get(call_key(call.call_id))
        if known is None:
            wanted.append(call)
            continue
        call_id, tokens_in, tokens_out = known
        counted_now = not (tokens_in or tokens_out) and isinstance(call.usage, UsageReading)
        if call_id == call.call_id and (counted_now or call.tokens_out > tokens_out):
            wanted.append(call)
    return tuple(wanted)


@dataclass(slots=True)
class RecordedCallBooks:
    """Books the calls external CLIs record. One per Host process: it remembers what it has read."""

    writes: HostLocalWrites
    prices: PriceBook
    booked_from: datetime = BOOKED_PER_CALL_FROM
    reader: CallReader = field(default_factory=CallReader)

    async def book(
        self,
        agent: UUID,
        home: RecordHome,
        sessions: Iterable[str],
        *,
        fallback_model: str | None,
        now: datetime,
    ) -> None:
        """Book what `sessions` recorded without letting a failure stop their delivery."""
        for session_id in sessions:
            try:
                await asyncio.to_thread(
                    self._book_session, agent, home, session_id, fallback_model, now
                )
            except (OSError, RuntimeError, ValueError, SQLiteError) as error:
                logger.error(
                    "Model calls of {} session {} were not booked: {}",
                    home.harness,
                    session_id,
                    error,
                )

    def _book_session(
        self,
        agent: UUID,
        home: RecordHome,
        session_id: str,
        fallback_model: str | None,
        now: datetime,
    ) -> None:
        unread = self.reader.unread(home, session_id)
        calls = [call for call in unread.calls if (call.occurred_at or now) >= self.booked_from]
        if calls:
            with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
                wanted = unbooked_calls(conn, home, calls)
            if wanted:
                rows = tuple(
                    price_recorded_call(
                        call, fallback_model=fallback_model, now=now, prices=self.prices
                    )
                    for call in wanted
                )
                with self.writes.local_turn_transaction(agent, write=True) as (conn, _):
                    _ = upsert_usage_rows(conn, rows)
                causes = Counter((row.model, row.unpriced) for row in rows)
                for (model, unpriced), count in causes.items():
                    if unpriced is not None:
                        warn_unpriced(model, unpriced, calls=count, agent_id=agent)
        self.reader.confirm(unread)
