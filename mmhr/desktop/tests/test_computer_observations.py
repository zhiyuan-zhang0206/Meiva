from __future__ import annotations

import json

import pytest

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from meiva.support.context.tests.agents import agent_uuid

from ..computer.protocol import Response
from ..computer.tests.slices import FakeOcr, text_block
from .test_computer_input import Desktop
from .test_computer_input import desktop as desktop


def payload(response: Response) -> dict[str, object]:
    assert response["ok"] is True, response
    raw = response["result"]
    assert is_object_dict(raw)
    decoded = object_of(json.loads, text_block(raw))
    assert is_object_dict(decoded)
    return decoded


async def test_region_snapshot_preserves_global_scale_and_ocr_cache(
    desktop: Desktop,
) -> None:
    desktop.daemon._state.scale = 1
    desktop.daemon._state.ocr_cache[agent_uuid(7)] = {
        "items": [{"text": "previous whole-screen text", "x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}]
    }
    FakeOcr([{"text": "region text", "x": 10.0, "y": 20.0}])
    result = payload(
        await desktop.call(
            "snapshot", {"region": {"x": 100, "y": 150, "w": 200, "h": 100}, "include_ocr": True}
        )
    )
    assert result["source"] == "region"
    assert result["frame"] == {
        "coordinate_space": "region_pixels",
        "origin": {"x": 100, "y": 150},
        "scale": 2,
        "pixels": {"width": 400, "height": 200},
    }
    assert desktop.daemon._state.scale == 1
    assert desktop.daemon._state.ocr_cache[agent_uuid(7)].get("items") == [
        {"text": "previous whole-screen text", "x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
    ]
    ocr = result["ocr"]
    assert is_object_list(ocr) and is_object_dict(ocr[0])
    assert ocr[0]["text"] == "region text"
    assert (await desktop.call("click", {"x": 40, "y": 20, "frame": result["frame"]}))["ok"] is True
    assert (desktop.action("click")["x"], desktop.action("click")["y"]) == (120, 160)


async def test_window_snapshot_carries_identity_and_never_moves_the_pointer(
    desktop: Desktop,
) -> None:
    result = payload(await desktop.call("snapshot", {"target": {"pid": 77, "window_id": 42}}))
    assert result["source"] == "window"
    frame = result["frame"]
    assert is_object_dict(frame)
    assert frame["target"] == {"pid": 77, "window_id": 42}
    assert frame["coordinate_space"] == "window_pixels"
    assert frame["origin"] == {"x": 30, "y": 40}
    assert desktop.action("screencapture_window")["pid"] == 77
    response = await desktop.call("move", {"x": 1, "y": 1, "frame": frame})
    assert response["ok"] is False and "only a single left click" in response["error"]
    assert (await desktop.call("click", {"x": 1, "y": 1, "frame": frame}))["ok"] is True
    assert (desktop.action("bg_click")["x"], desktop.action("bg_click")["y"]) == (0.5, 0.5)
    assert not any(req["method"] in {"click", "move"} for req in desktop.requests)
    assert desktop.daemon._state.scale == 2 and desktop.daemon._state.pointer is None


@pytest.mark.parametrize("target", [{"pid": 77}, {"bundle_id": "org.test.target"}])
async def test_focus_app_is_explicit_and_forwards_one_identity(
    desktop: Desktop, target: dict[str, object]
) -> None:
    result = payload(await desktop.call("focus_app", {"target": target}))
    assert result == {"focused": True, "pid": 77}
    assert desktop.action("focus_app") == {"id": 1, "method": "focus_app", **target}


@pytest.mark.parametrize(
    "tool,args",
    [
        (
            "snapshot",
            {"region": {"x": 0, "y": 0, "w": 10, "h": 10}, "target": {"pid": 77, "window_id": 42}},
        ),
        ("snapshot", {"region": {"x": 0, "y": 0, "w": 0, "h": 10}}),
        ("snapshot", {"region": {"x": 999, "y": 0, "w": 10, "h": 10}}),
        ("snapshot", {"region": {"x": 0, "y": 0, "w": 10, "h": 10}, "include_ax": True}),
        ("snapshot", {"target": {"pid": True, "window_id": 42}}),
        ("snapshot", {"target": {"pid": 77, "window_id": 0}}),
        ("focus_app", {"target": {"pid": 77, "bundle_id": "org.test.target"}}),
        ("focus_app", {"target": {"pid": True}}),
        ("focus_app", {"target": {"bundle_id": " "}}),
        ("list_windows", {"app": True}),
    ],
)
async def test_observation_selectors_fail_before_capture_or_focus(
    desktop: Desktop, tool: str, args: dict[str, object]
) -> None:
    assert (await desktop.call(tool, args))["ok"] is False
    assert not any(
        req["method"]
        in {"screencapture_region", "screencapture_window", "focus_app", "list_windows"}
        for req in desktop.requests
    )


_REGION = {"x": 0, "y": 0, "w": 10, "h": 10}
_WINDOW = {"pid": 77, "window_id": 42}


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        ({"max_edge": 800}, "max_edge needs inline_image=true"),
        ({"max_edge": 800, "inline_image": False}, "max_edge needs inline_image=true"),
        *(
            ({"inline_image": True, "max_edge": edge}, "max_edge must be an integer")
            for edge in (255, 2577, 0, -800, True, 800.0, "800")
        ),
        *(
            ({flag: value}, f"{flag} must be a boolean")
            for flag in ("inline_image", "include_ax_tree")
            for value in ("true", 1, 0, None)
        ),
        ({"inline_image": True, "include_ocr": True}, "cannot be combined with include_ocr"),
        ({"inline_image": True, "include_ax": True}, "cannot be combined with include_ocr"),
        ({"include_ax_tree": True, "region": _REGION}, "include_ax_tree is available only"),
        ({"include_ax_tree": True, "target": _WINDOW}, "include_ax_tree is available only"),
        # An otherwise valid tree request does not reach the front-app lookup first.
        ({"include_ax_tree": True, "max_edge": 800}, "max_edge needs inline_image=true"),
        (
            {"include_ax_tree": True, "inline_image": True, "max_edge": 9999},
            "max_edge must be an integer",
        ),
        (
            {"include_ax_tree": True, "inline_image": True, "include_ocr": True},
            "cannot be combined with include_ocr",
        ),
    ],
)
async def test_contradictory_snapshot_arguments_never_reach_the_helper(
    desktop: Desktop, args: dict[str, object], reason: str
) -> None:
    response = await desktop.call("snapshot", args)
    assert response["ok"] is False
    assert response["error"].startswith("ComputerUseError: ") and reason in response["error"]
    assert desktop.requests == []


async def test_window_identity_and_focus_confirmation_failures_are_explicit(
    desktop: Desktop,
) -> None:
    desktop.denied = "window target is stale or does not belong to the requested PID"
    response = await desktop.call("snapshot", {"target": {"pid": 77, "window_id": 42}})
    assert response["ok"] is False and "stale" in response["error"]
    desktop.denied = (
        "app activation was requested but focused PID could not be confirmed; capture again"
    )
    response = await desktop.call("focus_app", {"target": {"pid": 77}})
    assert response["ok"] is False and "could not be confirmed" in response["error"]
