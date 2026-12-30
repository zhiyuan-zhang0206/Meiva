"""Where a finished model call goes when nobody hears of it at once."""

import tempfile
from datetime import UTC, datetime
from pathlib import Path

from base.api_contracts.harness.arp.jsonl import RECORD_BATCH_LIMIT, CallUsage
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from meiva_harness.sdk.booking import host_recorder
from meiva_harness.storage.call_journal import CallJournal, CallPage, journaled_calls


def _call(call_id: str) -> CallUsage:
    return CallUsage(
        call_id=call_id,
        inbox_id=None,
        occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
        model="deepseek-flash",
        tokens_in=10,
        tokens_out=2,
        tokens_reasoning=0,
        cache_read=None,
        cache_write_5m=0,
        cache_write_1h=0,
        cache_write_30m=0,
        cost_usd=0.5,
    )


def test_call_pages_follow_insertion_order_independently_of_input_keys(tmp_path: Path) -> None:
    database = tmp_path / "model_calls.db"
    assert journaled_calls(database, 0) == CallPage()
    journal = CallJournal(database, darwin=False)
    journal.ensure()
    calls = tuple(_call(str(n)) for n in range(RECORD_BATCH_LIMIT + 1))
    for index, call in enumerate(calls):
        journal.record(call, "first" if index % 2 else None)
    journal.record(calls[0], "different input")

    first = journaled_calls(database, 0)
    assert first.calls == calls[:-1]
    assert first.next_seq is not None and first.unreadable is None
    assert journaled_calls(database, first.next_seq) == CallPage(calls[-1:])


def test_an_operation_goes_on_without_a_host_to_book_with() -> None:
    assert host_recorder({}) is None
    with tempfile.TemporaryDirectory(prefix="meiva-", dir="/tmp") as directory:
        record = host_recorder({HOST_SDK_SOCKET_ENV: str(Path(directory) / "gone.sock")})
        assert record is not None
        record(_call("unheard"))
