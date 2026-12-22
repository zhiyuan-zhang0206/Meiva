# meiva:note
# Envelope + typed-blob protocol tests for the exec subprocess
# (`meiva_harness/agent/execution/protocol.py`).
#
# The load-bearing assertions are the exact round-trips: the typed blob must
# reconstruct langchain messages field-for-field (AIMessage `usage_metadata`
# included — `convert_to_messages` loses it, which is why the protocol uses
# `JsonPlusSerializer` with the checkpoint allowlist) and `set` deltas, since
# the state snapshot (parent -> child) and the plugin state-update delta
# (child -> parent) both ride it.


from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeGuard
from uuid import UUID

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from base.api_contracts.operation_ids import ExecutionIdentity
from base.cluster.tests.machine_identity import machine_identity as machine_identity
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.log.tests.log_records import LogRecords
from meiva.support.context.tests.agents import agent_uuid
from meiva.tests.fixtures.pin_agent import exec_context
from meiva_harness.agent.execution.protocol import (
    MAX_ENVELOPE_BYTES,
    REQUEST_VERSION,
    RESULT_VERSION,
    STALE_FILE_AGE_S,
    ExecLaunch,
    ResultPayload,
    dumps_typed,
    loads_typed,
    make_request_path,
    make_result_path,
    prune_stale,
    read_request_deferring_report,
    read_result,
    write_request,
    write_result,
    write_result_stdlib,
)
from meiva_harness.agent.execution.tests.launch import exec_launch

_NOW = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)


def _context_description(agent_id: int | None) -> dict[str, object]:
    return exec_context(agent_id).describe()


def _load_json(text: str) -> dict[str, object]:
    value = object_of(json.loads, text)
    assert is_object_dict(value)
    return value


def _write_raw(path: Path, raw: dict[str, object]) -> None:
    path.write_text(json.dumps(raw), encoding="utf-8")


# ── typed blob: exact round-trip (the reason this codec was chosen) ──────


def test_typed_blob_aimessage_exact_round_trip() -> None:
    """AIMessage with tool_calls / usage_metadata / response_metadata must
    come back field-for-field identical — the alternative
    (`convert_to_messages`) silently relocates `usage_metadata` into
    `additional_kwargs`, which would corrupt the snapshot's message history."""
    msg = AIMessage(
        content="",
        tool_calls=[
            {"name": "execute_code", "args": {"code": "x = 1"}, "id": "tc-1", "type": "tool_call"}
        ],
        response_metadata={"model_provider": "anthropic", "stop_reason": "tool_use"},
        usage_metadata={"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
    )
    back = loads_typed(dumps_typed(msg))
    assert type(back) is AIMessage
    assert back.model_dump() == msg.model_dump()


def _is_object_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _is_message_list(value: object) -> TypeGuard[list[BaseMessage]]:
    return _is_object_list(value) and all(isinstance(item, BaseMessage) for item in value)


def _is_str_object_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


def test_typed_blob_tool_and_human_messages_exact_round_trip() -> None:
    """ToolMessage additional_kwargs (meiva_msg_type) and a plain HumanMessage
    survive unchanged."""
    msgs = [
        ToolMessage(
            content="out", tool_call_id="tc-1", additional_kwargs={"meiva_msg_type": "exec_output"}
        ),
        HumanMessage(content="hi"),
    ]
    back = loads_typed(dumps_typed(msgs))
    assert _is_message_list(back)
    assert [type(m) for m in back] == [type(m) for m in msgs]
    assert [m.model_dump() for m in back] == [m.model_dump() for m in msgs]


def test_typed_blob_set_round_trip() -> None:
    """A custom plugin reducer delta can be a `set` — the codec must keep the
    type (the LangGraph reducer would break on a list)."""
    back = loads_typed(dumps_typed({"seen": {"a", "b"}}))
    assert _is_str_object_dict(back)
    assert back == {"seen": {"a", "b"}}
    assert isinstance(back["seen"], set)


# ── request envelope ──────────────────────────────────────────────────────


def _make_state_dump() -> dict[str, object]:
    msg = AIMessage(
        content="snapshot message",
        tool_calls=[
            {"name": "execute_code", "args": {"code": "pass"}, "id": "tc-1", "type": "tool_call"}
        ],
        usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    )
    return {"messages": [msg], "halted": False}


def test_request_envelope_round_trip(tmp_path: Path) -> None:
    state = _make_state_dump()
    path = make_request_path(tmp_path, agent_id=agent_uuid(7), request_id=UUID(int=1))
    write_request(
        path,
        code="print('hi')",
        context=_context_description(7),
        timeout_s=300.0,
        state=state,
        launch=exec_launch(),
    )
    payload, _ = read_request_deferring_report(path)
    assert payload.code == "print('hi')"
    assert payload.agent_id == agent_uuid(7)
    assert payload.timeout_s == 300.0
    # The snapshot stays raw until materialized — the decode
    # is exactly what the child defers.
    assert payload.state is None
    assert payload.state_raw is not None
    assert payload.materialize_state() == state  # exact, typed (messages back as instances)


def test_request_envelope_transfers_emit_size_and_serialize_time(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    """Request writes and reads log the final envelope size and their own serialization cost."""
    path = make_request_path(tmp_path, agent_id=agent_uuid(7), request_id=UUID(int=1))
    write_request(
        path,
        code="print('hi')",
        context=_context_description(7),
        timeout_s=1.0,
        state=_make_state_dump(),
        launch=exec_launch(),
    )
    _, report = read_request_deferring_report(path)
    report()

    events = loguru_records.extras(event="exec_envelope")
    assert len(events) >= 2
    request_events = [event for event in events if event["envelope"] == "request"]
    by_op = {str(event["op"]): event for event in request_events}
    assert set(by_op) >= {"write", "read"}
    for attrs in by_op.values():
        assert attrs["size_bytes"] == path.stat().st_size
        assert isinstance(attrs["serialize_ms"], float)
        assert attrs["serialize_ms"] >= 0.0


def test_request_envelope_without_state(tmp_path: Path) -> None:
    path = make_request_path(tmp_path, agent_id=None, request_id=UUID(int=1))
    write_request(
        path,
        code="x = 1",
        context=_context_description(None),
        timeout_s=0.0,
        state=None,
        launch=exec_launch(),
    )
    payload, _ = read_request_deferring_report(path)
    assert payload.agent_id is None
    assert payload.state is None
    # no state keys in the raw JSON
    raw = _load_json(path.read_text(encoding="utf-8"))
    assert "state_b64" not in raw


def test_request_envelope_carries_the_launch_block(tmp_path: Path) -> None:
    launch = ExecLaunch(machine="node-a", settings={"llm_model": "m"})
    path = make_request_path(tmp_path, agent_id=agent_uuid(7), request_id=UUID(int=1))
    write_request(
        path,
        code="x = 1",
        context=_context_description(7),
        timeout_s=1.0,
        state=None,
        launch=launch,
    )
    assert read_request_deferring_report(path)[0].launch == launch


def test_request_envelope_without_a_launch_block_is_refused(tmp_path: Path) -> None:
    path = make_request_path(tmp_path, agent_id=agent_uuid(7), request_id=UUID(int=1))
    write_request(
        path,
        code="x = 1",
        context=_context_description(7),
        timeout_s=1.0,
        state=None,
        launch=exec_launch(),
    )
    raw = _load_json(path.read_text(encoding="utf-8"))
    del raw["launch"]
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="launch"):
        read_request_deferring_report(path)


def test_request_envelope_rejects_version_drift(tmp_path: Path) -> None:
    path = make_request_path(tmp_path, agent_id=agent_uuid(7), request_id=UUID(int=1))
    write_request(
        path,
        code="x = 1",
        context=_context_description(7),
        timeout_s=1.0,
        state=None,
        launch=exec_launch(),
    )
    raw = _load_json(path.read_text(encoding="utf-8"))
    raw["v"] = REQUEST_VERSION + 99
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="version"):
        read_request_deferring_report(path)


def test_request_envelope_rejects_unknown_and_orphan_fields(tmp_path: Path) -> None:
    path = make_request_path(tmp_path, agent_id=agent_uuid(7), request_id=UUID(int=1))
    write_request(
        path,
        code="x = 1",
        context=_context_description(7),
        timeout_s=1.0,
        state=None,
        launch=exec_launch(),
        execution_identity=ExecutionIdentity(UUID(int=5), _NOW),
    )
    original = _load_json(path.read_text(encoding="utf-8"))
    raw = _load_json(json.dumps(original))
    raw["extra"] = True
    _write_raw(path, raw)
    with pytest.raises(ValueError, match="extra"):
        read_request_deferring_report(path)

    raw = _load_json(json.dumps(original))
    launch = raw["launch"]
    assert is_object_dict(launch)
    launch["extra"] = True
    _write_raw(path, raw)
    with pytest.raises(ValueError, match="extra"):
        read_request_deferring_report(path)

    raw = _load_json(json.dumps(original))
    del raw["launch"]
    _write_raw(path, raw)
    with pytest.raises(ValueError, match="launch"):
        read_request_deferring_report(path)

    raw = _load_json(json.dumps(original))
    del raw["execution_uid"]
    _write_raw(path, raw)
    with pytest.raises(ValueError, match="execution_issued_at"):
        read_request_deferring_report(path)

    raw = _load_json(json.dumps(original))
    raw["state_tag"] = "tag"
    _write_raw(path, raw)
    with pytest.raises(ValueError, match="state_tag"):
        read_request_deferring_report(path)


# ── result envelope ───────────────────────────────────────────────────────


def test_result_envelope_round_trip(tmp_path: Path) -> None:
    payload = ResultPayload(
        kind="crashed",
        exc_type="ValueError",
        exc_msg="boom",
        full_traceback="Traceback...",
        state_update={"messages": [HumanMessage(content="note")]},
        sdk_calls=[{"method": "files.read", "count": 3}],
    )
    path = make_result_path(tmp_path, agent_id=agent_uuid(7), result_id=UUID(int=1))
    write_result(path, payload)
    back = read_result(path)
    assert back.kind == "crashed"
    assert back.exc_type == "ValueError"
    assert back.exc_msg == "boom"
    assert back.full_traceback == "Traceback..."
    assert back.state_update == payload.state_update  # messages back as instances
    assert back.sdk_calls == payload.sdk_calls


def test_result_envelope_minimal(tmp_path: Path) -> None:
    path = make_result_path(tmp_path, agent_id=agent_uuid(7), result_id=UUID(int=1))
    write_result(path, ResultPayload(kind="done"))
    back = read_result(path)
    assert back.kind == "done"
    assert back.state_update is None


def test_result_envelope_requires_sdk_calls(tmp_path: Path) -> None:
    path = make_result_path(tmp_path, agent_id=agent_uuid(7), result_id=UUID(int=1))
    write_result(path, ResultPayload(kind="done"))
    raw = _load_json(path.read_text(encoding="utf-8"))
    del raw["sdk_calls"]
    path.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(ValueError, match="sdk_calls"):
        read_result(path)


def test_result_envelope_rejects_unknown_kind(tmp_path: Path) -> None:
    path = make_result_path(tmp_path, agent_id=agent_uuid(7), result_id=UUID(int=1))
    write_result(path, ResultPayload(kind="done"))
    raw = _load_json(path.read_text(encoding="utf-8"))
    raw["kind"] = "exploded"
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="unknown kind"):
        read_result(path)


def test_result_envelope_rejects_version_drift(tmp_path: Path) -> None:
    path = make_result_path(tmp_path, agent_id=agent_uuid(7), result_id=UUID(int=1))
    write_result(path, ResultPayload(kind="done"))
    raw = _load_json(path.read_text(encoding="utf-8"))
    raw["v"] = RESULT_VERSION + 99
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="version"):
        read_result(path)


def test_result_envelope_rejects_unknown_fields_and_malformed_sdk_calls(tmp_path: Path) -> None:
    path = make_result_path(tmp_path, agent_id=agent_uuid(7), result_id=UUID(int=1))
    write_result(path, ResultPayload(kind="done"))
    original = _load_json(path.read_text(encoding="utf-8"))
    raw = _load_json(json.dumps(original))
    raw["extra"] = True
    _write_raw(path, raw)
    with pytest.raises(ValueError, match="extra"):
        read_result(path)

    raw = _load_json(json.dumps(original))
    raw["sdk_calls"] = ["not-an-object"]
    _write_raw(path, raw)
    with pytest.raises(ValueError, match="sdk_calls"):
        read_result(path)


def test_the_stdlib_result_writer_round_trips_through_read_result(tmp_path: Path) -> None:
    path = make_result_path(tmp_path, agent_id=agent_uuid(7), result_id=UUID(int=1))
    write_result_stdlib(
        path,
        ResultPayload(
            kind="crashed",
            exc_type="ValueError",
            exc_msg="fallback boom",
            full_traceback="ValueError: fallback boom",
            code_reached=False,
        ),
    )
    back = read_result(path)
    assert back == ResultPayload(
        kind="crashed",
        exc_type="ValueError",
        exc_msg="fallback boom",
        full_traceback="ValueError: fallback boom",
        code_reached=False,
    )
    assert _load_json(path.read_text(encoding="utf-8"))["v"] == RESULT_VERSION
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


# ── file hygiene ──────────────────────────────────────────────────────────


def test_envelope_files_are_owner_only(tmp_path: Path) -> None:
    request = make_request_path(tmp_path, agent_id=agent_uuid(7), request_id=UUID(int=1))
    write_request(
        request,
        code="x = 1",
        context=_context_description(7),
        timeout_s=1.0,
        state=None,
        launch=exec_launch(),
    )
    result = make_result_path(tmp_path, agent_id=agent_uuid(7), result_id=UUID(int=2))
    write_result(result, ResultPayload(kind="done"))
    for path in (request, result):
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == 0o600, f"{path.name} mode {oct(mode)} != 0600"
    agent_dir = request.parent
    assert stat.S_IMODE(agent_dir.stat().st_mode) == 0o700


def test_envelope_paths_are_named_by_their_call_identity(tmp_path: Path) -> None:
    request_id, result_id = UUID(int=1), UUID(int=2)
    request = make_request_path(tmp_path, agent_id=agent_uuid(7), request_id=request_id)
    result = make_result_path(tmp_path, agent_id=agent_uuid(7), result_id=result_id)
    assert request == tmp_path / str(agent_uuid(7)) / f"req-{request_id.hex}.json"
    assert result == tmp_path / str(agent_uuid(7)) / f"res-{result_id.hex}.json"


def test_pruning_judges_age_against_the_instant_it_is_given(tmp_path: Path) -> None:
    agent_dir = make_result_path(tmp_path, agent_id=agent_uuid(7), result_id=UUID(int=1)).parent
    recent = agent_dir / "res-recent.json"
    recent.write_text("{}", encoding="utf-8")
    edge = _NOW.timestamp() - STALE_FILE_AGE_S
    os.utime(recent, (edge + 1, edge + 1))
    gone = agent_dir / "res-gone.json"
    gone.write_text("{}", encoding="utf-8")
    os.utime(gone, (edge - 1, edge - 1))

    prune_stale(tmp_path, agent_uuid(7), now=_NOW)

    assert recent.exists()
    assert not gone.exists()


def test_result_write_fails_on_unknown_kind(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown result kind"):
        result_path = make_result_path(tmp_path, agent_id=agent_uuid(7), result_id=UUID(int=1))
        write_result(result_path, ResultPayload(kind="nope"))  # type: ignore[arg-type]


def test_stale_request_evidence_retained_while_result_is_pruned(tmp_path: Path) -> None:
    path = make_request_path(tmp_path, agent_id=agent_uuid(7), request_id=UUID(int=1))
    old_request = path.parent / "req-dead.json"
    old_request.write_text("{}", encoding="utf-8")
    old_gate = path.parent / "req-dead.job-ready.json"
    old_gate.write_text("{}", encoding="utf-8")
    old_result = path.parent / "res-dead.json"
    old_result.write_text("{}", encoding="utf-8")
    old_time = _NOW.timestamp() - STALE_FILE_AGE_S - 10

    for old in (old_request, old_gate, old_result):
        os.utime(old, (old_time, old_time))
    prune_stale(tmp_path, agent_uuid(7), now=_NOW)
    assert old_request.exists()
    assert old_gate.exists()
    assert not old_result.exists()
    assert path.parent.is_dir()


def test_failed_envelope_write_leaves_nothing_at_the_destination(tmp_path: Path) -> None:
    """A write failing before the rename never materializes at `path` (D-3)."""
    path = make_request_path(tmp_path, agent_id=agent_uuid(7), request_id=UUID(int=1))
    path.mkdir()

    with pytest.raises(OSError):
        write_request(
            path,
            code="x = 1",
            context=_context_description(7),
            timeout_s=1.0,
            state=None,
            launch=exec_launch(),
        )

    assert path.is_dir() and list(path.iterdir()) == []
    assert list(path.parent.glob(".*.tmp")) == []  # the scratch file is cleaned up


def test_envelope_write_commits_the_full_bytes_and_a_second_write_replaces_them(
    tmp_path: Path,
) -> None:
    """The committed file is complete, owner-only, and leaves no scratch behind."""
    path = make_request_path(tmp_path, agent_id=agent_uuid(7), request_id=UUID(int=1))
    write_request(
        path,
        code="x = 1",
        context=_context_description(7),
        timeout_s=1.0,
        state=None,
        launch=exec_launch(),
    )
    first = path.read_text(encoding="utf-8")

    write_request(
        path,
        code="x = 2",
        context=_context_description(7),
        timeout_s=2.0,
        state=None,
        launch=exec_launch(),
    )

    assert json.loads(path.read_text(encoding="utf-8"))["code"] == "x = 2"
    assert json.loads(first)["code"] == "x = 1"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert list(path.parent.glob(".*.tmp")) == []


@pytest.mark.parametrize(
    "context",
    [
        {"identity": {"agent_id": True, "owns_loop": True, "actor": None}},
        {"identity": {"agent_id": 7, "owns_loop": True, "actor": None, "extra": 1}},
        {"identity": {"agent_id": 7, "owns_loop": True}},
        {"identity": {"agent_id": 7, "owns_loop": True, "actor": None}, "extra": 1},
    ],
)
def test_exec_rejects_invalid_context_on_write_and_read(
    tmp_path: Path, context: dict[str, object]
) -> None:
    path = make_request_path(tmp_path, agent_id=agent_uuid(7), request_id=UUID(int=1))
    with pytest.raises(ValueError, match="validation error"):
        write_request(
            path, code="pass", context=context, timeout_s=1, state=None, launch=exec_launch()
        )
    write_request(
        path,
        code="pass",
        context=_context_description(7),
        timeout_s=1,
        state=None,
        launch=exec_launch(),
    )
    envelope = _load_json(path.read_text(encoding="utf-8"))
    envelope["context"] = context
    _ = path.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(ValueError, match="validation error"):
        _ = read_request_deferring_report(path)


def test_orphaned_write_temp_files_are_swept(tmp_path: Path) -> None:
    """A crashed writer's scratch file is swept by a later allocation."""

    path = make_request_path(tmp_path, agent_id=agent_uuid(7), request_id=UUID(int=1))
    agent_dir = path.parent
    orphan = agent_dir / ".req-dead.json.deadbeef.tmp"
    orphan.write_text("partial")
    live = agent_dir / ".req-live.json.cafef00d.tmp"
    live.write_text("partial")
    old_time = _NOW.timestamp() - STALE_FILE_AGE_S - 10
    os.utime(orphan, (old_time, old_time))
    os.utime(live, (_NOW.timestamp(), _NOW.timestamp()))

    prune_stale(tmp_path, agent_uuid(7), now=_NOW)

    assert not orphan.exists()
    assert live.exists()


def test_size_ceiling_enforced(tmp_path: Path) -> None:
    path = make_request_path(tmp_path, agent_id=agent_uuid(7), request_id=UUID(int=1))
    write_request(
        path,
        code="x = 1",
        context=_context_description(7),
        timeout_s=1.0,
        state=None,
        launch=exec_launch(),
    )
    path.write_bytes(b"x" * (MAX_ENVELOPE_BYTES + 1))
    with pytest.raises(ValueError, match=r"ceiling.*compact the conversation"):
        read_request_deferring_report(path)


def test_envelope_write_ceiling_is_enforced(tmp_path: Path) -> None:
    path = make_result_path(tmp_path, agent_id=agent_uuid(7), result_id=UUID(int=1))
    with pytest.raises(ValueError, match=r"ceiling.*compact the conversation"):
        write_result(path, ResultPayload(kind="crashed", exc_msg="x" * MAX_ENVELOPE_BYTES))
    assert not path.exists()


def test_no_agent_dirname(tmp_path: Path) -> None:
    path = make_request_path(tmp_path, agent_id=None, request_id=UUID(int=1))
    assert path.parent.name == "_no_agent_"
