"""The host proves a turn the Claude CLI started by itself from the record it appended."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest
from loguru import logger

from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.output_evidence import (
    ClaudeRecordFloor,
    capture_claude_record_floor,
)
from base.lm.harness.claude.transcript.window import project_record_path
from services.agent_runner.agent_host.invocation.provider.claude_record import (
    ClaudeHostRecord,
    ClaudeHostRecordError,
    consumed_claude_inputs,
    harness_turn_id,
    prove_absorbed_turn,
    prove_harness_turn,
    read_host_reply,
)

SESSION = "0190a000-0000-4b55-8e5c-21cf30688dfb"
WORKSPACE = Path("/work/harness")
# A Claude Code 2.1.322 record: an input absorbed into the CLI's own task-notification turn.
ABSORBED = (
    Path(__file__).parents[6]
    / "base/lm/harness/claude/transcript/tests/fixtures/absorbed_into_own_turn/main.jsonl"
)
ABSORBED_INPUT = "88888888-8888-4888-8888-888888888882"


def _row(kind: str, uuid: str, text: str, *, sidechain: bool = False) -> dict[str, object]:
    message: dict[str, object] = {"role": kind, "content": [{"type": "text", "text": text}]}
    if kind == "assistant":
        message |= {"id": f"msg-{uuid}", "model": "claude-sonnet-5-5", "stop_reason": "end_turn"}
    return {
        "type": kind,
        "uuid": uuid,
        "sessionId": SESSION,
        "isSidechain": sidechain,
        "timestamp": "2026-01-01T00:00:00Z",
        "message": message,
    }


def _record(home: Path, *rows: dict[str, object]) -> Path:
    path = project_record_path(home, WORKSPACE, SESSION)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for row in rows:
            _ = stream.write(json.dumps(row) + "\n")
    return path


def _floor(home: Path) -> ClaudeRecordFloor:
    floor = capture_claude_record_floor(home, WORKSPACE, SESSION)
    assert isinstance(floor, ClaudeRecordFloor)
    return floor


def test_the_cli_s_own_turn_is_proved_after_the_settled_floor(tmp_path: Path) -> None:
    _ = _record(tmp_path, _row("user", "in-1", "hello"), _row("assistant", "out-1", "hi"))
    floor = _floor(tmp_path)
    _ = _record(
        tmp_path,
        _row("assistant", "side", "sub-agent noise", sidechain=True),
        _row("assistant", "own-1", "background done"),
    )

    proof = prove_harness_turn(tmp_path, WORKSPACE, SESSION, floor=floor)

    assert proof.origin == "harness" and proof.stop_id == "own-1"
    assert proof.turn_id == harness_turn_id(SESSION, floor.offset)
    assert ClaudeHostRecord.model_validate_json(proof.model_dump_json()) == proof
    assert read_host_reply(tmp_path, WORKSPACE, proof) == "background done"


def test_a_delivered_input_is_never_proved_as_the_cli_s_own_turn(tmp_path: Path) -> None:
    _ = _record(tmp_path, _row("assistant", "out-0", "ready"))
    floor = _floor(tmp_path)
    _ = _record(tmp_path, _row("user", "delivered", "racing"), _row("assistant", "out-1", "ok"))

    with pytest.raises(ClaudeHostRecordError, match="delivered input"):
        _ = prove_harness_turn(
            tmp_path, WORKSPACE, SESSION, floor=floor, delivered=frozenset({"delivered"})
        )


def test_an_unclosed_turn_has_no_proof(tmp_path: Path) -> None:
    _ = _record(tmp_path, _row("assistant", "out-0", "ready"))
    floor = _floor(tmp_path)
    _ = _record(tmp_path, _row("assistant", "side", "still working", sidechain=True))

    with pytest.raises(ClaudeHostRecordError, match="does not close"):
        _ = prove_harness_turn(tmp_path, WORKSPACE, SESSION, floor=floor)


def _shadow_events(sink: list[str]) -> int:
    return sum("claude_ledger_shadow_mismatch" in line for line in sink)


def test_the_record_ledger_agrees_with_a_proved_task_notification_turn(tmp_path: Path) -> None:
    _ = _record(tmp_path, _row("user", "in-1", "hello"), _row("assistant", "out-1", "hi"))
    floor = _floor(tmp_path)
    opening = _row("user", "note-1", "<task-notification>done</task-notification>")
    opening |= {"promptId": "p-own", "origin": {"kind": "task-notification"}}
    _ = _record(tmp_path, opening, _row("assistant", "own-1", "background done"))
    sink: list[str] = []
    handle = logger.add(lambda message: sink.append(str(message.record["extra"])), level="WARNING")
    try:
        _ = prove_harness_turn(tmp_path, WORKSPACE, SESSION, floor=floor)
    finally:
        logger.remove(handle)
    assert _shadow_events(sink) == 0


def test_the_record_ledger_reports_a_proved_turn_it_cannot_see(tmp_path: Path) -> None:
    _ = _record(tmp_path, _row("user", "in-1", "hello"), _row("assistant", "out-1", "hi"))
    floor = _floor(tmp_path)
    _ = _record(tmp_path, _row("assistant", "own-1", "no opening row"))
    sink: list[str] = []
    handle = logger.add(lambda message: sink.append(str(message.record["extra"])), level="WARNING")
    try:
        proof = prove_harness_turn(tmp_path, WORKSPACE, SESSION, floor=floor)
    finally:
        logger.remove(handle)
    assert proof.stop_id == "own-1"
    assert _shadow_events(sink) == 1


def _absorbed_rows(key: str) -> list[dict[str, object]]:
    """The recorded rows, with our session and with the absorbed input's uuid derived from `key`."""
    text = ABSORBED.read_text(encoding="utf-8").replace(ABSORBED_INPUT, key_uuid(key))
    recorded = next(str(row["sessionId"]) for row in _objects(text) if "sessionId" in row)
    return _objects(text.replace(recorded, SESSION))


def _objects(text: str) -> list[dict[str, object]]:
    return [cast(dict[str, object], json.loads(line)) for line in text.splitlines()]


def test_an_input_the_cli_joined_to_its_own_turn_is_proved_from_that_turn(
    tmp_path: Path,
) -> None:
    rows = _absorbed_rows("joined")
    opening = next(index for index, row in enumerate(rows) if "origin" in row)
    _ = _record(tmp_path, *rows[:opening])
    floor = _floor(tmp_path)
    _ = _record(tmp_path, *rows[opening:])

    proof = prove_absorbed_turn(tmp_path, WORKSPACE, SESSION, "joined", floor=floor)

    assert (proof.origin, proof.input_keys) == ("harness", ("joined",))
    assert proof.turn_id == harness_turn_id(SESSION, floor.offset)
    assert proof.stop_id == rows[-1]["uuid"], "the closing message's text row closes the span"
    assert read_host_reply(tmp_path, WORKSPACE, proof) == "INTERLEAVED"


def test_the_cli_s_own_turn_closes_with_its_closing_message_s_last_block(tmp_path: Path) -> None:
    _ = _record(tmp_path, _row("assistant", "out-0", "ready"))
    floor = _floor(tmp_path)
    text = _row("assistant", "own-text", "done")
    block = {"type": "thinking", "thinking": ""}
    thinking = _row("assistant", "own-think", "") | {
        "message": {"role": "assistant", "id": "msg-own-text", "stop_reason": "end_turn"}
        | {"model": "claude-sonnet-5-5", "content": [block]}
    }
    _ = _record(tmp_path, thinking, text)

    proof = prove_harness_turn(tmp_path, WORKSPACE, SESSION, floor=floor)

    assert proof.stop_id == "own-text"
    assert read_host_reply(tmp_path, WORKSPACE, proof) == "done"


def test_an_input_is_not_proved_from_a_turn_it_did_not_join(tmp_path: Path) -> None:
    rows = _absorbed_rows("joined")
    _ = _record(tmp_path, *rows)

    with pytest.raises(ClaudeHostRecordError, match="own turn taking this input"):
        _ = prove_absorbed_turn(tmp_path, WORKSPACE, SESSION, "joined", floor=None)
    floor = _floor(tmp_path)
    _ = _record(tmp_path, _row("user", "later", "hello"), _row("assistant", "later-out", "hi"))
    with pytest.raises(ClaudeHostRecordError, match="own turn taking this input"):
        _ = prove_absorbed_turn(tmp_path, WORKSPACE, SESSION, "joined", floor=floor)


def test_the_record_names_the_inputs_the_cli_took_as_a_row_or_merged(tmp_path: Path) -> None:
    merged, typed, never = "merged-key", "typed-key", "never-key"
    _ = _record(tmp_path, *_absorbed_rows(merged), _row("user", key_uuid(typed), "typed"))
    consumed = consumed_claude_inputs(tmp_path, WORKSPACE, SESSION, (merged, typed, never))
    assert consumed == {merged, typed}
    assert (
        consumed_claude_inputs(
            tmp_path, WORKSPACE, "0" * 8 + "-0000-4000-8000-" + "0" * 12, (merged,)
        )
        == frozenset()
    )
