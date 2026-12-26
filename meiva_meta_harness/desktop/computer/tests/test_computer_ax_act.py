"""Tests for stable element ids (ax_ids.py) and the `ax_act` tool (ax_act.py).

`FakeAxApp` simulates the helper's side of the contract: every walk numbers the
nodes afresh (raw ids), the raw ids of the latest walk are the only ones that
can be acted on, and an element that left the window or changed answers
`stale`. The real accessibility calls are not exercised here.
"""

from __future__ import annotations

import json
from typing import NotRequired, TypedDict

import pytest

from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.paths import meiva_home
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.host.permissions_helper.client import (
    AxActResult,
    AxNode,
    AxTreeResult,
    PermissionsHelperError,
)
from meiva_meta_harness.host.permissions_helper.wire import (
    ClickResult,
    FrontmostApp,
    PingResult,
    ScreenSize,
)

from .. import ax_act as ax_action_tools
from .. import ax_tools
from ..ax_ids import AgentAxSession, AxIdTable, AxSession
from ..errors import ComputerUseError
from ..mcp_daemon import ComputerMcpDaemon
from .slices import AuditLog, FakeDesktopHelper, computer_use_config, text_block
from .slices import audit_log as audit_log

TYPED_TEXT = "hunter2-s3cret"


class _Element(TypedDict):
    fp: str
    role: str
    parent: str | None
    title: str
    frame: tuple[float, float, float, float]
    actions: NotRequired[list[str]]
    settable: NotRequired[bool]


def el(
    fp: str,
    role: str,
    parent: str | None,
    title: str = "",
    *,
    actions: list[str] | None = None,
    settable: bool | None = None,
) -> _Element:
    item: _Element = {
        "fp": fp,
        "role": role,
        "parent": parent,
        "title": title,
        "frame": (10, 20, 100, 40),
    }
    if actions is not None:
        item["actions"] = actions
    if settable is not None:
        item["settable"] = settable
    return item


# meiva:note
# The capabilities the fake helper advertises in its ping.
class _Caps(TypedDict, total=False):
    ax_tree_v1: bool
    ax_act_v1: bool
    ax_act_v2: bool
    ax_target_v1: bool
    ax_pid_tables_v1: bool


class FakeAxApp(FakeDesktopHelper):
    """The helper's per-PID element tables and globally monotonic raw ids."""

    def __init__(self) -> None:
        self.clicks: list[tuple[float, float]] = []
        self.elements: list[_Element] = [
            el("win", "AXWindow", None, "Compose"),
            el("send", "AXButton", "win", "Send", actions=["AXPress"]),
            el("to", "AXTextField", "win", "To", settable=True),
            el("note", "AXStaticText", "win", "Footer"),
        ]
        self.pid = 4242
        self.helper_pid: int | None = None
        self.next_raw = 100
        self.tables: dict[int, dict[int, str]] = {}
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.acted: list[tuple[str, str, str | None]] = []
        self.caps: _Caps = {
            "ax_tree_v1": True,
            "ax_act_v1": True,
            "ax_act_v2": True,
            "ax_target_v1": True,
            "ax_pid_tables_v1": True,
        }
        self.unanswered = False
        self.act_error: str | None = None

    @property
    def table(self) -> dict[int, str]:
        return self.tables.get(self.pid, {})

    @table.setter
    def table(self, value: dict[int, str]) -> None:
        self.tables[self.pid] = value

    # -- scripting
    def remove(self, fp: str) -> None:
        self.elements = [e for e in self.elements if e["fp"] != fp]

    def add(self, element: _Element) -> None:
        self.elements.append(element)

    def forget_table(self) -> None:
        """Another walk replaced the helper's table for the current PID."""
        self.tables[self.pid] = {}

    # -- helper surface
    def ping(self) -> PingResult:
        out: PingResult = {"pong": True, "preflight_screen": True, "ax_trusted": True, **self.caps}
        if self.helper_pid is not None:
            out["pid"] = self.helper_pid
        return out

    def frontmost_app(self) -> FrontmostApp:
        return {"app": "Mail"}

    def click(
        self,
        x: float,
        y: float,
        *,
        double: bool = False,
        button: str = "left",
        click_count: int | None = None,
        modifiers: list[str] | None = None,
        duration_ms: float | None = None,
    ) -> ClickResult:
        del double, button, click_count, modifiers, duration_ms
        self.clicks.append((x, y))
        return {"clicked": {"x": x, "y": y}, "double": False}

    def screen_size(self) -> ScreenSize:
        return {"x": 0.0, "y": 0.0, "w": 1512.0, "h": 982.0, "scale": 2.0}

    def _walk_members(
        self, target_pid: int, scope: int | None
    ) -> tuple[dict[int, str], list[_Element]]:
        pid_table = self.tables.setdefault(target_pid, {})
        if scope is None:
            fresh: dict[int, str] = {}
            self.tables[target_pid] = fresh
            return fresh, list(self.elements)
        top = pid_table[scope]
        return pid_table, [e for e in self.elements if e["fp"] == top or self._under(e, top)]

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
        raw_target_pid = target["pid"] if target is not None and "pid" in target else self.pid
        assert isinstance(raw_target_pid, int) and not isinstance(raw_target_pid, bool)
        pid_table, members = self._walk_members(raw_target_pid, scope)
        raw_of: dict[str, int] = {}
        nodes: list[AxNode] = []
        for depth_first in members:
            raw = self.next_raw
            self.next_raw += 1
            raw_of[depth_first["fp"]] = raw
            pid_table[raw] = depth_first["fp"]
            x, y, w, h = depth_first["frame"]
            node: AxNode = {
                "id": raw,
                "fp": depth_first["fp"],
                "depth": 0 if depth_first["parent"] is None else 1,
                "n": sum(1 for e in self.elements if e["parent"] == depth_first["fp"]),
                "role": depth_first["role"],
                "title": depth_first["title"],
                "actions": depth_first.get("actions", []),
                "x": x,
                "y": y,
                "w": w,
                "h": h,
            }
            parent_fp = depth_first["parent"]
            if parent_fp is not None and parent_fp in raw_of:
                node["parent"] = raw_of[parent_fp]
            nodes.append(node)
        return {
            "app": app or "Mail",
            "pid": raw_target_pid,
            "windows": 1,
            "framework": "",
            "ax_enable": "n/a",
            "nodes": nodes,
            "visited": len(nodes),
            "truncated": False,
            "timed_out": False,
            "unreadable": 0,
            "elapsed_ms": 1,
        }

    def _under(self, element: _Element, top: str) -> bool:
        return element["parent"] == top

    def ax_act(
        self,
        app: str,
        raw_id: int,
        action: str,
        *,
        pid: int | None = None,
        value: str | None = None,
        native_action: str | None = None,
        text: str | None = None,
        prefix: str | None = None,
        suffix: str | None = None,
        selection_type: str | None = None,
        timeout_ms: int = 2000,
    ) -> AxActResult:
        self.calls.append(
            (
                "ax_act",
                {
                    "app": app,
                    "raw_id": raw_id,
                    "action": action,
                    "pid": pid,
                    "value": value,
                    "native_action": native_action,
                    "text": text,
                    "prefix": prefix,
                    "suffix": suffix,
                    "selection_type": selection_type,
                    "timeout_ms": timeout_ms,
                },
            )
        )
        target_pid = self.pid if pid is None else pid
        fp = self.tables.get(target_pid, {}).get(raw_id)
        found = next((e for e in self.elements if e["fp"] == fp), None)
        if found is None:
            return {"completed": False, "stale": True}
        if self.act_error is not None:
            raise PermissionsHelperError(self.act_error)
        self.acted.append((found["fp"], action, value))
        x, y, w, h = found["frame"]
        out: AxActResult = {
            "action": action,
            "completed": not self.unanswered,
            "role": found["role"],
            "label": found["title"],
            "x": x,
            "y": y,
            "w": w,
            "h": h,
        }
        if self.unanswered:
            out["unanswered"] = True
        return out


@pytest.fixture
def app() -> FakeAxApp:
    return FakeAxApp()


@pytest.fixture
def daemon(app: FakeAxApp) -> ComputerMcpDaemon:
    return ComputerMcpDaemon(
        computer_use_config(),
        sock="/nonexistent-test.sock",
        helper=app,
        clock=system_clock(),
        home=meiva_home(),
        swiftc=None,
    )


async def call(
    daemon: ComputerMcpDaemon, tool: str, args: dict[str, object] | None = None
) -> dict[str, object]:
    resp = await daemon._dispatch(
        {
            "id": 1,
            "method": "call_tool",
            "tool": tool,
            "args": args or {},
            "agent_id": str(agent_uuid(7)),
        }
    )
    if resp["ok"] is False:
        raise ComputerUseError(resp["error"])
    res = resp["result"]
    assert isinstance(res, dict)
    parsed = object_of(json.loads, text_block(res))
    assert is_object_dict(parsed)
    return parsed


def _tree_text(result: dict[str, object]) -> str:
    tree = result["tree"]
    assert isinstance(tree, str)
    return tree


def ids_in(tree: str) -> dict[str, str]:
    """label -> element id for the lines of a rendered tree."""
    out: dict[str, str] = {}
    for line in tree.splitlines():
        head, _, rest = line.strip().partition(" ")
        if '"' in rest:
            out[rest.split('"')[1]] = head.strip("[]")
    return out


# ── ax_ids: alignment ───────────────────────────────────────────────────────


def raw_node(raw: int, fp: str, parent: int | None = None) -> AxNode:
    node: AxNode = {"id": raw, "fp": fp, "depth": 0, "n": 0}
    if parent is not None:
        node["parent"] = parent
    return node


def test_same_fingerprint_keeps_its_id_across_walks_and_new_ones_get_new_ids() -> None:
    table = AxIdTable(app="Mail", pid=1)
    first = table.align([raw_node(10, "a"), raw_node(11, "b", 10)], scoped=False)
    assert [n["id"] for n in first] == [1, 2] and first[1].get("parent") == 1
    second = table.align(
        [raw_node(50, "c"), raw_node(51, "b", 50), raw_node(52, "a", 51)], scoped=False
    )
    assert [n["id"] for n in second] == [3, 2, 1]
    assert second[1].get("parent") == 3 and second[2].get("parent") == 2
    assert table.raw_of(1) == 52 and table.raw_of(2) == 51


def test_an_element_that_left_the_walk_loses_its_raw_id_but_keeps_its_stable_id() -> None:
    table = AxIdTable(app="Mail", pid=1)
    table.align([raw_node(1, "a"), raw_node(2, "b", 1)], scoped=False)
    table.align([raw_node(9, "a")], scoped=False)
    with pytest.raises(ComputerUseError, match="not in the latest ax_tree"):
        table.raw_of(2)
    table.align([raw_node(20, "a"), raw_node(21, "b", 20)], scoped=False)
    assert table.raw_of(2) == 21  # scrolled back: same id


def test_a_scoped_walk_refreshes_only_its_subtree() -> None:
    table = AxIdTable(app="Mail", pid=1)
    table.align([raw_node(1, "a"), raw_node(2, "b", 1), raw_node(3, "c", 1)], scoped=False)
    table.align([raw_node(30, "b"), raw_node(31, "d", 30)], scoped=True)
    assert table.raw_of(2) == 30 and table.raw_of(1) == 1 and table.raw_of(3) == 3
    assert table.entry(4).fp == "d"


def test_a_fingerprint_collision_inside_one_walk_never_shares_an_id() -> None:
    table = AxIdTable(app="Mail", pid=1)
    out = table.align([raw_node(1, "dup"), raw_node(2, "dup", 1)], scoped=False)
    assert out[0]["id"] != out[1]["id"]


def test_unknown_ids_fail_with_the_instruction() -> None:
    with pytest.raises(ComputerUseError, match="call ax_tree first"):
        AxIdTable(app="Mail", pid=1).entry(5)


def test_per_agent_and_per_pid_tables_are_isolated_and_bounded() -> None:
    container = AxSession(max_agents=2, max_pids=2)
    a1 = container.for_agent(agent_uuid(1))
    a2 = container.for_agent(agent_uuid(2))
    assert container.for_agent(agent_uuid(1)) is a1
    assert a1 is not a2

    first = a1.table_for("Mail", 1)
    first.align([raw_node(1, "a")], scoped=False)
    a1.visual = {1: (10, 20, "A1")}
    a1.visual_scale = 2.0
    assert a1.table_for("Mail", 1) is first
    assert a1.table_for("Notes", 1) is not first
    second = a1.table_for("Mail", 2)
    assert a1.last_pid == 2
    assert a1.current("Notes") is a1.current(pid=1)
    assert a1.current() is second
    assert a2.last_pid is None and a2.visual == {} and a2.visual_scale == 1.0
    with pytest.raises(ComputerUseError, match="call ax_tree first"):
        a2.current()

    # max_pids=2 evicts the LRU PID (pid=1); pid=2 stays live.
    a1.table_for("Safari", 3)
    with pytest.raises(ComputerUseError, match="call ax_tree first"):
        a1.current(pid=1)
    assert a1.current(pid=2) is second

    # max_agents=2 evicts the LRU agent (a1); touching a2 first protects it.
    assert container.for_agent(agent_uuid(2)) is a2
    a3 = container.for_agent(agent_uuid(3))
    assert a3 is not a1
    assert container.for_agent(agent_uuid(2)) is a2
    assert container.for_agent(agent_uuid(1)) is not a1


def test_cross_agent_unscoped_walk_makes_same_pid_stale_without_misclick() -> None:
    helper = FakeAxApp()
    container = AxSession()
    a1 = container.for_agent(agent_uuid(1))
    a2 = container.for_agent(agent_uuid(2))

    # Agent 1 reads Mail (pid=4242) and Notes (pid=9000).
    helper.pid = 4242
    mail_tree = ax_tools.ax_tree_tool(
        helper,
        {"target": {"pid": 4242}},
        agent_uuid(1),
        2.0,
        a1,
        "s1",
        home=meiva_home(),
        swiftc=None,
    )
    send_id = ids_in(_tree_text(mail_tree))["Send"]

    # Agent 2 reads Mail (pid=4242) unscoped, wiping pid 4242's raw ids in the helper
    # and assigning strictly higher raw ids.
    ax_tools.ax_tree_tool(
        helper,
        {"target": {"pid": 4242}},
        agent_uuid(2),
        2.0,
        a2,
        "s2",
        home=meiva_home(),
        swiftc=None,
    )

    # Agent 1's old raw id is rejected as stale by the helper — never mis-clicks.
    with pytest.raises(ComputerUseError, match="gone or changed"):
        ax_action_tools.ax_act_tool(
            helper, {"id": send_id, "action": "press"}, agent_uuid(1), 2.0, a1
        )
    assert helper.acted == []

    # Meanwhile Agent 2's fresh walk of pid 4242 still works, and a walk of another
    # PID (9000) does not invalidate Agent 2's pid 4242 table.
    a2_tree = ax_tools.ax_tree_tool(
        helper,
        {"target": {"pid": 4242}},
        agent_uuid(2),
        2.0,
        a2,
        "s3",
        home=meiva_home(),
        swiftc=None,
    )
    a2_send = ids_in(_tree_text(a2_tree))["Send"]
    ax_tools.ax_tree_tool(
        helper,
        {"target": {"pid": 9000}},
        agent_uuid(1),
        2.0,
        a1,
        "s4",
        home=meiva_home(),
        swiftc=None,
    )
    out = ax_action_tools.ax_act_tool(
        helper, {"id": a2_send, "action": "press"}, agent_uuid(2), 2.0, a2
    )
    assert out["completed"] is True and helper.acted == [("send", "press", None)]


def test_helper_restart_rejects_cached_raw_ids_before_acting() -> None:
    helper = FakeAxApp()
    helper.helper_pid = 500
    session = AxSession().for_agent(agent_uuid(1))
    tree = ax_tools.ax_tree_tool(
        helper,
        {"target": {"pid": 4242}},
        agent_uuid(1),
        2.0,
        session,
        "s1",
        home=meiva_home(),
        swiftc=None,
    )
    send_id = ids_in(_tree_text(tree))["Send"]

    # Simulate helper restart: PID changes and raw id counter resets to 100.
    helper.helper_pid = 501
    helper.next_raw = 100
    helper.calls.clear()
    with pytest.raises(ComputerUseError, match="helper restarted"):
        ax_action_tools.ax_act_tool(
            helper, {"id": send_id, "action": "press"}, agent_uuid(1), 2.0, session
        )
    assert helper.calls == [] and helper.acted == []


def test_ax_act_requires_ax_pid_tables_v1_capability() -> None:
    helper = FakeAxApp()
    session = AxSession().for_agent(agent_uuid(1))
    tree = ax_tools.ax_tree_tool(
        helper,
        {"target": {"pid": 4242}},
        agent_uuid(1),
        2.0,
        session,
        "s1",
        home=meiva_home(),
        swiftc=None,
    )
    send_id = ids_in(_tree_text(tree))["Send"]
    helper.caps.pop("ax_pid_tables_v1")
    helper.calls.clear()
    with pytest.raises(ComputerUseError, match="predates ax_act"):
        ax_action_tools.ax_act_tool(
            helper, {"id": send_id, "action": "press"}, agent_uuid(1), 2.0, session
        )
    assert helper.calls == [] and helper.acted == []


def test_ax_act_declaration_omits_priority() -> None:
    schema = ax_action_tools.TOOL_DECLARATIONS[0]["input_schema"]
    assert is_object_dict(schema)
    props = schema["properties"]
    assert is_object_dict(props)
    assert "priority" not in props


# ── ax_act ──────────────────────────────────────────────────────────────────


async def test_actions_pin_the_pid_of_the_observed_tree(
    daemon: ComputerMcpDaemon, app: FakeAxApp
) -> None:
    tree = await call(daemon, "ax_tree", {"app": "Mail"})
    original_pid = app.pid
    app.pid = original_pid + 1
    await call(daemon, "ax_act", {"id": ids_in(_tree_text(tree))["Send"], "action": "press"})
    assert app.calls[-1][1]["pid"] == original_pid


async def test_pid_pinning_requires_helper_support_before_any_action(
    daemon: ComputerMcpDaemon, app: FakeAxApp
) -> None:
    tree = await call(daemon, "ax_tree", {"app": "Mail"})
    app.caps.pop("ax_target_v1")
    app.calls.clear()
    with pytest.raises(ComputerUseError, match="predates ax_act"):
        await call(daemon, "ax_act", {"id": ids_in(_tree_text(tree))["Send"], "action": "press"})
    assert app.calls == [] and app.acted == []


async def test_press_acts_on_the_element_and_reports_its_center_in_physical_pixels(
    app: FakeAxApp, daemon: ComputerMcpDaemon
) -> None:
    ids = ids_in(_tree_text(await call(daemon, "ax_tree", {"app": "Mail"})))
    out = await call(daemon, "ax_act", {"id": ids["Send"], "action": "press"})
    assert app.acted == [("send", "press", None)]
    assert out == {
        "element": ids["Send"],
        "action": "press",
        "completed": True,
        "role": "AXButton",
        "label": "Send",
        "x": 120,
        "y": 80,
    }


async def test_a_stale_raw_id_requires_observation_without_rewalking_or_acting(
    app: FakeAxApp, daemon: ComputerMcpDaemon
) -> None:
    ids = ids_in(_tree_text(await call(daemon, "ax_tree", {"app": "Mail"})))
    app.forget_table()  # the helper's table was replaced since
    app.calls.clear()
    with pytest.raises(ComputerUseError, match="call ax_tree again"):
        await call(daemon, "ax_act", {"id": ids["Send"], "action": "press"})
    assert [name for name, _ in app.calls] == ["ax_act"]
    assert app.acted == []


async def test_an_element_that_is_gone_is_never_guessed_at(
    app: FakeAxApp, daemon: ComputerMcpDaemon
) -> None:
    ids = ids_in(_tree_text(await call(daemon, "ax_tree", {"app": "Mail"})))
    app.remove("send")
    with pytest.raises(ComputerUseError, match="gone or changed"):
        await call(daemon, "ax_act", {"id": ids["Send"], "action": "press"})
    assert app.acted == []


async def test_unknown_id_and_missing_walk_fail_before_any_helper_call(
    app: FakeAxApp, daemon: ComputerMcpDaemon
) -> None:
    with pytest.raises(ComputerUseError, match="call ax_tree first"):
        await call(daemon, "ax_act", {"id": "e1", "action": "press"})
    await call(daemon, "ax_tree", {"app": "Mail"})
    app.calls.clear()
    with pytest.raises(ComputerUseError, match="unknown element e99"):
        await call(daemon, "ax_act", {"id": "e99", "action": "press"})
    assert app.calls == []


async def test_an_unanswered_action_is_reported_as_possibly_done(
    app: FakeAxApp, daemon: ComputerMcpDaemon
) -> None:
    ids = ids_in(_tree_text(await call(daemon, "ax_tree", {"app": "Mail"})))
    app.unanswered = True
    out = await call(daemon, "ax_act", {"id": ids["Send"], "action": "press"})
    note = out["note"]
    assert isinstance(note, str)
    assert out["completed"] is False and "may still have run" in note


@pytest.mark.parametrize(
    "args",
    [
        {"id": "12", "action": "press"},
        {"id": "e1", "action": "click"},
    ],
)
async def test_bad_arguments_are_rejected_before_the_helper(
    app: FakeAxApp, daemon: ComputerMcpDaemon, args: dict[str, object]
) -> None:
    with pytest.raises(ComputerUseError):
        await call(daemon, "ax_act", args)
    assert app.calls == []


# ── set_value and the audit trail ───────────────────────────────────────────


async def test_set_value_reaches_the_field_and_is_not_echoed_or_audited(
    app: FakeAxApp, daemon: ComputerMcpDaemon, audit_log: AuditLog
) -> None:
    ids = ids_in(_tree_text(await call(daemon, "ax_tree", {"app": "Mail"})))
    out = await call(
        daemon, "ax_act", {"id": ids["To"], "action": "set_value", "value": TYPED_TEXT}
    )
    assert app.acted == [("to", "set_value", TYPED_TEXT)]
    assert TYPED_TEXT not in json.dumps(out)
    acted = [e for e in audit_log if e["payload"]["action"] == "ax_act"]
    assert [e["payload"]["outcome"] for e in acted] == ["ok"]
    assert acted[0]["payload"]["coords"] == "120,80,set_value"
    assert TYPED_TEXT not in json.dumps(list(audit_log), default=str)


async def test_a_failed_set_value_leaves_the_value_out_of_the_audit_too(
    app: FakeAxApp, daemon: ComputerMcpDaemon, audit_log: AuditLog
) -> None:
    ids = ids_in(_tree_text(await call(daemon, "ax_tree", {"app": "Mail"})))
    app.act_error = "element value is not settable"
    with pytest.raises(ComputerUseError):
        await call(
            daemon, "ax_act", {"id": ids["Footer"], "action": "set_value", "value": TYPED_TEXT}
        )
    failed = [e for e in audit_log if e["payload"]["action"] == "ax_act"]
    assert [e["payload"]["outcome"] for e in failed] == ["error"]
    assert TYPED_TEXT not in json.dumps(list(audit_log), default=str)


async def test_perform_action_forwards_a_reported_platform_identifier(
    app: FakeAxApp, daemon: ComputerMcpDaemon
) -> None:
    app.elements[1]["actions"] = ["AXIncrement", "AXCustomApplicationAction"]
    ids = ids_in(_tree_text(await call(daemon, "ax_tree", {"app": "Mail"})))
    out = await call(
        daemon,
        "ax_act",
        {
            "id": ids["Send"],
            "action": "perform_action",
            "native_action": "AXCustomApplicationAction",
        },
    )
    assert app.calls[-1][1]["native_action"] == "AXCustomApplicationAction"
    assert out["action"] == "perform_action" and out["completed"] is True
    assert out["native_action"] == "AXCustomApplicationAction"


@pytest.mark.parametrize("selection", [None, "text", "cursor_before", "cursor_after"])
async def test_select_text_forwards_matching_context_without_echoing_or_auditing_it(
    app: FakeAxApp,
    daemon: ComputerMcpDaemon,
    audit_log: AuditLog,
    selection: str | None,
) -> None:
    ids = ids_in(_tree_text(await call(daemon, "ax_tree", {"app": "Mail"})))
    args: dict[str, object] = {
        "id": ids["To"],
        "action": "select_text",
        "text": TYPED_TEXT,
        "prefix": "",
        "suffix": "after-private",
    }
    if selection is not None:
        args["selection_type"] = selection
    out = await call(daemon, "ax_act", args)
    sent = app.calls[-1][1]
    assert (sent["text"], sent["prefix"], sent["suffix"], sent["selection_type"]) == (
        TYPED_TEXT,
        "",
        "after-private",
        selection or "text",
    )
    assert TYPED_TEXT not in json.dumps(out) + json.dumps(list(audit_log), default=str)
    assert "after-private" not in json.dumps(out) + json.dumps(list(audit_log), default=str)
    acted = [e for e in audit_log if e["payload"]["action"] == "ax_act"]
    assert acted[0]["payload"]["coords"] == "120,80,select_text"


@pytest.mark.parametrize(
    "action,extra",
    [
        ("select_text", {"text": "private"}),
        ("perform_action", {"native_action": "AXIncrement"}),
    ],
)
async def test_extended_actions_require_new_helper_capability_before_any_action(
    app: FakeAxApp, daemon: ComputerMcpDaemon, action: str, extra: dict[str, str]
) -> None:
    ids = ids_in(_tree_text(await call(daemon, "ax_tree", {"app": "Mail"})))
    app.caps.pop("ax_act_v2")
    app.calls.clear()
    with pytest.raises(ComputerUseError, match="predates ax_act"):
        await call(daemon, "ax_act", {"id": ids["To"], "action": action, **extra})
    assert app.calls == [] and app.acted == []


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"text": ""},
        {"text": None},
        {"text": 12},
        {"text": "x" * 10_001},
        {"text": "private", "prefix": None},
        {"text": "private", "suffix": 3},
        {"text": "private", "selection_type": None},
        {"text": "private", "selection_type": "replace"},
        {"text": "private", "selection_type": ["text"]},
        {"text": "private", "native_action": "AXPress"},
        {"text": "private", "value": "other-private"},
    ],
)
async def test_invalid_selection_arguments_fail_without_content_leak_or_helper_call(
    app: FakeAxApp, daemon: ComputerMcpDaemon, extra: dict[str, object]
) -> None:
    with pytest.raises(ComputerUseError) as error:
        await call(daemon, "ax_act", {"id": "e1", "action": "select_text", **extra})
    assert "private" not in str(error.value)
    assert app.calls == []


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"native_action": ""},
        {"native_action": 2},
        {"native_action": "AXPress", "text": "private"},
    ],
)
async def test_invalid_platform_action_arguments_fail_before_helper(
    app: FakeAxApp, daemon: ComputerMcpDaemon, extra: dict[str, object]
) -> None:
    with pytest.raises(ComputerUseError):
        await call(daemon, "ax_act", {"id": "e1", "action": "perform_action", **extra})
    assert app.calls == []


async def test_a_failed_selection_keeps_text_and_context_out_of_the_audit(
    app: FakeAxApp, daemon: ComputerMcpDaemon, audit_log: AuditLog
) -> None:
    ids = ids_in(_tree_text(await call(daemon, "ax_tree", {"app": "Mail"})))
    app.act_error = "text selection is ambiguous; add prefix or suffix"
    with pytest.raises(ComputerUseError, match="ambiguous"):
        await call(
            daemon,
            "ax_act",
            {
                "id": ids["To"],
                "action": "select_text",
                "text": TYPED_TEXT,
                "prefix": "private-context",
            },
        )
    assert TYPED_TEXT not in json.dumps(
        list(audit_log), default=str
    ) and "private-context" not in json.dumps(list(audit_log), default=str)
    assert [e["payload"]["outcome"] for e in audit_log if e["payload"]["action"] == "ax_act"] == [
        "error"
    ]


@pytest.mark.parametrize(
    "extra", [{"text": "private"}, {"native_action": None}, {"selection_type": "text"}]
)
def test_visual_ids_reject_ax_only_fields_before_any_foreground_click(
    extra: dict[str, object],
) -> None:
    helper = FakeAxApp()
    session = AgentAxSession()
    session.visual = {1: (10, 20, "Label")}
    with pytest.raises(ComputerUseError, match="only support action=press"):
        ax_action_tools.ax_act_tool(
            helper, {"id": "px:1", "action": "press", **extra}, agent_uuid(1), 1.0, session
        )
    assert helper.clicks == []
