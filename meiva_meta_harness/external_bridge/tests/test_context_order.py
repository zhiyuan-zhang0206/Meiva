"""The tool rows of an attached session stand in the order of the model's context."""

import json
from collections.abc import Iterable, Sequence
from pathlib import Path

import pytest

from base.api_contracts.external_bridge.wire import (
    BridgeItemRef,
    BridgePayload,
    BridgeProjection,
)
from meiva_meta_harness.external_bridge.core.antigravity_record import AntigravityRecord
from meiva_meta_harness.external_bridge.core.claude.record import ClaudeRecord
from meiva_meta_harness.external_bridge.core.codex_projection import project_frame
from meiva_meta_harness.external_bridge.core.codex_reading import CodexReading
from meiva_meta_harness.external_bridge.tests.antigravity_fixture import (
    planner_row,
    read_record,
    write_rows,
)

_SESSION = "00000000-0000-4000-b000-00000000f020"
_AT = "2026-12-28T10:00:00Z"
_TWO_ROUNDS = [
    *("call 1", "call 2", "call 3", "out 1", "out 2", "out 3"),
    *("call 4", "call 5", "out 4", "out 5"),
]


def _shown(payloads: Iterable[BridgePayload]) -> list[str]:
    """The rows as the Host places them: a new one directly behind the item that it follows.

    Every output must name its own call."""
    rows: list[BridgeItemRef] = []
    texts: dict[BridgeItemRef, str] = {}
    calls: dict[BridgeItemRef, BridgeItemRef] = {}
    for payload in payloads:
        if not isinstance(payload, BridgeProjection):
            continue
        if payload.ref not in texts:
            place = 0 if payload.follows is None else rows.index(payload.follows) + 1
            rows.insert(place, payload.ref)
        texts[payload.ref] = _name(payload)
        if payload.output_of is not None:
            calls[payload.ref] = payload.output_of
    named = {texts[output]: texts[call] for output, call in calls.items()}
    shown = [texts[ref] for ref in rows]
    assert named == {f"out {row[-1]}": f"call {row[-1]}" for row in shown if row.startswith("out")}
    return shown


def _name(payload: BridgeProjection) -> str:
    """`call 1` for the call of the command `run 1`, and the text of any other item."""
    if payload.item.kind == "tool_call":
        return f"call {payload.item.payload.rpartition('run ')[2][0]}"
    return payload.item.payload


def _claude_call(message: str, number: int) -> dict[str, object]:
    block = {"type": "tool_use", "id": f"toolu_{number}", "name": "Bash"}
    return {
        "type": "assistant",
        "uuid": f"call-{number}",
        "timestamp": _AT,
        "message": {
            "id": message,
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [{**block, "input": {"command": f"run {number}"}}],
        },
    }


def _claude_output(number: int) -> dict[str, object]:
    block = {"type": "tool_result", "tool_use_id": f"toolu_{number}", "content": f"out {number}"}
    return {
        "type": "user",
        "uuid": f"out-{number}",
        "timestamp": _AT,
        "message": {"role": "user", "content": [block]},
    }


def _claude_shown(path: Path, rows: Sequence[dict[str, object]], *, at_once: bool) -> list[str]:
    path.touch()
    reader = ClaudeRecord(path, session_id=_SESSION)
    payloads: list[BridgePayload] = []
    for row in rows:
        with path.open("a", encoding="utf-8") as record:
            _ = record.write(json.dumps(row) + "\n")
        if not at_once:
            payloads.extend(reader.read())
    payloads.extend(reader.read())
    return _shown(payloads)


@pytest.mark.parametrize("at_once", [True, False], ids=["whole-record", "row-by-row"])
def test_claude_calls_of_a_message_stand_together(tmp_path: Path, *, at_once: bool) -> None:
    """Claude Code records an output between two calls of one message, and a slow one last."""
    rows = [
        _claude_call("msg_1", 1),
        _claude_output(1),
        _claude_call("msg_1", 2),
        _claude_call("msg_1", 3),
        _claude_output(3),
        _claude_output(2),
        _claude_call("msg_2", 4),
        _claude_output(4),
        _claude_call("msg_2", 5),
        _claude_output(5),
    ]
    assert _claude_shown(tmp_path / "record.jsonl", rows, at_once=at_once) == _TWO_ROUNDS


def test_claude_calls_of_different_messages_follow_the_output_between_them(tmp_path: Path) -> None:
    rows = [
        _claude_call("msg_1", 1),
        _claude_output(1),
        _claude_call("msg_2", 2),
        _claude_output(2),
    ]
    shown = _claude_shown(tmp_path / "record.jsonl", rows, at_once=True)
    assert shown == ["call 1", "out 1", "call 2", "out 2"]


def test_antigravity_outputs_name_the_calls_of_their_planner_row(tmp_path: Path) -> None:
    planner = {
        **planner_row(0, ""),
        "tool_calls": [
            {"name": "run_command", "args": {"CommandLine": f"run {number}"}} for number in (1, 2)
        ],
    }
    outputs = [
        {
            "step_index": number,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": _AT,
            "content": f"out {number}",
        }
        for number in (1, 2)
    ]
    record = tmp_path / "record.jsonl"
    write_rows(record, planner, *outputs)
    shown = _shown(read_record(AntigravityRecord(record, session_id=_SESSION)))
    assert shown == ["call 1", "call 2", "out 1", "out 2"]


def _codex_shown(steps: Sequence[tuple[str, int, int]]) -> list[str]:
    """Each step is a phase, the number of a command and the second it happened at."""
    reading = CodexReading("thread")
    for phase, number, second in steps:
        started = phase == "started"
        item: dict[str, object] = {
            "type": "commandExecution",
            "id": f"cmd-{number}",
            "command": f"run {number}",
            "cwd": "/repo",
            "status": "inProgress" if started else "completed",
        }
        if not started:
            item |= {"exitCode": 0, "aggregatedOutput": f"out {number}"}
        project_frame(
            reading,
            (
                f"item/{phase}",
                {"turnId": "t1", f"{phase}AtMs": 1_700_000_000_000 + second * 1000, "item": item},
            ),
            thread_id="thread",
        )
    return _shown(reading.unsent)


def test_codex_calls_that_run_together_stand_together() -> None:
    steps = [
        *(("started", number, 0) for number in (1, 2, 3)),
        *(("completed", number, 5) for number in (3, 1, 2)),
        *(("started", number, 6) for number in (4, 5)),
        *(("completed", number, 9) for number in (5, 4)),
    ]
    assert _codex_shown(steps) == _TWO_ROUNDS


def test_a_codex_call_that_began_before_an_output_ended_stands_before_it() -> None:
    """The frame of the end can arrive first; the times say that both ran together."""
    steps = [("started", 1, 0), ("completed", 1, 5), ("started", 2, 3), ("completed", 2, 6)]
    assert _codex_shown(steps) == ["call 1", "call 2", "out 1", "out 2"]


def test_codex_calls_that_ran_one_after_the_other_alternate() -> None:
    """Codex names no model message, so nothing shows whether one message made both calls."""
    steps = [("started", 1, 0), ("completed", 1, 2), ("started", 2, 3), ("completed", 2, 4)]
    assert _codex_shown(steps) == ["call 1", "out 1", "call 2", "out 2"]


def test_an_output_stands_behind_its_calls_when_a_message_was_read_first(tmp_path: Path) -> None:
    rows: list[dict[str, object]] = [
        _claude_call("msg_1", 1),
        _claude_call("msg_1", 2),
        _claude_output(2),
        {
            "type": "assistant",
            "uuid": "text",
            "timestamp": _AT,
            "message": {
                "id": "msg_2",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": [{"type": "text", "text": "Reply"}],
            },
        },
        _claude_output(1),
    ]
    shown = _claude_shown(tmp_path / "record.jsonl", rows, at_once=False)
    assert shown == ["call 1", "call 2", "out 1", "out 2", "Reply"]
