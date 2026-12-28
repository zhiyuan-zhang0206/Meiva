"""Who controls the desktop during and after a `batch`, and what takes that control away."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import UUID

import pytest

from base.api_contracts.host.desktop_mcp import DesktopPeerReply
from base.host.boundary.json_values import is_object_dict
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.host.permissions_helper.client import PermissionsHelperError, UserAbortError

from ..batch import TIME_UP
from ..protocol import Response
from .slices import AuditLog
from .slices import audit_log as audit_log
from .test_computer_batch import (
    MAIL,
    ONE,
    PRESS,
    RETURN,
    Desk,
    Peer,
    actions,
    blocks,
    clicking,
    decoded,
    failure,
    report,
    typing,
    waiting,
)

TWO = agent_uuid(2)
_NOTES_PID = 51
_PRESS_ARGS: dict[str, object] = {"id": "e2", "action": "press"}
_RELEASED = "ComputerUseError: control released during the action"


class Fleet(Peer):
    """Knows the agents by their number: ONE is #1 and TWO is #2."""

    def __init__(self) -> None:
        super().__init__(DesktopPeerReply(ok=True, result={}))

    async def lookup_caller(self, agent_id: UUID) -> tuple[int | None, str | None]:
        return {ONE: 1, TWO: 2}[agent_id], None


@pytest.fixture
def desk() -> Desk:
    return Desk(Fleet())


@asynccontextmanager
async def paused(
    desk: Desk, *steps: object, snapshot: dict[str, object] | None = None
) -> AsyncGenerator[asyncio.Task[Response]]:
    """Agent ONE's batch, held at its first wait until the block ends."""
    desk.timers.gate.clear()
    running = asyncio.create_task(desk.batch(*steps, snapshot=snapshot))
    try:
        _ = await asyncio.wait_for(desk.timers.sleeping.wait(), 5)
        yield running
    finally:
        desk.timers.gate.set()
        _ = await running


# ── the lease ───────────────────────────────────────────────────────────────


async def test_an_app_batch_shares_the_desktop_with_other_apps_only(desk: Desk) -> None:
    await desk.tree(who=TWO)
    await desk.tree()
    async with paused(desk, PRESS, waiting(5), PRESS) as running:
        assert desk.leases() == [(ONE, 4242)]
        refused = failure(await desk.call("ax_act", _PRESS_ARGS, TWO))
        assert refused.startswith("screen busy on host here: app Mail (pid=4242) held by")
        assert "screen busy" in failure(await desk.call("click", {"x": 1, "y": 2}, TWO))
        await desk.tree(_NOTES_PID, TWO)
        assert (await desk.call("ax_act", _PRESS_ARGS, TWO))["ok"]
    assert report(await running)["completed_steps"] == 3
    assert sorted(desk.leases(), key=str) == sorted([(ONE, 4242), (TWO, _NOTES_PID)], key=str)


async def test_one_screen_step_makes_the_whole_batch_hold_the_screen(desk: Desk) -> None:
    await desk.tree(_NOTES_PID, TWO)
    await desk.tree()
    async with paused(desk, PRESS, waiting(5), clicking()) as running:
        assert desk.leases() == [(ONE, None)]
        refused = failure(await desk.call("ax_act", _PRESS_ARGS, TWO))
        assert refused.startswith("screen busy on host here: screen held by")
    assert desk.mac.log == ["press", "click"] and report(await running)["ok"] is True
    assert desk.leases() == [(ONE, None)]


async def test_a_batch_that_only_waits_holds_nothing(desk: Desk) -> None:
    async with paused(desk, waiting(5), snapshot={}) as running:
        assert desk.leases() == [] and desk.mac.overlay == []
        assert (await desk.call("click", {"x": 1, "y": 2}, TWO))["ok"]
    assert len(blocks(await running)) == 2
    assert desk.leases() == [(TWO, None)] and desk.mac.overlay == ["screen 180"]


async def test_a_batch_refused_by_a_peer_is_one_audited_error(
    desk: Desk, audit_log: AuditLog
) -> None:
    assert (await desk.call("click", {"x": 1, "y": 2}, TWO))["ok"]
    assert "screen busy" in failure(await desk.batch(RETURN, typing("a"), snapshot={}))
    assert desk.mac.log == ["click"]
    assert actions(audit_log) == [("click", "ok"), ("batch", "error")]


async def test_a_batch_that_did_nothing_keeps_no_control(desk: Desk) -> None:
    desk.mac.fail("type a", PermissionsHelperError("no focused field"))
    body = report(await desk.batch(waiting(5), typing("a"), RETURN))
    assert (body["completed_steps"], body["failed_step_index"], body["results"]) == (1, 1, [])
    assert desk.leases() == [] and desk.daemon._agent_hosts == {}
    assert desk.mac.overlay == ["screen 180", None]
    assert (await desk.call("click", {"x": 1, "y": 2}, TWO))["ok"]


async def test_a_batch_that_failed_after_an_action_keeps_control_for_180_s(desk: Desk) -> None:
    desk.mac.fail("type b", PermissionsHelperError("no focused field"))
    assert report(await desk.batch(typing("a"), waiting(1000), typing("b")))["ok"] is False
    assert desk.leases() == [(ONE, None)] and set(desk.daemon._agent_hosts) == {ONE}
    assert desk.mac.overlay == ["screen 180", "screen 180"]
    desk.timers.advance(179.9)
    assert "screen busy" in failure(await desk.call("click", {"x": 1, "y": 2}, TWO))
    desk.timers.advance(0.1)
    assert (await desk.call("click", {"x": 1, "y": 2}, TWO))["ok"]


# ── the overlay ─────────────────────────────────────────────────────────────


# The fake helper calls every app Mail.
_ONLY_ONE: str = "Meiva · #1 (Mail)"
_ONLY_TWO: str = "Meiva · #2 (Mail)"
_BOTH: str = "Meiva · #2 (Mail), #1 (Mail)"


async def _two_controls_an_app(desk: Desk) -> None:
    """Agent TWO acts in Notes, and agent ONE has read Mail."""
    await desk.tree(_NOTES_PID, TWO)
    assert (await desk.call("ax_act", _PRESS_ARGS, TWO))["ok"]
    await desk.tree()
    assert desk.mac.border == _ONLY_TWO


async def test_the_overlay_shows_a_first_batch_before_its_first_step(desk: Desk) -> None:
    desk.mac.on["type a"] = lambda: desk.timers.advance(10)
    async with paused(desk, waiting(5), typing("a")) as running:
        assert desk.mac.overlay == ["screen 180"] and desk.mac.log == []
        assert desk.mac.border == "Meiva · #1"
    assert report(await running)["ok"] is True
    assert desk.mac.overlay == ["screen 180", "screen 180"]


@pytest.mark.parametrize("fails", [False, True])
async def test_the_overlay_names_an_app_batch_beside_a_peers_app(desk: Desk, fails: bool) -> None:
    await _two_controls_an_app(desk)
    desk.timers.advance(100)
    if fails:
        desk.mac.fail("press", PermissionsHelperError("no such element"))
    async with paused(desk, waiting(1000), PRESS) as running:
        assert desk.mac.border == _BOTH
        assert desk.mac.overlay == ["app 180", "app 180"]
    assert report(await running)["ok"] is not fails
    assert desk.mac.border == (_ONLY_TWO if fails else _BOTH)
    assert desk.mac.overlay[2:] == ["app 79" if fails else "app 180"]


async def test_a_peer_giving_up_its_app_leaves_the_overlay_to_the_batch(desk: Desk) -> None:
    await _two_controls_an_app(desk)
    async with paused(desk, PRESS, waiting(5)):
        assert (await desk.call("release_control", {}, TWO))["ok"]
        assert desk.mac.border == _ONLY_ONE and None not in desk.mac.overlay


async def test_a_peers_expiry_leaves_the_overlay_to_the_batch(desk: Desk) -> None:
    await _two_controls_an_app(desk)
    desk.timers.advance(179.99)
    async with paused(desk, waiting(5), PRESS):
        assert desk.mac.border == _BOTH
        desk.timers.advance(0.01)
        async with asyncio.timeout(5):
            while desk.mac.border != _ONLY_ONE:
                await asyncio.sleep(0.01)
    assert None not in desk.mac.overlay


async def test_a_failed_action_does_not_stay_in_an_overlay_a_peer_refreshed(desk: Desk) -> None:
    await desk.tree(_NOTES_PID, TWO)
    await desk.tree()
    acting, proceed = threading.Event(), threading.Event()

    def fail_later() -> None:
        acting.set()
        assert proceed.wait(5)
        raise PermissionsHelperError("no such element")

    desk.mac.on["press"] = fail_later
    pressing = asyncio.create_task(desk.call("ax_act", _PRESS_ARGS))
    try:
        assert await asyncio.to_thread(acting.wait, 5)
        write: dict[str, object] = {"id": "e3", "action": "set_value", "value": "x"}
        assert (await desk.call("ax_act", write, TWO))["ok"]
    finally:
        proceed.set()
    assert "no such element" in failure(await pressing)
    assert desk.leases() == [(TWO, _NOTES_PID)] and desk.mac.border == _ONLY_TWO


async def test_a_failed_action_alone_does_not_touch_the_overlay(desk: Desk) -> None:
    desk.mac.fail("click", PermissionsHelperError("no such display"))
    assert not (await desk.call("click", {"x": 1, "y": 2}))["ok"]
    assert desk.mac.overlay == []


@pytest.mark.parametrize("error", [PermissionsHelperError("old helper"), OSError("offline")])
async def test_a_batch_runs_without_an_overlay(desk: Desk, error: Exception) -> None:
    desk.mac.fail("overlay", error)
    assert report(await desk.batch(typing("a"), RETURN))["ok"] is True
    assert desk.mac.overlay == [] and desk.leases() == [(ONE, None)]


async def test_a_batch_cancelled_by_a_shutdown_leaves_no_overlay(desk: Desk) -> None:
    desk.timers.gate.clear()
    running = asyncio.create_task(desk.batch(typing("a"), waiting(5), typing("b")))
    _ = await asyncio.wait_for(desk.timers.sleeping.wait(), 5)
    _ = running.cancel()
    with pytest.raises(asyncio.CancelledError):
        _ = await running
    assert desk.leases() == [] and desk.mac.overlay == ["screen 180", None]


# ── control taken away ──────────────────────────────────────────────────────


async def test_a_forced_release_stops_the_batch_before_its_next_step(
    desk: Desk, audit_log: AuditLog
) -> None:
    steps = [typing("a"), waiting(5), waiting(6), typing("b")]
    async with paused(desk, *steps, snapshot={}) as running:
        assert (await desk.call("release_control", {"force": True}, TWO))["ok"]
    [text] = blocks(await running)
    assert decoded(text) == {
        "ok": False,
        "completed_steps": 2,
        "failed_step_index": 2,
        "error": _RELEASED,
        "results": [{"typed": 1}],
        "snapshot_skipped": _RELEASED,
    }
    assert desk.mac.log == ["type a"] and desk.timers.sleeps == [0.005]
    assert desk.leases() == [] and desk.daemon._agent_hosts == {}
    assert desk.mac.overlay == ["screen 180", None]
    assert actions(audit_log) == [("type_text", "ok"), ("release_control", "ok")]


async def test_a_forced_release_while_the_overlay_appears_stops_the_batch(desk: Desk) -> None:
    showing, proceed = threading.Event(), threading.Event()

    def wait_once() -> None:
        del desk.mac.on["overlay"]
        showing.set()
        assert proceed.wait(5)

    desk.mac.on["overlay"] = wait_once
    running = asyncio.create_task(desk.batch(typing("a")))
    try:
        assert await asyncio.to_thread(showing.wait, 5)
        release = asyncio.create_task(desk.call("release_control", {"force": True}, TWO))
        while desk.leases():
            await asyncio.sleep(0)
    finally:
        proceed.set()
    assert (await release)["ok"] and report(await running)["error"] == _RELEASED
    assert desk.mac.log == [] and desk.leases() == []
    assert desk.mac.overlay[0] == "screen 180" and desk.mac.border is None


async def test_a_batch_may_not_take_back_control_that_a_peer_now_holds(desk: Desk) -> None:
    async with paused(desk, typing("a"), waiting(5), typing("b")) as running:
        assert (await desk.call("release_control", {"force": True}, TWO))["ok"]
        assert (await desk.call("click", {"x": 1, "y": 2}, TWO))["ok"]
    assert report(await running)["error"] == _RELEASED
    assert desk.mac.log == ["type a", "click"] and desk.leases() == [(TWO, None)]
    assert desk.mac.overlay == ["screen 180", None, "screen 180"]


async def test_a_forced_release_does_not_wait_for_a_batch_that_holds_the_mouse(desk: Desk) -> None:
    assert (await desk.call("mouse_down", {"x": 1, "y": 2}))["ok"]
    async with paused(desk, typing("a"), waiting(5), typing("b")) as running:
        kick = desk.call("release_control", {"force": True}, TWO)
        assert (await asyncio.wait_for(kick, 5))["ok"]
        assert "mouse_release_all" in desk.mac.asked and desk.daemon._state.mouse_holder is None
    assert report(await running)["error"] == _RELEASED


@pytest.mark.parametrize(
    ("stopped_at", "done", "audited"),
    [
        ("type a", 0, ["type_text"]),
        ("type b", 1, ["type_text", "type_text"]),
        ("capture", 3, ["type_text", "type_text", "key", "snapshot"]),
    ],
)
async def test_the_user_stopping_the_batch_ends_all_control(
    desk: Desk, audit_log: AuditLog, stopped_at: str, done: int, audited: list[str]
) -> None:
    assert (await desk.call("click", {"x": 1, "y": 2}))["ok"]
    assert desk.leases() == [(ONE, None)] and set(desk.daemon._agent_hosts) == {ONE}
    desk.mac.fail(stopped_at, UserAbortError("Stopped by the user"))
    [text] = blocks(await desk.batch(typing("a"), typing("b"), RETURN, snapshot={}))
    body, error = decoded(text), "UserAbortError: Stopped by the user"
    assert (body["completed_steps"], body["failed_step_index"]) == (done, done)
    assert (body["error"], body["snapshot_skipped"]) == (error, error)
    assert "snapshot_error" not in body and desk.mac.log[-1] == stopped_at
    assert desk.leases() == [] and desk.daemon._agent_hosts == {}
    assert desk.mac.overlay == ["screen 180", "screen 180", None]
    done_before = [("click", "ok"), *((name, "ok") for name in audited[:-1])]
    assert actions(audit_log) == [*done_before, (audited[-1], "error")]


# ── the 12 s limit ──────────────────────────────────────────────────────────


async def test_no_step_and_no_snapshot_starts_after_12_s(desk: Desk) -> None:
    desk.mac.on["type a"] = lambda: desk.timers.advance(12)
    [text] = blocks(await desk.batch(typing("a"), typing("b"), snapshot={}))
    body = decoded(text)
    assert (body["completed_steps"], body["failed_step_index"], body["error"]) == (1, 1, TIME_UP)
    assert body["snapshot_skipped"] == TIME_UP
    assert desk.mac.log == ["type a"] and desk.timers.sleeps == []
    assert desk.leases() == [(ONE, None)]


async def test_a_step_that_starts_just_in_time_still_runs(desk: Desk) -> None:
    desk.mac.on["type a"] = lambda: desk.timers.advance(11.9)
    body = report(await desk.batch(typing("a"), typing("b")))
    assert body["ok"] is True and desk.mac.log == ["type a", "type b"]


async def test_a_batch_that_finished_late_succeeds_without_its_snapshot(desk: Desk) -> None:
    desk.mac.on["type a"] = lambda: desk.timers.advance(12)
    [text] = blocks(await desk.batch(typing("a"), snapshot={}))
    body = decoded(text)
    assert (body["ok"], body["snapshot_skipped"]) == (True, TIME_UP)


async def test_a_wait_ends_at_the_limit(desk: Desk) -> None:
    desk.mac.on["type a"] = lambda: desk.timers.advance(10)
    body = report(await desk.batch(typing("a"), waiting(5000), typing("b")))
    assert (body["failed_step_index"], body["error"]) == (2, TIME_UP)
    assert desk.timers.sleeps == [2.0] and desk.mac.log == ["type a"]


# ── the closing snapshot and a peer's app ───────────────────────────────────


async def test_the_closing_tree_does_not_replace_the_ids_of_a_peers_app(desk: Desk) -> None:
    desk.mac.apps = [MAIL, {"pid": _NOTES_PID, "name": "Notes", "bundle_id": "org.test.notes"}]
    desk.mac.front = "Notes"
    await desk.tree(_NOTES_PID, TWO)
    assert (await desk.call("ax_act", _PRESS_ARGS, TWO))["ok"]
    await desk.tree()
    [text] = blocks(await desk.batch(PRESS, snapshot={"include_ax_tree": True}))
    body = decoded(text)
    assert body["ok"] is True and "screen busy" in str(body["snapshot_error"])
    assert "capture" not in desk.mac.log
    assert (await desk.call("ax_act", _PRESS_ARGS, TWO))["ok"]


# ── control of another host ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("stopped_by", "completed", "reserved"),
    [
        (None, 2, True),
        (PermissionsHelperError("no focused field"), 1, True),
        (PermissionsHelperError("no focused field"), 0, False),
        (UserAbortError("Stopped by the user"), 1, False),
    ],
)
async def test_a_remote_batch_reserves_that_host_only_when_it_holds_control_there(
    desk: Desk, stopped_by: Exception | None, completed: int, reserved: bool
) -> None:
    if stopped_by is not None:
        desk.mac.fail(["type a", "type b"][completed], stopped_by)
    steps = [typing("a"), typing("b")]
    there = await desk.batch(*steps)
    assert report(there)["completed_steps"] == completed
    assert there["ok"] is True and is_object_dict(there["result"])
    here = Desk(Peer(DesktopPeerReply(ok=True, result=there["result"])))
    assert report(await here.batch(*steps, host="there")) == report(there)
    assert (desk.leases() == [(ONE, None)]) is reserved
    assert (await here.call("click", {"x": 1, "y": 2}))["ok"] is not reserved
