"""Tests for the `ax_tree` tool (meiva_meta_harness/desktop/computer/ax_tools.py).

Filtering, truncation, rendering and the quality verdict are pure functions of
the helper's raw result, tested here on hand-built node lists. The tool entry
runs against a faked helper through the daemon dispatch. The live accessibility
walk itself (the Swift side) needs a desktop and is not exercised here.
"""

from __future__ import annotations

import json

import pytest

from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.paths import meiva_home
from meiva_meta_harness.host.permissions_helper.client import AxNode, AxTreeResult
from meiva_meta_harness.host.permissions_helper.wire import (
    AppInfo,
    AppsResult,
    FrontmostApp,
    PingResult,
    ScreenSize,
)

from .. import ax_tools as ax
from ..ax_ids import AxSession
from ..errors import ComputerUseError
from ..mcp_daemon import ComputerMcpDaemon
from ..screen import DesktopHelper
from .slices import FakeDesktopHelper, computer_use_config, text_block


def node(
    nid: int,
    parent: int | None,
    role: str,
    *,
    depth: int,
    n: int = 0,
    frame: tuple[float, float, float, float] | None = (10.0, 20.0, 100.0, 40.0),
    title: str | None = None,
    value: str | None = None,
    focused: bool | None = None,
    enabled: bool | None = None,
    actions: list[str] | None = None,
) -> AxNode:
    out: AxNode = {
        "id": nid,
        "fp": f"fp{nid}",
        "depth": depth,
        "n": n,
        "role": role,
    }
    if parent is not None:
        out["parent"] = parent
    if frame is not None:
        out["x"], out["y"], out["w"], out["h"] = frame
    if title is not None:
        out["title"] = title
    if value is not None:
        out["value"] = value
    if focused is not None:
        out["focused"] = focused
    if enabled is not None:
        out["enabled"] = enabled
    if actions is not None:
        out["actions"] = actions
    return out


WINDOW = (0.0, 0.0, 1000.0, 800.0)


def window(n: int) -> AxNode:
    return node(1, None, "AXWindow", depth=0, n=n, frame=WINDOW, title="Compose")


def result(nodes: list[AxNode], *, unreadable: int = 0, timed_out: bool = False) -> AxTreeResult:
    return {
        "app": "Mail",
        "pid": 1,
        "windows": 1,
        "framework": "",
        "ax_enable": "n/a",
        "nodes": nodes,
        "visited": len(nodes),
        "truncated": False,
        "timed_out": timed_out,
        "unreadable": unreadable,
        "elapsed_ms": 5,
    }


def compose_window() -> list[AxNode]:
    """A window with a wrapper group, a duplicate label, a disabled control, and
    an offscreen and a zero-size element."""
    return [
        window(5),
        node(2, 1, "AXGroup", depth=1, n=3),  # unlabeled wrapper: collapsed
        node(3, 1, "AXButton", depth=1, n=1, title="Send", frame=(20.0, 30.0, 60.0, 20.0)),
        node(4, 1, "AXTextField", depth=1, title="To", value="a@b.co", focused=True),
        node(5, 1, "AXButton", depth=1, title="Draft", enabled=False),
        node(6, 1, "AXButton", depth=1, title="Hidden", frame=(5000.0, 5000.0, 10.0, 10.0)),
        node(7, 2, "AXButton", depth=2, title="Cancel"),
        node(8, 2, "AXButton", depth=2, title="Empty", frame=(0.0, 0.0, 0.0, 0.0)),
        node(9, 3, "AXStaticText", depth=2, value="Send", frame=(25.0, 32.0, 30.0, 10.0)),
        node(10, 2, "AXStaticText", depth=2, value="Subject line"),
    ]


def shown(nodes: list[AxNode], mode: ax.Mode = "interactive", cap: int = 150) -> str:
    kept, hidden = ax.select(nodes, mode, cap)
    return ax.render(nodes, kept, hidden, 2.0, mode)


def test_interactive_render_collapses_filters_and_converts_to_physical_pixels() -> None:
    assert shown(compose_window()) == "\n".join(
        [
            '[e1] window "Compose" @1000,800 2000x1600',
            '  [e7] button "Cancel" @120,80 200x80',
            '  [e10] statictext "Subject line" @120,80 200x80',
            '  [e3] button "Send" @100,80 120x40',
            '  [e4] textfield "To" @120,80 200x80 {focused} val="a@b.co"',
            '  [e5] button "Draft" @120,80 200x80 {disabled}',
        ]
    )


# ── quality ─────────────────────────────────────────────────────────────────


def test_quality_ok_for_a_usable_tree() -> None:
    q = ax.assess_quality(result(compose_window()), scoped=False)
    assert q["ok"] is True and q["reason"] is None and q["suggest"] is None
    assert q["interactive"] >= 3


def test_quality_no_window() -> None:
    q = ax.assess_quality(result([]), scoped=False)
    assert q["ok"] is False and q["reason"] == "no_window"
    assert q["suggest"] is not None and "snapshot" in q["suggest"]


def test_an_unreadable_or_timed_out_empty_walk_is_unresponsive_not_no_window() -> None:
    assert ax.assess_quality(result([], unreadable=1), scoped=False)["reason"] == "unresponsive"
    assert ax.assess_quality(result([], timed_out=True), scoped=False)["reason"] == "unresponsive"
    assert ax.assess_quality(result([]), scoped=False)["reason"] == "no_window"


# ── tool entry through the daemon ───────────────────────────────────────────


class FakeAxHelper(FakeDesktopHelper):
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.supported = True
        self.forbid_frontmost = False
        self.target_supported = True
        self.pid_tables_supported = True
        self.helper_pid: int | None = None
        self.frontmost_name = "Mail"
        self.apps: list[AppInfo] = [
            {"pid": 1, "name": "Mail", "bundle_id": "com.apple.mail"},
        ]
        self.tree = result(compose_window())

    def ping(self) -> PingResult:
        self.calls.append(("ping", {}))
        out: PingResult = (
            {
                "pong": True,
                "preflight_screen": True,
                "ax_trusted": True,
                "ax_tree_v1": True,
                "ax_target_v1": self.target_supported,
                "ax_pid_tables_v1": self.pid_tables_supported,
            }
            if self.supported
            else {"pong": True, "preflight_screen": True, "ax_trusted": True}
        )
        if self.helper_pid is not None:
            out["pid"] = self.helper_pid
        return out

    def list_apps(self) -> AppsResult:
        return {"apps": list(self.apps)}

    def frontmost_app(self) -> FrontmostApp:
        if self.forbid_frontmost:
            pytest.fail("explicit AX targets must not select the foreground app")
        return {"app": self.frontmost_name}

    def screen_size(self) -> ScreenSize:
        return {"x": 0.0, "y": 0.0, "w": 1512.0, "h": 982.0, "scale": 2.0}

    def ax_tree(
        self,
        app: str | None = None,
        *,
        target: dict[str, object] | None = None,
        scope: int | None = None,
        scope_fp: str | None = None,
        max_nodes: int = 600,
        max_depth: int = 14,
        budget_ms: int = 1500,
        timeout_ms: int = 400,
        enable_ax: bool = True,
    ) -> AxTreeResult:
        self.calls.append(
            (
                "ax_tree",
                {
                    "app": app,
                    "target": target,
                    "scope": scope,
                    "scope_fp": scope_fp,
                    "max_nodes": max_nodes,
                    "max_depth": max_depth,
                    "budget_ms": budget_ms,
                    "timeout_ms": timeout_ms,
                    "enable_ax": enable_ax,
                },
            )
        )
        return self.tree


@pytest.fixture
def fake_ax() -> FakeAxHelper:
    return FakeAxHelper()


async def call_ax(
    args: dict[str, object] | None = None,
    daemon: ComputerMcpDaemon | None = None,
    helper: DesktopHelper | None = None,
) -> dict[str, object]:
    daemon = daemon or ComputerMcpDaemon(
        computer_use_config(),
        sock="/nonexistent-test.sock",
        helper=helper if helper is not None else FakeAxHelper(),
        clock=system_clock(),
        home=meiva_home(),
        swiftc=None,
    )
    resp = await daemon._dispatch(
        {"id": 1, "method": "call_tool", "tool": "ax_tree", "args": args or {}, "agent_id": None}
    )
    if resp["ok"] is False:
        raise ComputerUseError(resp["error"])
    res = resp["result"]
    assert isinstance(res, dict)
    parsed = object_of(json.loads, text_block(res))
    assert is_object_dict(parsed)
    return parsed


async def test_ax_tree_defaults_to_the_frontmost_app_and_renders(fake_ax: FakeAxHelper) -> None:
    out = await call_ax(helper=fake_ax)
    assert out["app"] == "Mail"
    quality = out["quality"]
    tree = out["tree"]
    assert is_object_dict(quality) and isinstance(tree, str)
    assert quality["ok"] is True
    assert tree.startswith('[e1] window "Compose" @1000,800 2000x1600')
    assert fake_ax.calls[-1][1]["app"] == "Mail"
    assert fake_ax.calls[-1][1]["scope"] is None


@pytest.mark.parametrize("target", [{"pid": 4242}, {"bundle_id": "org.test.editor"}])
async def test_explicit_app_target_is_forwarded_without_frontmost_lookup(
    fake_ax: FakeAxHelper,
    target: dict[str, object],
) -> None:
    fake_ax.forbid_frontmost = True
    out = await call_ax({"target": target}, helper=fake_ax)
    assert fake_ax.calls[-1][1]["target"] == target
    assert fake_ax.calls[-1][1]["app"] is None
    assert out["pid"] == fake_ax.tree["pid"]
    assert out["app"] == fake_ax.tree["app"]


@pytest.mark.parametrize(
    "args", [{"target": {"pid": True}}, {"target": {}}, {"app": "Mail", "target": {"pid": 1}}]
)
async def test_ax_target_invalid_or_conflicting_selectors_fail_before_walk(
    fake_ax: FakeAxHelper, args: dict[str, object]
) -> None:
    with pytest.raises(ComputerUseError):
        await call_ax(args, helper=fake_ax)
    assert not any(name == "ax_tree" for name, _ in fake_ax.calls)


async def test_tree_target_guarantee_requires_new_capability_before_any_walk(
    fake_ax: FakeAxHelper,
) -> None:
    fake_ax.target_supported = False
    with pytest.raises(ComputerUseError, match="predates ax_tree"):
        await call_ax({"target": {"pid": 4242}}, helper=fake_ax)
    assert not any(name == "ax_tree" for name, _ in fake_ax.calls)


async def test_ax_tree_scope_goes_through_the_raw_id_and_widens_the_walk(
    fake_ax: FakeAxHelper,
) -> None:
    daemon = ComputerMcpDaemon(
        computer_use_config(),
        sock="/nonexistent-test.sock",
        helper=fake_ax,
        clock=system_clock(),
        home=meiva_home(),
        swiftc=None,
    )
    await call_ax({"app": "Mail"}, daemon, helper=fake_ax)
    await call_ax(
        {"app": "Mail", "scope": "e2", "max_nodes": 300},
        daemon,
    )
    call = fake_ax.calls[-1][1]
    assert call["target"] == {"pid": fake_ax.tree["pid"]}
    assert (call["app"], call["scope"], call["scope_fp"], call["max_nodes"]) == (
        None,
        2,
        "fp2",
        1200,
    )


@pytest.mark.parametrize(
    "args",
    [
        {"mode": "everything"},
        {"scope": "12"},
    ],
)
async def test_ax_tree_rejects_bad_arguments(
    fake_ax: FakeAxHelper, args: dict[str, object]
) -> None:
    with pytest.raises(ComputerUseError):
        await call_ax(args, helper=fake_ax)
    assert fake_ax.calls == []


@pytest.mark.parametrize(
    "action", ["AXIncrement", "AXDecrement", "AXCancel", "AXExpand", "AXApplicationAction"]
)
def test_interactive_tree_exposes_platform_actions_without_a_fixed_action_allowlist(
    action: str,
) -> None:
    nodes = [window(1), node(2, 1, "AXUnknown", depth=1, actions=[action])]
    assert f"[e2] unknown @120,80 200x80 {action}" in shown(nodes)


def test_tree_requires_ax_pid_tables_v1_before_any_walk(fake_ax: FakeAxHelper) -> None:
    fake_ax.pid_tables_supported = False
    session = AxSession().for_agent(None)
    with pytest.raises(ComputerUseError, match="predates ax_tree"):
        ax.ax_tree_tool(
            fake_ax,
            {"target": {"pid": 1}},
            None,
            2.0,
            session,
            "s1",
            home=meiva_home(),
            swiftc=None,
        )
    assert not any(name == "ax_tree" for name, _ in fake_ax.calls)


def test_scoped_tree_rejects_after_helper_restart_and_unscoped_resets_table(
    fake_ax: FakeAxHelper,
) -> None:
    fake_ax.helper_pid = 100
    session = AxSession().for_agent(None)
    ax.ax_tree_tool(
        fake_ax, {"target": {"pid": 1}}, None, 2.0, session, "s1", home=meiva_home(), swiftc=None
    )
    fake_ax.helper_pid = 200
    fake_ax.calls.clear()
    with pytest.raises(ComputerUseError, match="helper restarted"):
        ax.ax_tree_tool(
            fake_ax,
            {"target": {"pid": 1}, "scope": "e2"},
            None,
            2.0,
            session,
            "s2",
            home=meiva_home(),
            swiftc=None,
        )
    assert not any(name == "ax_tree" for name, _ in fake_ax.calls)
    ax.ax_tree_tool(
        fake_ax, {"target": {"pid": 1}}, None, 2.0, session, "s3", home=meiva_home(), swiftc=None
    )
    assert session.current(pid=1).helper_pid == 200


def test_scoped_tree_resolves_non_last_pid_and_bundle_id(fake_ax: FakeAxHelper) -> None:
    fake_ax.apps = [
        {"pid": 1, "name": "Mail", "bundle_id": "com.apple.mail"},
        {"pid": 2, "name": "Notes", "bundle_id": "com.apple.Notes"},
    ]
    session = AxSession().for_agent(None)
    fake_ax.tree = result(compose_window())
    ax.ax_tree_tool(
        fake_ax, {"target": {"pid": 1}}, None, 2.0, session, "s1", home=meiva_home(), swiftc=None
    )
    notes_tree = result(compose_window())
    notes_tree["app"] = "Notes"
    notes_tree["pid"] = 2
    fake_ax.tree = notes_tree
    ax.ax_tree_tool(
        fake_ax, {"target": {"pid": 2}}, None, 2.0, session, "s2", home=meiva_home(), swiftc=None
    )
    assert session.last_pid == 2

    # Scoped call by bundle_id resolves pid=1 rather than reading last_pid=2.
    fake_ax.tree = result(compose_window())
    ax.ax_tree_tool(
        fake_ax,
        {"target": {"bundle_id": "com.apple.mail"}, "scope": "e2"},
        None,
        2.0,
        session,
        "s3",
        home=meiva_home(),
        swiftc=None,
    )
    last_call = fake_ax.calls[-1][1]
    assert last_call["target"] == {"pid": 1} and last_call["app"] is None


@pytest.mark.parametrize(
    "args,expected_pid",
    [
        ({"target": {"pid": 42}}, 42),
        ({"target": {"bundle_id": "com.apple.mail"}}, 10),
        ({"app": "Mail"}, 10),
        ({"app": "com.apple.mail"}, 10),
        ({}, 10),
    ],
)
def test_resolve_tree_pid_resolves_and_pins_pid(
    fake_ax: FakeAxHelper, args: dict[str, object], expected_pid: int
) -> None:
    fake_ax.apps = [
        {"pid": 10, "name": "Mail", "bundle_id": "com.apple.mail"},
        {"pid": 42, "name": "Notes", "bundle_id": "com.apple.Notes"},
    ]
    original = dict(args)
    session = AxSession().for_agent(None)
    assert ax.resolve_tree_pid(fake_ax, args, session) == expected_pid
    assert args == original


def test_resolve_tree_pid_scope_uses_observed_pid_for_app_and_frontmost(
    fake_ax: FakeAxHelper,
) -> None:
    # Two running Mail processes make unscoped name lookup ambiguous, but a scoped
    # read must still check and pin the previously observed PID.
    fake_ax.apps = [
        {"pid": 10, "name": "Mail", "bundle_id": "com.apple.mail"},
        {"pid": 99, "name": "Mail", "bundle_id": "com.apple.mail.beta"},
    ]
    session = AxSession().for_agent(None)
    table = session.table_for("Mail", 10)
    table.align(compose_window(), scoped=False)

    assert ax.resolve_tree_pid(fake_ax, {"app": "Mail", "scope": "e2"}, session) == 10
    assert ax.resolve_tree_pid(fake_ax, {"scope": "e2"}, session) == 10


@pytest.mark.parametrize(
    "args",
    [
        {"app": "Missing"},
        {"app": "Mail"},  # ambiguous when two apps share the name
        {"target": {"bundle_id": "com.missing.app"}},
        {"target": {"bundle_id": "com.dup.app"}},
        {"app": "Mail", "target": {"pid": 1}},
        {"app": None},
        {"mode": "bogus"},
        {"scope": "bad"},
        {},  # empty frontmost below
    ],
)
def test_resolve_tree_pid_rejects_ambiguous_missing_or_invalid_targets(
    fake_ax: FakeAxHelper, args: dict[str, object]
) -> None:
    fake_ax.frontmost_name = ""
    fake_ax.apps = [
        {"pid": 10, "name": "Mail", "bundle_id": "com.apple.mail"},
        {"pid": 11, "name": "Mail", "bundle_id": "com.dup.app"},
        {"pid": 12, "name": "Other", "bundle_id": "com.dup.app"},
    ]
    session = AxSession().for_agent(None)
    with pytest.raises(ComputerUseError):
        ax.resolve_tree_pid(fake_ax, args, session)


def test_ax_tree_declaration_omits_priority() -> None:
    schema = ax.TOOL_DECLARATIONS[0]["input_schema"]
    assert is_object_dict(schema)
    props = schema["properties"]
    assert is_object_dict(props)
    assert "priority" not in props
