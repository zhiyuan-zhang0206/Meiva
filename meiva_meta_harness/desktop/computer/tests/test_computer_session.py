"""The declared tool surface and the complete control conflict matrix."""

from __future__ import annotations

import pytest

from base.clock.tests.manual_timers import ManualTimers
from meiva.support.context.tests.agents import agent_uuid

from ..ax_ids import AgentAxSession
from ..errors import ComputerUseError
from ..execute import TOOLS
from ..session import Access, Caller, ControlLeases, access_for

_PRESS: dict[str, object] = {"tool": "ax_act", "args": {"id": "e2", "action": "press"}}
_RAISE: dict[str, object] = {
    "tool": "ax_act",
    "args": {"id": "e2", "action": "perform_action", "native_action": "AXRaise"},
}
_CLICK: dict[str, object] = {"tool": "click", "args": {"x": 1, "y": 2}}
_WAIT: dict[str, object] = {"wait_ms": 5}


@pytest.mark.parametrize(
    ("steps", "access"),
    [
        ([_WAIT, _WAIT], Access.READ),
        ([_PRESS, _WAIT, _PRESS], Access.APP),
        ([_PRESS, _WAIT, _CLICK], Access.SCREEN),
        ([_PRESS, _RAISE], Access.SCREEN),
    ],
)
def test_a_batch_needs_the_widest_scope_of_its_steps(
    steps: list[dict[str, object]], access: Access
) -> None:
    assert access_for("batch", {"steps": steps}) is access


def test_all_tools_have_the_intended_scope() -> None:
    reads = {
        "snapshot",
        "find_text",
        "list_apps",
        "list_windows",
        "window_info",
        "session_info",
        "frontmost_app",
        "cursor_position",
        "clipboard_read",
        "ax_tree",
    }
    screen = {
        "click",
        "click_text",
        "drag",
        "mouse_down",
        "mouse_up",
        "move",
        "scroll",
        "type_text",
        "key",
        "focus_app",
        "clipboard_write",
    }
    by_arguments = {"ax_act", "batch"}
    assert {tool["name"] for tool in TOOLS} == reads | screen | by_arguments | {"release_control"}
    assert all(access_for(tool, {}) is Access.READ for tool in reads)
    assert all(access_for(tool, {}) is Access.SCREEN for tool in screen)
    assert access_for("release_control", {}) is Access.RELEASE
    assert all("priority" not in str(tool["input_schema"]) for tool in TOOLS)


@pytest.mark.parametrize(
    ("element", "action", "native", "access"),
    [
        ("e1", "press", None, Access.APP),
        ("e2", "set_value", None, Access.APP),
        ("e3", "select_text", None, Access.APP),
        ("e4", "perform_action", "AXIncrement", Access.APP),
        ("e4", "perform_action", "AXRaise", Access.SCREEN),
        ("e4", "focus", None, Access.SCREEN),
        ("e4", "show_menu", None, Access.SCREEN),
        ("px:1", "press", None, Access.SCREEN),
    ],
)
def test_ax_scope(element: str, action: str, native: str | None, access: Access) -> None:
    args: dict[str, object] = {"id": element, "action": action}
    if native is not None:
        args["native_action"] = native
    assert access_for("ax_act", args) is access


def _claim(leases: ControlLeases, who: int, pid: int | None, *, success: bool = True) -> None:
    ax = AgentAxSession()
    if pid is not None:
        _ = ax.table_for(f"App{pid}", pid)
    request = leases.candidate(Caller(agent_uuid(who)), Access.APP if pid else Access.SCREEN, ax)
    leases.start(request)
    leases.finish(request, success=success)


@pytest.mark.parametrize("first", [None, 10, 20])
@pytest.mark.parametrize("second", [None, 10, 20])
@pytest.mark.parametrize("same_agent", [True, False])
def test_symmetric_control_matrix(first: int | None, second: int | None, same_agent: bool) -> None:
    timers = ManualTimers()
    leases = ControlLeases(timers)
    _claim(leases, 1, first)
    timers.advance(90)
    if not same_agent and (None in (first, second) or first == second):
        with pytest.raises(ComputerUseError, match="idle TTL 90s"):
            _claim(leases, 2, second)
        assert list(leases.active()) == [first]
        assert timers.sleeps == []
        return
    _claim(leases, 1 if same_agent else 2, second)
    if None in (first, second):
        assert list(leases.active()) == [None]
        assert leases.holder == agent_uuid(1)
    else:
        assert set(leases.active()) == {first, second}
    timers.advance(91)
    assert len(leases.active()) == 1
    timers.advance(89)
    assert not leases.active()


def test_failed_upgrade_preserves_old_leases_and_expiry() -> None:
    timers = ManualTimers()
    leases = ControlLeases(timers)
    _claim(leases, 1, 10)
    timers.advance(10)
    _claim(leases, 1, 20)
    _claim(leases, 1, None, success=False)
    assert set(leases.active()) == {10, 20}
    timers.advance(170)
    assert set(leases.active()) == {20}
    assert leases.release(agent_uuid(2)) == []
    assert leases.release(agent_uuid(1)) == [agent_uuid(1)]
    assert not leases.active()


def test_release_groups_all_pids_by_owner() -> None:
    leases = ControlLeases(ManualTimers())
    _claim(leases, 1, 10)
    _claim(leases, 1, 20)
    _claim(leases, 2, 30)
    assert leases.release(agent_uuid(1)) == [agent_uuid(1)]
    assert set(leases.active()) == {30}
    _claim(leases, 1, 40)
    assert set(leases.release(None, force=True)) == {agent_uuid(1), agent_uuid(2)}
    assert not leases.active()
