from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from base.clock.tests.fakes import clock_over
from base.clock.tests.manual_timers import ManualTimers
from base.lm.harness.antigravity.config import AntigravityConfig
from base.lm.harness.antigravity.tests.support import Harness, start
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.events import AssistantText, ToolResult, ToolUse


def _trajectory(path: Path, kind: str | None = None, *, running: bool = False) -> None:
    steps = (
        [{"type": f"CORTEX_STEP_TYPE_{kind}", "status": "CORTEX_STEP_STATUS_RUNNING"}]
        if kind
        else []
    )
    _ = path.write_text(
        json.dumps(
            {
                "status": "CASCADE_RUN_STATUS_RUNNING" if running else "CASCADE_RUN_STATUS_IDLE",
                "trajectory": {"steps": steps},
                "numTotalSteps": len(steps),
            }
        )
    )


def _summary(
    parent: str, *, killed: bool = False, running: bool = False, modified: str = ""
) -> dict[str, object]:
    return {
        "status": "CASCADE_RUN_STATUS_RUNNING" if running else "CASCADE_RUN_STATUS_IDLE",
        "killed": killed,
        "lastModifiedTime": modified,
        "trajectoryMetadata": {"parentConversationId": parent},
    }


class _ProbeTimers(ManualTimers):
    async def asleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


async def _start_wait(tmp_path: Path) -> tuple[Harness, list[str], ManualTimers]:
    timers = _ProbeTimers()
    harness = await start(tmp_path, clock=clock_over(timers))
    try:
        await harness.session.deliver([HarnessInput.of("wait", "reactive")])
        reply = await harness.wait_for_type(AssistantText)
        return harness, [reply.turn_id], timers
    except BaseException:
        await harness.stop()
        raise


def _summaries(tmp_path: Path, summaries: object) -> None:
    _ = (tmp_path / "trajectories.json").write_text(json.dumps({"trajectorySummaries": summaries}))


def _live_child(tmp_path: Path) -> None:
    _summaries(tmp_path, {"child": _summary("conv-acp")})
    _trajectory(tmp_path / "trajectory.json")
    _trajectory(tmp_path / "trajectory-child.json", running=True)


async def test_foreground_idle_checks_only_the_live_parent(tmp_path: Path) -> None:
    _live_child(tmp_path)
    control = tmp_path / "rpc-control"
    control.mkdir()
    (control / "block-child").touch()
    harness, turns, _ = await _start_wait(tmp_path)
    try:
        session = harness.session
        assert await asyncio.wait_for(session.foreground_idle(turns), timeout=1)
        assert not (control / "seen-child").exists()
        assert not await session.foreground_idle(["another-turn"])
        _trajectory(tmp_path / "trajectory.json", "PLANNER_RESPONSE")
        assert not await session.foreground_idle(turns)
        _trajectory(tmp_path / "trajectory.json", running=True)
        assert not await session.foreground_idle(turns)
    finally:
        (control / "release-child").touch()
        await harness.stop()
    assert not await harness.session.foreground_idle(turns)


@pytest.mark.parametrize("activity", ["stdout", "schedule"])
async def test_parent_activity_refreshes_wait_within_the_same_prompt(
    tmp_path: Path, activity: str
) -> None:
    _live_child(tmp_path)
    harness, turns, _ = await _start_wait(tmp_path)
    session = harness.session
    try:
        assert await session.waiting_on_background(turns)
        _trajectory(tmp_path / "trajectory.json", running=True)
        if activity == "stdout":
            session._handle_update(
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Awake"},
                }
            )
        else:
            session._track_schedule(ToolUse(turns[0], "timer", "schedule", {"DurationSeconds": 5}))
        assert not await session.waiting_on_background(turns)
    finally:
        await harness.stop()


async def test_child_output_keeps_the_cached_wait_until_it_expires(tmp_path: Path) -> None:
    _live_child(tmp_path)
    harness, turns, clock = await _start_wait(tmp_path)
    try:
        assert await harness.session.waiting_on_background(turns)
        brain = harness.home / ".gemini/antigravity-cli/brain"
        parent = brain / "conv-acp/.system_generated"
        descriptors = parent / "subagents"
        descriptors.mkdir()
        _ = (descriptors / "child.json").write_text('{"conversationId":"child"}')
        rows: list[dict[str, object]] = [
            {
                "step_index": 9,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [{"name": "invoke_subagent", "args": {}}],
            },
            {
                "step_index": 10,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "content": 'Created the following subagent:\n{"conversationId":"child"}',
            },
        ]
        with (parent / "logs/transcript_full.jsonl").open("a") as transcript:
            _ = transcript.write("".join(json.dumps(row) + "\n" for row in rows))
        logs = brain / "child/.system_generated/logs"
        logs.mkdir(parents=True)
        _ = (logs / "transcript_full.jsonl").write_text(
            '{"step_index":1,"source":"MODEL","type":"PLANNER_RESPONSE",'
            '"status":"DONE","content":"Child update",'
            '"tool_calls":[{"name":"run_command","args":{}}]}\n'
        )
        _trajectory(tmp_path / "trajectory.json", running=True)
        _ = await harness.wait_for(
            lambda event: isinstance(event, ToolResult) and event.tool_use_id == "child"
        )
        assert "Child update" not in repr(harness.events)
        for _ in range(3):
            clock.advance(0.5)
            assert await harness.session.waiting_on_background(turns)
        clock.advance(0.5)
        assert not await harness.session.waiting_on_background(turns)
    finally:
        await harness.stop()


async def test_conditional_timer_uses_a_real_parent_notice_as_its_wakeup(tmp_path: Path) -> None:
    harness, turns, clock = await _start_wait(tmp_path)
    session = harness.session
    try:
        turn = session._prompt_turn
        assert turn is not None
        rows = session._transcript().rows
        session._observe_parent_activity(turn, rows)
        session._track_schedule(
            ToolUse(
                turns[0], "timer", "schedule", {"DurationSeconds": 120, "TimerCondition": "any"}
            )
        )
        session._track_schedule(
            ToolResult(
                turns[0],
                "timer",
                is_error=False,
                content="Tool is running as a background task with task id: conv-acp/task-10",
            )
        )
        floor = clock.monotonic() + 120
        assert session.silence_floor_monotonic(turns) == floor

        notice = {
            "status": "DONE",
            "content": (
                "[Message] timestamp=2026-11-29T17:00:00Z sender=conv-acp/task-10 "
                "priority=MESSAGE_PRIORITY_HIGH content=timer prompt"
            ),
        }
        rows.append({**notice, "type": "USER_INPUT"})
        session._observe_parent_activity(turn, rows)
        assert session.silence_floor_monotonic(turns) == floor

        rows.append({**notice, "type": "SYSTEM_MESSAGE"})
        session._observe_parent_activity(turn, rows)
        assert session.silence_floor_monotonic(turns) is None
    finally:
        await harness.stop()


@pytest.mark.parametrize("change", ["epoch", "interrupt", "stop"])
async def test_background_wait_discards_a_result_outdated_during_the_probe(
    tmp_path: Path, change: str
) -> None:
    _live_child(tmp_path)
    control = tmp_path / "rpc-control"
    control.mkdir()
    (control / "block-child").touch()
    harness, turns, _ = await _start_wait(tmp_path)
    try:
        session = harness.session
        transport, turn = session._transport, session._prompt_turn
        assert transport is not None and turn is not None
        probe = asyncio.create_task(session.waiting_on_background(turns))
        await harness.wait_for_marker("rpc-control/seen-child")
        if change == "epoch":
            transport.invalidate_background_wait()
        elif change == "interrupt":
            turn.ticket.interrupt_requested = True
        else:
            turn.stop_reason = "end_turn"
            turn.stop_deadline = float("inf")
        (control / "release-child").touch()
        assert not await probe
        if change == "epoch":
            assert transport._background_sample is None
            _trajectory(tmp_path / "trajectory.json", running=True)
            assert not await session.waiting_on_background(turns)
    finally:
        (control / "release-child").touch()
        await harness.stop()


@pytest.mark.parametrize(
    "kind", ["PLANNER_RESPONSE", "GENERIC"], ids=["planner", "background-task"]
)
async def test_live_grandchild_keeps_parent_waiting_until_work_ends(
    tmp_path: Path, kind: str
) -> None:
    harness, turns, clock = await _start_wait(tmp_path)
    try:
        parent = tmp_path / "trajectory.json"
        child = tmp_path / "trajectory-child.json"
        grandchild = tmp_path / "trajectory-grandchild.json"
        _trajectory(parent)
        _trajectory(child)
        _trajectory(grandchild, kind)
        _trajectory(tmp_path / "trajectory-unrelated.json", "GENERIC")
        live = {
            "child": _summary("conv-acp"),
            "grandchild": _summary("child"),
            "unrelated": _summary("another-conversation"),
        }
        _summaries(tmp_path, live)
        assert await harness.session.waiting_on_background(turns)

        _trajectory(parent, "PLANNER_RESPONSE")
        clock.advance(2)
        assert not await harness.session.waiting_on_background(turns)
        _trajectory(parent, running=True)
        clock.advance(2)
        assert not await harness.session.waiting_on_background(turns)
        _trajectory(parent)
        _trajectory(grandchild)
        clock.advance(2)
        assert not await harness.session.waiting_on_background(turns)

        _ = grandchild.write_text('{"status":"unknown"}')
        clock.advance(2)
        assert not await harness.session.waiting_on_background(turns)
        _trajectory(child, running=True)
        clock.advance(2)
        assert await harness.session.waiting_on_background(turns)

        _trajectory(child, "GENERIC")
        clock.advance(2)
        assert await harness.session.waiting_on_background(turns)
        _trajectory(grandchild, kind)
        _summaries(tmp_path, {**live, "child": _summary("conv-acp", killed=True)})
        clock.advance(2)
        assert not await harness.session.waiting_on_background(turns)
    finally:
        await harness.stop()


@pytest.mark.parametrize("live_planner", [False, True], ids=["running", "live-planner"])
async def test_parent_becoming_busy_during_child_probe_fails_confirmation(
    tmp_path: Path, live_planner: bool
) -> None:
    control = tmp_path / "rpc-control"
    control.mkdir()
    _trajectory(tmp_path / "trajectory.json")
    _trajectory(tmp_path / "trajectory-child.json", running=True)
    _trajectory(
        control / "parent-after-child",
        "PLANNER_RESPONSE" if live_planner else None,
        running=not live_planner,
    )
    _summaries(tmp_path, {"child": _summary("conv-acp")})
    harness, turns, _ = await _start_wait(tmp_path)
    try:
        assert not await harness.session.waiting_on_background(turns)
        assert (control / "seen-child").exists()
        assert not (control / "parent-after-child").exists()
    finally:
        await harness.stop()


async def test_cyclic_summaries_cannot_make_the_parent_or_unrelated_cascades_descendants(
    tmp_path: Path,
) -> None:
    _summaries(
        tmp_path,
        {
            "conv-acp": _summary("child", running=True),
            "child": _summary("conv-acp"),
            "self": _summary("self", running=True),
            "loop-a": _summary("loop-b", running=True),
            "loop-b": _summary("loop-a", running=True),
        },
    )
    control = tmp_path / "rpc-control"
    control.mkdir()
    for child in ("self", "loop-a", "loop-b"):
        _trajectory(tmp_path / f"trajectory-{child}.json", running=True)
    harness, turns, _ = await _start_wait(tmp_path)
    try:
        assert not await harness.session.waiting_on_background(turns)
        assert {file.name for file in control.iterdir()} == {"seen-conv-acp", "seen-child"}
    finally:
        await harness.stop()


async def test_fast_child_wins_and_confirmed_child_skips_historical_probes(tmp_path: Path) -> None:
    control = tmp_path / "rpc-control"
    control.mkdir()
    (control / "block-slow").touch()
    (control / "block-live").touch()
    _summaries(tmp_path, {"slow": _summary("conv-acp", running=True), "live": _summary("conv-acp")})
    _trajectory(tmp_path / "trajectory-live.json", "GENERIC")
    harness, turns, clock = await _start_wait(tmp_path)
    try:
        probe = asyncio.create_task(harness.session.waiting_on_background(turns))
        await harness.wait_for_marker("rpc-control/seen-slow")
        await harness.wait_for_marker("rpc-control/seen-live")
        (control / "release-live").touch()
        assert await asyncio.wait_for(probe, timeout=1)

        for file in control.glob("seen-*"):
            file.unlink()
        assert await harness.session.waiting_on_background(turns)
        assert not list(control.glob("seen-*"))

        clock.advance(2)
        _summaries(
            tmp_path, {"slow": _summary("conv-acp", running=True), "live": _summary("conv-acp")}
        )
        assert await harness.session.waiting_on_background(turns)
        assert {file.name for file in control.glob("seen-*")} == {"seen-conv-acp", "seen-live"}

        clock.advance(2)
        _summaries(tmp_path, {"live": _summary("conv-acp", killed=True)})
        (control / "seen-live").unlink()
        assert not await harness.session.waiting_on_background(turns)
        assert not (control / "seen-live").exists()
    finally:
        (control / "release-slow").touch()
        await harness.stop()


async def test_probe_prioritizes_running_and_caps_old_idle_children(tmp_path: Path) -> None:
    control = tmp_path / "rpc-control"
    control.mkdir()
    summaries = {
        f"idle-{i}": _summary("conv-acp", modified=f"2026-11-29T00:00:{i:02}Z") for i in range(12)
    }
    summaries.update({f"running-{i}": _summary("conv-acp", running=True) for i in range(10)})
    _summaries(tmp_path, summaries)
    _trajectory(tmp_path / "trajectory-idle-0.json", running=True)
    harness, turns, _ = await _start_wait(tmp_path)
    try:
        assert not await harness.session.waiting_on_background(turns)
        assert {file.name for file in control.glob("seen-*")} == {
            "seen-conv-acp",
            *(f"seen-running-{i}" for i in range(10)),
            *(f"seen-idle-{i}" for i in range(4, 12)),
        }
    finally:
        await harness.stop()


@pytest.mark.parametrize("malformed", [[], None, "bad"])
async def test_malformed_trajectory_summaries_do_not_prove_background_wait(
    tmp_path: Path, malformed: object
) -> None:
    _summaries(tmp_path, malformed)
    harness, turns, _ = await _start_wait(tmp_path)
    try:
        assert not await harness.session.waiting_on_background(turns)
    finally:
        await harness.stop()


async def test_cancelling_background_wait_propagates_during_child_probe(tmp_path: Path) -> None:
    control = tmp_path / "rpc-control"
    control.mkdir()
    (control / "block-child").touch()
    _summaries(tmp_path, {"child": _summary("conv-acp")})
    harness, turns, _ = await _start_wait(tmp_path)
    try:
        probe = asyncio.create_task(harness.session.waiting_on_background(turns))
        await harness.wait_for_marker("rpc-control/seen-child")
        _ = probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            _ = await probe
    finally:
        (control / "release-child").touch()
        await harness.stop()


@pytest.mark.parametrize(
    "field",
    [
        "descendant_rpc_concurrency",
        "max_idle_descendant_probes",
        "descendant_rpc_timeout_seconds",
        "background_wait_probe_interval_seconds",
    ],
)
@pytest.mark.parametrize("value", [True, False, 0, -1, float("inf"), float("nan")])
def test_background_probe_bounds_require_positive_numbers(
    tmp_path: Path, field: str, value: int | float
) -> None:
    with pytest.raises(ValueError, match=field):
        _ = AntigravityConfig(cwd=tmp_path, **{field: value})  # pyright: ignore[reportArgumentType]


async def test_child_rpc_timeout_makes_room_for_the_next_candidate(tmp_path: Path) -> None:
    control = tmp_path / "rpc-control"
    control.mkdir()
    slow = {f"slow-{i}": _summary("conv-acp", running=True) for i in range(4)}
    for child in slow:
        (control / f"block-{child}").touch()
    _summaries(tmp_path, {**slow, "live": _summary("conv-acp")})
    _trajectory(tmp_path / "trajectory-live.json", "GENERIC")
    harness, turns, _ = await _start_wait(tmp_path)
    try:
        async with asyncio.timeout(4):
            assert await harness.session.waiting_on_background(turns)
        assert {file.name for file in control.glob("seen-*")} == {
            "seen-conv-acp",
            "seen-live",
            *(f"seen-{child}" for child in slow),
        }
    finally:
        for child in slow:
            (control / f"release-{child}").touch()
        await harness.stop()
