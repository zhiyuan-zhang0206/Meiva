from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from agent.graph.claim.harness_read_sink import recorded_output_keys_in_file
from base.lm.harness.antigravity.reconciliation.output_evidence import (
    AgySegmentReceipt,
    inspect_antigravity,
)
from base.lm.harness.antigravity.tests.support import sent_request
from base.lm.harness.antigravity.transcript.file import AntigravityRecordFile
from base.lm.harness.antigravity.transcript.input_store import (
    Ledger,
    inputs_path,
    load_ledger,
    resolve_unbound,
)
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.output_evidence import inspect_claude
from base.lm.harness.codex.transcript.output_evidence import CodexInputReceipt, inspect_codex
from base.lm.harness.session.evidence.model import (
    AbsentInSealedSegment,
    ConfirmedOutput,
    HeuristicInputMatch,
    Indeterminate,
    InputAttempt,
    RecordBinding,
)
from base.lm.harness.session.transcript.record_file import RecordFile

SESSION = "session-1"
STAMP = "2026-11-30T01:00:00Z"
BUDGET = 32 * 1024


def _attempt(key: str) -> InputAttempt:
    return InputAttempt(RecordBinding("binding-1", SESSION, 7), f"attempt-{key}", key)


def _write(path: Path, rows: Sequence[Mapping[str, object]]) -> tuple[bytes, ...]:
    encoded = tuple(json.dumps(row).encode() + b"\n" for row in rows)
    _ = path.write_bytes(b"".join(encoded))
    return encoded


def _agy(kind: str, **fields: object) -> dict[str, object]:
    return {"type": kind, "created_at": STAMP, "status": "DONE", **fields}


def _receipt(key: str, offset: int, rows: Sequence[bytes]) -> AgySegmentReceipt:
    data = b"".join(rows)
    return AgySegmentReceipt(
        _attempt(key), offset, offset + len(data), hashlib.sha256(data).hexdigest(), f"ack:{key}"
    )


def test_antigravity_later_tool_does_not_belong_to_earlier_input(tmp_path: Path) -> None:
    path = tmp_path / "transcript_full.jsonl"
    lines = _write(
        path,
        [
            _agy("USER_INPUT", content=sent_request(path, "A", "first")),
            _agy("PLANNER_RESPONSE", thinking="reasoning only"),
            _agy("USER_INPUT", content=sent_request(path, "B", "second")),
            _agy(
                "PLANNER_RESPONSE",
                tool_calls=[{"name": "run_command", "args": dict[str, object]()}],
            ),
            _agy("GENERIC", status="ERROR", content="Command failed"),
        ],
    )
    assert recorded_output_keys_in_file("antigravity", AntigravityRecordFile(path), ["A"]) == {"A"}
    assert recorded_output_keys_in_file("antigravity", AntigravityRecordFile(path), ["B"]) == {"B"}
    a = inspect_antigravity(
        path, _attempt("A"), max_bytes=BUDGET, receipt=_receipt("A", 0, lines[:2])
    )
    b = inspect_antigravity(
        path,
        _attempt("B"),
        max_bytes=BUDGET,
        receipt=_receipt("B", sum(map(len, lines[:2])), lines[2:]),
    )
    assert isinstance(a.output, AbsentInSealedSegment)
    assert isinstance(b.output, ConfirmedOutput)
    assert b.output.output_key.endswith(":call:0")
    overlapping = inspect_antigravity(
        path, _attempt("A"), max_bytes=BUDGET, receipt=_receipt("A", 0, lines)
    )
    assert overlapping.output == Indeterminate("ambiguous")
    mutated = inspect_antigravity(
        path, _attempt("A"), max_bytes=BUDGET, receipt=_receipt("A", 0, [b"x" * len(lines[0])])
    )
    assert mutated.output == Indeterminate("source_changed")


@pytest.mark.parametrize("order", [("A", "B"), ("B", "A")])
def test_antigravity_same_text_does_not_promote_legacy_bound(
    tmp_path: Path, order: tuple[str, str]
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    rows = [_agy("USER_INPUT", content=sent_request(path, key, "identical")) for key in order]
    _ = _write(path, [rows[0], _agy("PLANNER_RESPONSE", content="answer")])
    ledger = load_ledger(inputs_path(path))
    legacy = resolve_unbound([(0, rows[0])], {}, ledger.sent)
    assert legacy == {0: order[0]}
    assert recorded_output_keys_in_file("antigravity", AntigravityRecordFile(path), order) == {
        order[0]
    }
    for key in order:
        verdict = inspect_antigravity(
            path, _attempt(key), max_bytes=BUDGET, ledger=Ledger(ledger.sent, legacy)
        )
        assert verdict.delivery == "unknown"
        assert verdict.output == Indeterminate("ambiguous")
        assert verdict.attribution == HeuristicInputMatch(("A", "B"), "agy:0")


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


def test_claude_later_tool_does_not_belong_to_earlier_input(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    rows = [
        _claude_input("A", None),
        _assistant("seal-a", key_uuid("A"), {"type": "thinking"}),
        _claude_input("B", "seal-a"),
        _claude(
            "assistant",
            "tool-b",
            key_uuid("B"),
            message={
                "role": "assistant",
                "id": "msg-tool",
                "stop_reason": "tool_use",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "call-b",
                        "name": "Bash",
                        "input": dict[str, object](),
                    }
                ],
            },
        ),
        _claude(
            "user",
            "failed-b",
            "tool-b",
            message={
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "call-b", "is_error": True}],
            },
        ),
        _assistant("seal-b", "failed-b", {"type": "thinking"}),
    ]
    _ = _write(path, rows)
    assert recorded_output_keys_in_file("claude_code", RecordFile(path), ["A"]) == {"A"}
    assert recorded_output_keys_in_file("claude_code", RecordFile(path), ["B"]) == {"B"}
    assert isinstance(
        inspect_claude(path, _attempt("A"), max_bytes=BUDGET).output, AbsentInSealedSegment
    )
    b = inspect_claude(path, _attempt("B"), max_bytes=BUDGET)
    assert isinstance(b.output, ConfirmedOutput)
    assert b.output.output_key == "claude:tool-b"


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


def test_codex_later_tool_does_not_belong_to_earlier_input(tmp_path: Path) -> None:
    path = tmp_path / "rollout.jsonl"
    _ = _write(
        path,
        [
            {"type": "session_meta", "payload": {"id": SESSION}},
            _start("turn-a"),
            _codex_input("turn-a", "A"),
            _codex_event("turn-a", "task_complete"),
            _start("turn-b"),
            _codex_input("turn-b", "B"),
            _codex_tool("turn-b"),
            _codex_event("turn-b", "task_complete"),
        ],
    )
    assert recorded_output_keys_in_file("codex", RecordFile(path), ["A"]) == {"A"}
    assert recorded_output_keys_in_file("codex", RecordFile(path), ["B"]) == {"B"}
    a = inspect_codex(path, _attempt("A"), max_bytes=BUDGET)
    b = inspect_codex(
        path, _attempt("B"), max_bytes=BUDGET, receipt=CodexInputReceipt("turn-b", "input-B")
    )
    assert isinstance(a.output, AbsentInSealedSegment)
    assert isinstance(b.output, ConfirmedOutput)
    assert "command-b" in b.output.output_key
    wrong_receipt = inspect_codex(
        path, _attempt("B"), max_bytes=BUDGET, receipt=CodexInputReceipt("turn-a", "input-B")
    )
    assert wrong_receipt.output == Indeterminate("ambiguous")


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
