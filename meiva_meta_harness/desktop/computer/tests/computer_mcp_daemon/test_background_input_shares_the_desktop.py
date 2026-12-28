"""Who controls what while input goes to windows in the background, alone and in a batch."""

from __future__ import annotations

import asyncio
import threading
from uuid import UUID

import pytest

from base.host.boundary.json_values import is_object_dict, is_object_list
from meiva_meta_harness.host.permissions_helper.client import (
    BackgroundRefusedError,
    PermissionsHelperError,
    UserAbortError,
)
from meiva_meta_harness.host.permissions_helper.wire import AppInfo

from ...protocol import Response
from ..slices import AuditLog
from ..slices import audit_log as audit_log
from ..test_computer_batch import (
    MAIL,
    ONE,
    PRESS,
    Desk,
    actions,
    blocks,
    clicking,
    decoded,
    failure,
    report,
    typing,
    waiting,
)
from ..test_computer_batch_control import TWO, Fleet, paused

NOTES = 51
MAIL_PID: dict[str, object] = {"pid": 4242}
PRIVATE_TEXT = "for your eyes only"
MOVE: dict[str, object] = {"tool": "move", "args": {"x": 1, "y": 2}}


def window(pid: int, number: int = 7) -> dict[str, object]:
    return {"pid": pid, "window_id": number}


def frame(pid: int) -> dict[str, object]:
    return {
        "coordinate_space": "window_pixels",
        "origin": {"x": 30, "y": 40},
        "scale": 2,
        "pixels": {"width": 200, "height": 100},
        "target": window(pid),
    }


def bg_click(pid: int = 4242, **args: object) -> dict[str, object]:
    return {"tool": "click", "args": {"x": 10, "y": 20, "frame": frame(pid), **args}}


def bg_type(pid: int = 4242, text: str = "a") -> dict[str, object]:
    return {"tool": "type_text", "args": {"text": text, "target": window(pid)}}


def bg_key(pid: int = 4242, **args: object) -> dict[str, object]:
    return {"tool": "key", "args": {"key": "return", "target": window(pid), **args}}


EACH = pytest.mark.parametrize(
    ("step", "entry"),
    [(bg_click(), "bg_click 4242"), (bg_type(), "bg_type 4242"), (bg_key(), "bg_key 4242")],
)


async def run(desk: Desk, step: dict[str, object], who: UUID = ONE) -> Response:
    """Send one step as a call of its own."""
    tool, args = step["tool"], step["args"]
    assert isinstance(tool, str) and is_object_dict(args)
    return await desk.call(tool, args, who)


@pytest.fixture
def desk() -> Desk:
    return Desk(Fleet())


# ── single calls ────────────────────────────────────────────────────────────


async def test_agents_act_in_different_apps_at_the_same_time(desk: Desk) -> None:
    meet = threading.Barrier(2)

    def both_are_here() -> None:
        _ = meet.wait(timeout=5)

    desk.mac.on = {"bg_type 4242": both_are_here, f"bg_click {NOTES}": both_are_here}
    replies = await asyncio.gather(run(desk, bg_type()), run(desk, bg_click(NOTES), TWO))
    assert [reply["ok"] for reply in replies] == [True, True]
    assert set(desk.leases()) == {(ONE, 4242), (TWO, NOTES)}
    assert {shown.split()[0] for shown in desk.mac.overlay if shown is not None} == {"app"}
    assert desk.mac.border is not None and desk.mac.border.startswith("Meiva · ")
    assert {"#1 (Mail)", "#2 (pid 51)"} <= set(desk.mac.border[len("Meiva · ") :].split(", "))


@EACH
async def test_an_app_takes_input_from_one_agent_at_a_time(
    desk: Desk, step: dict[str, object], entry: str
) -> None:
    acting, go_on = threading.Event(), threading.Event()

    def hold() -> None:
        acting.set()
        assert go_on.wait(timeout=5)

    desk.mac.on[entry] = hold
    first = asyncio.create_task(run(desk, step))
    try:
        assert await asyncio.to_thread(acting.wait, 5)
        busy = "screen busy on host here: app Mail (pid=4242) held by"
        for other in (bg_click(), bg_type(), bg_key()):
            assert failure(await run(desk, other, TWO)).startswith(busy)
        assert "screen busy" in failure(await run(desk, clicking(), TWO))
    finally:
        go_on.set()
    assert (await first)["ok"] is True
    # The control outlasts the call, for `ax_act` in the same app too.
    await desk.tree(who=ONE)
    assert "screen busy" in failure(await run(desk, bg_key(), TWO))
    assert (await run(desk, PRESS))["ok"] is True
    assert desk.mac.log == [entry, "press"] and desk.leases() == [(ONE, 4242)]


@EACH
async def test_a_peer_with_the_screen_has_every_app(
    desk: Desk, step: dict[str, object], entry: str
) -> None:
    assert (await run(desk, clicking(), TWO))["ok"] is True
    asked = len(desk.mac.asked)
    assert "screen held by" in failure(await run(desk, step))
    assert desk.mac.log == ["click"] and entry not in desk.mac.log
    assert len(desk.mac.asked) == asked and desk.leases() == [(TWO, None)]


@EACH
async def test_background_input_renews_the_callers_own_screen_control(
    desk: Desk, step: dict[str, object], entry: str
) -> None:
    assert (await run(desk, clicking()))["ok"] is True
    desk.timers.advance(100)
    assert (await run(desk, step))["ok"] is True
    desk.timers.advance(100)
    assert desk.leases() == [(ONE, None)] and desk.mac.log == ["click", entry]
    assert desk.mac.overlay == ["screen 180", "screen 180"] and desk.mac.border == "Meiva · #1"


@EACH
@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (
            BackgroundRefusedError("background_refused/window_gone: list the windows again"),
            "ComputerUseError: background_refused/window_gone: list the windows again",
        ),
        (PermissionsHelperError("no answer"), "PermissionsHelperError: no answer"),
    ],
)
async def test_a_call_that_failed_keeps_no_control(
    desk: Desk, step: dict[str, object], entry: str, error: Exception, shown: str
) -> None:
    desk.mac.apps = []  # The app quit, so nothing can name it any more.
    desk.mac.fail(entry, error)
    assert failure(await run(desk, step)) == shown
    assert desk.leases() == [] and desk.mac.overlay == [] and desk.daemon._agent_hosts == {}
    assert desk.mac.log == [entry]
    assert (await run(desk, clicking(), TWO))["ok"] is True


@pytest.mark.parametrize(
    ("app", "name"),
    [
        (MAIL, "Mail"),
        ({**MAIL, "name": None}, "org.test.mail"),
        ({**MAIL, "name": None, "bundle_id": None}, "pid 4242"),
        ({**MAIL, "pid": 9}, "pid 4242"),
    ],
)
async def test_the_overlay_names_the_app_under_control(desk: Desk, app: AppInfo, name: str) -> None:
    desk.mac.apps = [app]
    assert (await run(desk, bg_key()))["ok"] is True
    assert (desk.mac.overlay, desk.mac.border) == (["app 180"], f"Meiva · #1 ({name})")


@EACH
async def test_the_users_stop_takes_all_control_away(
    desk: Desk, step: dict[str, object], entry: str
) -> None:
    assert (await run(desk, bg_type(NOTES), TWO))["ok"] is True
    desk.mac.fail(entry, UserAbortError("Stopped by the user"))
    assert failure(await run(desk, step)) == "UserAbortError: Stopped by the user"
    assert desk.leases() == [] and desk.daemon._agent_hosts == {}


async def test_an_ended_lookup_does_not_take_an_app_that_a_peer_took_meanwhile(desk: Desk) -> None:
    """The name of the app is asked before control is taken, and that can take a while."""
    lookup, go_on = threading.Event(), threading.Event()

    def ask_slowly() -> None:
        del desk.mac.on["list_apps"]
        lookup.set()
        assert go_on.wait(timeout=5)

    desk.mac.on["list_apps"] = ask_slowly
    late = asyncio.create_task(run(desk, bg_type()))
    try:
        assert await asyncio.to_thread(lookup.wait, 5)
        assert (await run(desk, bg_key(), TWO))["ok"] is True
    finally:
        go_on.set()
    assert "screen busy" in failure(await late)
    assert desk.mac.log == ["bg_key 4242"] and desk.leases() == [(TWO, 4242)]


@pytest.mark.parametrize(
    ("walk", "waits"),
    [({}, True), ({"target": MAIL_PID}, True), ({"target": {"pid": NOTES}}, False)],
)
async def test_an_app_action_waits_for_the_walks_that_can_replace_its_element_ids(
    desk: Desk, walk: dict[str, object], waits: bool
) -> None:
    await desk.tree()
    walking, go_on = threading.Event(), threading.Event()

    def hold() -> None:
        walking.set()
        assert go_on.wait(timeout=5)

    desk.mac.on["ax_tree"] = hold
    peers_walk = asyncio.create_task(desk.call("ax_tree", walk, TWO))
    try:
        assert await asyncio.to_thread(walking.wait, 5)
        action = asyncio.create_task(run(desk, PRESS))
        if waits:
            _ = await asyncio.wait({action}, timeout=0.2)
            assert desk.leases() == [(ONE, 4242)] and desk.mac.log == []
        else:
            assert (await asyncio.wait_for(action, 5))["ok"] is True
    finally:
        go_on.set()
    assert (await peers_walk)["ok"] is True
    _ = await action
    assert desk.mac.log == ["press"]


# ── batches ─────────────────────────────────────────────────────────────────


async def test_a_background_batch_takes_one_app_and_leaves_the_others(
    desk: Desk, audit_log: AuditLog
) -> None:
    await desk.tree()
    steps = [PRESS, bg_click(), bg_type(text=PRIVATE_TEXT), waiting(5), bg_key(modifiers=["shift"])]
    async with paused(desk, *steps, snapshot={"target": window(4242)}) as running:
        assert desk.leases() == [(ONE, 4242)] and desk.mac.overlay == ["app 180"]
        assert desk.mac.border == "Meiva · #1 (Mail)"
        assert "app Mail (pid=4242)" in failure(await run(desk, bg_key(), TWO))
        assert (await run(desk, bg_key(NOTES), TWO))["ok"] is True
    reply = await running
    body = report(reply)
    window_7 = {"frontmost_changed": False, **window(4242)}
    assert (body["ok"], body["completed_steps"]) == (True, 5)
    results = body["results"]
    assert is_object_list(results) and results[1:] == [
        {"pressed": True, **window_7},
        {"posted": len(PRIVATE_TEXT), **window_7},
        {"posted_key": 36, "modifiers": ["shift"], **window_7},
    ]
    snapshot = decoded(blocks(reply)[1])
    assert snapshot["source"] == "window"
    took = ["press", "bg_click 4242", "bg_type 4242", f"bg_key {NOTES}", "bg_key 4242"]
    assert desk.mac.log == took
    assert set(desk.leases()) == {(ONE, 4242), (TWO, NOTES)}
    assert PRIVATE_TEXT not in repr(list(audit_log))
    typed = [row["payload"] for row in audit_log if row["payload"]["action"] == "type_text"]
    assert [(row["outcome"], row["app"], row["target"]) for row in typed] == [
        ("ok", "Mail", window(4242))
    ]


@pytest.mark.parametrize(
    "steps",
    [[bg_click(), bg_key(NOTES)], [bg_type(), waiting(5), bg_type(NOTES)], [PRESS, bg_key(NOTES)]],
)
async def test_a_background_batch_in_two_apps_is_refused_whole(
    desk: Desk, audit_log: AuditLog, steps: list[dict[str, object]]
) -> None:
    if PRESS in steps:
        await desk.tree()
    before = list(desk.mac.asked), list(desk.mac.calls)
    refused = failure(await desk.batch(*steps, snapshot={}))
    assert "must all act on one app, but these act on pids 51, 4242" in refused
    assert (desk.mac.asked, desk.mac.calls) == before
    assert desk.mac.log == [] and desk.mac.overlay == [] and desk.leases() == []
    assert actions(audit_log)[-1] == ("batch", "error")


async def test_several_windows_of_one_app_are_one_app(desk: Desk) -> None:
    other: dict[str, object] = {"key": "return", "target": window(4242, 8)}
    body = report(await desk.batch(bg_type(), {"tool": "key", "args": other}))
    assert body["ok"] is True and desk.leases() == [(ONE, 4242)]


async def test_one_foreground_step_makes_the_batch_hold_the_screen(desk: Desk) -> None:
    async with paused(desk, bg_click(), bg_key(NOTES), waiting(5), MOVE, bg_type()) as running:
        assert desk.leases() == [(ONE, None)] and desk.mac.overlay == ["screen 180"]
        assert "screen held by" in failure(await run(desk, bg_key(99), TWO))
    assert report(await running)["completed_steps"] == 5
    assert desk.mac.log == ["bg_click 4242", f"bg_key {NOTES}", "bg_type 4242"]
    assert desk.leases() == [(ONE, None)]


@pytest.mark.parametrize(
    ("step", "why"),
    [
        (bg_click(button="right"), "click: background_refused/unsupported_input: "),
        (bg_click(x=200), "click: point is outside the observation frame"),
        (bg_type(text=""), "type_text: background_refused/unsupported_input: "),
        (bg_type(text="x" * 2049), "type_text: background_refused/unsupported_input: "),
        (bg_type(text="\x1b"), "type_text: background_refused/unsupported_input: "),
        (bg_type(pid=0), "type_text: "),
        (bg_key(cmd=True), "key: background_refused/unsupported_input: "),
        (bg_key(modifiers=["ctrl"]), "key: background_refused/unsupported_input: "),
        (bg_key(key="shift"), "key: background_refused/unsupported_input: "),
        (bg_key(target=None), "key: "),
        ({"tool": "move", "args": {"x": 1, "y": 1, "frame": frame(4242)}}, "move: a window frame"),
        ({"tool": "scroll", "args": {"x": 1, "y": 1, "dy": 1, "frame": frame(4242)}}, "scroll: "),
    ],
)
async def test_an_invalid_background_step_means_no_step_runs(
    desk: Desk, step: dict[str, object], why: str
) -> None:
    valid = [bg_click(), bg_type(), bg_key(), waiting(5)]
    assert failure(await desk.batch(*valid, step)).startswith(f"steps[4] {why}")
    assert desk.mac.untouched and desk.leases() == [] and desk.timers.sleeps == []


async def test_a_batch_refused_at_its_first_action_keeps_no_control(desk: Desk) -> None:
    refusal = "background_refused/occluded: raise it or use ax_act"
    desk.mac.fail("bg_click 4242", BackgroundRefusedError(refusal))
    body = report(await desk.batch(bg_click(), bg_type()))
    assert (body["completed_steps"], body["failed_step_index"]) == (0, 0)
    assert body["error"] == f"ComputerUseError: {refusal}"
    assert desk.mac.log == ["bg_click 4242"] and desk.leases() == []
    assert desk.mac.overlay == ["app 180", None]


async def test_a_batch_that_failed_after_an_action_keeps_control_of_its_app(desk: Desk) -> None:
    desk.mac.fail("bg_type 4242", PermissionsHelperError("focus moved after 1 of 2 key presses"))
    body = report(await desk.batch(bg_click(), bg_type(text="ab"), bg_key()))
    assert (body["completed_steps"], body["failed_step_index"]) == (1, 1)
    assert body["error"] == "PermissionsHelperError: focus moved after 1 of 2 key presses"
    assert desk.mac.log == ["bg_click 4242", "bg_type 4242"]
    assert desk.leases() == [(ONE, 4242)] and desk.mac.overlay == ["app 180", "app 180"]
    assert "screen busy" in failure(await run(desk, bg_key(), TWO))


async def test_the_users_stop_ends_a_background_batch(desk: Desk) -> None:
    desk.mac.fail("bg_type 4242", UserAbortError("Stopped by the user"))
    body = report(await desk.batch(bg_click(), bg_type(), bg_key(), snapshot={}))
    assert body["error"] == "UserAbortError: Stopped by the user"
    assert desk.mac.log == ["bg_click 4242", "bg_type 4242"] and desk.leases() == []


async def test_a_background_batch_waits_for_no_screen_a_peer_has(desk: Desk) -> None:
    assert (await run(desk, clicking(), TWO))["ok"] is True
    assert "screen held by" in failure(await desk.batch(bg_click(), bg_key()))
    assert "screen held by" in failure(await desk.batch(bg_click(), typing("a")))
    assert desk.mac.log == ["click"] and desk.leases() == [(TWO, None)]
