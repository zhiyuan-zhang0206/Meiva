"""Where a finished model call goes when nobody hears of it at once."""

import tempfile
from datetime import UTC, datetime
from pathlib import Path

from base.api_contracts.harness.arp.jsonl import CallUsage
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from meiva_harness.sdk.booking import host_recorder
from meiva_harness.storage.call_journal import CallJournal, journaled_calls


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


def test_a_call_between_turns_is_found_with_the_input_before_it(tmp_path: Path) -> None:
    database = tmp_path / "model_calls.db"
    assert journaled_calls(database, ("first",)) == ((), None)
    journal = CallJournal(database, darwin=False)
    journal.ensure()
    for call_id, key in (("a", "first"), ("compaction", None), ("b", "second")):
        journal.record(_call(call_id), key)

    assert journaled_calls(database, ("first",)) == ((_call("a"), _call("compaction")), None)
    assert journaled_calls(database, ("second", "first", "other"))[0] == (
        _call("a"),
        _call("compaction"),
        _call("b"),
    )


def test_an_operation_goes_on_without_a_host_to_book_with() -> None:
    assert host_recorder({}) is None
    with tempfile.TemporaryDirectory(prefix="meiva-", dir="/tmp") as directory:
        record = host_recorder({HOST_SDK_SOCKET_ENV: str(Path(directory) / "gone.sock")})
        assert record is not None
        record(_call("unheard"))
