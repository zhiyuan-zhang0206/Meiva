from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.lm.harness.antigravity.foreground import PromptTurn
from base.lm.harness.antigravity.mapping import OutputProjection
from base.lm.harness.antigravity.session import AgySession
from base.lm.harness.antigravity.subagent_files import SubagentReader
from base.lm.harness.antigravity.tests.fake_replay import STREAMING
from base.lm.harness.antigravity.tests.support import input_row, make_session, sent_request, start
from base.lm.harness.antigravity.transcript.snapshot import TranscriptSnapshot, projected_block_key
from base.lm.harness.base_session import ActiveTurn
from base.lm.harness.delivery import HarnessInput, TextBlock
from base.lm.harness.events import (
    AssistantText,
    BridgeEvent,
    ReasoningDelta,
    ReasoningText,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnCompleted,
)


def _recorded_replies(scenario: str) -> list[str]:
    rows = [
        json.loads(line)["row"]
        for line in (STREAMING / scenario / "record.jsonl").read_text().splitlines()
    ]
    return [
        row["content"].strip()
        for row in rows
        if row["type"] == "PLANNER_RESPONSE" and row.get("content")
    ]


@pytest.mark.parametrize("scenario", ["text_only", "tool_call"])
async def test_streamed_chunks_make_up_the_recorded_reply(tmp_path: Path, scenario: str) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.deliver([HarnessInput("one", (TextBlock(f"replay-{scenario}"),))])
        await harness.wait_for(lambda event: isinstance(event, TurnCompleted))
        deltas = [event for event in harness.events if isinstance(event, TextDelta)]
        assert deltas
        replies = [event for event in harness.events if isinstance(event, AssistantText)]
        assert all(event.block is not None for event in deltas)
        assert {event.block for event in deltas} == {event.block for event in replies}
        recorded = _recorded_replies(scenario)
        assert "".join(event.text for event in deltas).strip() == recorded[-1]
        assert [
            event.text for event in harness.events if isinstance(event, AssistantText)
        ] == recorded
    finally:
        await harness.stop()


def _planner(text: str, inputs: int) -> dict[str, object]:
    return {
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "content": text,
        "input_tokens": inputs,
        "output_tokens": 3,
    }


def _chunk(text: str) -> dict[str, object]:
    return {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}


def _native_notice(task: int) -> dict[str, object]:
    return {
        "type": "SYSTEM_MESSAGE",
        "content": (
            f"[Message] timestamp=2026-11-22T19:38:44Z sender=conv/task-{task} "
            "priority=MESSAGE_PRIORITY_HIGH content=timer"
        ),
    }


def _background_launch(step_index: int) -> dict[str, object]:
    return {
        "step_index": step_index,
        "source": "MODEL",
        "type": "GENERIC",
        "status": "RUNNING",
        "content": (
            "Created At: 2026-11-29T07:38:14Z\n"
            f"Tool is running as a background task with task id: conv/task-{step_index}"
        ),
    }


def _tool_planner(
    name: str, args: dict[str, object], *, thinking: str = "", inputs: int = 10
) -> dict[str, object]:
    row: dict[str, object] = {
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "tool_calls": [{"name": name, "args": args}],
        "input_tokens": inputs,
        "output_tokens": 5,
    }
    if thinking:
        row["thinking"] = thinking
    return row


def _tool_frame(call_id: str, name: str, args: dict[str, object]) -> dict[str, object]:
    return {"sessionUpdate": "tool_call", "toolCallId": call_id, "name": name, "rawInput": args}


def test_in_turn_background_command_and_timer_notices_do_not_starve_steered_reply() -> None:
    projection = OutputProjection(0, fences_replay=True, keys=["k1", "k2"])
    rows: list[dict[str, object]] = [
        input_row("k1"),
        _tool_planner("run_command", {"CommandLine": "train.sh"}),
        _background_launch(10),
        _planner("MEIVA_DISPLAY_TO_USER\nJob started", 10),
        {
            "type": "SYSTEM_MESSAGE",
            "content": (
                "[Message] timestamp=2026-11-29T07:44:25Z sender=conv/task-10 "
                "priority=MESSAGE_PRIORITY_HIGH "
                "content=Background command is still running after 300s: train.sh"
            ),
        },
        _tool_planner("schedule", {"DurationSeconds": 600, "Prompt": "check job"}),
        _background_launch(14),
        _planner("MEIVA_HIDE_FROM_USER\nStill running, scheduled 10m check.", 15),
        input_row("k2"),
        _tool_planner("search_web", {"query": "q1"}, thinking="checking web"),
        _planner("MEIVA_DISPLAY_TO_USER\nAnswer for k2", 20),
        {
            "type": "SYSTEM_MESSAGE",
            "content": (
                "[Message] timestamp=2026-11-29T08:04:14Z sender=conv/task-14 "
                "priority=MESSAGE_PRIORITY_HIGH content=check job"
            ),
        },
        {"type": "CHECKPOINT", "status": "DONE", "content": "compacted"},
        _tool_planner("manage_task", {"Action": "status", "TaskId": "conv/task-10"}),
        _planner("MEIVA_HIDE_FROM_USER\nChecked after compaction.", 25),
    ]
    steps = projection.steps(rows)
    assert all(step.notice is None and projection.owns(step) for step in steps)

    projection.pending.extend(
        (
            {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": "checking web"},
            },
            _tool_frame("call-search", "search_web", {"query": "q1"}),
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "call-search",
                "status": "completed",
            },
            _chunk("MEIVA_DISPLAY_TO_USER\nAnswer for k2"),
            _tool_frame(
                "call-status", "manage_task", {"Action": "status", "TaskId": "conv/task-10"}
            ),
            _chunk("MEIVA_HIDE_FROM_USER\nChecked after compaction."),
        )
    )
    projected = list(projection.project(rows))
    assert len(projected) == 6
    assert all(item.input_key == "k2" and item.notice is None for item in projected)
    offsets = tuple(index * 100 for index in range(len(rows)))
    assert [projected_block_key(offsets, item.evidence) for item in projected] == [
        "agy:900:thinking",
        "agy:900:call:0",
        "agy:900:call:0",
        "agy:1000",
        "agy:1300:call:0",
        "agy:1400",
    ]
    assert not projection.pending


def test_degraded_prior_turn_notice_does_not_poison_turns_after_a_clean_turn() -> None:
    projection = OutputProjection(0, fences_replay=True, keys=["k1", "k2", "k3"])
    rows: list[dict[str, object]] = [
        input_row("k1"),
        _native_notice(1),
        _planner("T1", 10),
    ]
    projection.close_foreground(["k1"], len(rows), accounted=False, degraded=True)

    rows.extend((input_row("k2"), _planner("T2", 20)))
    k2_step = projection.steps(rows)[-1]
    assert k2_step.input_key == "k2" and k2_step.notice is not None and k2_step.notice.index == 1
    projection.close_foreground(["k2"], len(rows), accounted=True, degraded=False)

    rows.extend((input_row("k3"), _planner("MEIVA_DISPLAY_TO_USER\nT3 live", 30)))
    k3_step = projection.steps(rows)[-1]
    assert k3_step.input_key == "k3" and k3_step.notice is None and projection.owns(k3_step)

    projection.pending.append(_chunk("MEIVA_DISPLAY_TO_USER\nT3 live"))
    [emitted] = list(projection.project(rows))
    assert emitted.input_key == "k3" and emitted.notice is None
    assert not projection.pending


def test_closed_steered_turn_preserves_in_turn_commands_and_does_not_starve_next_turn() -> None:
    projection = OutputProjection(0, fences_replay=True, keys=["k1", "k2", "k3"])
    rows: list[dict[str, object]] = [
        input_row("k1"),
        _tool_planner("run_command", {"CommandLine": "train.sh"}),
        _background_launch(10),
        _planner("MEIVA_DISPLAY_TO_USER\nJob started", 10),
        input_row("k2"),
        {
            "type": "SYSTEM_MESSAGE",
            "content": (
                "[Message] timestamp=2026-11-29T07:44:25Z sender=conv/task-10 "
                "priority=MESSAGE_PRIORITY_HIGH "
                "content=Background command is still running after 300s: train.sh"
            ),
        },
        _tool_planner("schedule", {"DurationSeconds": 600, "Prompt": "check job"}),
        _background_launch(14),
        {
            "type": "SYSTEM_MESSAGE",
            "content": (
                "[Message] timestamp=2026-11-29T07:54:25Z sender=conv/task-14 "
                "priority=MESSAGE_PRIORITY_HIGH content=check job"
            ),
        },
        _planner("MEIVA_DISPLAY_TO_USER\nTurn 1 done", 20),
    ]
    projection.close_foreground(["k1", "k2"], len(rows), accounted=True, degraded=False)
    assert projection.pending_notices(rows) == set()

    rows.extend((input_row("k3"), _planner("MEIVA_DISPLAY_TO_USER\nTurn 2 live", 30)))
    steps = projection.steps(rows)
    assert all(step.notice is None and projection.owns(step) for step in steps)
    assert projection.pending_notices(rows) == set()

    projection.pending.append(_chunk("MEIVA_DISPLAY_TO_USER\nTurn 2 live"))
    [emitted] = list(projection.project(rows))
    assert emitted.input_key == "k3" and emitted.notice is None
    assert not projection.pending


def test_three_steer_closed_turn_keeps_unanswered_detached_timer_for_background_reply(
    tmp_path: Path,
) -> None:
    projection = OutputProjection(0, fences_replay=True, keys=["k1", "k2", "k3"])
    rows: list[dict[str, object]] = [
        input_row("k1"),
        _native_notice(99),
        _planner("K1 reply", 10),
        input_row("k2"),
        _planner("K2 reply", 15),
        input_row("k3"),
        _planner("K3 reply", 20),
    ]
    projection.close_foreground(["k1", "k2", "k3"], len(rows), accounted=True, degraded=False)
    rows.append(_planner("DETACHED TIMER REPLY", 99))
    transcript = TranscriptSnapshot(rows, tuple(range(len(rows))))
    replies = list(projection.background_replies(transcript, "conv", SubagentReader(tmp_path)))
    assert len(replies) == 1
    assert replies[0].notice.sender == "conv/task-99"
    assert replies[0].steps[-1].row["content"] == "DETACHED TIMER REPLY"


def test_blank_reply_and_steer_do_not_drop_unanswered_detached_timer() -> None:
    projection = OutputProjection(0, fences_replay=True, keys=["k1", "k2"])
    rows: list[dict[str, object]] = [
        input_row("k1"),
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "content": "",
            "input_tokens": 5,
            "output_tokens": 0,
        },
        _native_notice(99),
        _planner("K1 real reply", 10),
        input_row("k2"),
        _planner("DETACHED TIMER ACTUAL REPLY", 20),
    ]
    steps = projection.steps(rows)
    timer_step = steps[-1]
    assert timer_step.input_key == "k2"
    assert timer_step.notice is not None and timer_step.notice.sender == "conv/task-99"
    assert not projection.owns(timer_step)

    projection.pending.append(_chunk("DETACHED TIMER ACTUAL REPLY"))
    assert list(projection.project(rows)) == []
    assert len(projection.pending) == 1


def test_repeated_identical_tool_calls_project_in_order_for_same_owner_but_block_ambiguous_owners() -> (
    None
):
    args: dict[str, object] = {"Action": "status", "TaskId": "conv/task-10"}
    projection = OutputProjection(0, keys=["one"])
    rows: list[dict[str, object]] = [
        input_row("one"),
        _tool_planner("manage_task", args, inputs=10),
        _tool_planner("manage_task", args, inputs=20),
    ]
    for index in (1, 2):
        call_id = f"call-{index}"
        projection.pending.extend(
            (
                _tool_frame(call_id, "manage_task", args),
                {"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "completed"},
            )
        )
        emitted = list(projection.project(rows))
        assert len(emitted) == 2
        assert all(item.input_key == "one" and item.notice is None for item in emitted)
        assert projection.seen == {(row, "tool", 0) for row in range(1, index + 1)}
        assert not projection.pending

    ambiguous = OutputProjection(0, keys=["one"])
    ambiguous_rows: list[dict[str, object]] = [
        input_row("one"),
        _tool_planner("manage_task", args, inputs=10),
        _native_notice(1),
        _tool_planner("manage_task", args, inputs=20),
    ]
    ambiguous.pending.append(_tool_frame("call-ambiguous", "manage_task", args))
    assert list(ambiguous.project(ambiguous_rows)) == []
    assert len(ambiguous.pending) == 1


def test_carried_detached_timer_stays_provisional_across_intra_turn_steer_after_clean_turn() -> (
    None
):
    projection = OutputProjection(0, fences_replay=True, keys=["k1", "k2", "k2_steer"])
    rows: list[dict[str, object]] = [
        input_row("k1"),
        _planner("T1", 10),
    ]
    projection.close_foreground(["k1"], len(rows), accounted=True, degraded=False)

    rows.extend(
        (
            _native_notice(99),
            input_row("k2"),
            input_row("k2_steer"),
            _planner("DETACHED TIMER REPLY", 99),
        )
    )
    timer_step = projection.steps(rows)[-1]
    assert timer_step.input_key == "k2_steer"
    assert timer_step.notice is not None and timer_step.notice.sender == "conv/task-99"
    assert not projection.owns(timer_step)

    projection.pending.append(_chunk("DETACHED TIMER REPLY"))
    assert list(projection.project(rows)) == []
    assert len(projection.pending) == 1


def test_carried_detached_timer_recovers_background_reply_after_closed_steered_turn(
    tmp_path: Path,
) -> None:
    projection = OutputProjection(0, fences_replay=True, keys=["k1", "k2", "k2_steer"])
    rows: list[dict[str, object]] = [
        input_row("k1"),
        _planner("K1", 10),
        _native_notice(99),
    ]
    projection.close_foreground(["k1"], len(rows), accounted=True, degraded=False)

    rows.extend(
        (
            input_row("k2"),
            _planner("K2", 15),
            input_row("k2_steer"),
            _planner("K2s", 20),
        )
    )
    projection.close_foreground(["k2", "k2_steer"], len(rows), accounted=True, degraded=False)
    rows.append(_planner("DETACHED TIMER REPLY", 99))

    transcript = TranscriptSnapshot(rows, tuple(range(len(rows))))
    replies = list(projection.background_replies(transcript, "conv", SubagentReader(tmp_path)))
    assert len(replies) == 1
    assert replies[0].notice.sender == "conv/task-99"
    assert replies[0].steps[-1].row["content"] == "DETACHED TIMER REPLY"


def test_idle_detached_timer_releases_on_second_turn_after_clean_first_turn() -> None:
    projection = OutputProjection(0, fences_replay=True, keys=["k1", "k2"])
    rows: list[dict[str, object]] = [
        _native_notice(99),
        input_row("k1"),
        _planner("K1", 10),
    ]
    k1_step = projection.steps(rows)[-1]
    assert k1_step.input_key == "k1"
    assert k1_step.notice is not None and k1_step.notice.sender == "conv/task-99"
    assert not projection.owns(k1_step)

    projection.close_foreground(["k1"], len(rows), accounted=True, degraded=False)

    rows.extend((input_row("k2"), _planner("MEIVA_DISPLAY_TO_USER\nK2 live", 20)))
    k2_step = projection.steps(rows)[-1]
    assert k2_step.input_key == "k2" and k2_step.notice is None and projection.owns(k2_step)
    assert projection.pending_notices(rows) == set()

    projection.pending.append(_chunk("MEIVA_DISPLAY_TO_USER\nK2 live"))
    [emitted] = list(projection.project(rows))
    assert emitted.input_key == "k2" and emitted.notice is None
    assert not projection.pending


def _child_notice(sender: str) -> dict[str, object]:
    return {
        "type": "SYSTEM_MESSAGE",
        "content": f"[Message] timestamp=2026-11-29T17:28:00Z sender={sender} priority=MESSAGE_PRIORITY_HIGH content=progress",
    }


def test_in_turn_subagent_replies_stream_while_acp_prompt_is_open() -> None:
    projection = OutputProjection(0, fences_replay=True, keys=["original", "steer"])
    rows: list[dict[str, object]] = [
        input_row("original"),
        {"step_index": 1, **_tool_planner("invoke_subagent", {"Prompt": "start job"})},
        {
            "step_index": 2,
            "type": "GENERIC",
            "source": "MODEL",
            "status": "DONE",
            "content": 'Created At: 2026-11-29T17:26:00Z\nCreated the following subagent:\n{"conversationId":"spawned"}\nThe subagent will send you a message.',
        },
        {"step_index": 3, **_tool_planner("send_message", {"Recipient": "contacted"})},
        {
            "step_index": 4,
            "type": "GENERIC",
            "source": "MODEL",
            "status": "DONE",
            "content": 'Created At: 2026-11-29T17:26:30Z\nMessage sent to "contacted".',
        },
        input_row("steer"),
        _child_notice("spawned"),
        _planner("First progress reply", 10),
        _child_notice("contacted"),
        _planner("Second progress reply", 10),
        _child_notice("unrelated"),
        _planner("Ambiguous progress reply", 10),
    ]
    projection.pending.extend(
        map(_chunk, ("First progress reply", "Second progress reply", "Ambiguous progress reply"))
    )
    assert [f.input_key for f in projection.project(rows)] == ["steer", "steer"]
    assert list(projection.pending) == [_chunk("Ambiguous progress reply")]

    projection.close_foreground(["original", "steer"], len(rows), accounted=True)
    rows.extend((_child_notice("spawned"), _planner("Detached progress reply", 10)))
    assert not projection.owns(projection.steps(rows)[-1])


def _model_result(step: int, content: str, *, status: str = "DONE") -> dict[str, object]:
    return {
        "step_index": step,
        "type": "GENERIC",
        "source": "MODEL",
        "status": status,
        "content": content,
    }


def _spawn_rows() -> tuple[dict[str, object], dict[str, object]]:
    return (
        {"step_index": 1, **_tool_planner("invoke_subagent", {"Prompt": "start job"})},
        _model_result(2, 'Created the following subagent:\n{"conversationId":"spawned"}'),
    )


def test_closed_steered_turn_routes_late_child_reply_and_resets_child_ownership(
    tmp_path: Path,
) -> None:
    projection = OutputProjection(0, fences_replay=True, keys=["original", "steer", "k3"])
    rows = [
        input_row("original"),
        *_spawn_rows(),
        input_row("steer"),
        _child_notice("spawned"),
        _planner("Turn 1 done", 10),
    ]
    assert projection.owns(projection.steps(rows)[-1])
    projection.close_foreground(["original", "steer"], len(rows), accounted=True)
    assert projection.pending_notices(rows) == set()

    descriptors = tmp_path / ".gemini/antigravity-cli/brain/conv/.system_generated/subagents"
    descriptors.mkdir(parents=True)
    _ = (descriptors / "spawned.json").write_text('{"conversationId":"spawned"}')
    rows.extend((_child_notice("spawned"), _planner("Detached progress reply", 11)))
    transcript = TranscriptSnapshot(rows, tuple(range(len(rows))))
    [reply] = projection.background_replies(transcript, "conv", SubagentReader(tmp_path))
    assert reply.notice.sender == "spawned"
    assert reply.events("background", "conv", 1)[1].text == "Detached progress reply"
    assert not reply.incomplete_span

    rows.extend((input_row("k3"), _planner("Turn 2 live", 20)))
    projection.pending.append(_chunk("Turn 2 live"))
    [emitted] = projection.project(rows)
    assert emitted.input_key == "k3" and emitted.notice is None
    assert projection.pending_notices(rows) == set()

    rows.extend((_child_notice("spawned"), _planner("Unaddressed progress in Turn 2", 21)))
    assert not projection.owns(projection.steps(rows)[-1])


@pytest.mark.parametrize(
    "mode", ["indexed", "indexed_interleaved", "legacy", "out_of_range", "invalid_index"]
)
def test_second_turn_can_address_old_child_with_parallel_tool_results(mode: str) -> None:
    projection = OutputProjection(0, fences_replay=True, keys=["k1", "k2"])
    rows = [input_row("k1"), *_spawn_rows(), _planner("Turn 1 done", 10)]
    projection.close_foreground(["k1"], len(rows), accounted=True)
    planner: dict[str, object] = {
        "step_index": 10,
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "tool_calls": [
            {"name": "run_command", "args": {"CommandLine": "check"}},
            {"name": "send_message", "args": {"Recipient": "spawned"}},
        ],
    }
    result = _model_result(12, 'Message sent to "spawned".')
    command = _model_result(11, "command output")
    if mode == "legacy":
        _ = planner.pop("step_index")
        _ = result.pop("step_index")
    elif mode == "out_of_range":
        result["step_index"] = 13
    elif mode == "invalid_index":
        result["step_index"] = True
    rows.extend((input_row("k2"), planner))
    if mode != "indexed":
        rows.append({**command, "source": "SYSTEM"})
    rows.extend((command, result) if mode == "legacy" else (result, result.copy(), command))
    rows.extend((_child_notice("spawned"), _planner("Reply after wakeup", 20)))
    step = projection.steps(rows)[-1]
    assert step.input_key == "k2"
    assert projection.owns(step) == (mode in {"legacy", "indexed", "indexed_interleaved"})


@pytest.mark.parametrize(
    ("tool", "recipient", "output", "status"),
    [
        ("run_command", "spawned", 'Message sent to "spawned".', "DONE"),
        ("send_message", "spawned", 'Message sent to "spawned".', "ERROR"),
        ("invoke_subagent", "spawned", 'Created the following subagent:\n{"broken":', "DONE"),
    ],
)
def test_unsuccessful_or_unrelated_outputs_do_not_register_child(
    tool: str, recipient: str, output: str, status: str
) -> None:
    projection = OutputProjection(0, fences_replay=True, keys=["original"])
    rows = [
        input_row("original"),
        {"step_index": 1, **_tool_planner(tool, {"Recipient": recipient})},
        _model_result(2, output, status=status),
        _child_notice("spawned"),
        _planner("Unaddressed progress", 10),
    ]
    assert not projection.owns(projection.steps(rows)[-1])


def _thought_chunk(text: str) -> dict[str, object]:
    return {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": text}}


def _usage_update(used: int) -> dict[str, object]:
    return {"sessionUpdate": "usage_update", "used": used, "size": 1048576}


def _drain_events(session: AgySession, collected: list[BridgeEvent]) -> list[BridgeEvent]:
    while not session._events.empty():
        item = session._events.get_nowait()
        if isinstance(item, BridgeEvent):
            collected.append(item)
    return collected


def _streaming_session(
    tmp_path: Path,
    *,
    session_id: str = "conv-stream",
    key: str = "k1",
) -> tuple[AgySession, PromptTurn, list[BridgeEvent], Path]:
    session = make_session(tmp_path)
    emitted: list[BridgeEvent] = []
    session._session_id = session_id
    ticket = ActiveTurn(turn_id="turn-1", key=key, blocks=())
    ticket.started_at = 0.0
    turn = PromptTurn(ticket, 0, requires_output_attribution=False)
    turn.register_request(1, key)
    session._active = ticket
    session._prompt_turn = turn
    session._projection = OutputProjection(0, fences_replay=False, keys=[key])
    assert session._home is not None
    record = (
        session._home
        / ".gemini/antigravity-cli/brain"
        / session_id
        / ".system_generated/logs/transcript_full.jsonl"
    )
    record.parent.mkdir(parents=True, exist_ok=True)
    _ = record.write_text(
        json.dumps({"type": "USER_INPUT", "content": sent_request(record, key, "hello")}) + "\n",
        encoding="utf-8",
    )
    return session, turn, emitted, record


def _of_type[T: BridgeEvent](events: list[BridgeEvent], kind: type[T]) -> list[T]:
    return [event for event in events if isinstance(event, kind)]


def _finish_streaming_turn(
    session: AgySession,
    turn: PromptTurn,
    record: Path,
    emitted: list[BridgeEvent],
    *,
    final_reply: str,
    end_mode: str,
) -> None:
    if end_mode == "all_consumed":
        session._handle_update(_chunk("Final word."))
        session._handle_update(_usage_update(60))
        assert _of_type(_drain_events(session, emitted), AssistantText) == []
        session._handle_result(1, {"id": 1, "result": {"stopReason": "end_turn"}})
        return
    if end_mode == "trailing_chunk_on_disk":
        session._handle_update(_chunk("Final word."))
    else:
        turn.requires_output_attribution = True
    with record.open("a", encoding="utf-8") as handle:
        _ = handle.write(json.dumps(_planner(final_reply, 60)) + "\n")
    session._handle_result(
        1,
        {
            "id": 1,
            "result": {"stopReason": "end_turn", "usage": {"inputTokens": 60, "outputTokens": 3}},
        },
    )


def _texts(events: list[BridgeEvent], kind: type[ReasoningText | AssistantText]) -> list[str]:
    return [event.text for event in events if isinstance(event, kind)]


def _joined_deltas(events: list[BridgeEvent], kind: type[ReasoningDelta | TextDelta]) -> str:
    return "".join(event.text for event in events if isinstance(event, kind))


def _stream_thinking_and_tool_phase(
    session: AgySession, emitted: list[BridgeEvent], tmp_path: Path
) -> None:
    session._handle_update(_thought_chunk("Step 1 "))
    session._handle_update(_usage_update(10))
    session._handle_update(_thought_chunk("check files "))
    session._watch_output()
    session._handle_update(_thought_chunk("before calling tool."))
    session._handle_update(_usage_update(20))

    _ = _drain_events(session, emitted)
    assert _texts(emitted, ReasoningText) == []
    reasoning_deltas = _of_type(emitted, ReasoningDelta)
    assert _joined_deltas(emitted, ReasoningDelta) == "Step 1 check files before calling tool."
    assert all(e.block is None for e in reasoning_deltas)

    session._handle_update(_tool_frame("call-1", "read_file", {"Path": str(tmp_path / "a")}))
    session._handle_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call-1",
            "status": "completed",
            "content": [{"type": "content", "content": {"type": "text", "text": "ok"}}],
        }
    )
    _ = _drain_events(session, emitted)
    assert _texts(emitted, ReasoningText) == ["Step 1 check files before calling tool."]
    assert (len(_of_type(emitted, ToolUse)), len(_of_type(emitted, ToolResult))) == (1, 1)


@pytest.mark.parametrize("end_mode", ["all_consumed", "trailing_chunk_on_disk", "restore_verified"])
def test_usage_updates_do_not_split_streamed_thinking_or_reply_across_tool_calls(
    tmp_path: Path, end_mode: str
) -> None:
    session, turn, emitted, record = _streaming_session(tmp_path)
    _stream_thinking_and_tool_phase(session, emitted, tmp_path)

    session._handle_update(_thought_chunk("Step 2 "))
    session._handle_update(_usage_update(30))
    session._handle_update(_thought_chunk("compose final reply."))
    session._watch_output()
    assert len(_texts(_drain_events(session, emitted), ReasoningText)) == 1

    session._handle_update(_chunk("MEIVA_DISPLAY_TO_USER\n"))
    session._handle_update(_usage_update(40))
    session._handle_update(_chunk("First sentence. "))
    session._watch_output()
    session._handle_update(_chunk("Second sentence. "))
    session._handle_update(_usage_update(50))

    _ = _drain_events(session, emitted)
    assert _texts(emitted, ReasoningText) == [
        "Step 1 check files before calling tool.",
        "Step 2 compose final reply.",
    ]
    assert _texts(emitted, AssistantText) == []
    assert _joined_deltas(emitted, TextDelta) == (
        "MEIVA_DISPLAY_TO_USER\nFirst sentence. Second sentence. "
    )

    final_reply = "MEIVA_DISPLAY_TO_USER\nFirst sentence. Second sentence. Final word."
    _finish_streaming_turn(
        session, turn, record, emitted, final_reply=final_reply, end_mode=end_mode
    )

    _ = _drain_events(session, emitted)
    assert _texts(emitted, AssistantText) == [final_reply]
    assert turn.ticket.parts == [final_reply]
    assert _joined_deltas(emitted, TextDelta) == final_reply
    assert [e.text for e in _of_type(emitted, TurnCompleted)] == [final_reply]


def test_streamed_reply_settles_once_when_planner_lands_during_reactive_wait(
    tmp_path: Path,
) -> None:
    session, turn, emitted, record = _streaming_session(tmp_path)

    session._handle_update(_chunk("MEIVA_DISPLAY_TO_USER\n"))
    session._handle_update(_usage_update(10))
    session._handle_update(_chunk("Waiting on background task."))
    session._watch_output()
    assert [e for e in _drain_events(session, emitted) if isinstance(e, AssistantText)] == []

    reply = "MEIVA_DISPLAY_TO_USER\nWaiting on background task."
    with record.open("a", encoding="utf-8") as handle:
        _ = handle.write(json.dumps(_planner(reply, 20)) + "\n")
    session._handle_update(_usage_update(20))

    assert [e.text for e in _drain_events(session, emitted) if isinstance(e, AssistantText)] == [
        reply
    ]
    assert turn.ticket.parts == [reply]

    session._watch_output()
    session._handle_result(1, {"id": 1, "result": {"stopReason": "end_turn"}})
    assert [e.text for e in _drain_events(session, emitted) if isinstance(e, AssistantText)] == [
        reply
    ]
    assert turn.ticket.parts == [reply]
