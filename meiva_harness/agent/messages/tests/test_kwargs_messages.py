"""The `meiva_harness.agent.messages` constructors store the discriminator as a plain `str`.

A `StrEnum` member would send the checkpoint serializer down its Enum custom-type path."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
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
from meiva_harness.messages.kwargs import ExecStatus, MeivaMsgType, read_meiva_kwargs

_PICKED_UP_AT = datetime(2026, 1, 1, tzinfo=UTC)


def test_stored_discriminator_is_plain_str() -> None:
    """Constructors store `meiva_msg_type` / `meiva_note_tag` as plain `str`, never
    the StrEnum member — the serialization-safety invariant."""
    inbound = inbound_message(
        content="hi",
        source="user",
        inbound_id=1,
        body_start=0,
        times=InboundTimes(arrived_at=None, picked_up_at=_PICKED_UP_AT),
    )
    note = system_note_message(
        content="n", tag=NoteTag.MEMORY, picked_up_at=_PICKED_UP_AT, inputs=TimestampPolicy.off()
    )
    exec_out = exec_output_message(
        content="ok",
        tool_call_id="t1",
        status=ExecStatus.COMPLETED,
        body_start=0,
        created_at=datetime.now(UTC),
    )

    inbound_kwargs = read_meiva_kwargs(inbound)
    note_kwargs = read_meiva_kwargs(note)
    exec_kwargs = read_meiva_kwargs(exec_out)
    assert type(inbound_kwargs.get("meiva_msg_type")) is str
    assert inbound_kwargs.get("meiva_msg_type") == MeivaMsgType.INBOUND
    assert type(note_kwargs.get("meiva_msg_type")) is str
    assert type(note_kwargs.get("meiva_note_tag")) is str
    assert note_kwargs.get("meiva_note_tag") == NoteTag.MEMORY
    assert type(exec_kwargs.get("meiva_msg_type")) is str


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


def test_exec_output_sdk_calls_survive_checkpoint_roundtrip() -> None:
    """The metadata is plain JSON and survives the checkpoint serializer as-is."""
    serde = JsonPlusSerializer()
    msg = exec_output_message(
        content="ok",
        tool_call_id="t1",
        sdk_calls=[{"method": "files.read", "count": 3}],
        status=ExecStatus.COMPLETED,
        body_start=0,
        created_at=datetime.now(UTC),
    )
    restored = object_of(serde.loads_typed, serde.dumps_typed(msg))
    assert isinstance(restored, BaseMessage)
    assert read_meiva_kwargs(restored).get("sdk_calls") == [{"method": "files.read", "count": 3}]


def test_exec_output_records_status_start_and_body_offset() -> None:
    started = datetime(2026, 10, 4, 10, 56, 22, tzinfo=UTC)
    msg = exec_output_message(
        content="Code execution output after running for 1min 53s:\n\nhi\n",
        tool_call_id="t",
        status=ExecStatus.TIMED_OUT,
        body_start=len("Code execution output after running for 1min 53s:\n\n"),
        started_at=started,
        exec_ms=113_000,
        created_at=datetime.now(UTC),
    )
    kwargs = read_meiva_kwargs(msg)
    assert kwargs.get("meiva_exec_status") == "timed_out"
    assert kwargs.get("meiva_exec_started_at") == started.isoformat()
    assert kwargs.get("meiva_exec_ms") == 113_000
    assert msg.text[kwargs.get("meiva_exec_body_start", -1) :] == "hi\n"


def test_inbound_records_where_its_content_begins() -> None:
    msg = inbound_message(
        content="Agent 5 [t]:\n\nhi",
        source="agent:5",
        inbound_id=1,
        body_start=14,
        times=InboundTimes(arrived_at=None, picked_up_at=_PICKED_UP_AT),
    )
    kwargs = read_meiva_kwargs(msg)
    assert msg.text[kwargs.get("meiva_inbound_body_start", -1) :] == "hi"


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


def test_exec_output_requires_a_creation_time() -> None:
    with pytest.raises(TypeError, match="created_at"):
        exec_output_message(  # pyright: ignore[reportCallIssue]
            content="ok", tool_call_id="t1", status=ExecStatus.COMPLETED, body_start=0
        )
