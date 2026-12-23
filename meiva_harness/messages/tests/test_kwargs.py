from __future__ import annotations

from langchain_core.messages import HumanMessage


def test_read_time_prefers_picked_up_over_created_at() -> None:
    from langchain_core.messages import AIMessage

    from meiva_harness.messages.kwargs import message_read_time

    inbound = HumanMessage(
        content="x",
        additional_kwargs={
            "meiva_created_at": "2026-01-01T00:00:00+00:00",
            "meiva_picked_up_at": "2026-01-01T00:00:09+00:00",
        },
    )
    ai = AIMessage(content="y", additional_kwargs={"meiva_created_at": "2026-01-01T00:00:05+00:00"})
    assert message_read_time(inbound) == "2026-01-01T00:00:09+00:00"
    assert message_read_time(ai) == "2026-01-01T00:00:05+00:00"
    assert message_read_time(HumanMessage(content="legacy")) is None
