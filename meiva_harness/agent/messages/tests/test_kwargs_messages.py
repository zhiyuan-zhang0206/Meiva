"""The `meiva_harness.agent.messages` constructors store the discriminator as a plain `str`.

A `StrEnum` member would send the checkpoint serializer down its Enum custom-type path."""

from __future__ import annotations

from datetime import UTC, datetime

from langchain_core.messages import BaseMessage
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.harness.values import NoteTag
from base.host.boundary.untyped import object_of
from meiva_harness.agent.messages import (
    InboundTimes,
    exec_output_message,
    inbound_message,
    system_note_message,
)
from meiva_harness.messages.kwargs import ExecStatus, read_meiva_kwargs

_PICKED_UP_AT = datetime(2026, 1, 1, tzinfo=UTC)


def test_checkpoint_roundtrip_no_custom_type() -> None:
    """A tagged message round-trips through the LangGraph checkpoint serializer
    with the discriminator staying a plain `str` (no Enum custom-type path)."""
    serde = JsonPlusSerializer()
    note = system_note_message(
        content="n", tag=NoteTag.SECURITY, picked_up_at=_PICKED_UP_AT, inputs=TimestampPolicy.off()
    )
    restored = object_of(serde.loads_typed, serde.dumps_typed(note))
    assert isinstance(restored, BaseMessage)
    tag = read_meiva_kwargs(restored).get("meiva_note_tag")
    assert type(tag) is str
    assert tag == NoteTag.SECURITY


def test_exec_output_sdk_calls_present_empty_and_omitted() -> None:
    """The exec_output's `sdk_calls` (the run's real SDK-call tally) is written
    when known — `[]` stays a present, real zero — and omitted when unknown."""
    sized = exec_output_message(
        content="ok",
        tool_call_id="t1",
        sdk_calls=[{"method": "files.read", "count": 3}],
        status=ExecStatus.COMPLETED,
        body_start=0,
        created_at=datetime.now(UTC),
    )
    assert read_meiva_kwargs(sized).get("sdk_calls") == [{"method": "files.read", "count": 3}]

    empty = exec_output_message(
        content="ok",
        tool_call_id="t2",
        sdk_calls=[],
        status=ExecStatus.COMPLETED,
        body_start=0,
        created_at=datetime.now(UTC),
    )
    assert read_meiva_kwargs(empty).get("sdk_calls") == []

    unknown = exec_output_message(
        content="ok",
        tool_call_id="t3",
        status=ExecStatus.COMPLETED,
        body_start=0,
        created_at=datetime.now(UTC),
    )
    assert "sdk_calls" not in read_meiva_kwargs(unknown)


def test_inbound_without_a_queue_row_carries_no_inbound_id_and_keeps_its_message_id() -> None:
    msg = inbound_message(
        content="hi",
        source="codex",
        inbound_id=None,
        body_start=0,
        times=InboundTimes(
            arrived_at=datetime(2026, 10, 13, tzinfo=UTC), picked_up_at=_PICKED_UP_AT
        ),
    )
    kwargs = read_meiva_kwargs(msg)
    assert "meiva_inbound_id" not in kwargs
    assert kwargs.get("meiva_created_at") == "2026-10-13T00:00:00+00:00"
    assert "meiva_picked_up_at" in kwargs
