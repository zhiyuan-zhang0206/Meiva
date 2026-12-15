from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path

import pytest
import zstandard

from agent.runtime.external.harness_read_sink import recorded_output_keys_in_file
from base.host.boundary.json_values import is_object_dict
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
from base.lm.harness.session.evidence.record import json_object
from base.lm.harness.session.transcript.record_file import RecordFile, ZstdRecordFile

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


@pytest.mark.parametrize("receipt_case", ["first", "second", "swapped", "prefix"])
def test_antigravity_caller_receipt_cannot_bind_or_seal_a_segment(
    tmp_path: Path, receipt_case: str
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    lines = _write(
        path,
        [
            _agy("USER_INPUT", content=sent_request(path, "A", "same")),
            _agy("PLANNER_RESPONSE", thinking="reasoning only"),
            _agy("USER_INPUT", content=sent_request(path, "B", "same")),
            _agy(
                "PLANNER_RESPONSE",
                tool_calls=[{"name": "run_command", "args": dict[str, object]()}],
            ),
            _agy("GENERIC", status="ERROR", content="Command failed"),
        ],
    )
    assert recorded_output_keys_in_file("antigravity", AntigravityRecordFile(path), ["A"]) == {"A"}
    assert recorded_output_keys_in_file("antigravity", AntigravityRecordFile(path), ["B"]) == {"B"}
    b_start = sum(map(len, lines[:2]))
    receipt_a = _receipt("A", 0, lines[:2])
    receipt_b = _receipt("B", b_start, lines[2:])
    swapped = replace(
        receipt_b, attempt=receipt_a.attempt, transport_proof_ref=receipt_a.transport_proof_ref
    )
    prefix = _receipt("B", b_start, lines[2:3])
    receipt = {"first": receipt_a, "second": receipt_b, "swapped": swapped, "prefix": prefix}[
        receipt_case
    ]
    result = inspect_antigravity(path, receipt.attempt, max_bytes=BUDGET, receipt=receipt)
    assert result.delivery == "unknown"
    assert result.output == Indeterminate("ambiguous")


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


@pytest.mark.parametrize("key", ["cid-s1-a", "cid-s1-b"])
def test_codex_native_cold_rollout_agrees_with_plain(tmp_path: Path, key: str) -> None:
    plain = _CODEX_FIXTURES / "basic/rollout.jsonl"
    packed = tmp_path / "rollout.jsonl.zst"
    data = plain.read_bytes()
    compressed = zstandard.ZstdCompressor().compress(data)
    _ = packed.write_bytes(compressed)
    attempt = replace(
        _attempt(key), binding=RecordBinding("binding-1", "0190a000-0000-725d-8802-9bacdb0afceb", 7)
    )
    expected = inspect_codex(plain, attempt, max_bytes=len(data))
    assert isinstance(expected.output, ConfirmedOutput)
    archive = ZstdRecordFile(packed)
    archive.prepare(None)
    assert recorded_output_keys_in_file("codex", archive, [key]) == {key}
    assert inspect_codex(packed, attempt, max_bytes=len(data)) == expected
    assert inspect_codex(packed, attempt, max_bytes=len(data) - 1).output == Indeterminate(
        "over_budget"
    )
    _ = packed.write_bytes(compressed[:-1])
    assert inspect_codex(packed, attempt, max_bytes=len(data)).output == Indeterminate("unreadable")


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


def test_codex_native_late_command_requires_stable_cut(tmp_path: Path) -> None:
    attempt, rows, prefix = _late_command_fixture()
    late_call = rows[-1]
    assert recorded_output_keys_in_file(
        "codex", RecordFile(_LATE_COMMAND), [attempt.input_key]
    ) == {attempt.input_key}
    assert isinstance(
        inspect_codex(_LATE_COMMAND, attempt, max_bytes=BUDGET).output, ConfirmedOutput
    )
    path = tmp_path / "rollout.jsonl"
    prefix_bytes = _write(path, prefix)
    assert inspect_codex(path, attempt, max_bytes=BUDGET).output == Indeterminate("unsealed")
    successor = _start("other-turn")
    _ = _write(path, [*prefix, successor])
    absence = inspect_codex(path, attempt, max_bytes=BUDGET).output
    assert isinstance(absence, AbsentInSealedSegment)
    assert absence.closed_cut_ref == f"codex:{sum(map(len, prefix_bytes))}"
    _ = _write(path, [*prefix, late_call])
    tool_only = inspect_codex(path, attempt, max_bytes=BUDGET).output
    assert isinstance(tool_only, ConfirmedOutput)
    assert "exec-0190a000-0000-4f8f-80a5-8b15f4ff517e" in tool_only.output_key

    _ = _write(
        path,
        [
            *prefix,
            successor,
            _codex_input("other-turn", "B"),
            _codex_event("other-turn", "task_complete"),
            late_call,
        ],
    )
    other = replace(_attempt("B"), binding=attempt.binding)
    assert recorded_output_keys_in_file("codex", RecordFile(path), ["B"]) == {"B"}
    assert inspect_codex(path, attempt, max_bytes=BUDGET).output == tool_only
    assert inspect_codex(path, other, max_bytes=BUDGET).output == Indeterminate("unsealed")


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


def test_claude_native_multiblock_with_complete_parent_chain(tmp_path: Path) -> None:
    fixture = Path("base/lm/harness/claude/transcript/tests/fixtures/subagents/main.jsonl")
    rows = fixture.read_bytes().splitlines()[21:28]
    original = b"0190a000-0000-4984-8d36-ba93f088e74a"
    path = tmp_path / "session.jsonl"
    _ = path.write_bytes(b"\n".join(rows).replace(original, key_uuid("A").encode()) + b"\n")
    attempt = replace(
        _attempt("A"), binding=RecordBinding("binding-1", "0190a000-0000-42e9-8c22-20126561f556", 7)
    )
    assert recorded_output_keys_in_file("claude_code", RecordFile(path), ["A"]) == {"A"}
    result = inspect_claude(path, attempt, max_bytes=BUDGET)
    assert isinstance(result.output, ConfirmedOutput)
    assert result.output.output_key == "claude:0190a000-0000-4168-8f0a-011516404bbd"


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
