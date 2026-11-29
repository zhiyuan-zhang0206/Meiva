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
from base.lm.harness.events import AssistantText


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
