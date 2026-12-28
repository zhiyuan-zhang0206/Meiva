from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    AssistantText,
    InputInContext,
    InputLost,
    InputReceived,
    InputRejected,
    InterruptConfirmed,
    SessionFailed,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnFaulted,
    TurnStarted,
    UnsolicitedOutput,
    Usage,
)
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.mapping import OutputProjection
from base.lm.harness.antigravity.session import ActiveTurn
from base.lm.harness.antigravity.tests.support import input_row, release_timer, start
from base.lm.harness.antigravity.transcript.input_store import load_ledger, text_sha256
from base.lm.harness.antigravity.transcript.snapshot import TranscriptSnapshot
from base.lm.harness.antigravity.turns.foreground import (
    PromptTurn,
    PromptUsage,
    bill_prompt,
    planner_usage,
    turn_usage,
)
from base.lm.harness.antigravity.turns.subagent_files import SubagentReader
from base.lm.harness.delivery import (
    AudioBlock,
    FileBlock,
    HarnessInput,
    ImageBlock,
    TextBlock,
    VideoBlock,
)
from base.lm.harness.process import PsutilChildProbe
from base.lm.harness.session import InputsNotWrittenError, SessionClosedError


async def test_one_prompt_preserves_ordered_text_and_images(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    image = ImageBlock("image/png", "YQ==")
    try:
        await harness.session.deliver(
            [HarnessInput("one", (TextBlock("look"), image, TextBlock("tail")))]
        )
        done = await harness.wait_for_type(TurnCompleted)
        [prompt] = harness.prompts()
        params = prompt["params"]
        assert is_object_dict(params)
        assert params["prompt"] == [
            {"type": "text", "text": "look"},
            {"type": "image", "mimeType": "image/png", "data": "YQ=="},
            {"type": "text", "text": "tail"},
        ]
        assert done.text == "OK" and done.usage == Usage(40, 3, 0, 30)
    finally:
        await harness.stop()


def _assert_tool_result(events: list[ArpEvent], turn_id: str, tool_id: str, text: str) -> None:
    call = next(e for e in events if isinstance(e, ToolUse) and e.tool_use_id == tool_id)
    assert ToolResult(turn_id, tool_id, False, text, block=call.block) in events


def _is_background(event: object) -> bool:
    return isinstance(event, TurnCompleted) and event.text == "BACKGROUND"


@pytest.mark.parametrize("extra_args", [(), ("--test-early-hub",)])
async def test_cancel_keeps_process_and_next_turn_works(
    tmp_path: Path, extra_args: tuple[str, ...]
) -> None:
    harness = await start(tmp_path, extra_args=extra_args)
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        timer_turn = await harness.wait_for_type(TurnCompleted)
        pid = harness.session.cli_pid
        await harness.session.deliver([HarnessInput.of("hold", "hold")])
        tool = await harness.wait_for_type(ToolUse, lambda e: e.tool_use_id == "tool-1")
        if extra_args:
            await release_timer(harness)
        report = await harness.session.interrupt(turn_id=tool.turn_id)
        assert report.cli_alive and report.cli_pid == pid and report.settled
        cancel = [frame for frame in harness.frames() if frame.get("method") == "session/cancel"]
        assert cancel == [
            {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "conv-acp"}}
        ]
        _ = await harness.wait_for_type(InterruptConfirmed)
        assert harness.session.background_work().items
        timer = await release_timer(harness)
        assert timer.turn_id == timer_turn.turn_id and not timer.is_error
        harness.release()
        background = await harness.wait_for_type(TurnCompleted, _is_background)
        assert background.text == "BACKGROUND"
        await harness.wait_for_marker("collision-receipt-read")
        await harness.session.deliver([HarnessInput.of("next", "after-cancel")])
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "OK")
        assert done.text == "OK" and harness.session.cli_pid == pid
        assert [
            event
            for event in harness.events
            if isinstance(event, ToolResult) and event.tool_use_id != "timer"
        ] == [
            ToolResult(
                tool.turn_id, "tool-1", is_error=True, content="Cancelled", block=tool.block
            ),
            ToolResult(done.turn_id, "tool-2", is_error=False, content=""),
        ]
    finally:
        await harness.stop()


async def test_background_completion_and_answer_arrive_while_idle(tmp_path: Path) -> None:
    sink: list[UnsolicitedOutput] = []
    harness = await start(tmp_path, unsolicited=sink.append)
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        done = await harness.wait_for_type(TurnCompleted)
        assert done.text == "TIMER_SET"
        assert harness.session.background_work().items
        harness.release("release-tool")
        _ = await harness.wait_for_type(ToolResult, lambda e: e.tool_use_id == "timer")
        assert harness.session.background_work().items
        joined = asyncio.Event()

        async def send() -> None:
            joined.set()
            await harness.session.deliver([HarnessInput.of("next", "next")])

        async with asyncio.TaskGroup() as tasks:
            delivery = tasks.create_task(send())
            await joined.wait()
            assert not delivery.done()
            assert len(harness.prompts()) == 1
            harness.release()
        background = await harness.wait_for_type(TurnCompleted, _is_background)
        new = await harness.wait_for_type(
            TurnCompleted, lambda e: e.text == "OK" and e.turn_id != done.turn_id
        )
        assert background.text == "BACKGROUND" and sink == []
        assert new.text == "OK" and new.usage == Usage(40, 3, 0, 30)
        assert not harness.session.background_work().items
        assert len(harness.prompts()) == 2
    finally:
        await harness.stop()


async def test_detached_timer_reply_stays_out_of_an_already_active_turn(tmp_path: Path) -> None:
    harness = await start(
        tmp_path,
        extra_args=(
            "--test-overlap",
            "--test-receipt=hold:first",
            "--test-receipt=steer:steer",
        ),
    )
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        _ = await harness.wait_for_type(TurnCompleted)
        await harness.session.deliver([HarnessInput.of("first", "hold")])
        tool = await harness.wait_for_type(ToolUse, lambda e: e.tool_use_id == "tool-1")
        harness.release("release-tool")
        _ = await harness.wait_for_type(ToolResult, lambda e: e.tool_use_id == "timer")
        harness.release()
        # Let the peer record the detached reply while the first prompt is
        # active. The next receipt marks where foreground input resumes.
        await harness.wait_for_marker("collision-receipt-read")
        assert harness.session.active_turn_id == tool.turn_id
        assert await harness.session.steer(
            SteerCommand(
                HarnessInput.of("steer", "steer"), tool.turn_id, harness.session.generation
            )
        )
        _ = await harness.wait_for_type(InputReceived, lambda e: e.key == "steer")
        assert not any(isinstance(e, InputInContext) and e.key == "steer" for e in harness.events)
        harness.release("release-steer")
        _ = await harness.wait_for_type(InputInContext, lambda e: e.key == "steer")
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.turn_id == tool.turn_id)
        background = await harness.wait_for_type(TurnCompleted, _is_background)
        assert background.text == "BACKGROUND"
        assert done.text == "ORIGINAL_DONE\nSTEER_DONE"
        assert done.usage == Usage(80, 6, 0, 60) and not done.usage_uncertain
    finally:
        await harness.stop()


async def test_foreground_tool_and_usage_precede_the_detached_reply(tmp_path: Path) -> None:
    harness = await start(tmp_path, extra_args=("--test-receipt=overlap-first:first",))
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        _ = await harness.wait_for_type(TurnCompleted)
        await harness.session.deliver([HarnessInput.of("first", "overlap-first")])
        _ = await harness.wait_for_type(InputReceived, lambda e: e.key == "first")
        foreground_turn_id = harness.session.active_turn_id
        assert foreground_turn_id is not None
        assert len(await harness.wait_for_prompts(2)) == 2
        harness.release("release-tool")
        _ = await harness.wait_for_type(ToolResult, lambda e: e.tool_use_id == "timer")
        harness.release("release-foreground")
        await harness.wait_for_marker("foreground-sent")
        _ = await harness.wait_for_type(InputInContext, lambda e: e.key == "first")
        assistant = await harness.wait_for_type(AssistantText, lambda e: e.text == "FOREGROUND")
        assert assistant.turn_id == foreground_turn_id
        assert not any(isinstance(e, UnsolicitedOutput) for e in harness.events)
        assert harness.session.background_work().items
        harness.release()
        harness.release("release-front-result")
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.turn_id == foreground_turn_id)
        assert done.text == "FOREGROUND"
        _assert_tool_result(harness.events, done.turn_id, "tool-1", "WORK_DONE")
        background = await harness.wait_for_type(TurnCompleted, _is_background)
        assert background.text == "BACKGROUND"
        assert not harness.session.background_work().items
    finally:
        await harness.stop()


@pytest.mark.parametrize(
    "args",
    [
        ("--test-early-hub",),
        ("--test-background-row-first",),
        ("--test-early-hub", "--test-interleaved-chunks"),
        ("--test-early-hub", "--test-truncated-foreground"),
    ],
)
async def test_early_hub_notice_settles_foreground_uncertain(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    harness = await start(tmp_path, extra_args=(*args, "--test-receipt=overlap-first:first"))
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        _ = await harness.wait_for_type(TurnCompleted)
        await harness.session.deliver([HarnessInput.of("first", "overlap-first")])
        _ = await harness.wait_for_type(InputReceived, lambda e: e.key == "first")
        foreground_turn_id = harness.session.active_turn_id
        assert foreground_turn_id is not None
        # `InputReceived` precedes the peer recording the input; the hub notice must follow that row.
        await harness.wait_for_marker("foreground-recorded")
        harness.release("release-tool")
        _ = await harness.wait_for_type(ToolResult, lambda e: e.tool_use_id == "timer")
        harness.release("release-foreground")
        await harness.wait_for_marker("foreground-sent")
        _ = await harness.wait_for_type(InputInContext, lambda e: e.key == "first")
        harness.release()
        harness.release("release-front-result")
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.turn_id == foreground_turn_id)
        assert done.text == "" and done.usage_uncertain
    finally:
        await harness.stop()


async def test_hub_notice_tail_settles_with_attributed_head_and_uncertain_usage(
    tmp_path: Path,
) -> None:
    harness = await start(
        tmp_path,
        extra_args=(
            "--test-early-hub",
            "--test-multi-planner",
            "--test-receipt=overlap-first:first",
        ),
    )
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        timer = await harness.wait_for_type(TurnCompleted)
        await harness.session.deliver([HarnessInput.of("first", "overlap-first")])
        _ = await harness.wait_for_type(InputReceived, lambda e: e.key == "first")
        harness.release("release-foreground")
        first = await harness.wait_for_type(AssistantText, lambda e: e.text == "FIRST")
        _ = await harness.wait_for_type(InputInContext, lambda e: e.key == "first")
        harness.release("release-tool")
        _ = await harness.wait_for_type(ToolResult, lambda e: e.tool_use_id == "timer")
        harness.release("release-front-result")
        await harness.wait_for_marker("front-result-sent")
        assert harness.session.active_turn_id == first.turn_id
        harness.release()
        done = await harness.wait_for_type(
            TurnCompleted,
            lambda e: e.turn_id != timer.turn_id and e.text != "BACKGROUND",
        )
        assert done.text == "FIRST" and done.usage_uncertain
    finally:
        await harness.stop()


async def test_permission_rejection_is_a_failed_tool_and_turn(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.deliver([HarnessInput.of("permission", "permission")])
        done = await harness.wait_for_type(TurnCompleted)
        assert done.is_error and done.permission_denials == ("Run command",)
        assert ToolResult(done.turn_id, "denied", True, "") in harness.events
    finally:
        await harness.stop()


async def test_jsonrpc_error_faults_only_its_turn(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.deliver([HarnessInput.of("first", "broken")])
        fault = await harness.wait_for_type(TurnFaulted)
        assert "provider error" in fault.error
        await harness.session.deliver([HarnessInput.of("next", "next")])
        assert (await harness.wait_for_type(TurnCompleted)).text == "OK"
    finally:
        await harness.stop()


@pytest.mark.parametrize("cancel_while_blocked", [False, True])
async def test_large_steer_to_peer_that_stops_reading_retires_the_generation(
    tmp_path: Path, cancel_while_blocked: bool
) -> None:
    harness = await start(
        tmp_path,
        cancel_seconds=0.1,
        write_seconds=3.0 if cancel_while_blocked else 0.1,
        extra_args=("--test-child",),
    )
    try:
        await harness.session.deliver([HarnessInput.of("first", "hold-no-stdin")])
        tool = await harness.wait_for_type(ToolUse)
        image = ImageBlock("image/png", base64.b64encode(b"x" * (2 * 1024**2)).decode())
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:

            async def send_batch() -> None:
                with pytest.raises(InputsNotWrittenError) as failure:
                    await harness.session.deliver(
                        [
                            HarnessInput.of("large", "steer", [image]),
                            HarnessInput.of("tail", "never written"),
                        ]
                    )
                assert failure.value.keys == {"tail"}

            sending = tasks.create_task(send_batch())
            _ = await harness.wait_for_type(InputReceived, lambda e: e.key == "large")
            assert not sending.done()
            if cancel_while_blocked:
                report = await harness.session.interrupt(turn_id=tool.turn_id)
                assert report.cli_alive is False and report.settled is None
        failure = await harness.wait_for_type(SessionFailed)
        assert (
            "cancel unconfirmed" if cancel_while_blocked else "prompt write failed"
        ) in failure.error
        assert not any(
            isinstance(e, (InputRejected, InputLost)) and e.key == "large" for e in harness.events
        )
        _ = await harness.wait_for_type(InputRejected, lambda e: e.key == "tail")
        await harness.stop()
        assert not PsutilChildProbe().is_alive(int((tmp_path / "child.pid").read_text()))
    finally:
        await harness.stop()


async def test_cancel_timeout_with_responsive_stdin_retires_the_generation(tmp_path: Path) -> None:
    harness = await start(
        tmp_path, cancel_seconds=0.1, extra_args=("--test-ignore-cancel", "--test-child")
    )
    try:
        await harness.session.deliver([HarnessInput.of("first", "hold")])
        tool = await harness.wait_for_type(ToolUse)
        report = await harness.session.interrupt(turn_id=tool.turn_id)
        assert report.cli_alive is False and report.settled is None
        assert harness.session.active_turn_id is None
        assert not PsutilChildProbe().is_alive(int((tmp_path / "child.pid").read_text()))
        await harness.wait_for_method("session/cancel")
        await harness.session.deliver([HarnessInput.of("next", "next")])
        reply = await harness.wait_for_type(TurnCompleted)
        assert reply.text == "OK" and reply.generation == 2
    finally:
        await harness.stop()


async def test_root_exit_with_inherited_stdout_does_not_strand_the_reader(tmp_path: Path) -> None:
    harness = await start(tmp_path, cancel_seconds=0.2, extra_args=("--test-child",))
    try:
        await harness.session.deliver([HarnessInput.of("first", "eof")])
        _ = await harness.wait_for_type(SessionFailed)
        await harness.session.deliver([HarnessInput.of("next", "next")])
        done = await harness.wait_for_type(TurnCompleted)
        assert done.text == "OK" and done.generation == 2
        assert not PsutilChildProbe().is_alive(int((tmp_path / "child.pid").read_text()))
    finally:
        await harness.stop()


async def test_close_wakes_the_first_delivery_waiting_on_reopen(tmp_path: Path) -> None:
    harness = await start(tmp_path, extra_args=("--test-stall-load",), cancel_seconds=0.1)
    try:
        await harness.session.deliver([HarnessInput.of("eof", "eof")])
        _ = await harness.wait_for_type(SessionFailed)
        sending = asyncio.create_task(harness.session.deliver([HarnessInput.of("reopen", "next")]))
        await harness.wait_for_method("session/load")
        assert not sending.done()
        await harness.stop()
        with pytest.raises(SessionClosedError, match="session is closed"):
            await asyncio.wait_for(sending, timeout=2)
        _ = await harness.wait_for_type(InputRejected, lambda e: e.key == "reopen")
    finally:
        await harness.stop()


async def test_single_prompt_usage_wins_over_unrelated_and_incomplete_rows(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.deliver([HarnessInput.of("metered", "noisy-usage")])
        done = await harness.wait_for_type(TurnCompleted)
        assert done.usage == Usage(40, 3, 0, 30) and done.steps == ()
    finally:
        await harness.stop()


def test_usage_handles_cumulative_steer_and_missing_cancel_usage() -> None:
    steps = (Usage(40, 3, 0, 30), Usage(65, 9, 0, 50))
    early = PromptUsage(10, 3, 30, 0, 2)
    cumulative = PromptUsage(25, 12, 80, 0, 7)
    complete = turn_usage((early, cumulative), steps, request_count=2, terminal_reported=True)
    assert complete.usage == Usage(105, 12, 0, 80) and not complete.uncertain
    for partial in (steps[:1], ()):
        incomplete = turn_usage(
            (early, cumulative), partial, request_count=2, terminal_reported=True
        )
        assert incomplete.usage == cumulative.billed() and incomplete.uncertain
    cancelled = turn_usage((early,), steps, request_count=2, terminal_reported=False)
    assert cancelled.usage == Usage(105, 12, 0, 80) and cancelled.uncertain
    single = turn_usage((cumulative,), steps[:1], request_count=1, terminal_reported=True)
    assert single.usage == cumulative.billed() and not single.uncertain


def test_planner_span_requires_own_inputs_and_final_row_without_background() -> None:
    rows: list[dict[str, object]] = [
        input_row("one"),
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "input_tokens": 40,
            "output_tokens": 3,
            "content": "FIRST",
        },
        input_row("two"),
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "input_tokens": 65,
            "output_tokens": 9,
            "content": "FINAL",
        },
    ]
    keys = ["one", "two"]
    assert planner_usage(rows, keys, "FINAL") == (Usage(40, 3), Usage(65, 9))
    assert planner_usage(rows[:-1], keys, "FINAL") == ()
    notice: dict[str, object] = {
        "type": "SYSTEM_MESSAGE",
        "content": "[Message] timestamp=2026-11-22T19:38:44Z sender=conv/task-12 priority=MESSAGE_PRIORITY_HIGH content=timer",
    }
    background = {**rows[-1], "content": "BACKGROUND", "input_tokens": 999}
    overlapping = [*rows[:2], notice, background, *rows[2:]]
    assert planner_usage(overlapping, keys, "FINAL") == (Usage(40, 3), Usage(65, 9))


def test_disjoint_steer_usage_survives_background_overlap_and_requires_first_planner() -> None:
    reports = (PromptUsage(2346, 89, 14735, 0, 36), PromptUsage(2317, 59, 15032, 0, 47))

    def planner(usage: PromptUsage, text: str) -> dict[str, object]:
        return {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "input_tokens": usage.input,
            "cache_read_tokens": usage.cached_read,
            "output_tokens": usage.output,
            "content": text,
        }

    first, final = planner(reports[0], "FIRST"), planner(reports[1], "FINAL")
    rows: list[dict[str, object]] = [
        input_row("one"),
        first,
        {
            "type": "SYSTEM_MESSAGE",
            "content": "[Message] timestamp=2026-11-22T19:38:44Z sender=conv/task-12 priority=MESSAGE_PRIORITY_HIGH content=timer",
        },
        {**final, "content": "TIMER", "input_tokens": 20_000},
        input_row("two"),
        final,
    ]
    steps = planner_usage(rows, ("one", "two"), "FINAL")
    bill = turn_usage(reports, steps, request_count=2, terminal_reported=True)
    assert bill.usage == Usage(34_430, 148, 0, 29_767) and not bill.uncertain
    billed = bill_prompt(rows, ("one", "two"), "FINAL", dict(enumerate(reports, 1)), 2)
    assert billed.calls == 2 and billed.usage == bill.usage and billed.steps == steps
    partial = planner_usage([rows[0], *rows[2:]], ("one", "two"), "FINAL")
    bill = turn_usage(reports, partial, request_count=2, terminal_reported=True)
    assert bill.usage == Usage(17_349, 59, 0, 15_032) and bill.uncertain


def test_turn_keeps_candidates_buffered_without_unique_ownership() -> None:
    key, answers = "one", ("BACKGROUND", "FOREGROUND")
    ticket = ActiveTurn(turn_id="turn", key=key, blocks=())
    turn = PromptTurn(ticket, 0)
    turn.register_request(1, key)
    turn.stop_reason = "end_turn"
    turn.reports[1] = PromptUsage(10, 3, 0, 0, 0)
    projection = OutputProjection(0, keys=[key])
    rows: list[dict[str, object]] = [
        input_row(key),
        {
            "type": "SYSTEM_MESSAGE",
            "content": "[Message] timestamp=2026-11-22T19:38:44Z sender=conv/task-1 priority=MESSAGE_PRIORITY_HIGH content=timer",
        },
    ]
    for answer in answers:
        rows.append(
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": answer,
                "input_tokens": 10,
                "output_tokens": 3,
            }
        )
        projection.pending.append(
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": answer},
            }
        )
    turn.prove_projection(projection, rows)
    assert list(projection.project(rows)) == []
    assert len(projection.pending) == len(answers)
    assert not turn.projection_ready(projection, rows)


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


def test_foreground_total_must_cover_text_on_both_sides_of_the_hub_notice() -> None:
    key = "one"
    turn = PromptTurn(ActiveTurn(turn_id="turn", key=key, blocks=()), 0)
    turn.register_request(1, key)
    turn.stop_reason = "end_turn"
    turn.reports[1] = PromptUsage(30, 6, 0, 0, 0)
    projection = OutputProjection(0, keys=[key])
    rows: list[dict[str, object]] = [
        input_row(key),
        _planner("FIRST", 10),
        {
            "type": "SYSTEM_MESSAGE",
            "content": "[Message] timestamp=2026-11-22T19:38:44Z sender=conv/task-1 priority=MESSAGE_PRIORITY_HIGH content=timer",
        },
        _planner("TRUE FINAL", 20),
    ]
    projection.pending.extend((_chunk("FIRST"), _chunk("TRUE FINAL")))
    turn.prove_projection(projection, rows)
    [first] = list(projection.project(rows))
    assert first.input_key == key and first.frame == _chunk("FIRST")
    assert turn.verified_steps is None
    assert not turn.projection_ready(projection, rows)
    projection.close_foreground([key], len(rows), accounted=False)
    assert list(projection.project(rows)) == []


def _native_notice(task: int) -> dict[str, object]:
    return {
        "type": "SYSTEM_MESSAGE",
        "content": (
            f"[Message] timestamp=2026-11-22T19:38:44Z sender=conv/task-{task} "
            "priority=MESSAGE_PRIORITY_HIGH content=timer"
        ),
    }


def test_partial_native_echo_survives_foreground_settlement(tmp_path: Path) -> None:
    key, prefix = "one", "  native  "
    turn = PromptTurn(ActiveTurn(turn_id="turn", key=key, blocks=()), 0)
    turn.register_request(1, key)
    turn.stop_reason = "end_turn"
    rows: list[dict[str, object]] = [
        input_row(key),
        _planner("Middle", 10),
        _native_notice(1),
        _planner("native reply", 20),
    ]
    transcript = TranscriptSnapshot(rows, tuple(range(len(rows))))
    children = SubagentReader(tmp_path)
    projection = OutputProjection(0, keys=[key])
    projection.pending.extend((_chunk(prefix), _chunk("Middle")))
    turn.prove_projection(projection, rows)
    [foreground] = projection.project(rows)
    assert foreground.input_key == key and foreground.frame == _chunk("Middle")
    [native] = projection.background_replies(transcript, "conv", children)
    assert native.notice.sender == "conv/task-1" and projection.has_undrained_native
    assert not list(turn.restore_verified_text(projection, TranscriptSnapshot(rows, ())))

    turn.close_projection(projection, rows)
    assert list(projection.pending) == [_chunk(prefix)]
    projection.pending.append(_chunk("reply "))
    [echo] = projection.project(rows, idle=True)

    assert echo.reply == "native reply" and echo.input_key is None
    assert not projection.has_undrained_native and not projection.pending
    assert not list(projection.background_replies(transcript, "conv", children))


def test_idle_native_echo_matches_identical_replies_once_each(tmp_path: Path) -> None:
    rows = [_native_notice(1), _planner("OK", 10), _native_notice(2), _planner("OK", 20)]
    transcript = TranscriptSnapshot(rows, tuple(range(len(rows))))
    children = SubagentReader(tmp_path)
    projection = OutputProjection(0)
    delivered = list(projection.background_replies(transcript, "conv", children))
    assert [reply.notice.sender for reply in delivered] == ["conv/task-1", "conv/task-2"]

    for index in (1, 2):
        projection.pending.append(_chunk("  OK  "))
        [echo] = projection.project(rows, idle=True)
        assert echo.notice == delivered[index - 1].notice
        assert projection.has_undrained_native == (index == 1)
    assert not projection.pending
    assert not list(projection.background_replies(transcript, "conv", children))


def test_repeated_text_consumes_earliest_row_for_the_same_owner() -> None:
    projection = OutputProjection(0, keys=["one"])
    rows: list[dict[str, object]] = [
        input_row("one"),
        _planner("SAME", 10),
        _planner("SAME", 20),
    ]
    for index in (1, 2):
        projection.pending.append(_chunk("SAME"))
        [projected] = projection.project(rows)
        assert projected.input_key == "one" and projected.frame == _chunk("SAME")
        assert projection.seen == {(row, "content", 0) for row in range(1, index + 1)}
        assert not projection.pending


@pytest.mark.parametrize("first_planner_visible", [True, False])
def test_terminal_cumulative_steer_usage_without_early_receipt(
    first_planner_visible: bool,
) -> None:
    turn = PromptTurn(ActiveTurn(turn_id="turn", key="one", blocks=()), 0)
    turn.register_request(5, "one")
    turn.register_request(6, "two")
    turn.stop_reason = "end_turn"
    assert PromptUsage.from_result({"stopReason": "end_turn"}.get("usage")) is None
    receipt = PromptUsage.from_result(
        {
            "inputTokens": 6576,
            "outputTokens": 4268,
            "cachedReadTokens": 19166,
            "cachedWriteTokens": 0,
            "thoughtTokens": 343,
            "totalTokens": 30010,
        }
    )
    assert receipt is not None
    turn.reports[6] = receipt
    first = {**_planner("BEGIN_ALPHA", 2277), "cache_read_tokens": 8500, "output_tokens": 4100}
    final = {
        **_planner("DONE_ALPHA and STEER_BRAVO", 4299),
        "cache_read_tokens": 10666,
        "output_tokens": 168,
    }
    rows: list[dict[str, object]] = [
        input_row("one"),
        *([first] if first_planner_visible else []),
        input_row("two"),
        {
            "type": "SYSTEM_MESSAGE",
            "content": "[Message] timestamp=2026-11-22T19:38:44Z sender=conv/task-1 priority=MESSAGE_PRIORITY_HIGH content=timer",
        },
        final,
        _planner("BACKGROUND", 99),
    ]
    projection = OutputProjection(0, keys=["one", "two"])
    projection.pending.extend(
        _chunk(text) for text in ("BEGIN_ALPHA", "DONE_ALPHA and STEER_BRAVO", "BACKGROUND")
    )
    if not first_planner_visible:
        turn.reports[6] = PromptUsage(4299, 168, 10666, 0, 0)
        turn.prove_projection(projection, rows)
        assert not turn.projection_ready(projection, rows)
        assert list(projection.project(rows)) == []
        return
    turn.prove_projection(projection, rows)
    assert turn.verified_steps is None
    assert not turn.projection_ready(projection, rows)
    events = list(projection.project(rows))
    assert [(event.input_key, event.frame) for event in events] == [("one", _chunk("BEGIN_ALPHA"))]


def test_cancel_boundary_keeps_an_existing_planner_out_of_the_timer_reply() -> None:
    projection = OutputProjection(0, keys=["one"])
    interrupted = _planner("LATE FOREGROUND", 10)
    rows: list[dict[str, object]] = [
        input_row("one"),
        {
            "type": "SYSTEM_MESSAGE",
            "content": "[Message] timestamp=2026-11-22T19:38:44Z sender=conv/task-1 priority=MESSAGE_PRIORITY_HIGH content=timer",
        },
        {**interrupted, "status": "RUNNING"},
    ]
    projection.close_foreground(["one"], len(rows), accounted=False, cancelled=True)
    rows[2] = interrupted
    rows.append(_planner("BACKGROUND", 99))
    projection.pending.extend((_chunk("LATE FOREGROUND"), _chunk("BACKGROUND")))
    [reply] = list(projection.project(rows))
    assert (
        reply.reply == "BACKGROUND"
        and reply.notice is not None
        and reply.notice.belongs_to("conv", None)
    )
    assert list(projection.pending) == [_chunk("LATE FOREGROUND")]


def test_command_completion_after_foreground_closes_keeps_native_ownership() -> None:
    key = "one"
    projection = OutputProjection(0, keys=[key])
    rows: list[dict[str, object]] = [
        input_row(key),
        {
            "step_index": 12,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "content": "Created At: 2026-11-22T19:38:44Z\nTool is running as a background task with task id: conv/task-12",
        },
    ]
    projection.close_foreground([key], len(rows), accounted=False)
    rows.extend(
        (
            {
                "type": "SYSTEM_MESSAGE",
                "content": '[Message] timestamp=2026-11-22T19:38:44Z sender=conv/task-12 priority=MESSAGE_PRIORITY_HIGH content=Task id "conv/task-12" finished with result:\nDone',
            },
            _planner("BACKGROUND", 99),
        )
    )
    projection.pending.append(_chunk("BACKGROUND"))
    [reply] = list(projection.project(rows))
    assert (
        reply.input_key is None
        and reply.notice is not None
        and reply.notice.belongs_to("conv", None)
    )


async def test_multimodal_prompt_delivers_all_media_blocks_and_binds_ledger(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, extra_args=("--test-multimodal",))
    image = ImageBlock("image/png", "YQ==")
    audio = AudioBlock("audio/wav", "Yg==")
    video = VideoBlock("video/mp4", "Yw==", uri="file:///ws/demo.mp4")
    pdf = FileBlock("application/pdf", "ZA==", uri="file:///ws/spec.pdf")
    try:
        await harness.session.deliver(
            [HarnessInput("multi", (TextBlock("inspect"), image, audio, video, pdf))]
        )
        in_context = await harness.wait_for_type(InputInContext, lambda e: e.key == "multi")
        done = await harness.wait_for_type(TurnCompleted)
        assert in_context.turn_id == done.turn_id
        [prompt] = harness.prompts()
        params = prompt["params"]
        assert is_object_dict(params)
        assert params["prompt"] == [
            {"type": "text", "text": "inspect"},
            {"type": "image", "mimeType": "image/png", "data": "YQ=="},
            {"type": "audio", "mimeType": "audio/wav", "data": "Yg=="},
            {
                "type": "resource",
                "resource": {
                    "uri": "file:///ws/demo.mp4",
                    "mimeType": "video/mp4",
                    "blob": "Yw==",
                },
            },
            {
                "type": "resource",
                "resource": {
                    "uri": "file:///ws/spec.pdf",
                    "mimeType": "application/pdf",
                    "blob": "ZA==",
                },
            },
        ]
        ledger = load_ledger(
            harness.home
            / ".gemini/antigravity-cli/brain/conv-acp/.system_generated/logs/meiva-inputs.jsonl"
        )
        assert [(s.key, s.text_sha256, s.image_count, s.media_count) for s in ledger.sent] == [
            ("multi", text_sha256("inspect"), 1, 4)
        ]
        assert ledger.bound == {0: "multi"}
    finally:
        await harness.stop()


@pytest.mark.parametrize(
    "block",
    [
        AudioBlock("audio/mpeg", "Yg=="),
        VideoBlock("video/webm", "Yw==", uri="file:///ws/clip.webm"),
        FileBlock("application/pdf", "ZA==", uri="file:///ws/doc.pdf"),
    ],
)
async def test_media_only_multimodal_prompt_reaches_in_context(
    tmp_path: Path, block: AudioBlock | VideoBlock | FileBlock
) -> None:
    harness = await start(tmp_path, extra_args=("--test-multimodal",))
    try:
        await harness.session.deliver([HarnessInput("media-only", (block,))])
        in_context = await harness.wait_for_type(InputInContext, lambda e: e.key == "media-only")
        done = await harness.wait_for_type(TurnCompleted)
        assert in_context.turn_id == done.turn_id
        ledger = load_ledger(
            harness.home
            / ".gemini/antigravity-cli/brain/conv-acp/.system_generated/logs/meiva-inputs.jsonl"
        )
        assert [(s.key, s.text_sha256, s.image_count, s.media_count) for s in ledger.sent] == [
            ("media-only", text_sha256(""), 0, 1)
        ]
        assert ledger.bound == {0: "media-only"}
    finally:
        await harness.stop()


async def test_legacy_server_falls_back_to_uri_note_for_unsupported_media(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    pdf = FileBlock("application/pdf", "ZA==", uri="file:///ws/spec.pdf")
    try:
        await harness.session.deliver([HarnessInput("fallback", (TextBlock("read"), pdf))])
        _ = await harness.wait_for_type(InputInContext, lambda e: e.key == "fallback")
        _ = await harness.wait_for_type(TurnCompleted)
        [prompt] = harness.prompts()
        params = prompt["params"]
        assert is_object_dict(params)
        assert params["prompt"] == [
            {"type": "text", "text": "read"},
            {
                "type": "text",
                "text": "[Unsupported file attachment omitted (application/pdf): file:///ws/spec.pdf]",
            },
        ]
    finally:
        await harness.stop()


@pytest.mark.parametrize("steer", [False, True])
async def test_an_input_the_cli_cannot_take_is_rejected_and_the_session_goes_on(
    tmp_path: Path, steer: bool
) -> None:
    harness = await start(tmp_path)
    session = harness.session
    refused = HarnessInput("refused", (FileBlock("application/pdf", "ZA=="),))
    try:
        pid = session.cli_pid
        if steer:
            await session.deliver([HarnessInput.of("first", "hold")])
            started = await harness.wait_for_type(TurnStarted)
            command = SteerCommand(refused, started.turn_id, session.generation)
            assert not await session.steer(command)
        await session.deliver([refused])
        rejected = await harness.wait_for_type(InputRejected, lambda e: e.key == "refused")
        assert "file-only prompt" in rejected.reason
        await session.deliver([HarnessInput.of("next", "steer" if steer else "next")])
        harness.release()
        done = await harness.wait_for_type(TurnCompleted)
        assert not done.is_error and session.cli_pid == pid
        assert not any(isinstance(event, SessionFailed) for event in harness.events)
    finally:
        await harness.stop()


async def test_embedded_context_only_server_sends_audio_as_resource(tmp_path: Path) -> None:
    caps = '--test-prompt-caps={"image":true,"audio":false,"embeddedContext":true}'
    harness = await start(tmp_path, extra_args=(caps,))
    try:
        await harness.session.deliver(
            [HarnessInput("aud", (AudioBlock("audio/wav", "Yg==", uri="file:///ws/a.wav"),))]
        )
        _ = await harness.wait_for_type(InputInContext, lambda e: e.key == "aud")
        _ = await harness.wait_for_type(TurnCompleted)
        [prompt] = harness.prompts()
        params = prompt["params"]
        assert is_object_dict(params)
        assert params["prompt"] == [
            {
                "type": "resource",
                "resource": {"uri": "file:///ws/a.wav", "mimeType": "audio/wav", "blob": "Yg=="},
            }
        ]
    finally:
        await harness.stop()
