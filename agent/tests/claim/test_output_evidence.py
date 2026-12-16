from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.reconciliation.output_evidence import (
    AgySegmentReceipt,
    inspect_antigravity,
)
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.output_evidence import inspect_claude
from base.lm.harness.codex.transcript.output_evidence import inspect_codex
from base.lm.harness.session.evidence.model import (
    AbsentInSealedSegment,
    ConfirmedOutput,
    Indeterminate,
    InputAttempt,
    RecordBinding,
)
from base.lm.harness.session.evidence.record import json_object

SESSION = "session-1"
STAMP = "2026-11-30T01:00:00Z"
BUDGET = 32 * 1024


def _attempt(key: str) -> InputAttempt:
    return InputAttempt(RecordBinding("binding-1", SESSION, 7), f"attempt-{key}", key)


def _write(path: Path, rows: Sequence[Mapping[str, object]]) -> tuple[bytes, ...]:
    encoded = tuple(json.dumps(row).encode() + b"\n" for row in rows)
    _ = path.write_bytes(b"".join(encoded))
    return encoded


def _receipt(key: str, offset: int, rows: Sequence[bytes]) -> AgySegmentReceipt:
    data = b"".join(rows)
    return AgySegmentReceipt(
        _attempt(key), offset, offset + len(data), hashlib.sha256(data).hexdigest(), f"ack:{key}"
    )


def test_antigravity_native_step_gap_cannot_confirm_tool(tmp_path: Path) -> None:
    fixture = Path("base/lm/harness/antigravity/tests/fixtures/streaming/tool_call/record.jsonl")
    rows = [json_object(line)["row"] for line in fixture.read_bytes().splitlines()]
    path = tmp_path / "transcript_full.jsonl"
    gapped: list[Mapping[str, object]] = []
    for index, row in enumerate(rows):
        assert is_object_dict(row)
        gapped.append({**row, "step_index": index + bool(index)})
    receipt = _receipt("A", 0, _write(path, gapped))
    result = inspect_antigravity(path, receipt.attempt, max_bytes=BUDGET, receipt=receipt)
    assert result.delivery == "unknown"
    assert result.output == Indeterminate("ambiguous")


def _claude(kind: str, uuid: str, parent: str | None, **fields: object) -> dict[str, object]:
    return {
        "type": kind,
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": SESSION,
        "timestamp": STAMP,
        "isSidechain": False,
        **fields,
    }


def _claude_input(key: str, parent: str | None) -> dict[str, object]:
    return _claude("user", key_uuid(key), parent, message={"role": "user", "content": key})


def _assistant(
    uuid: str, parent: str, block: Mapping[str, object], **fields: object
) -> dict[str, object]:
    return _claude(
        "assistant",
        uuid,
        parent,
        message={
            "role": "assistant",
            "id": "msg-" + uuid,
            "stop_reason": "end_turn",
            "content": [block],
        },
        **fields,
    )


def test_claude_needs_real_parent_and_ignores_sidechain(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    rows = [
        _claude_input("A", None),
        _assistant(
            "child",
            key_uuid("A"),
            {"type": "text", "text": "child"},
            isSidechain=True,
            agentId="child",
        ),
        _assistant("seal", key_uuid("A"), {"type": "thinking"}),
        _claude_input("B", "seal"),
    ]
    _ = _write(path, rows)
    assert isinstance(
        inspect_claude(path, _attempt("A"), max_bytes=BUDGET).output, AbsentInSealedSegment
    )
    _ = _write(path, [rows[0], {**rows[2], "parentUuid": "background-parent"}])
    assert inspect_claude(path, _attempt("A"), max_bytes=BUDGET).output == Indeterminate(
        "ambiguous"
    )
    _ = _write(path, rows[:2])
    assert inspect_claude(path, _attempt("A"), max_bytes=BUDGET).output == Indeterminate("unsealed")


def _codex_event(turn: str, kind: str, **data: object) -> dict[str, object]:
    return {
        "type": "event_msg",
        "timestamp": STAMP,
        "payload": {"type": kind, "turn_id": turn, **data},
    }


def _start(turn: str, *, trigger: str | None = None) -> dict[str, object]:
    return _codex_event(
        turn,
        "task_started",
        root_turn_id=turn,
        turn_attribution={
            "turn_id": turn,
            "root_turn_id": turn,
            "parent_turn_id": None,
            "turn_trigger": trigger,
        },
    )


def _item(turn: str, kind: str, name: str, **data: object) -> dict[str, object]:
    return _codex_event(
        turn,
        "item_completed",
        started_at_ms=100,
        completed_at_ms=101,
        item={"type": kind, "id": name, **data},
    )


def _codex_input(turn: str, key: str) -> dict[str, object]:
    return _item(
        turn, "UserMessage", f"input-{key}", client_id=key, content=[{"type": "text", "text": key}]
    )


def _codex_tool(turn: str) -> dict[str, object]:
    return _item(
        turn,
        "CommandExecution",
        "command-b",
        command=["false"],
        cwd="/work",
        status="failed",
        exit_code=1,
        duration={"secs": 0, "nanos": 0},
        aggregated_output="",
    )


@pytest.mark.parametrize("contender", ["steer", "background", "unattributed", "unsealed"])
def test_codex_refuses_ambiguous_parent_spans(tmp_path: Path, contender: str) -> None:
    path = tmp_path / "rollout.jsonl"
    rows = [
        {"type": "session_meta", "payload": {"id": SESSION}},
        _start("turn-a", trigger="timer" if contender == "background" else None),
        _codex_input("turn-a", "A"),
    ]
    if contender == "steer":
        rows += [_codex_input("turn-a", "B"), _codex_tool("turn-a")]
    if contender == "unattributed":
        rows += [{"type": "response_item", "payload": {"type": "function_call", "name": "tool"}}]
    if contender != "unsealed":
        rows += [_codex_event("turn-a", "task_complete")]
    _ = _write(path, rows)
    expected = "unsealed" if contender == "unsealed" else "ambiguous"
    assert inspect_codex(path, _attempt("A"), max_bytes=BUDGET).output == Indeterminate(expected)


def test_claude_reasoning_block_at_eof_requires_a_closed_cut(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    _ = _write(
        path, [_claude_input("A", None), _assistant("seal", key_uuid("A"), {"type": "thinking"})]
    )
    assert inspect_claude(path, _attempt("A"), max_bytes=BUDGET).output == Indeterminate("unsealed")


@pytest.mark.parametrize("harness", ["antigravity", "claude_code", "codex"])
def test_provider_read_failures_cannot_prove_absence(tmp_path: Path, harness: str) -> None:
    readers = {
        "antigravity": inspect_antigravity,
        "claude_code": inspect_claude,
        "codex": inspect_codex,
    }
    inspect = readers[harness]
    path = tmp_path / "record.jsonl"
    assert inspect(path, _attempt("A"), max_bytes=BUDGET).output == Indeterminate("unreadable")
    _ = path.write_bytes(b'{"type":"user"}\n')
    assert inspect(path, _attempt("A"), max_bytes=1).output == Indeterminate("over_budget")
    _ = path.write_bytes(b'{"type":"user"}')
    assert inspect(path, _attempt("A"), max_bytes=BUDGET).output == Indeterminate("unsealed")


def test_claude_terminal_message_may_span_multiple_rows(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    terminal = {
        "role": "assistant",
        "id": "one-message",
        "stop_reason": "end_turn",
    }
    _ = _write(
        path,
        [
            _claude_input("A", None),
            _claude(
                "assistant",
                "reasoning",
                key_uuid("A"),
                message={
                    **terminal,
                    "content": [{"type": "thinking"}],
                },
            ),
            _claude(
                "assistant",
                "answer",
                "reasoning",
                message={
                    **terminal,
                    "content": [{"type": "text", "text": "answer"}],
                },
            ),
        ],
    )
    result = inspect_claude(path, _attempt("A"), max_bytes=BUDGET)
    assert isinstance(result.output, ConfirmedOutput)
    assert result.output.output_key == "claude:answer"


@pytest.mark.parametrize("late", [False, True])
def test_claude_competing_successor_and_terminal_block(tmp_path: Path, late: bool) -> None:
    path = tmp_path / "session.jsonl"
    terminal = {"role": "assistant", "id": "same-native-message", "stop_reason": "end_turn"}
    thinking = _claude(
        "assistant",
        "thinking",
        key_uuid("A"),
        message={**terminal, "content": [{"type": "thinking"}]},
    )
    answer = _claude(
        "assistant",
        "answer",
        "thinking",
        message={**terminal, "content": [{"type": "text", "text": "answer"}]},
    )
    successor = _claude_input("B", "thinking")
    tail = [successor, answer] if late else [answer, successor]
    _ = _write(path, [_claude_input("A", None), thinking, *tail])
    assert inspect_claude(path, _attempt("A"), max_bytes=BUDGET).output == Indeterminate(
        "ambiguous"
    )
    _ = _write(path, [_claude_input("A", None), thinking, answer, _claude_input("B", "answer")])
    result = inspect_claude(path, _attempt("A"), max_bytes=BUDGET)
    assert isinstance(result.output, ConfirmedOutput)
    assert result.output.output_key == "claude:answer"


@pytest.mark.parametrize(
    ("foreign", "summary"),
    [(False, "Visible answer"), (True, None)],
)
def test_codex_unowned_turn_output_cannot_prove_absence(
    tmp_path: Path, foreign: bool, summary: str | None
) -> None:
    path = tmp_path / "rollout.jsonl"
    rows = [
        {"type": "session_meta", "payload": {"id": SESSION}},
        _start("turn-a"),
        _codex_input("turn-a", "A"),
    ]
    if foreign:
        tool = _codex_tool("unknown-turn")
        payload = tool["payload"]
        assert is_object_dict(payload)
        rows.append({**tool, "payload": {**payload, "root_turn_id": "turn-a"}})
    rows.append(_codex_event("turn-a", "task_complete", last_agent_message=summary))
    _ = _write(path, rows)
    assert inspect_codex(path, _attempt("A"), max_bytes=BUDGET).output == Indeterminate("ambiguous")


_CODEX_FIXTURES = Path("base/lm/harness/codex/transcript/tests/fixtures")


_LATE_COMMAND = _CODEX_FIXTURES / "late_command/rollout.jsonl"


def _late_command_fixture() -> tuple[
    InputAttempt, list[dict[str, object]], list[dict[str, object]]
]:
    attempt = replace(
        _attempt("cid-s4-a"),
        binding=RecordBinding("binding-1", "0190a000-0000-76c3-8fda-0e4cb195534a", 7),
    )
    rows = [json_object(line) for line in _LATE_COMMAND.read_bytes().splitlines()]
    seal = rows[-2]
    payload = seal["payload"]
    assert is_object_dict(payload) and payload["type"] == "task_complete"
    assert payload["last_agent_message"] == "started"
    empty_seal = {**seal, "payload": {**payload, "last_agent_message": None}}
    return attempt, rows, [rows[0], rows[1], rows[6], empty_seal]


def test_codex_native_orphan_tool_result_defers_across_stable_cut(tmp_path: Path) -> None:
    attempt, rows, prefix = _late_command_fixture()
    path = tmp_path / "rollout.jsonl"
    result = rows[11]
    payload = result["payload"]
    assert is_object_dict(payload) and payload["type"] == "custom_tool_call_output"
    window = [result, prefix[-1], _start("other-turn")]
    _ = _write(path, [*prefix[:-1], *window])
    assert inspect_codex(path, attempt, max_bytes=BUDGET).output == Indeterminate("ambiguous")
    _ = _write(path, [*prefix, _start("other-turn"), result, rows[-1]])
    assert inspect_codex(path, attempt, max_bytes=BUDGET).output == Indeterminate("ambiguous")
    _ = _write(path, [*prefix[:-1], rows[9], *window, rows[-1]])
    assert isinstance(inspect_codex(path, attempt, max_bytes=BUDGET).output, ConfirmedOutput)


@pytest.mark.parametrize("index", [2, -1])
def test_codex_native_conflicting_thread_id_defers(tmp_path: Path, index: int) -> None:
    attempt, rows, prefix = _late_command_fixture()
    path = tmp_path / "rollout.jsonl"
    rollout = [*prefix, rows[-1]]
    selected = rollout[index]
    payload = selected["payload"]
    assert is_object_dict(payload)
    rollout[index] = {**selected, "payload": {**payload, "thread_id": "other-thread"}}
    _ = _write(path, rollout)
    assert inspect_codex(path, attempt, max_bytes=BUDGET).output == Indeterminate("source_changed")


@pytest.mark.parametrize("child", [False, True])
def test_codex_excludes_only_proven_foreign_tool_spans(tmp_path: Path, child: bool) -> None:
    path = tmp_path / "rollout.jsonl"
    root, other = ("turn-a" if child else "turn-b"), "turn-b"
    start = _codex_event(
        other,
        "task_started",
        root_turn_id=root,
        turn_attribution={
            "turn_id": other,
            "root_turn_id": root,
            "parent_turn_id": "turn-a" if child else None,
            "turn_trigger": "background_task" if child else None,
        },
    )
    tool = _codex_tool(other)
    payload = tool["payload"]
    assert is_object_dict(payload)
    _ = _write(
        path,
        [
            {"type": "session_meta", "payload": {"id": SESSION}},
            _start("turn-a"),
            _codex_input("turn-a", "A"),
            start,
            {**tool, "payload": {**payload, "root_turn_id": root}},
            _codex_event("turn-a", "task_complete"),
            _start("turn-c"),
        ],
    )
    assert isinstance(
        inspect_codex(path, _attempt("A"), max_bytes=BUDGET).output, AbsentInSealedSegment
    )


@pytest.mark.parametrize("contender", ["fork", "missing_block", "duplicate_block"])
def test_claude_native_blocks_require_unique_complete_chain(tmp_path: Path, contender: str) -> None:
    fixture = Path("base/lm/harness/claude/transcript/tests/fixtures/subagents/main.jsonl")
    rows = [json_object(line) for line in fixture.read_bytes().splitlines()[21:27]]
    anchor, thinking, text, successor = rows[0], rows[2], rows[3], rows[5]
    uuid = key_uuid("A")
    anchor = {**anchor, "uuid": uuid}
    if contender == "fork":
        blocks = [{**text, "parentUuid": uuid}, {**thinking, "parentUuid": uuid}]
        successor = {**successor, "parentUuid": thinking["uuid"]}
        message = text["message"]
        assert is_object_dict(message)
        blocks[0].update(apiBlockIndex=0, message={**message, "id": "competing-message"})
    elif contender == "missing_block":
        blocks = [{**thinking, "parentUuid": uuid, "apiBlockIndex": 1}]
        successor = {**successor, "parentUuid": thinking["uuid"]}
    else:
        blocks = [{**thinking, "parentUuid": uuid}, {**text, "apiBlockIndex": 0}]
    path = tmp_path / "session.jsonl"
    _ = _write(path, [anchor, *blocks, successor])
    session = anchor["sessionId"]
    assert isinstance(session, str)
    attempt = replace(_attempt("A"), binding=RecordBinding("binding-1", session, 7))
    assert inspect_claude(path, attempt, max_bytes=BUDGET).output == Indeterminate("ambiguous")


def test_codex_compaction_between_turns_does_not_supply_successor_cut(tmp_path: Path) -> None:
    path = tmp_path / "rollout.jsonl"
    rows = [
        {"type": "session_meta", "payload": {"id": SESSION}},
        _start("turn-a"),
        _codex_input("turn-a", "A"),
        _codex_event("turn-a", "task_complete"),
        {
            "type": "compacted",
            "payload": {
                "message": "",
                "replacement_history": [_start("turn-b"), _codex_tool("turn-a")],
            },
        },
    ]
    encoded = _write(path, rows)
    assert inspect_codex(path, _attempt("A"), max_bytes=BUDGET).output == Indeterminate("unsealed")
    _ = _write(path, [*rows, _start("turn-b")])
    absence = inspect_codex(path, _attempt("A"), max_bytes=BUDGET).output
    assert isinstance(absence, AbsentInSealedSegment)
    assert absence.closed_cut_ref == f"codex:{sum(map(len, encoded))}"
