"""Background input from the tool call to the wire: what the helper is asked, and what is refused
before it is asked. The real helper client talks to a scripted socket."""

from __future__ import annotations

import json

import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

from ..computer.execute import TOOLS
from ..computer.protocol import Response
from ..computer.tests.slices import text_block
from .test_computer_input import Desktop
from .test_computer_input import desktop as desktop

WINDOW: dict[str, object] = {"pid": 77, "window_id": 42}
# The 100 x 50 point window that the scripted helper captures at two pixels per point.
FRAME: dict[str, object] = {
    "coordinate_space": "window_pixels",
    "origin": {"x": 30, "y": 40},
    "scale": 2,
    "pixels": {"width": 200, "height": 100},
    "target": WINDOW,
}
CLICK: dict[str, object] = {"x": 40, "y": 21, "frame": FRAME}
TYPE: dict[str, object] = {"text": "hi", "target": WINDOW}
KEY: dict[str, object] = {"key": "return", "target": WINDOW}
EACH_TOOL = pytest.mark.parametrize(
    ("tool", "args", "method"),
    [("click", CLICK, "bg_click"), ("type_text", TYPE, "bg_type"), ("key", KEY, "bg_key")],
)
UNSUPPORTED = "background_refused/unsupported_input: "


def _body(response: Response) -> dict[str, object]:
    assert response["ok"] is True, response
    assert is_object_dict(response["result"])
    body = object_of(json.loads, text_block(response["result"]))
    assert is_object_dict(body)
    return body


def _error(response: Response) -> str:
    assert response["ok"] is False, response
    return response["error"]


def _acts(desktop: Desktop) -> list[dict[str, object]]:
    """Every request that could change the desktop, without the request ID."""
    questions = {"ping", "list_apps", "frontmost_app", "overlay_show", "overlay_hide"}
    return [
        {name: value for name, value in request.items() if name != "id"}
        for request in desktop.requests
        if request["method"] not in questions
    ]


def _payload(desktop: Desktop) -> dict[str, object]:
    [row] = [event for event in desktop.events if event["event_type"] == "computer_action"]
    return dict(row["payload"])


# ── click ───────────────────────────────────────────────────────────────────


async def test_a_click_with_a_window_frame_is_one_background_press(desktop: Desktop) -> None:
    desktop.daemon._state.pointer = (500, 600)
    assert _body(await desktop.call("click", {**CLICK, "task_id": 42})) == {
        "pressed": True,
        "role": "AXButton",
        "label": "Send",
        "frontmost_changed": False,
        **WINDOW,
    }
    assert _acts(desktop) == [
        {
            "method": "bg_click",
            **WINDOW,
            "x": 20,
            "y": 10.5,
            "expected_width": 100,
            "expected_height": 50,
            "size_tolerance": 1.5,
        }
    ]
    assert desktop.daemon._state.pointer == (500, 600) and desktop.daemon._state.scale == 2
    assert _payload(desktop) == {
        "action": "click",
        "app": "org.test.target",
        "outcome": "ok",
        "error": None,
        "coords": "40,21",
        "path": None,
        "task_id": 42,
        "target": WINDOW,
    }


async def test_a_downscaled_frame_presses_the_same_point_with_more_tolerance(
    desktop: Desktop,
) -> None:
    # 100 x 50 points at 0.6 pixels per point: the short side rounds down from 30.
    small = {**FRAME, "scale": 0.6, "pixels": {"width": 60, "height": 29}}
    assert (await desktop.call("click", {"x": 12, "y": 6.3, "frame": small}))["ok"] is True
    [press] = _acts(desktop)
    assert (press["x"], press["y"]) == (pytest.approx(20), pytest.approx(10.5))
    assert press["expected_width"] == pytest.approx(100)
    assert press["expected_height"] == pytest.approx(48.333, abs=0.001)
    assert press["size_tolerance"] == pytest.approx(1 + 1 / 0.6)


async def test_a_captured_window_can_be_clicked_with_its_own_frame(desktop: Desktop) -> None:
    captured = _body(await desktop.call("snapshot", {"target": WINDOW}))
    assert captured["frame"] == FRAME
    click = {"x": 199, "y": 99, "frame": captured["frame"]}
    assert (await desktop.call("click", click))["ok"] is True
    assert (desktop.action("bg_click")["x"], desktop.action("bg_click")["y"]) == (99.5, 49.5)


@pytest.mark.parametrize(
    "spelled", [{"button": "left"}, {"click_count": 1}, {"modifiers": []}, {"duration_ms": 0}]
)
async def test_a_single_left_click_may_be_spelled_out(
    desktop: Desktop, spelled: dict[str, object]
) -> None:
    assert (await desktop.call("click", {**CLICK, "double": False, **spelled}))["ok"] is True
    assert [act["method"] for act in _acts(desktop)] == ["bg_click"]


async def test_the_reply_of_a_press_is_passed_on_whole(desktop: Desktop) -> None:
    desktop.background_extra = {"unanswered": True, "frontmost_changed": True}
    body = _body(await desktop.call("click", CLICK))
    assert body["pressed"] is body["unanswered"] is body["frontmost_changed"] is True


@pytest.mark.parametrize(
    "extra",
    [
        {"button": "right"},
        {"button": "middle"},
        {"click_count": 2},
        {"click_count": 3},
        {"double": True},
        {"modifiers": ["shift"]},
        {"modifiers": ["cmd"]},
        {"duration_ms": 1},
    ],
)
async def test_any_other_click_in_a_window_is_refused_before_the_helper_is_asked(
    desktop: Desktop, extra: dict[str, object]
) -> None:
    refused = _error(await desktop.call("click", {**CLICK, **extra}))
    assert refused.startswith(UNSUPPORTED) and "focus_app" in refused
    assert desktop.requests == [] and desktop.daemon._state.screen.active() == {}
    assert _payload(desktop)["error"] == refused


@pytest.mark.parametrize(
    "args",
    [
        {**CLICK, "x": 200},
        {**CLICK, "y": -1},
        {**CLICK, "x": True},
        {**CLICK, "frame": {**FRAME, "scale": 0}},
        {**CLICK, "frame": {**FRAME, "target": {"pid": 77}}},
        {**CLICK, "frame": {**FRAME, "target": {"pid": 0, "window_id": 42}}},
        {**CLICK, "frame": {**FRAME, "target": {"pid": 77, "window_id": 2**32}}},
        {**CLICK, "frame": {**FRAME, "coordinate_space": "region_pixels"}},
        {**CLICK, "frame": {name: FRAME[name] for name in FRAME if name != "target"}},
        {**CLICK, "target": WINDOW},
    ],
)
async def test_a_click_that_names_no_point_of_a_window_asks_the_helper_nothing(
    desktop: Desktop, args: dict[str, object]
) -> None:
    assert (await desktop.call("click", args))["ok"] is False
    assert desktop.requests == [] and desktop.daemon._state.screen.active() == {}


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("move", {"x": 1, "y": 1}),
        ("scroll", {"x": 1, "y": 1, "dy": 3}),
        ("drag", {"start_x": 1, "start_y": 1, "end_x": 9, "end_y": 9}),
        ("mouse_down", {"x": 1, "y": 1}),
        ("mouse_up", {"x": 1, "y": 1}),
    ],
)
async def test_every_other_pointer_tool_refuses_a_window_frame(
    desktop: Desktop, tool: str, args: dict[str, object]
) -> None:
    refused = _error(await desktop.call(tool, {**args, "frame": FRAME}))
    assert "a window frame supports only a single left click" in refused
    assert "focus_app" in refused
    assert _acts(desktop) == [] and desktop.daemon._state.screen.active() == {}


# ── type_text and key ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "a",
        "Hello, world",
        "\u4f60\u597d\uff0c\u4e16\u754c",  # "Hello, world" in Chinese
        "👩‍👩‍👧 ok",
        "a\tb",
        "one\r\ntwo\nthree\r",
        "é" * 2048,
        "😀" * 2048,
    ],
)
async def test_text_for_a_window_is_sent_unchanged_and_never_audited(
    desktop: Desktop, text: str
) -> None:
    body = _body(await desktop.call("type_text", {"text": text, "target": WINDOW, "task_id": 3}))
    assert body == {"posted": len(text), "frontmost_changed": False, **WINDOW}
    assert _acts(desktop) == [{"method": "bg_type", **WINDOW, "text": text}]
    assert _payload(desktop) == {
        "action": "type_text",
        "app": "org.test.target",
        "outcome": "ok",
        "error": None,
        "coords": None,
        "path": None,
        "task_id": 3,
        "target": WINDOW,
    }


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("", "1 to 2048 code points, not 0"),
        ("hunter2" + "x" * 2042, "1 to 2048 code points, not 2049"),
        ("hunter2" + "😀" * 2042, "1 to 2048 code points, not 2049"),
        *((f"hunter2{control}", "control characters") for control in "\0\x07\x08\x0b\x0c\x1b\x1f"),
        *((f"hunter2{control}", "control characters") for control in "\x7f\x80\x85\x9f"),
    ],
)
async def test_text_a_window_cannot_take_is_refused_without_repeating_it(
    desktop: Desktop, text: str, why: str
) -> None:
    refused = _error(await desktop.call("type_text", {"text": text, "target": WINDOW}))
    assert refused.startswith(UNSUPPORTED) and why in refused
    assert desktop.requests == [] and desktop.daemon._state.screen.active() == {}
    assert "hunter2" not in refused and "hunter2" not in repr(list(desktop.events))


@pytest.mark.parametrize("text", [["hunter2"], {"text": "hunter2"}, 5, None])
@pytest.mark.parametrize("place", [{}, {"target": WINDOW}])
async def test_text_that_is_no_string_is_refused_without_repeating_it(
    desktop: Desktop, text: object, place: dict[str, object]
) -> None:
    refused = _error(await desktop.call("type_text", {"text": text, **place}))
    assert "valid string" in refused and desktop.requests == []
    assert "hunter2" not in refused and "hunter2" not in repr(list(desktop.events))


@pytest.mark.parametrize("text", ["", "a\x1b", "x" * 2049])
async def test_text_without_a_target_has_none_of_these_limits(desktop: Desktop, text: str) -> None:
    assert _body(await desktop.call("type_text", {"text": text})) == {"typed": text}
    assert _acts(desktop) == [{"method": "type", "text": text}]


@pytest.mark.parametrize(
    ("args", "key", "modifiers"),
    [
        ({"key": "return"}, 36, []),
        ({"key": "a", "modifiers": ["shift"]}, 0, ["shift"]),
        ({"key": "Tab", "modifiers": ["alt", "shift"]}, 48, ["alt", "shift"]),
        ({"keycode": 53, "cmd": False, "duration_ms": 0}, 53, []),
        ({"keycode": 64}, 64, []),
    ],
)
async def test_a_key_for_a_window_is_posted_to_it_alone(
    desktop: Desktop, args: dict[str, object], key: int, modifiers: list[str]
) -> None:
    body = _body(await desktop.call("key", {**args, "target": WINDOW}))
    done = {"posted_key": key, "modifiers": modifiers, "frontmost_changed": False}
    assert body == {**done, **WINDOW}
    assert _acts(desktop) == [{"method": "bg_key", **WINDOW, "key": key, "modifiers": modifiers}]
    payload = _payload(desktop)
    assert payload["target"] == WINDOW and payload["app"] == "org.test.target"
    assert payload["coords"] == str(args.get("key") or args.get("keycode"))


@pytest.mark.parametrize(
    ("args", "why"),
    [
        ({"key": "s", "cmd": True}, "cmd or ctrl"),
        ({"key": "s", "modifiers": ["cmd"]}, "cmd or ctrl"),
        ({"key": "s", "modifiers": ["shift", "ctrl"]}, "cmd or ctrl"),
        ({"key": "a", "duration_ms": 1}, "cannot be held"),
        ({"key": "shift"}, "a modifier key does nothing"),
        *(({"keycode": code}, "a modifier key does nothing") for code in range(54, 64)),
    ],
)
async def test_a_key_a_window_cannot_take_is_refused_before_the_helper_is_asked(
    desktop: Desktop, args: dict[str, object], why: str
) -> None:
    refused = _error(await desktop.call("key", {**args, "target": WINDOW}))
    assert refused.startswith(UNSUPPORTED) and why in refused
    assert desktop.requests == [] and desktop.daemon._state.screen.active() == {}


@pytest.mark.parametrize("tool", ["type_text", "key"])
@pytest.mark.parametrize(
    "target",
    [
        None,
        "77",
        {},
        {"pid": 77},
        {"window_id": 42},
        {"pid": 0, "window_id": 42},
        {"pid": 2**31, "window_id": 42},
        {"pid": 77, "window_id": 0},
        {"pid": 77, "window_id": 2**32},
        {"pid": True, "window_id": 42},
        {"pid": "77", "window_id": 42},
        {"pid": 77, "window_id": 42, "app": "Mail"},
    ],
)
async def test_a_target_that_names_no_window_never_means_the_app_in_front(
    desktop: Desktop, tool: str, target: object
) -> None:
    args: dict[str, object] = {"text": "hi"} if tool == "type_text" else {"key": "a"}
    refused = _error(await desktop.call(tool, {**args, "target": target}))
    assert "target" in refused and "background_refused" not in refused
    assert desktop.requests == [] and desktop.daemon._state.screen.active() == {}


def test_every_tool_that_names_a_window_declares_it_the_same_way() -> None:
    whole = {"type": "integer", "minimum": 1}
    window = {
        "type": "object",
        "properties": {
            "pid": {**whole, "maximum": 2**31 - 1},
            "window_id": {**whole, "maximum": 2**32 - 1},
        },
        "required": ["pid", "window_id"],
        "additionalProperties": False,
    }
    declared: dict[object, dict[str, object]] = {}
    for tool in TOOLS:
        schema = tool["input_schema"]
        assert is_object_dict(schema) and is_object_dict(schema["properties"])
        declared[tool["name"]] = schema["properties"]
        if tool["name"] in {"type_text", "key"}:
            assert "target" not in str(schema.get("required"))
    # No default: null is not a way to leave the window out.
    assert declared["type_text"]["target"] == {**window, "title": "Target"}
    assert declared["key"]["target"] == {**window, "title": "Target"}
    assert declared["snapshot"]["target"] == window


# ── what the helper answers ─────────────────────────────────────────────────


@EACH_TOOL
async def test_a_helper_without_background_input_is_never_asked_for_foreground_input(
    desktop: Desktop, tool: str, args: dict[str, object], method: str
) -> None:
    desktop.background_capable = False
    refused = _error(await desktop.call(tool, args))
    assert refused == (
        "PermissionsHelperError: permissions helper lacks bg_input_v1; "
        "update it before using background input"
    )
    assert _acts(desktop) == [] and desktop.daemon._state.screen.active() == {}
    desktop.background_capable = True
    assert (await desktop.call(tool, args))["ok"] is True
    assert [act["method"] for act in _acts(desktop)] == [method]


@EACH_TOOL
@pytest.mark.parametrize("reason", ["occluded: it is covered", "window_gone: it is closed"])
async def test_a_refusal_keeps_the_words_of_the_helper(
    desktop: Desktop, tool: str, args: dict[str, object], method: str, reason: str
) -> None:
    desktop.refusals[method] = f"background_refused/{reason}"
    refused = _error(await desktop.call(tool, args))
    assert refused == f"ComputerUseError: background_refused/{reason}"
    assert [act["method"] for act in _acts(desktop)] == [method]
    assert desktop.daemon._state.screen.active() == {}
    payload = _payload(desktop)
    assert (payload["outcome"], payload["error"]) == ("error", refused)
    assert payload["target"] == WINDOW


@EACH_TOOL
async def test_an_error_that_may_come_after_a_part_was_done_is_no_refusal(
    desktop: Desktop, tool: str, args: dict[str, object], method: str
) -> None:
    desktop.refusals[method] = "focus moved after 3 of 9 key presses"
    refused = _error(await desktop.call(tool, args))
    assert refused == "PermissionsHelperError: focus moved after 3 of 9 key presses"
    assert [act["method"] for act in _acts(desktop)] == [method]
