from __future__ import annotations

import json
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import pytest

from base.lm.harness.antigravity.subagents import (
    Child,
    addressed_child,
    parent_spawns,
    parse_child,
)
from base.lm.harness.antigravity.tests.support import Harness, start
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.events import (
    AssistantText,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
    Usage,
)

FIXTURE = Path(__file__).with_name("fixtures") / "subagent_conversation.json"
RECORDED = cast(dict[str, Any], json.loads(FIXTURE.read_text(encoding="utf-8")))
PARALLEL = cast(
    dict[str, Any],
    json.loads(FIXTURE.with_name("subagent_parallel.json").read_text(encoding="utf-8")),
)
CHILD = "child-conv"


def _record(home: Path, conversation_id: str) -> Path:
    return (
        home
        / ".gemini/antigravity-cli/brain"
        / conversation_id
        / ".system_generated/logs/transcript_full.jsonl"
    )


def _write_record(record: Path, rows: list[dict[str, Any]]) -> None:
    record.parent.mkdir(parents=True, exist_ok=True)
    _ = record.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


@contextmanager
def _open_spy(*paths: Path) -> Generator[list[str]]:
    opened: list[str] = []
    watched = set(map(str, paths))

    def hook(event: str, args: tuple[object, ...]) -> None:
        if event == "open" and isinstance(args[0], str) and args[0] in watched:
            opened.append(args[0])

    sys.addaudithook(hook)
    try:
        yield opened
    finally:
        watched.clear()


def test_a_descriptor_names_the_child_and_its_label() -> None:
    assert parse_child(RECORDED["parent_descriptor"]) == Child(CHILD, "Task Runner")
    assert parse_child({"conversationId": ""}) is None
    assert parse_child({"spawnStepIndex": 2}) is None
    assert parse_child([]) is None


def test_parallel_calls_each_get_their_own_arguments_and_output() -> None:
    events = list(parent_spawns(PARALLEL["parent_rows"], turn_id="turn-1"))
    assert [(call.tool_use_id, result.tool_use_id) for call, result in events] == [
        ("child-a", "child-a"),
        ("child-b", "child-b"),
    ]
    for (call, result), needle in zip(events, ("AAA-111", "BBB-222"), strict=True):
        assert call.name == "invoke_subagent" and needle in str(call.tool_input["Prompt"])
        assert f'"{call.tool_use_id}"' in result.content
        assert call.parent_tool_use_id is result.parent_tool_use_id is None


def test_a_spawn_whose_output_row_is_missing_is_not_found() -> None:
    [event] = list(parent_spawns(PARALLEL["parent_rows"][:3], turn_id="turn-1"))
    assert event[0].tool_use_id == "child-a"


def test_empty_recipient_cannot_be_an_addressed_child() -> None:
    assert (
        addressed_child(
            {"source": "MODEL", "status": "DONE", "content": 'Message sent to "".'},
            {"name": "send_message", "args": {"Recipient": ""}},
        )
        is None
    )


async def _parent_callback(harness: Harness, sender: str) -> tuple[TurnStarted, TurnCompleted]:
    wake = cast(
        TurnStarted,
        await harness.wait_for(
            lambda event: (
                isinstance(event, TurnStarted)
                and event.origin is TurnOrigin.HARNESS
                and event.detail == sender
            )
        ),
    )
    callback = cast(
        TurnCompleted,
        await harness.wait_for(
            lambda event: isinstance(event, TurnCompleted) and event.turn_id == wake.turn_id
        ),
    )
    return wake, callback


def _assert_parent_tools(harness: Harness, senders: tuple[str, ...]) -> None:
    calls = [event for event in harness.events if isinstance(event, ToolUse)]
    results = [event for event in harness.events if isinstance(event, ToolResult)]
    assert [(call.name, call.tool_use_id, call.parent_tool_use_id) for call in calls] == [
        ("invoke_subagent", sender, None) for sender in senders
    ]
    assert [(result.tool_use_id, result.parent_tool_use_id) for result in results] == [
        (sender, None) for sender in senders
    ]
    assert all(f'"{result.tool_use_id}"' in result.content for result in results)


def _assert_parent_callbacks(
    callbacks: list[tuple[TurnStarted, TurnCompleted]], senders: tuple[str, ...]
) -> None:
    assert [wake.detail for wake, _ in callbacks] == list(senders)
    assert len({wake.record_start for wake, _ in callbacks}) == len(senders)
    assert [reply.usage for _, reply in callbacks] == [
        Usage(267, 3, cache_read_input_tokens=30)
    ] * len(senders)
    assert [reply.text for _, reply in callbacks] == ["PARENT CALLBACK"] * len(senders)


@pytest.mark.parametrize(
    ("mode", "senders"),
    [("now", (CHILD,)), ("watch", (CHILD,)), ("parallel", ("child-a", "child-b"))],
    ids=["settlement", "watch", "parallel"],
)
async def test_a_turn_reports_its_spawn_and_real_callback_without_opening_child_record(
    tmp_path: Path, mode: str, senders: tuple[str, ...]
) -> None:
    child_paths = [_record(tmp_path / "home", sender) for sender in senders]
    for child in child_paths:
        _write_record(
            child,
            [
                *RECORDED["child_rows"],
                {"type": "PLANNER_RESPONSE", "content": "PRIVATE CHILD OUTPUT"},
            ],
        )
    with _open_spy(*child_paths) as opened:
        with child_paths[0].open("rb"):
            pass
        assert len(opened) == 1
        opened.clear()
        harness = await start(tmp_path)
        try:
            await harness.session.deliver([HarnessInput.of("delegate", f"delegate-{mode}")])
            if mode == "watch":
                _ = await harness.wait_for_type(ToolResult)
                assert not any(isinstance(event, TurnCompleted) for event in harness.events)
                harness.release("finish-delegate")
            completed = await harness.wait_for_type(TurnCompleted)
            assert completed.usage == Usage(40, 5, cache_read_input_tokens=30)
            assert completed.text == "OK"
            harness.release("return-to-parent")
            callbacks = [await _parent_callback(harness, sender) for sender in senders]
        finally:
            await harness.stop()
        _assert_parent_callbacks(callbacks, senders)
        _assert_parent_tools(harness, senders)
        assert "PRIVATE CHILD OUTPUT" not in repr(harness.events)
        assert opened == []


async def test_loading_parent_does_not_open_old_child_record_or_announce_its_spawn(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    parent = _record(home, "conv-acp")
    child = _record(home, CHILD)
    _write_record(parent, RECORDED["parent_rows"])
    _write_record(child, RECORDED["child_rows"])
    descriptors = parent.parent.parent / "subagents"
    descriptors.mkdir()
    _ = (descriptors / f"{CHILD}.json").write_text(json.dumps(RECORDED["parent_descriptor"]))
    with _open_spy(child) as opened:
        harness = await start(tmp_path, resume="conv-acp")
        try:
            await harness.session.deliver([HarnessInput.of("next", "next")])
            assert (await harness.wait_for_type(TurnCompleted)).text == "OK"
        finally:
            await harness.stop()
        assert not any(isinstance(event, ToolUse | ToolResult) for event in harness.events)
        assert opened == []


@pytest.mark.parametrize(
    "evidence", ["descriptor", "parent_result", "prior_turn_result", "notice_completion"]
)
async def test_watcher_retries_a_parent_notice_when_its_attribution_arrives_late(
    tmp_path: Path,
    evidence: str,
) -> None:
    harness = await start(tmp_path)
    session = harness.session
    child = _record(harness.home, CHILD)
    _write_record(child, RECORDED["child_rows"])
    parent = _record(harness.home, "conv-acp")
    planner, result = RECORDED["parent_rows"][1:3]
    notice = RECORDED["parent_rows"][4]
    unfinished = {**result, "status": "RUNNING"}
    running_notice = {**notice, "status": "RUNNING"}
    if evidence == "prior_turn_result":
        _write_record(parent, [planner, unfinished])
    elif evidence == "notice_completion":
        _write_record(parent, [planner, result])
    try:
        await session.deliver([HarnessInput.of("wait", "reactive")])
        reply = await harness.wait_for_type(AssistantText)
        turns = [reply.turn_id]
        turn, transport = session._prompt_turn, session._transport
        assert turn is not None and transport is not None
        session._track_schedule(
            ToolUse(
                turns[0], "timer", "schedule", {"DurationSeconds": 120, "TimerCondition": "any"}
            )
        )
        session._track_schedule(
            ToolResult(
                turns[0],
                "timer",
                False,
                "Tool is running as a background task with task id: conv-acp/task-10",
            )
        )
        floor = session.silence_floor_monotonic(turns)
        assert floor is not None
        added = [json.dumps(running_notice if evidence == "notice_completion" else notice)]
        if evidence == "parent_result":
            added[:0] = [json.dumps(planner), json.dumps(unfinished)]
        expected = len(session._transcript().rows) - turn.transcript_offset + len(added)
        with _open_spy(child) as opened:
            with parent.open("a") as handle:
                _ = handle.write("\n".join(added) + "\n")
            _ = await harness.wait_for(lambda _: turn.parent_rows_seen >= expected)
            assert session.silence_floor_monotonic(turns) == floor
            epoch = transport._background_epoch

            _finish_attribution(parent, evidence, (running_notice, notice), (unfinished, result))
            _ = await harness.wait_for(lambda _: session.silence_floor_monotonic(turns) is None)
            assert transport._background_epoch == epoch + 1

            with parent.open("a") as handle:
                _ = handle.write('{"type":"CHECKPOINT","status":"DONE"}\n')
            _ = await harness.wait_for(lambda _: turn.parent_rows_seen >= expected + 1)
            assert transport._background_epoch == epoch + 1
            assert opened == []
            if evidence in {"prior_turn_result", "notice_completion"}:
                assert turn.transcript_offset >= 2
                assert CHILD not in turn.announced_spawns
    finally:
        await harness.stop()


def _finish_attribution(
    parent: Path,
    evidence: str,
    notice_update: tuple[object, object],
    result_update: tuple[object, object],
) -> None:
    if evidence == "descriptor":
        descriptors = parent.parent.parent / "subagents"
        descriptors.mkdir()
        _ = (descriptors / f"{CHILD}.json").write_text(json.dumps(RECORDED["parent_descriptor"]))
    else:
        old, new = notice_update if evidence == "notice_completion" else result_update
        updated = parent.read_text().replace(json.dumps(old), json.dumps(new), 1)
        _ = parent.write_text(updated)
