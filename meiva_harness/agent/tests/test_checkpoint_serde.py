"""Checkpoint msgpack allowlist — `STATIC_CHECKPOINT_MSGPACK_TYPES`.

LangGraph's `JsonPlusSerializer` deserializes pydantic-v2 channel values through
an explicit type allowlist. Without one it runs permissive and warns on **every**
checkpoint load for each unregistered type ("Deserializing unregistered type
meiva_harness.agent.state.* from checkpoint... This will be blocked in a future version") —
one line per type per process start. The framework's saver (`services/agent_runner/agent_host/daemon.py`)
passes `allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES`.

Guards:
- the five nested sub-states round-trip silently under the allowlist serde.
"""

import logging

import pytest
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from base.host.boundary.untyped import object_of
from meiva_harness.agent.state import (
    AttachEntry,
    AttachState,
)
from meiva_harness.history.checkpoint_serde import STATIC_CHECKPOINT_MSGPACK_TYPES

_SERDE_LOGGER = "langgraph.checkpoint.serde.jsonplus"


def _allowlist_serde() -> JsonPlusSerializer:
    return JsonPlusSerializer(allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES)


def _warning_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.message
        for r in caplog.get_records("call")
        if r.name == _SERDE_LOGGER and r.levelno >= logging.WARNING
    ]


# ── the nested sub-states round-trip silently under the allowlist ────


def test_allowlist_round_trip_is_silent(caplog: pytest.LogCaptureFixture) -> None:
    state = AttachState(pending=[AttachEntry(path="/example/render.png", label="render")])
    serde = _allowlist_serde()
    with caplog.at_level(logging.WARNING, logger=_SERDE_LOGGER):
        restored = object_of(serde.loads_typed, serde.dumps_typed(state))
    assert type(restored) is type(state)
    assert restored == state
    assert _warning_messages(caplog) == []


# ── every nested sub-state is registered ──────────────────────────────────


def test_static_allowlist_covers_all_nested_substates() -> None:
    """Hard guard for the allowlist contract: every nested sub-state — a
    BaseAgentState field whose value is a BaseModel instance — must be named
    in `meiva_harness/history/checkpoint_serde.py::STATIC_CHECKPOINT_MSGPACK_TYPES`. A new
    sub-state added without registration deserializes as a raw dict the
    moment the permissive default is gone (fails loudly on load, but the
    channel is already broken); this test makes the miss fail at CI time
    instead.

    Imported from meiva_harness.agent.state directly so the set is discovered from the
    schema, not duplicated here.
    """
    from pydantic import BaseModel as PydanticBaseModel

    from meiva_harness.agent.state import BaseAgentState

    nested: list[tuple[str, str]] = []
    for field in BaseAgentState.model_fields.values():
        annotation = field.annotation
        if isinstance(annotation, type) and issubclass(annotation, PydanticBaseModel):
            nested.append((annotation.__module__, annotation.__name__))
    assert nested, "expected at least one nested sub-state in BaseAgentState"
    for key in nested:
        assert key in STATIC_CHECKPOINT_MSGPACK_TYPES, (
            f"nested sub-state {key} missing from "
            f"meiva_harness/history/checkpoint_serde.py::STATIC_CHECKPOINT_MSGPACK_TYPES — add it "
            f"or the channel degrades to a raw dict on checkpoint load"
        )
