from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.events import (
    AssistantText,
    HarnessCause,
    InputInContext,
    InputReceived,
    SessionClosed,
    SessionFailed,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
    UnsolicitedOutput,
    Usage,
)
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.manual_timers import ManualTimers
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.tests.support import Harness, release_timer, start
from base.lm.harness.antigravity.transcript.snapshot import transcript_path
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.process import PsutilChildProbe
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session import BackgroundKind


async def _next_prompt(harness: Harness, command: str = "next") -> TurnCompleted:
    await harness.session.deliver([HarnessInput.of("next", command)])
    done = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "OK")
    assert done.usage == Usage(40, 3, 0, 30)
    assert not harness.session.background_work().items
    assert not any(isinstance(e, SessionFailed) for e in harness.events)
    return done


async def _wait_for_retired_peer(harness: Harness, pid: int) -> None:
    probe = PsutilChildProbe()
    async with asyncio.timeout(5):
        while probe.is_alive(pid):
            await asyncio.sleep(0.005)
    assert harness.session.cli_pid is None
    assert not any(
        isinstance(e, SessionClosed | SessionFailed | TurnFaulted) for e in harness.events
    )


def _assert_reopened(
    harness: Harness, old_pid: int, done: TurnCompleted, *, fault: TurnFaulted | None = None
) -> None:
    assert harness.session.cli_pid is not None and harness.session.cli_pid != old_pid
    assert not PsutilChildProbe().is_alive(old_pid)
    assert done.generation == 2 and done.session_id == "conv-acp"
    [load] = [frame for frame in harness.frames() if frame.get("method") == "session/load"]
    params = load["params"]
    assert is_object_dict(params)
    assert params["sessionId"] == done.session_id
    assert not any(isinstance(e, SessionClosed | SessionFailed) for e in harness.events)
    assert [e for e in harness.events if isinstance(e, TurnFaulted)] == (
        [] if fault is None else [fault]
    )


async def _wait_for_keepalive_removal(harness: Harness) -> None:
    async with asyncio.timeout(3):
        while True:
            assert [e.error for e in harness.events if isinstance(e, SessionFailed)] == []
            if not harness.session.background_work().items:
                return
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("expires", [False, True])
async def test_native_echo_fence_waits_for_a_due_timer(tmp_path: Path, expires: bool) -> None:
    wall = ManualTimers()
    clock = Clock(ClockConfig("UTC", "UTC"), timers=SYSTEM_TIMERS, now=wall.now)
    harness = await start(tmp_path, clock=clock)
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        _ = await harness.wait_for_type(TurnCompleted)
        assert harness.session.background_work().items
        pid = harness.session.cli_pid
        await harness.session.deliver([HarnessInput.of("first", "unresolved-attribution")])
        _ = await harness.wait_for(
            lambda e: isinstance(e, TurnCompleted) and e.text == "" and e.usage_uncertain
        )
        harness.release("delay-native-frame")
        harness.release("release-native")
        _ = await harness.wait_for(
            lambda e: isinstance(e, TurnCompleted) and e.text == "LATE NATIVE REPLY"
        )
        [timer] = harness.session.background_work().items
        assert timer.scheduled_at is not None
        wall.advance(timer.scheduled_at - wall.now().timestamp() + 0.1)
        assert harness.session._background.reply_deadline() is not None
        started = asyncio.Event()

        async def send() -> TurnCompleted:
            started.set()
            return await _next_prompt(harness)

        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            delivery = tasks.create_task(send())
            _ = await started.wait()
            assert not delivery.done() and len(harness.prompts()) == 2
            assert harness.session.cli_pid == pid and harness.session.background_work().items
            if expires:
                # The peer sends no timer frames. The transcript watcher expires the wait.
                wall.advance(31)
            else:
                _ = await release_timer(harness)
                harness.release()
                native = await harness.wait_for_type(
                    TurnCompleted, lambda e: e.text == "BACKGROUND"
                )
                assert native.generation == 1
        assert pid is not None
        _assert_reopened(harness, pid, delivery.result())
    finally:
        await harness.stop()


async def test_timer_expiry_reopens_the_cli_and_keeps_the_reload_projection(tmp_path: Path) -> None:
    wall = ManualTimers()
    clock = Clock(ClockConfig("UTC", "UTC"), timers=SYSTEM_TIMERS, now=wall.now)
    harness = await start(
        tmp_path, clock=clock, reply_seconds=0.2, extra_args=("--test-two-timers",)
    )
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        await harness.wait_for_type(TurnCompleted)
        assert len(harness.session.background_work().items) == 2
        await harness.session.deliver([HarnessInput.of("first", "unresolved-attribution")])
        await harness.wait_for(
            lambda e: isinstance(e, TurnCompleted) and e.text == "" and e.usage_uncertain
        )
        harness.release("delay-native-frame")
        harness.release("release-native")
        await harness.wait_for(
            lambda e: isinstance(e, TurnCompleted) and e.text == "LATE NATIVE REPLY"
        )
        pid, generation = harness.session.cli_pid, harness.session.generation
        wall.advance(6)
        await harness.session.deliver([HarnessInput.of("second", "resumed")])
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.generation > generation)
        assert harness.session.cli_pid != pid
        assert done.text == "MEIVA_DISPLAY_TO_USER\nFresh reply"
    finally:
        await harness.stop()


async def test_unverified_background_tail_cannot_hold_foreground_completion(tmp_path: Path) -> None:
    harness = await start(
        tmp_path,
        extra_args=("--test-missing-background-planner", "--test-receipt=overlap-first:first"),
        reply_seconds=2,
    )
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        timer = await harness.wait_for_type(TurnCompleted)
        await harness.session.deliver([HarnessInput.of("first", "overlap-first")])
        await harness.wait_for_type(InputReceived, lambda e: e.key == "first")
        await release_timer(harness)
        harness.release("release-foreground")
        await harness.wait_for_type(InputInContext, lambda e: e.key == "first")
        await harness.wait_for_type(AssistantText, lambda e: e.text == "FOREGROUND")
        harness.release()
        await harness.wait_for_marker("background-sent")
        harness.release("release-front-result")
        done = await harness.wait_for_type(
            TurnCompleted,
            lambda e: e.turn_id != timer.turn_id and e.text != "BACKGROUND",
        )
        assert done.text == "FOREGROUND"
        assert harness.session.background_work().items
        pid = harness.session.cli_pid
        assert pid is not None
        reopened = await _next_prompt(harness)
        _assert_reopened(harness, pid, reopened)
        assert (
            sum(isinstance(e, TurnCompleted) and e.turn_id == done.turn_id for e in harness.events)
            == 1
        )
        assert not any(isinstance(e, UnsolicitedOutput) for e in harness.events)
    finally:
        await harness.stop()


def _has_in_context(events: Sequence[object], key: str) -> bool:
    return any(isinstance(e, InputInContext) and e.key == key for e in events)


async def _finish_steered_foreground(harness: Harness, turn_id: str, pid: int) -> None:
    assert not harness.session.background_work().items
    assert harness.session.active_turn_id == turn_id
    assert harness.session.cli_pid == pid
    assert not _has_in_context(harness.events, "steer")
    harness.release("release-steer")
    _ = await harness.wait_for_type(InputInContext, lambda e: e.key == "steer")
    done = await harness.wait_for_type(TurnCompleted, lambda e: e.turn_id == turn_id)
    assert done.text == "ORIGINAL_DONE\nSTEER_DONE" and done.generation == 1
    await _wait_for_retired_peer(harness, pid)
    _assert_reopened(harness, pid, await _next_prompt(harness))


@pytest.mark.parametrize("completed_timer", [False, True])
async def test_expired_detached_timer_leaves_steered_foreground_alive(
    tmp_path: Path, completed_timer: bool
) -> None:
    wall = ManualTimers()
    clock = Clock(ClockConfig("UTC", "UTC"), timers=SYSTEM_TIMERS, now=wall.now)
    registry = FileSessionRegistry(tmp_path / "registry")
    harness = await start(
        tmp_path,
        extra_args=(
            "--test-overlap",
            "--test-four-minute-timer",
            "--test-early-command-result",
            "--test-receipt=steer:steer",
        ),
        clock=clock,
        registry=registry,
    )
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        await harness.wait_for_type(TurnCompleted)
        assert harness.session.background_work().items
        pid = harness.session.cli_pid
        assert pid is not None
        wall.advance(198)
        await harness.session.deliver([HarnessInput.of("first", "hold")])
        tool = await harness.wait_for_type(ToolUse, lambda e: e.tool_use_id == "tool-1")
        wall.advance(13)
        await harness.session.deliver([HarnessInput.of("steer", "steer")])
        await harness.wait_for_type(InputReceived, lambda e: e.key == "steer")
        wall.advance(6)
        expected_result = ToolResult(tool.turn_id, "tool-1", False, "WORK_DONE", block=tool.block)
        await harness.wait_for(lambda e: e == expected_result)
        if completed_timer:
            await release_timer(harness)

        wall.advance(31 if completed_timer else 54)
        await _wait_for_keepalive_removal(harness)
        await _finish_steered_foreground(harness, tool.turn_id, pid)
    finally:
        await harness.stop()


@pytest.mark.parametrize("early_hub", [False, True])
async def test_idle_expiry_recycles_before_dispatch_and_fences_the_old_timer(
    tmp_path: Path, early_hub: bool
) -> None:
    args = ("--test-overlap", "--test-early-hub") if early_hub else ("--test-overlap",)
    harness = await start(
        tmp_path,
        extra_args=(*args, "--test-receipt=hold:first", "--test-receipt=steer:steer"),
        reply_seconds=0.25,
    )
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        await harness.wait_for_type(TurnCompleted)
        pid = harness.session.cli_pid
        assert pid is not None
        await release_timer(harness)
        await harness.session.deliver([HarnessInput.of("first", "hold")])
        tool = await harness.wait_for_type(ToolUse, lambda e: e.tool_use_id == "tool-1")
        assert not PsutilChildProbe().is_alive(pid)
        harness.release()
        await harness.session.deliver([HarnessInput.of("steer", "steer")])
        harness.release("release-steer")
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.turn_id == tool.turn_id)
        assert done.text == "ORIGINAL_DONE\nSTEER_DONE"
        _assert_reopened(harness, pid, done)
        assert not (tmp_path / "background-sent").exists()
    finally:
        await harness.stop()


async def test_overlapping_live_timer_notice_settles_foreground_uncertain(
    tmp_path: Path,
) -> None:
    harness = await start(
        tmp_path, extra_args=("--test-overlap", "--test-early-hub", "--test-timer-before-steer")
    )
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        await harness.wait_for_type(TurnCompleted)
        await harness.session.deliver([HarnessInput.of("first", "hold")])
        tool = await harness.wait_for_type(ToolUse, lambda e: e.tool_use_id == "tool-1")
        await release_timer(harness)
        await harness.session.deliver([HarnessInput.of("steer", "steer")])
        harness.release("release-steer")
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.turn_id == tool.turn_id)
        assert done.text == "" and done.usage_uncertain
        assert not any(
            isinstance(e, TurnStarted) and e.origin is TurnOrigin.HARNESS for e in harness.events
        )
    finally:
        await harness.stop()


@pytest.mark.parametrize(
    ("case", "expected_text"),
    [
        ("fresh-one", "ACTUAL_FRESH"),
        ("fresh-tool", "ACTUAL_FRESH"),
        ("fresh-record-only", "ACTUAL_FRESH"),
        ("fresh-textless", ""),
    ],
)
async def test_resumed_prompt_without_usage_ignores_timer_replay(
    tmp_path: Path, case: str, expected_text: str
) -> None:
    stop_reason = "max_tokens"
    args = ("--test-early-hub", "--test-timer-replay-on-load")
    harness = await start(tmp_path, extra_args=args, reply_seconds=0.25)
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        timer = await harness.wait_for_type(TurnCompleted)
        pid = harness.session.cli_pid
        assert pid is not None
        await release_timer(harness)
        await _wait_for_retired_peer(harness, pid)
        await harness.session.deliver([HarnessInput.of("fresh", f"{case}:{stop_reason}")])
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.turn_id != timer.turn_id)
        _assert_reopened(harness, pid, done)
        assert done.text == expected_text and done.stop_reason == stop_reason
        assert [
            (e.text, e.record_only)
            for e in harness.events
            if isinstance(e, AssistantText) and e.turn_id == done.turn_id
        ] == ([(expected_text, case == "fresh-record-only")] if expected_text else [])
        assert not any(
            isinstance(e, ToolUse) and e.tool_use_id == "old-timer-command" for e in harness.events
        )
        assert not any(
            isinstance(e, TurnStarted) and e.origin is TurnOrigin.HARNESS for e in harness.events
        )
    finally:
        await harness.stop()


async def test_pending_timer_allows_two_steered_terminals_with_separate_receipts(
    tmp_path: Path,
) -> None:
    harness = await start(
        tmp_path,
        extra_args=(
            "--test-overlap",
            "--test-early-hub",
            "--test-timer-before-steer",
            "--test-terminal-before-steer",
        ),
    )
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        await harness.wait_for_type(TurnCompleted)
        await harness.session.deliver([HarnessInput.of("first", "hold")])
        first = await harness.wait_for_type(AssistantText, lambda e: e.text == "FIRST_DONE")
        await release_timer(harness)
        await harness.session.deliver([HarnessInput.of("steer", "steer")])
        harness.release("release-steer")
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.turn_id == first.turn_id)
        assert done.text == "FIRST_DONE\nSTEER_DONE"
        assert done.usage == Usage(95, 7, 0, 60) and not done.usage_uncertain
        assert not any(
            isinstance(e, TurnStarted) and e.origin is TurnOrigin.HARNESS for e in harness.events
        )
        assert harness.session.background_work().items
    finally:
        await harness.stop()


async def test_prompt_rpc_fault_recycles_the_peer_after_timer_expiry(tmp_path: Path) -> None:
    wall = ManualTimers()
    clock = Clock(ClockConfig("UTC", "UTC"), timers=SYSTEM_TIMERS, now=wall.now)
    registry = FileSessionRegistry(tmp_path / "registry")
    harness = await start(
        tmp_path, clock=clock, registry=registry, extra_args=("--test-fault-held-prompt",)
    )
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        await harness.wait_for_type(TurnCompleted)
        old_pid = harness.session.cli_pid
        assert old_pid is not None
        await harness.session.deliver([HarnessInput.of("first", "hold")])
        tool = await harness.wait_for_type(ToolUse, lambda e: e.tool_use_id == "tool-1")
        wall.advance(36)
        await _wait_for_keepalive_removal(harness)
        assert harness.session.cli_pid == old_pid
        harness.release("release-fault")
        fault = await harness.wait_for_type(TurnFaulted)
        assert fault.turn_id == tool.turn_id and "provider fault" in fault.error
        _assert_reopened(harness, old_pid, await _next_prompt(harness), fault=fault)
    finally:
        await harness.stop()


async def test_held_schedule_detaches_to_schedule_and_projects_natural_wakeup(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, extra_args=("--test-hold-schedule-prompt",))
    try:
        await harness.session.deliver([HarnessInput.of("k1", "held-arm")])
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "armed")
        assert harness.session.active_turn_id is None
        assert done.usage == Usage(200, 15, 0, 80)
        assert not done.usage_uncertain
        pid = harness.session.cli_pid
        assert pid is not None and PsutilChildProbe().is_alive(pid)
        [item] = harness.session.background_work().items
        assert item.kind is BackgroundKind.SCHEDULE
        assert item.item_id == "conv-acp/task-2"
        assert not any(frame.get("method") == "session/cancel" for frame in harness.frames())

        harness.release("fire-held-timer")
        wake = await harness.wait_for_type(
            TurnStarted,
            lambda e: e.origin is TurnOrigin.HARNESS and e.cause is HarnessCause.SCHEDULED_WAKE,
        )
        wake_done = await harness.wait_for_type(TurnCompleted, lambda e: e.turn_id == wake.turn_id)
        assert wake_done.text == "woken"
        assert wake_done.usage == Usage(101, 6, 0, 90)
        assert not harness.session.background_work().items
        assert harness.session.active_turn_id is None
        assert harness.session.cli_pid == pid
    finally:
        await harness.stop()


async def test_followup_prompt_while_held_schedule_armed_preserves_timer_and_detaches(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, extra_args=("--test-hold-schedule-prompt",))
    try:
        await harness.session.deliver([HarnessInput.of("k1", "held-arm")])
        await harness.wait_for_type(TurnCompleted, lambda e: e.text == "armed")
        pid = harness.session.cli_pid
        assert pid is not None
        assert [i.item_id for i in harness.session.background_work().items] == ["conv-acp/task-2"]

        await harness.session.deliver([HarnessInput.of("k2", "held-followup")])
        turn2 = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "hello-while-armed")
        assert harness.session.active_turn_id is None
        assert turn2.usage == Usage(120, 7, 0, 90)
        assert not turn2.usage_uncertain
        assert harness.session.cli_pid == pid
        assert [i.kind for i in harness.session.background_work().items] == [
            BackgroundKind.SCHEDULE
        ]
        assert not any(frame.get("method") == "session/cancel" for frame in harness.frames())

        harness.release("fire-held-timer")
        wake = await harness.wait_for_type(
            TurnStarted,
            lambda e: e.origin is TurnOrigin.HARNESS and e.cause is HarnessCause.SCHEDULED_WAKE,
        )
        wake_done = await harness.wait_for_type(TurnCompleted, lambda e: e.turn_id == wake.turn_id)
        assert wake_done.text == "woken"
        assert not harness.session.background_work().items
        assert harness.session.active_turn_id is None
    finally:
        await harness.stop()


async def test_manage_task_kill_clears_detached_held_schedule_immediately(tmp_path: Path) -> None:
    harness = await start(tmp_path, extra_args=("--test-hold-schedule-prompt",))
    try:
        await harness.session.deliver([HarnessInput.of("k1", "held-arm-long")])
        await harness.wait_for_type(TurnCompleted, lambda e: e.text == "armed")
        assert [i.item_id for i in harness.session.background_work().items] == ["conv-acp/task-2"]

        await harness.session.deliver([HarnessInput.of("k2", "held-kill")])
        killed = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "killed")
        assert killed.usage == Usage(192, 12, 0, 165)
        assert not harness.session.background_work().items
        assert harness.session.active_turn_id is None
        assert not any(isinstance(e, SessionFailed) for e in harness.events)
    finally:
        await harness.stop()


async def test_foreground_tool_beside_held_schedule_never_detaches_early(tmp_path: Path) -> None:
    harness = await start(tmp_path, extra_args=("--test-hold-schedule-prompt",))
    try:
        await harness.session.deliver([HarnessInput.of("k1", "held-arm-slow-tool")])
        await harness.wait_for_marker("held-slow-running")
        await harness.wait_for_type(ToolUse, lambda e: e.tool_use_id == "fg-cmd")
        await asyncio.sleep(1.2)
        assert harness.session.active_turn_id is not None
        assert not any(isinstance(e, TurnCompleted) for e in harness.events)

        harness.release("finish-slow-cmd")
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "armed")
        assert done.text == "armed"
        assert harness.session.active_turn_id is None
        assert [i.kind for i in harness.session.background_work().items] == [
            BackgroundKind.SCHEDULE
        ]
    finally:
        await harness.stop()


async def test_cancel_during_followup_clears_held_schedule_without_stale_work(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, extra_args=("--test-hold-schedule-prompt",))
    try:
        await harness.session.deliver([HarnessInput.of("k1", "held-arm-long")])
        await harness.wait_for_type(TurnCompleted, lambda e: e.text == "armed")
        assert [i.item_id for i in harness.session.background_work().items] == ["conv-acp/task-2"]

        await harness.session.deliver([HarnessInput.of("k2", "held-slow")])
        await harness.wait_for_marker("held-followup-running")
        fg = await harness.wait_for_type(ToolUse, lambda e: e.tool_use_id == "fg-cmd-2")
        await asyncio.sleep(1.0)
        assert harness.session.active_turn_id == fg.turn_id

        report = await harness.session.interrupt(turn_id=fg.turn_id)
        assert report.settled
        await harness.wait_for_type(TurnCompleted, lambda e: e.interrupted)
        assert not harness.session.background_work().items
        assert harness.session.active_turn_id is None
    finally:
        await harness.stop()


async def test_held_schedule_detaches_when_transcript_skips_internal_step_index(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, extra_args=("--test-hold-schedule-prompt",))
    try:
        await harness.session.deliver([HarnessInput.of("k1", "held-arm-gap")])
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "armed")
        rows = harness.session.transcript().rows
        # Transcript omitted internal step 3, so len(rows) == 4 while max step_index == 4 (5 steps).
        assert len(rows) == 4
        assert rows[-1].get("step_index") == 4
        assert harness.session.active_turn_id is None
        assert done.usage == Usage(200, 15, 0, 80)
        assert not done.usage_uncertain
        [item] = harness.session.background_work().items
        assert item.kind is BackgroundKind.SCHEDULE
        assert item.item_id == "conv-acp/task-2"

        harness.release("fire-held-timer")
        wake = await harness.wait_for_type(
            TurnStarted,
            lambda e: e.origin is TurnOrigin.HARNESS and e.cause is HarnessCause.SCHEDULED_WAKE,
        )
        wake_done = await harness.wait_for_type(TurnCompleted, lambda e: e.turn_id == wake.turn_id)
        assert wake_done.text == "woken"
        assert not harness.session.background_work().items
    finally:
        await harness.stop()


def _append_transcript(path: Path, *rows: Mapping[str, object]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            _ = handle.write(json.dumps(row) + "\n")


def _wakeup_step_rows(
    base: int,
) -> tuple[dict[str, object], dict[str, object], dict[str, object], dict[str, object]]:
    notice: dict[str, object] = {
        "step_index": base,
        "type": "SYSTEM_MESSAGE",
        "source": "SYSTEM",
        "status": "DONE",
        "content": (
            "[Message] timestamp=2026-12-26T19:38:27Z sender=conv-acp/task-1 "
            "priority=MESSAGE_PRIORITY_HIGH content=timer prompt"
        ),
    }
    cmd_call: dict[str, object] = {
        "step_index": base + 1,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "input_tokens": 10,
        "cache_read_tokens": 0,
        "output_tokens": 5,
        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls"}}],
    }
    cmd_running: dict[str, object] = {
        "step_index": base + 2,
        "type": "GENERIC",
        "source": "MODEL",
        "status": "RUNNING",
    }
    planner_gen: dict[str, object] = {
        "step_index": base + 5,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "GENERATING",
        "tool_calls": [],
    }
    return notice, cmd_call, cmd_running, planner_gen


async def _drive_active_wakeup_past_initial_deadline(
    harness: Harness, wall: ManualTimers
) -> tuple[Path, int, float, dict[str, object]]:
    session = harness.session
    t0 = wall.now().timestamp()
    await session.deliver([HarnessInput.of("timer", "background")])
    _ = await harness.wait_for_type(TurnCompleted)
    pid = session.cli_pid
    assert pid is not None
    assert session.session_id is not None
    record = transcript_path(session.session_id, home=harness.home)
    assert record is not None
    base = len(session.transcript().rows)
    notice, cmd_call, cmd_running, planner_gen = _wakeup_step_rows(base)

    # Timer becomes due at t0 + 5 (initial deadline t0 + 35).
    wall.advance(5)
    _append_transcript(record, notice, cmd_call, cmd_running)
    session._observe_idle_transcript(session.transcript())
    session._watch_output()

    # Step 1 finishes and step 2 runs at t0 + 15 -> deadline moves to t0 + 45.
    wall.advance(10)
    cmd_done: dict[str, object] = {**cmd_running, "status": "DONE"}
    read_call: dict[str, object] = {
        "step_index": base + 3,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "input_tokens": 12,
        "cache_read_tokens": 0,
        "output_tokens": 4,
        "tool_calls": [{"name": "read_file", "args": {"Path": "notes.md"}}],
    }
    read_running: dict[str, object] = {
        "step_index": base + 4,
        "type": "GENERIC",
        "source": "MODEL",
        "status": "RUNNING",
    }
    _ = record.write_text(
        record.read_text(encoding="utf-8").replace(json.dumps(cmd_running), json.dumps(cmd_done)),
        encoding="utf-8",
    )
    _append_transcript(record, read_call, read_running)
    session._observe_idle_transcript(session.transcript())
    session._watch_output()

    # Step 2 finishes and step 3 begins generating at t0 + 30 -> deadline moves to t0 + 60.
    wall.advance(15)
    read_done: dict[str, object] = {**read_running, "status": "DONE"}
    _ = record.write_text(
        record.read_text(encoding="utf-8").replace(json.dumps(read_running), json.dumps(read_done)),
        encoding="utf-8",
    )
    _append_transcript(record, planner_gen)
    session._observe_idle_transcript(session.transcript())
    session._watch_output()

    # Past original due + 30s (t0 + 36 > t0 + 35), peer stays alive with extended deadline t0 + 60.
    wall.advance(6)
    session._observe_idle_transcript(session.transcript())
    session._watch_output()
    assert session.cli_pid == pid
    assert PsutilChildProbe().is_alive(pid)
    assert session.background_work().items
    assert session._background.reply_deadline() == t0 + 60
    assert not any(isinstance(e, SessionFailed) for e in harness.events)
    return record, pid, t0, planner_gen


@pytest.mark.parametrize("expires_after_silence", [False, True])
async def test_active_multi_step_timer_wakeup_keepalive_and_silence_expiry(
    tmp_path: Path, expires_after_silence: bool
) -> None:
    wall = ManualTimers()
    clock = Clock(ClockConfig("UTC", "UTC"), timers=SYSTEM_TIMERS, now=wall.now)
    harness = await start(tmp_path, clock=clock, reply_seconds=30.0)
    try:
        record, pid, t0, planner_gen = await _drive_active_wakeup_past_initial_deadline(
            harness, wall
        )
        session = harness.session
        if expires_after_silence:
            wall.advance(23)
            session._observe_idle_transcript(session.transcript())
            session._watch_output()
            assert session.cli_pid == pid and session.background_work().items

            wall.advance(1)
            assert wall.now().timestamp() == t0 + 60
            session._observe_idle_transcript(session.transcript())
            session._watch_output()
            await _wait_for_retired_peer(harness, pid)
            assert not session.background_work().items
            return

        wall.advance(8)
        planner_done: dict[str, object] = {
            **planner_gen,
            "status": "DONE",
            "input_tokens": 15,
            "cache_read_tokens": 0,
            "output_tokens": 6,
            "content": "DONE AFTER TOOLS",
        }
        _ = record.write_text(
            record.read_text(encoding="utf-8").replace(
                json.dumps(planner_gen), json.dumps(planner_done)
            ),
            encoding="utf-8",
        )
        session._observe_idle_transcript(session.transcript())
        session._watch_output()
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "DONE AFTER TOOLS")
        assert done.generation == 1
        assert session.cli_pid == pid
        assert PsutilChildProbe().is_alive(pid)
        assert not session.background_work().items
        assert not any(isinstance(e, SessionFailed) for e in harness.events)
    finally:
        await harness.stop()


async def test_idle_acp_frames_extend_due_timer_deadline_until_silence(tmp_path: Path) -> None:
    wall = ManualTimers()
    clock = Clock(ClockConfig("UTC", "UTC"), timers=SYSTEM_TIMERS, now=wall.now)
    harness = await start(tmp_path, clock=clock, reply_seconds=30.0)
    try:
        session = harness.session
        t0 = wall.now().timestamp()
        await session.deliver([HarnessInput.of("timer", "background")])
        _ = await harness.wait_for_type(TurnCompleted)
        pid = session.cli_pid
        assert pid is not None

        wall.advance(20)
        session._handle_update(
            {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "think"}}
        )
        assert session._background.reply_deadline() == t0 + 50

        wall.advance(16)
        session._watch_output()
        assert session.cli_pid == pid and PsutilChildProbe().is_alive(pid)

        wall.advance(4)
        session._handle_update({"sessionUpdate": "usage_update", "used": 20, "size": 1000})
        assert session._background.reply_deadline() == t0 + 70

        wall.advance(29)
        session._watch_output()
        assert session.cli_pid == pid and session.background_work().items

        wall.advance(1)
        session._watch_output()
        await _wait_for_retired_peer(harness, pid)
        assert not session.background_work().items
    finally:
        await harness.stop()


async def test_frameless_idle_transcript_progress_refreshes_deadline_before_tick(
    tmp_path: Path,
) -> None:
    wall = ManualTimers()
    clock = Clock(ClockConfig("UTC", "UTC"), timers=SYSTEM_TIMERS, now=wall.now)
    harness = await start(tmp_path, clock=clock, reply_seconds=30.0)
    try:
        session = harness.session
        t0 = wall.now().timestamp()
        await session.deliver([HarnessInput.of("init", "next")])
        _ = await harness.wait_for_type(TurnCompleted)
        pid = session.cli_pid
        assert pid is not None
        session._replay_idle()
        assert session._projection is None

        assert session._background.observe_launched_schedule(
            "conv-acp/task-99", {"DurationSeconds": 5, "Prompt": "frameless"}, detached=True
        )
        assert session.session_id is not None
        record = transcript_path(session.session_id, home=harness.home)
        assert record is not None
        base = len(session.transcript().rows)

        # Simulate a 0.2s poll delay past initial due + 30s where a row landed on disk.
        wall.advance(35.2)
        _append_transcript(
            record,
            {
                "step_index": base,
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM",
                "status": "DONE",
                "content": (
                    "[Message] timestamp=2026-12-26T19:38:57Z sender=conv-acp/task-99 "
                    "priority=MESSAGE_PRIORITY_HIGH content=frameless"
                ),
            },
        )
        session._observe_idle_transcript(session.transcript())
        session._watch_output()
        assert session.cli_pid == pid
        assert PsutilChildProbe().is_alive(pid)
        assert session._background.reply_deadline() == pytest.approx(t0 + 65.2)
        assert [item.item_id for item in session.background_work().items] == ["conv-acp/task-99"]
    finally:
        await harness.stop()
