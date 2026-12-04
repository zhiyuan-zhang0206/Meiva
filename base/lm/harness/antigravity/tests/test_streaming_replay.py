from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.lm.harness.antigravity.mapping import OutputProjection
from base.lm.harness.antigravity.subagent_files import SubagentReader
from base.lm.harness.antigravity.tests.fake_replay import STREAMING
from base.lm.harness.antigravity.tests.support import input_row, start
from base.lm.harness.antigravity.transcript.snapshot import TranscriptSnapshot, projected_block_key
from base.lm.harness.delivery import HarnessInput, TextBlock
from base.lm.harness.events import AssistantText, TextDelta, TurnCompleted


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
