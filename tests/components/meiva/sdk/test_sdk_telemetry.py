"""Unit tests for meiva/support/sdk/telemetry.py — the SDK-usage runtime primitives.

Covers independent public entries, explicit execution tallies, call-local snapshots
and the event write (`emit`).
"""

from __future__ import annotations

from typing import Any

import pytest

from base.telemetry.tests.capture.event_capture import EmittedEvents
from base.telemetry.tests.capture.event_capture import emitted_events as emitted_events
from meiva.support.context.tests.agents import agent_uuid
from meiva.support.sdk import telemetry as sdk_usage_telemetry
from meiva.support.sdk.tally import SdkCallTally
from meiva_harness.history.sdk_calls import sdk_calls_by_tool_call_id


# meiva:note
# (fn, detail) of every emitted call, in emit order. The emitter omits `detail` when the call
# carried none, so its absence reads as `None` here rather than as an empty mapping.
def _emitted_calls(emitted_events: EmittedEvents) -> list[tuple[str, object]]:
    return [
        (str(event.attributes["fn"]), event.attributes.get("detail")) for event in emitted_events
    ]


# ── scope gate ────────────────────────────────────────────────────────────────


def test_emit_without_execution_tally(emitted_events: EmittedEvents) -> None:
    assert (
        sdk_usage_telemetry.run_metered(
            "ns.fn",
            lambda: "ok",
            (),
            {},
            identity={},
        )
        == "ok"
    )
    assert _emitted_calls(emitted_events) == [("ns.fn", None)]


@pytest.mark.parametrize(
    ("fn", "args", "kwargs", "target"),
    [
        ("agents.interrupt", (12, "why"), {}, 12),
        ("agents.terminate", (), {"agent_id": 9}, 9),
        ("agents.spawn", ("a prompt",), {}, None),
        ("agents.list_agents", (), {"display_to_user": True}, None),
        ("files.read", (5,), {}, None),
    ],
)
def test_an_agents_call_records_the_agent_it_was_aimed_at(
    emitted_events: EmittedEvents,
    fn: str,
    args: tuple[object, ...],
    kwargs: dict[str, object],
    target: int | None,
) -> None:
    sdk_usage_telemetry.run_metered(
        fn,
        lambda *_a, **_k: None,
        args,
        kwargs,
        identity={"agent_id": agent_uuid(3), "source": f"agent:{agent_uuid(3)}"},
    )

    [event] = emitted_events
    assert event.target_agent_id == (None if target is None else str(target))


def test_call_owns_its_entry_identity_snapshot(emitted_events: EmittedEvents) -> None:
    """Mutation of the caller's mapping during the body cannot relabel the emitted event."""
    identity: dict[str, Any] = {"agent_id": agent_uuid(41), "source": f"agent:{agent_uuid(41)}"}

    def body() -> str:
        identity.update(agent_id=agent_uuid(42), source=f"agent:{agent_uuid(42)}")
        return "done"

    assert (
        sdk_usage_telemetry.run_metered(
            "ns.fn",
            body,
            (),
            {},
            identity=identity,
        )
        == "done"
    )
    emitted = next(iter(emitted_events))
    assert emitted.agent_id == agent_uuid(41)
    assert emitted.source == f"agent:{agent_uuid(41)}"


def test_emit_with_explicit_execution_tally(emitted_events: EmittedEvents) -> None:
    tally = SdkCallTally()
    assert (
        sdk_usage_telemetry.run_metered(
            "ns.fn",
            lambda: "ok",
            (),
            {},
            identity={},
            tally=tally,
        )
        == "ok"
    )
    assert _emitted_calls(emitted_events) == [("ns.fn", None)]


# ── independent public entries ───────────────────────────────────────────────


def test_each_public_entry_emits(emitted_events: EmittedEvents) -> None:
    def inner() -> str:
        return sdk_usage_telemetry.run_metered(
            "ns.inner",
            lambda: "inner",
            (),
            {},
            identity={},
            tally=tally,
        )

    tally = SdkCallTally()
    out = sdk_usage_telemetry.run_metered(
        "ns.outer",
        inner,
        (),
        {},
        identity={},
        tally=tally,
    )
    assert out == "inner"
    assert _emitted_calls(emitted_events) == [("ns.inner", None), ("ns.outer", None)]


def test_return_and_exception_pass_through(emitted_events: EmittedEvents) -> None:
    _ = emitted_events

    def add(a: int, b: int) -> int:
        return a + b

    tally = SdkCallTally()
    assert (
        sdk_usage_telemetry.run_metered(
            "ns.fn",
            add,
            (2, 3),
            {},
            identity={},
            tally=tally,
        )
        == 5
    )

    def boom() -> None:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        sdk_usage_telemetry.run_metered(
            "ns.boom",
            boom,
            (),
            {},
            identity={},
            tally=tally,
        )


def test_failed_call_still_emits(emitted_events: EmittedEvents) -> None:
    def boom() -> None:
        raise ValueError("x")

    tally = SdkCallTally()
    with pytest.raises(ValueError, match="x"):
        sdk_usage_telemetry.run_metered(
            "ns.boom",
            boom,
            (),
            {},
            identity={},
            tally=tally,
        )
    assert _emitted_calls(emitted_events) == [
        ("ns.boom", None)
    ]  # invocation counts even when the call raises


def test_emit_carries_top_level_duration(emitted_events: EmittedEvents) -> None:
    sdk_usage_telemetry.emit(
        "shell.run",
        {"k": 1},
        duration=0.42,
        identity={},
    )
    assert [event.attributes for event in emitted_events] == [
        {"fn": "shell.run", "duration": 0.42, "detail": {"k": 1}}
    ]


def test_every_call_is_recorded(emitted_events: EmittedEvents) -> None:
    for _ in range(10):
        sdk_usage_telemetry.emit("files.read", identity={})
    assert len(emitted_events) == 10


def test_emit_omits_detail_when_empty(emitted_events: EmittedEvents) -> None:
    sdk_usage_telemetry.emit("files.read", identity={})
    assert "detail" not in next(iter(emitted_events)).attributes


# ── explicit execution tally ──────────────────────────────────────────────────


def test_explicit_owner_collects_full_tally_per_fn(emitted_events: EmittedEvents) -> None:
    """Loop N executions count N; a call that never runs counts nothing; emit's
    spy sees the same order of calls."""
    tally = SdkCallTally()
    for _ in range(3):
        sdk_usage_telemetry.run_metered(
            "files.read",
            lambda: "ok",
            (),
            {},
            identity={},
            tally=tally,
        )
    sdk_usage_telemetry.run_metered(
        "shell.run",
        lambda: "ok",
        (),
        {},
        identity={},
        tally=tally,
    )
    assert tally.snapshot() == {"files.read": 3, "shell.run": 1}
    assert [fn for fn, _ in _emitted_calls(emitted_events)] == [
        "files.read",
        "files.read",
        "files.read",
        "shell.run",
    ]


def test_tally_counts_a_failed_public_entry_too(emitted_events: EmittedEvents) -> None:
    """Like its event, a call that raises still counts — it really executed."""
    _ = emitted_events

    def boom() -> None:
        raise ValueError("x")

    tally = SdkCallTally()
    with pytest.raises(ValueError, match="x"):
        sdk_usage_telemetry.run_metered(
            "ns.boom",
            boom,
            (),
            {},
            identity={},
            tally=tally,
        )
    assert tally.snapshot() == {"ns.boom": 1}


def test_tally_counts_each_public_entry(emitted_events: EmittedEvents) -> None:
    """Internal public SDK fan-out is a separate entry in the execution tally."""
    _ = emitted_events

    def inner() -> str:
        return sdk_usage_telemetry.run_metered(
            "ns.inner",
            lambda: "inner",
            (),
            {},
            identity={},
            tally=tally,
        )

    tally = SdkCallTally()
    sdk_usage_telemetry.run_metered(
        "ns.outer",
        inner,
        (),
        {},
        identity={},
        tally=tally,
    )
    assert tally.snapshot() == {"ns.inner": 1, "ns.outer": 1}


def test_calls_keep_their_explicit_tally_owner(emitted_events: EmittedEvents) -> None:
    _ = emitted_events
    sdk_usage_telemetry.run_metered(
        "ns.fn", lambda: "ok", (), {}, identity={}
    )  # framework-internal: no tally
    first = SdkCallTally()
    sdk_usage_telemetry.run_metered(
        "a.fn",
        lambda: "ok",
        (),
        {},
        identity={},
        tally=first,
    )
    second = SdkCallTally()
    sdk_usage_telemetry.run_metered(
        "b.fn",
        lambda: "ok",
        (),
        {},
        identity={},
        tally=second,
    )
    assert first.snapshot() == {"a.fn": 1}
    assert second.snapshot() == {"b.fn": 1}


def test_tally_entries_sorts_by_descending_count_then_method() -> None:
    assert sdk_usage_telemetry.tally_entries({"b.x": 2, "a.x": 2, "c.x": 5}) == [
        {"method": "c.x", "count": 5},
        {"method": "a.x", "count": 2},
        {"method": "b.x", "count": 2},
    ]
    assert sdk_usage_telemetry.tally_entries({}) == []


# ── reading the metadata back off exec_output messages ────────────────────────


def _exec_output(tool_call_id: str, sdk_calls: list[dict[str, Any]] | None) -> Any:
    from langchain_core.messages import ToolMessage

    kwargs: dict[str, Any] = {"meiva_msg_type": "exec_output"}
    if sdk_calls is not None:
        kwargs["sdk_calls"] = sdk_calls
    return ToolMessage(content="out", tool_call_id=tool_call_id, additional_kwargs=kwargs)


def test_sdk_calls_by_tool_call_id_reads_exec_output_metadata() -> None:
    """Present-and-empty maps to `[]` (a real zero); a message without the field
    (pre-tally history) stays absent from the map; other messages are ignored."""
    from langchain_core.messages import HumanMessage, ToolMessage

    messages = [
        HumanMessage(content="hi"),
        _exec_output("tc-1", [{"method": "files.read", "count": 3}]),
        _exec_output("tc-2", []),
        _exec_output("tc-3", None),
        ToolMessage(content="x", tool_call_id="tc-4"),
    ]
    index = sdk_calls_by_tool_call_id(messages)
    assert index == {
        "tc-1": [sdk_usage_telemetry.SdkCall(method="files.read", count=3)],
        "tc-2": [],
    }


def test_sdk_calls_by_tool_call_id_respects_the_start_window() -> None:
    """Only messages[start:] is scanned — the rendered span."""
    messages = [
        _exec_output("tc-1", [{"method": "files.read", "count": 1}]),
        _exec_output("tc-2", [{"method": "shell.run", "count": 1}]),
    ]
    assert set(sdk_calls_by_tool_call_id(messages, start=1)) == {"tc-2"}
