import asyncio
import json
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path

from base.host.boundary.untyped import object_sequence
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.pricing.archive import load_price_book
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.provider.recorded_calls import RecordHome
from meiva_meta_harness.agent_host.invocation.settlement.model_calls import (
    BOOKED_PER_CALL_FROM,
    RecordedCallBooks,
)
from meiva_meta_harness.agent_host.invocation.tests.delivery_fixture import delivery_writes
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT

_FIRST = "0190a000-0000-7000-8000-000000000001"
_FORK = "0190a000-0000-7000-8000-000000000002"


def _write(home: RecordHome, session: str, *calls: tuple[str, int, datetime]) -> None:
    path = project_record_path(home.provider_home, Path("/work"), session)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for message_id, tokens_out, at in calls:
            row = {
                "type": "assistant",
                "sessionId": session,
                "timestamp": at.isoformat(),
                "message": {
                    "id": message_id,
                    "model": "claude-sonnet-5-5",
                    "usage": {"input_tokens": 10, "output_tokens": tokens_out},
                },
            }
            _ = stream.write(json.dumps(row) + "\n")


def _ledger(writes: HostLocalWrites) -> Sequence[object]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return object_sequence(
            conn.execute(
                "SELECT call_id, tokens_out FROM host_llm_usage_ledger ORDER BY call_id"
            ).fetchall()
        )


async def test_books_each_message_once_with_its_whole_reply(tmp_path: Path) -> None:
    writes = delivery_writes(tmp_path, asyncio.Event())
    home = RecordHome("claude_code", tmp_path / "claude")
    now = BOOKED_PER_CALL_FROM + timedelta(hours=1)
    prices = load_price_book()

    async def book(books: RecordedCallBooks, session: str) -> None:
        await books.book(AGENT, home, (session,), fallback_model=None, now=now)

    books = RecordedCallBooks(writes, prices)
    _write(
        home,
        _FIRST,
        ("msg_before", 5, BOOKED_PER_CALL_FROM - timedelta(seconds=1)),
        ("msg_1", 3, now),
    )
    await book(books, _FIRST)
    assert _ledger(writes) == [(f"claude:{_FIRST}:msg_1", 3)]

    # The reply's final count comes later, and a fork copies the message without a mark.
    _write(home, _FIRST, ("msg_1", 80, now))
    _write(home, _FORK, ("msg_1", 80, now), ("msg_2", 7, now))
    await book(books, _FIRST)
    await book(books, _FORK)
    expected: list[object] = [(f"claude:{_FIRST}:msg_1", 80), (f"claude:{_FORK}:msg_2", 7)]
    assert _ledger(writes) == expected

    # A new Host process reads the records from the start.
    restarted = RecordedCallBooks(writes, prices)
    await book(restarted, _FIRST)
    await book(restarted, _FORK)
    assert _ledger(writes) == expected


async def test_a_call_with_contradictory_counts_is_booked_unpriced_beside_the_others(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    writes = delivery_writes(tmp_path, asyncio.Event())
    home = RecordHome("codex", tmp_path / "codex")
    now = BOOKED_PER_CALL_FROM + timedelta(hours=1)
    record = (
        home.provider_home / "sessions/2026/12/23" / f"rollout-2026-12-23T01-00-00-{_FIRST}.jsonl"
    )
    record.parent.mkdir(parents=True)
    _ = record.write_text(
        "".join(
            json.dumps(
                {
                    "type": "token_usage_record",
                    "timestamp": now.isoformat(),
                    "payload": {
                        "response_id": response,
                        "model": "gpt-6.1-sol",
                        "usage": {
                            "input_tokens": 10,
                            "cached_input_tokens": cached,
                            "output_tokens": 5,
                        },
                    },
                }
            )
            + "\n"
            for response, cached in (("bad", 11), ("good", 4))
        ),
        encoding="utf-8",
    )

    books = RecordedCallBooks(writes, load_price_book())
    await books.book(AGENT, home, (_FIRST,), fallback_model=None, now=now)

    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = object_sequence(
            conn.execute(
                "SELECT call_id, tokens_in, cache_read, priced, cost_usd IS NULL "
                "FROM host_llm_usage_ledger ORDER BY call_id"
            ).fetchall()
        )
    assert rows == [(f"codex:{_FIRST}:bad", 10, 11, 0, 1), (f"codex:{_FIRST}:good", 10, 4, 1, 0)]
    [warning] = loguru_records.extras(event="llm_usage_unpriced", level="WARNING")
    assert warning["cause"] == "bad_usage"
    assert "cache_read=11" in str(warning["detail"])
