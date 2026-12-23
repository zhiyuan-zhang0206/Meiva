from __future__ import annotations

from datetime import UTC, datetime

from langchain_core.messages import AnyMessage, HumanMessage

from meiva_harness.agent.hooks.dump_name import earliest_read_time


def _stamped(stamp: str) -> HumanMessage:
    return HumanMessage(content="m", additional_kwargs={"meiva_created_at": stamp})


def test_a_stamp_without_a_timezone_is_read_as_utc_and_a_bad_one_is_skipped() -> None:
    messages: list[AnyMessage] = [_stamped("2026-08-13T07:00:00"), _stamped("garbage")]

    assert earliest_read_time(messages) == datetime(2026, 8, 13, 7, 0, tzinfo=UTC)
