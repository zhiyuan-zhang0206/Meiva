"""Tests for `ax_tree(include_ocr_gap)` (ax_gap.py) and px: clicks (ax_act.py).

Selection of the visual-only text is a pure function of OCR boxes and the
frames the accessibility tree covers. The tool runs against a faked helper and
a faked screen read; real OCR and a real desktop are not involved.
"""

from __future__ import annotations

import json

import pytest

from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.paths import meiva_home
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.computer import ax_gap
from meiva_meta_harness.desktop.computer.ax_gap import Frame, VisualBox
from meiva_meta_harness.desktop.computer.errors import ComputerUseError
from meiva_meta_harness.desktop.computer.mcp_daemon import ComputerMcpDaemon
from meiva_meta_harness.desktop.computer.ocr import OcrItem
from meiva_meta_harness.desktop.computer.tests.slices import (
    FakeDesktopHelper,
    FakeOcr,
    computer_use_config,
    text_block,
)
from meiva_meta_harness.host.permissions_helper.client import AxNode, AxTreeResult
from meiva_meta_harness.host.permissions_helper.wire import (
    ClickResult,
    FrontmostApp,
    PingResult,
    ScreenSize,
)

WINDOW = (0.0, 0.0, 1000.0, 800.0)


def ocr(text: str, x: float, y: float, w: float = 80.0, h: float = 20.0) -> OcrItem:
    return {"text": text, "x": x, "y": y, "w": w, "h": h}


# ── pure selection ──────────────────────────────────────────────────────────


def test_text_inside_an_ax_element_is_not_visual_only() -> None:
    covers = [(10.0, 10.0, 100.0, 40.0)]  # logical points; scale 2 -> physical 20..220
    items = [ocr("Send", 30, 30), ocr("Painted", 600, 400)]
    boxes, hidden = ax_gap.visual_only(items, covers, WINDOW, 2.0)
    assert [b.text for b in boxes] == ["Painted"] and hidden == 0


def test_boxes_are_reported_as_physical_pixel_centers() -> None:
    boxes, _ = ax_gap.visual_only([ocr("A", 100, 100, 60, 20)], [], WINDOW, 2.0)
    assert boxes == [VisualBox("A", 130, 110, 60, 20)]


# ── the tool ────────────────────────────────────────────────────────────────


def _node(
    nid: int,
    parent: int | None,
    role: str,
    frame: Frame,
    *,
    title: str | None = None,
    n: int = 0,
) -> AxNode:
    out: AxNode = {
        "id": nid,
        "fp": f"fp{nid}",
        "depth": 0 if parent is None else 1,
        "n": n,
        "role": role,
        "x": frame[0],
        "y": frame[1],
        "w": frame[2],
        "h": frame[3],
    }
    if parent is not None:
        out["parent"] = parent
    if title is not None:
        out["title"] = title
    return out


class FakeAxHelper(FakeDesktopHelper):
    """A window (1000x800 logical) holding one Send button at (10,20,100,40)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.clicks: list[tuple[float, float]] = []
        nodes = [
            _node(1, None, "AXWindow", WINDOW, title="Compose", n=1),
            _node(2, 1, "AXButton", (10.0, 20.0, 100.0, 40.0), title="Send"),
        ]
        self.tree: AxTreeResult = {
            "app": "Mail",
            "pid": 1,
            "windows": 1,
            "framework": "",
            "ax_enable": "n/a",
            "nodes": nodes,
            "visited": 2,
            "truncated": False,
            "timed_out": False,
            "unreadable": 0,
            "elapsed_ms": 1,
        }

    def ping(self) -> PingResult:
        return {
            "pong": True,
            "preflight_screen": True,
            "ax_trusted": True,
            "ax_tree_v1": True,
            "ax_target_v1": True,
            "ax_pid_tables_v1": True,
        }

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


@pytest.fixture
def gap() -> FakeOcr:
    return FakeOcr([ocr("Send", 30, 30), ocr("Canvas label", 600, 400)])


@pytest.fixture
def clicks(fake_ax: FakeAxHelper) -> FakeAxHelper:
    """The fake itself records the clicks it receives (`clicks.clicks`)."""
    return fake_ax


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


async def test_include_ocr_gap_appends_only_the_text_the_tree_misses(
    fake_ax: FakeAxHelper, gap: FakeOcr
) -> None:
    out = await call(
        ComputerMcpDaemon(
            computer_use_config(),
            sock="/x.sock",
            helper=fake_ax,
            clock=system_clock(),
            home=meiva_home(),
            swiftc=None,
        ),
        "ax_tree",
        {"include_ocr_gap": True},
    )
    # "Send" sits inside the Send button's frame (10,20,100,40 logical, x2); the canvas label does not.
    tree = out["tree"]
    assert isinstance(tree, str)
    assert '[px:1] text "Canvas label" @640,410 80x20' in tree
    assert "[px:2]" not in tree and 'text "Send"' not in tree
    assert out["visual_only"] == 1 and "ocr_gap_error" not in out


async def test_ocr_failure_is_soft_the_tree_is_still_returned(fake_ax: FakeAxHelper) -> None:
    FakeOcr(error="swiftc not found on PATH")
    out = await call(
        ComputerMcpDaemon(
            computer_use_config(),
            sock="/x.sock",
            helper=fake_ax,
            clock=system_clock(),
            home=meiva_home(),
            swiftc=None,
        ),
        "ax_tree",
        {"include_ocr_gap": True},
    )
    tree = out["tree"]
    ocr_gap_error = out["ocr_gap_error"]
    assert isinstance(tree, str) and isinstance(ocr_gap_error, str)
    assert tree.startswith("[e1] window") and "swiftc not found on PATH" in ocr_gap_error


async def test_the_gap_needs_a_whole_window_read(fake_ax: FakeAxHelper, gap: FakeOcr) -> None:
    with pytest.raises(ComputerUseError, match="drop scope"):
        await call(
            ComputerMcpDaemon(
                computer_use_config(),
                sock="/x.sock",
                helper=fake_ax,
                clock=system_clock(),
                home=meiva_home(),
                swiftc=None,
            ),
            "ax_tree",
            {"include_ocr_gap": True, "scope": "e1"},
        )


async def test_a_px_press_clicks_the_text_center_in_logical_points(
    fake_ax: FakeAxHelper, gap: FakeOcr, clicks: FakeAxHelper
) -> None:
    daemon = ComputerMcpDaemon(
        computer_use_config(),
        sock="/x.sock",
        helper=fake_ax,
        clock=system_clock(),
        home=meiva_home(),
        swiftc=None,
    )
    await call(daemon, "ax_tree", {"include_ocr_gap": True})
    out = await call(daemon, "ax_act", {"id": "px:1", "action": "press"})
    assert clicks.clicks == [(320.0, 205.0)]
    assert out == {
        "element": "px:1",
        "action": "press",
        "completed": True,
        "label": "Canvas label",
        "x": 640,
        "y": 410,
    }


@pytest.mark.parametrize(
    "args",
    [
        {"id": "px:1", "action": "set_value", "value": "x"},
        {"id": "px:1", "action": "focus"},
        {"id": "px:9", "action": "press"},
    ],
)
async def test_px_elements_only_press_and_only_the_latest_ones(
    fake_ax: FakeAxHelper,
    gap: FakeOcr,
    clicks: FakeAxHelper,
    args: dict[str, object],
) -> None:
    daemon = ComputerMcpDaemon(
        computer_use_config(),
        sock="/x.sock",
        helper=fake_ax,
        clock=system_clock(),
        home=meiva_home(),
        swiftc=None,
    )
    await call(daemon, "ax_tree", {"include_ocr_gap": True})
    with pytest.raises(ComputerUseError):
        await call(daemon, "ax_act", args)
    assert clicks.clicks == []


async def test_a_later_ax_tree_without_the_gap_retires_the_px_ids(
    fake_ax: FakeAxHelper, gap: FakeOcr, clicks: FakeAxHelper
) -> None:
    daemon = ComputerMcpDaemon(
        computer_use_config(),
        sock="/x.sock",
        helper=fake_ax,
        clock=system_clock(),
        home=meiva_home(),
        swiftc=None,
    )
    await call(daemon, "ax_tree", {"include_ocr_gap": True})
    await call(daemon, "ax_tree")
    with pytest.raises(ComputerUseError, match="unknown visual element px:1"):
        await call(daemon, "ax_act", {"id": "px:1", "action": "press"})
    assert clicks.clicks == []
