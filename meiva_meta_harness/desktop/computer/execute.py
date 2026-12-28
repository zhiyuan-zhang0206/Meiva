"""MCP tool declarations and per-tool execution for the computer-mcp daemon."""

from __future__ import annotations

import json
from base64 import b64encode
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

from base.api_contracts.host.desktop_mcp import with_host_property
from base.host.boundary.json_values import is_object_dict
from meiva_meta_harness.host.permissions_helper.client import BackgroundRefusedError

from . import ax_act, ax_tools
from . import ocr as ocr_mod
from .ax_ids import AgentAxSession
from .batch import BATCH_TOOL_DECLARATION
from .errors import ComputerUseError
from .inline_image import DEFAULT_EDGE, MAX_EDGE, MIN_EDGE, inline_frame
from .input import (
    BACKGROUND_TEXT_MAX_CHARS,
    COORDINATION_PROPERTIES,
    ClickInput,
    ClipboardWriteInput,
    DragInput,
    KeyInput,
    MouseDownInput,
    MouseUpInput,
    MoveInput,
    ScrollInput,
    TypeTextInput,
    tool_schema,
    validate_input,
)
from .ocr import OcrCache
from .ocr.text import click_text_tool, find_text_tool
from .screen import (
    ButtonOptions,
    ClickOptions,
    KeyOptions,
    MouseUpOptions,
    ScrollOptions,
    capture_region,
    capture_screen,
    current_scale,
    image_size,
    snapshot_path,
    to_logical,
)
from .screen import (
    DesktopHelper as DesktopHelper,
)
from .targets import (
    AppTarget,
    CaptureFrame,
    CaptureRegion,
    CoordinateSpace,
    ObservationFrame,
    WindowTarget,
    app_selector,
)

# Required arguments per tool. The MCP input schemas declare them; the daemon
# enforces them too, so a missing argument fails with a readable message
# instead of a bare KeyError leaking out of the helper call.
_REQUIRED_ARGS: dict[str, tuple[str, ...]] = {
    "click": ("x", "y"),
    "drag": ("start_x", "start_y", "end_x", "end_y"),
    "type_text": ("text",),
    "move": ("x", "y"),
    "find_text": ("text",),
    "click_text": ("text",),
}


def _require(tool: str, args: dict[str, object]) -> None:
    """Fail fast with a readable message when a required argument is absent."""
    for key in _REQUIRED_ARGS.get(tool, ()):
        if key not in args:
            raise ComputerUseError(f"{tool} requires argument {key!r}")


def content_blocks(
    result: dict[str, object], *, image: bytes | None = None, mime_type: str = "image/jpeg"
) -> list[dict[str, object]]:
    """A plain-dict result as one JSON text block, and `image` as an image block after it."""
    content: list[dict[str, object]] = [
        {"type": "text", "text": json.dumps(result, ensure_ascii=False)}
    ]
    if image is not None:
        data = b64encode(image).decode("ascii")
        content.append({"type": "image", "data": data, "mimeType": mime_type})
    return content


def mcp_result(
    result: dict[str, object], *, image: bytes | None = None, mime_type: str = "image/jpeg"
) -> dict[str, object]:
    """Wrap a tool's plain-dict result in the MCP CallToolResult shape.

    The per-agent wrapper and the direct dial both validate the daemon's
    call_tool result as `mcp.types.CallToolResult`, which requires a `content`
    block list."""
    return {"content": content_blocks(result, image=image, mime_type=mime_type), "isError": False}


# What a `snapshot` call adds to its capture.
class SnapshotOptions(NamedTuple):
    max_edge: int | None  # the attached JPEG's longest edge in px; None attaches no image
    include_ax_tree: bool


def _flag(args: dict[str, object], name: str) -> bool:
    value = args.get(name, False)
    if not isinstance(value, bool):
        raise ComputerUseError(f"{name} must be a boolean")
    return value


def _inline_edge(args: dict[str, object]) -> int | None:
    edge = args.get("max_edge")
    if not _flag(args, "inline_image"):
        if edge is not None:
            raise ComputerUseError("max_edge needs inline_image=true")
        return None
    if args.get("include_ocr") or args.get("include_ax"):
        raise ComputerUseError(
            "inline_image cannot be combined with include_ocr or include_ax: they report "
            "full-resolution pixels, not inline_frame pixels"
        )
    if edge is None:
        return DEFAULT_EDGE
    if isinstance(edge, bool) or not isinstance(edge, int) or not MIN_EDGE <= edge <= MAX_EDGE:
        raise ComputerUseError(f"max_edge must be an integer from {MIN_EDGE} to {MAX_EDGE}")
    return edge


def snapshot_options(args: dict[str, object]) -> SnapshotOptions:
    """Refuse contradictory `snapshot` arguments. It reads nothing else, so it can run before
    the first helper call."""
    if "region" in args and "target" in args:
        raise ComputerUseError("snapshot accepts region or target, not both")
    options = SnapshotOptions(_inline_edge(args), _flag(args, "include_ax_tree"))
    if "region" in args or "target" in args:
        if args.get("include_ax"):
            raise ComputerUseError("include_ax is available only for a whole-screen snapshot")
        if options.include_ax_tree:
            raise ComputerUseError("include_ax_tree is available only for a whole-screen snapshot")
    return options


def _capture_window_snapshot(
    helper: DesktopHelper, raw_target: object, agent_id: UUID | None, *, stamp: str, home: Path
) -> tuple[Path, CaptureFrame, int, int]:
    target = WindowTarget.parse(raw_target)
    path = snapshot_path(agent_id, stamp=stamp, home=home)
    captured = helper.screencapture_window(target.pid, target.window_id, str(path))
    actual_path = Path(captured["path"]) if Path(captured["path"]).is_file() else path
    pw, ph = image_size(actual_path)
    if (pw, ph) != (captured["width"], captured["height"]):
        raise ComputerUseError("window image dimensions do not match the helper response")
    frame = CaptureFrame.parse(
        {
            "coordinate_space": CoordinateSpace.WINDOW_PIXELS.value,
            "origin": captured["origin"],
            "scale": captured["scale"],
            "pixels": {"width": pw, "height": ph},
            "target": {"pid": target.pid, "window_id": target.window_id},
        }
    )
    return actual_path, frame, pw, ph


def _snapshot_tool(
    helper: DesktopHelper,
    args: dict[str, object],
    agent_id: UUID | None,
    ocr_cache: OcrCache | None,
    *,
    ax_session: AgentAxSession,
    tree_pid: int | None,
    stamp: str,
    home: Path,
    swiftc: str | None,
) -> dict[str, object]:
    options = snapshot_options(args)
    if "region" in args or "target" in args:
        if "region" in args:
            region = CaptureRegion.parse(args["region"])
            path, scale, (pw, ph) = capture_region(
                helper, region, path=snapshot_path(agent_id, stamp=stamp, home=home)
            )
            frame = CaptureFrame(CoordinateSpace.REGION_PIXELS, region.x, region.y, scale, pw, ph)
            source = "region"
        else:
            path, frame, pw, ph = _capture_window_snapshot(
                helper, args["target"], agent_id, stamp=stamp, home=home
            )
            source = "window"
        result: dict[str, object] = {
            "path": str(path),
            "source": source,
            "frame": frame.as_dict(),
            "pixels": {"width": pw, "height": ph},
        }
    else:
        path, size, scale, (pw, ph) = capture_screen(helper, agent_id, stamp=stamp, home=home)
        result = {
            "path": str(path),
            "source": "screen",
            "screen": {"width": size["w"], "height": size["h"], "scale": scale},
            "pixels": {"width": pw, "height": ph},
        }
        frame = CaptureFrame(CoordinateSpace.REGION_PIXELS, 0, 0, scale, pw, ph)
        if args.get("include_ax"):
            app = helper.frontmost_app()["app"]
            if app:
                ax = helper.ax_window_info(app)
                # AX geometry is logical; convert to the click space like OCR.
                result["ax"] = {
                    **ax,
                    "x": ax["x"] * scale,
                    "y": ax["y"] * scale,
                    "w": ax["w"] * scale,
                    "h": ax["h"] * scale,
                }
    if options.max_edge is not None:
        # `frame` keeps describing the PNG at `path`, and its absence a whole-screen capture.
        frame = inline_frame(frame, options.max_edge)
        result["inline_frame"] = frame.as_dict()
    if options.include_ax_tree:
        result["ax_tree"] = ax_tools.ax_tree_tool(
            helper,
            {"mode": "interactive"},
            agent_id,
            frame.scale,
            ax_session,
            stamp,
            home=home,
            swiftc=swiftc,
            tree_pid=tree_pid,
        )
    if args.get("include_ocr"):
        # Soft failure: snapshot stays usable without text recognition.
        try:
            items = ocr_mod.ocr_image(path, home=home, swiftc=swiftc)
            result["ocr"] = items
            if ocr_cache is not None and "frame" not in result:
                ocr_cache["items"] = items
        except ocr_mod.OcrError as e:
            result["ocr"] = []
            result["ocr_error"] = str(e)
    return result


def _logical_point(
    helper: DesktopHelper,
    x: float,
    y: float,
    frame: ObservationFrame | None,
    scale: float | None,
) -> tuple[float, float]:
    if frame is not None:
        return CaptureFrame.parse(frame).global_point(x, y)
    scale = current_scale(helper, scale)
    return to_logical(x, scale), to_logical(y, scale)


def _in_background(send: Callable[[], Mapping[str, object]]) -> dict[str, object]:
    """Make one background call, and never another in its place.

    A refusal means that nothing was pressed or sent, and its message says so. Any other error
    may have come after a part was done, and is left as it is."""
    try:
        return dict(send())
    except BackgroundRefusedError as exc:
        raise ComputerUseError(str(exc)) from exc


def _click_tool(
    helper: DesktopHelper, args: dict[str, object], scale: float | None
) -> dict[str, object]:
    request = validate_input(ClickInput, args)
    at = request.window_point()
    if at is not None:
        return _in_background(
            lambda: helper.bg_click(
                at.target.pid,
                at.target.window_id,
                at.x,
                at.y,
                expected_width=at.width,
                expected_height=at.height,
                size_tolerance=at.size_tolerance,
            )
        )
    lx, ly = _logical_point(helper, request.x, request.y, request.frame, scale)
    given = request.model_fields_set
    options: ClickOptions = {"double": request.double}
    if "button" in given:
        options["button"] = request.button
    if "click_count" in given:
        options["click_count"] = request.click_count
    if "modifiers" in given:
        options["modifiers"] = list[str](request.modifiers)
    if "duration_ms" in given:
        options["duration_ms"] = request.duration_ms
    return dict(helper.click(lx, ly, **options))


def _key_tool(helper: DesktopHelper, args: dict[str, object]) -> dict[str, object]:
    request = validate_input(KeyInput, args)
    code, window = request.code(), request.target
    if window is not None:
        modifiers = list[str](request.modifiers)
        return _in_background(
            lambda: helper.bg_key(window.pid, window.window_id, code, modifiers=modifiers)
        )
    given = request.model_fields_set
    options: KeyOptions = {"cmd": request.cmd}
    if "modifiers" in given:
        options["modifiers"] = list[str](request.modifiers)
    elif request.key is not None and request.key.lower() in {"shift", "ctrl", "alt", "cmd"}:
        options["modifiers"] = []
    if "duration_ms" in given:
        options["duration_ms"] = request.duration_ms
    echoed = helper.key(code, **options)
    return {"pressed": echoed["key"], "cmd": echoed["cmd"]}


def _type_text_tool(helper: DesktopHelper, args: dict[str, object]) -> dict[str, object]:
    request = validate_input(TypeTextInput, args)
    window = request.target
    if window is not None:
        return _in_background(lambda: helper.bg_type(window.pid, window.window_id, request.text))
    return {"typed": helper.type_text(request.text)["typed"]}


def _drag_tool(
    helper: DesktopHelper, args: dict[str, object], scale: float | None
) -> dict[str, object]:
    request = validate_input(DragInput, args)
    start = _logical_point(helper, request.start_x, request.start_y, request.frame, scale)
    end = _logical_point(helper, request.end_x, request.end_y, request.frame, scale)
    given = request.model_fields_set
    options: ButtonOptions = {}
    if "button" in given:
        options["button"] = request.button
    if "modifiers" in given:
        options["modifiers"] = list[str](request.modifiers)
    return dict(helper.drag(*start, *end, **options))


def _mouse_down_tool(
    helper: DesktopHelper, args: dict[str, object], scale: float | None
) -> dict[str, object]:
    request = validate_input(MouseDownInput, args)
    given = request.model_fields_set
    options: ButtonOptions = {}
    if "button" in given:
        options["button"] = request.button
    if "modifiers" in given:
        options["modifiers"] = list[str](request.modifiers)
    if request.x is None or request.y is None:
        return dict(helper.mouse_down(**options))
    lx, ly = _logical_point(helper, request.x, request.y, request.frame, scale)
    return dict(helper.mouse_down(lx, ly, **options))


def _mouse_up_tool(
    helper: DesktopHelper, args: dict[str, object], scale: float | None
) -> dict[str, object]:
    request = validate_input(MouseUpInput, args)
    options: MouseUpOptions = {}
    if "button" in request.model_fields_set:
        options["button"] = request.button
    if request.x is None or request.y is None:
        return dict(helper.mouse_up(**options))
    lx, ly = _logical_point(helper, request.x, request.y, request.frame, scale)
    return dict(helper.mouse_up(lx, ly, **options))


def _move_tool(
    helper: DesktopHelper, args: dict[str, object], scale: float | None
) -> dict[str, object]:
    request = validate_input(MoveInput, args)
    lx, ly = _logical_point(helper, request.x, request.y, request.frame, scale)
    return dict(helper.move(lx, ly, modifiers=list(request.modifiers)))


def _scroll_tool(
    helper: DesktopHelper, args: dict[str, object], scale: float | None
) -> dict[str, object]:
    request = validate_input(ScrollInput, args)
    if request.x is not None and request.y is not None:
        lx, ly = _logical_point(helper, request.x, request.y, request.frame, scale)
    else:
        cursor = helper.cursor_position()
        lx, ly = cursor["x"], cursor["y"]
    given = request.model_fields_set
    options: ScrollOptions = {}
    if "dx" in given:
        options["dx"] = request.dx
    if "modifiers" in given:
        options["modifiers"] = list[str](request.modifiers)
    return dict(helper.scroll(lx, ly, request.dy, **options))


def _clipboard_write_tool(helper: DesktopHelper, args: dict[str, object]) -> dict[str, object]:
    request = validate_input(ClipboardWriteInput, args)
    return {"written": helper.clipboard_write(request.text)["length"]}


def _window_info_tool(helper: DesktopHelper, args: dict[str, object]) -> dict[str, object]:
    # owner is optional — the caller usually wants the focused window, and
    # defaulting here saves a frontmost_app round trip.
    owner = args.get("owner") or helper.frontmost_app()["app"]
    if not owner:
        raise ComputerUseError("window_info needs an owner and no app is frontmost")
    return {**helper.window_info(str(owner))}


def _application_tool(
    helper: DesktopHelper, tool: str, args: dict[str, object]
) -> dict[str, object]:
    if tool == "list_apps":
        return dict(helper.list_apps())
    if tool == "list_windows":
        return dict(helper.list_windows(app_selector(args.get("app"))))
    if tool == "focus_app":
        target = AppTarget.parse(args.get("target"))
        selector: dict[str, object] = (
            {"pid": target.pid} if target.pid is not None else {"bundle_id": target.bundle_id}
        )
        return dict(helper.focus_app(selector))
    if tool == "window_info":
        return _window_info_tool(helper, args)
    if tool == "session_info":
        return {**helper.session_info()}
    if tool == "frontmost_app":
        return {**helper.frontmost_app()}
    raise ComputerUseError(f"unknown application tool {tool!r}")


def _clipboard_read_tool(helper: DesktopHelper, args: dict[str, object]) -> dict[str, object]:
    del args  # the tool declares no action arguments
    return dict(helper.clipboard_read())


# Tools whose pointer arguments are physical pixels converted with the measured scale.
_SCALED_TOOLS: dict[
    str, Callable[[DesktopHelper, dict[str, object], float | None], dict[str, object]]
] = {
    "click": _click_tool,
    "drag": _drag_tool,
    "scroll": _scroll_tool,
    "move": _move_tool,
    "mouse_down": _mouse_down_tool,
    "mouse_up": _mouse_up_tool,
}
# Tools that depend on nothing but their own arguments.
_ARGS_ONLY_TOOLS: dict[str, Callable[[DesktopHelper, dict[str, object]], dict[str, object]]] = {
    "key": _key_tool,
    "type_text": _type_text_tool,
    "clipboard_read": _clipboard_read_tool,
    "clipboard_write": _clipboard_write_tool,
}


# meiva:note
# Run one tool against the permissions helper. Raises on failure.
#
# `stamp` names any screen capture the tool writes (see `snapshot_stamp`). `pointer` is retained for
# callers of the existing internal interface; scroll reads the live native cursor without explicit
# x/y. `scale` is the last measured physical->logical scale, falling back to the helper report.
# `ocr_cache` carries the last OCR text boxes (snapshot include_ocr / find_text / click_text),
# reused by find_text(snapshot_fresh=false).
def _execute(
    helper: DesktopHelper,
    tool: str,
    args: dict[str, object],
    agent_id: UUID | None,
    pointer: tuple[float, float] | None = None,
    scale: float | None = None,
    ocr_cache: OcrCache | None = None,
    *,
    stamp: str,
    home: Path,
    swiftc: str | None,
) -> dict[str, object]:
    del pointer  # Retain the internal call signature; cursor reads are now live.
    _require(tool, args)
    if tool == "find_text":
        return find_text_tool(
            helper, args, agent_id, ocr_cache, stamp=stamp, home=home, swiftc=swiftc
        )
    if tool in _SCALED_TOOLS:
        return _SCALED_TOOLS[tool](helper, args, scale)
    if tool in _ARGS_ONLY_TOOLS:
        return _ARGS_ONLY_TOOLS[tool](helper, args)
    if tool == "click_text":
        return click_text_tool(
            helper, args, agent_id, ocr_cache, stamp=stamp, home=home, swiftc=swiftc
        )
    if tool == "cursor_position":
        position = helper.cursor_position()
        current = current_scale(helper, scale)
        return {"x": position["x"] * current, "y": position["y"] * current, "scale": current}
    if tool in {
        "list_apps",
        "list_windows",
        "focus_app",
        "window_info",
        "session_info",
        "frontmost_app",
    }:
        return _application_tool(helper, tool, args)
    raise ComputerUseError(f"unknown tool {tool!r}")


def _check_point(frame: ObservationFrame | None, x: float | None, y: float | None) -> None:
    if frame is not None:
        _ = CaptureFrame.parse(frame).global_point(x, y)


def _check_snapshot(args: dict[str, object]) -> None:
    _ = snapshot_options(args)
    _ = _flag(args, "include_ax"), _flag(args, "include_ocr")
    if "region" in args:
        _ = CaptureRegion.parse(args["region"])
    if "target" in args:
        _ = WindowTarget.parse(args["target"])


def check_action(tool: str, args: dict[str, object]) -> None:
    """Refuse what the tool would refuse before its first helper call, without calling the helper.

    Covers what a `batch` runs: its step tools and its closing `snapshot`."""
    _require(tool, args)
    match tool:
        case "click":
            click = validate_input(ClickInput, args)
            if click.window_point() is None:
                _check_point(click.frame, click.x, click.y)
        case "move" | "scroll":
            at = validate_input({"move": MoveInput, "scroll": ScrollInput}[tool], args)
            _check_point(at.frame, at.x, at.y)
        case "drag":
            drag = validate_input(DragInput, args)
            _check_point(drag.frame, drag.start_x, drag.start_y)
            _check_point(drag.frame, drag.end_x, drag.end_y)
        case "key":
            _ = validate_input(KeyInput, args).code()
        case "type_text":
            _ = validate_input(TypeTextInput, args)
        case "focus_app":
            _ = AppTarget.parse(args.get("target"))
        case "ax_act":
            ax_act.check_args(args)
        case "snapshot":
            _check_snapshot(args)
        case _:
            raise ComputerUseError(f"{tool!r} cannot run in a batch")


def execute_tool(
    helper: DesktopHelper,
    tool: str,
    args: dict[str, object],
    agent_id: UUID | None,
    pointer: tuple[float, float] | None = None,
    scale: float | None = None,
    ocr_cache: OcrCache | None = None,
    *,
    ax_session: AgentAxSession,
    tree_pid: int | None = None,
    stamp: str,
    home: Path,
    swiftc: str | None,
) -> dict[str, object]:
    """The daemon's entry: the tools that use the caller's accessibility session, else `_execute`."""
    if tool == "snapshot":
        return _snapshot_tool(
            helper,
            args,
            agent_id,
            ocr_cache,
            ax_session=ax_session,
            tree_pid=tree_pid,
            stamp=stamp,
            home=home,
            swiftc=swiftc,
        )
    if tool == "ax_tree":
        return ax_tools.ax_tree_tool(
            helper,
            args,
            agent_id,
            scale,
            ax_session,
            stamp,
            home=home,
            swiftc=swiftc,
            tree_pid=tree_pid,
        )
    if tool == "ax_act":
        return ax_act.ax_act_tool(helper, args, agent_id, scale, ax_session)
    return _execute(
        helper,
        tool,
        args,
        agent_id,
        pointer=pointer,
        scale=scale,
        ocr_cache=ocr_cache,
        stamp=stamp,
        home=home,
        swiftc=swiftc,
    )


def _with_host_schema(declaration: dict[str, object]) -> dict[str, object]:
    raw_schema = declaration.get("input_schema")
    schema = (
        with_host_property(raw_schema)
        if is_object_dict(raw_schema)
        else with_host_property({"type": "object"})
    )
    return {**declaration, "input_schema": schema}


_REFUSED_NOTE = (
    "An error with background_refused/<reason> means nothing was pressed or sent, so another way "
    "is safe to try; after any other error look at the window first."
)
_KEYBOARD_NOTE = (
    "target={pid,window_id} (from list_windows) sends it to that window in the background, "
    "without bringing the app forward and never falling back to the foreground. The window must "
    "be its app's focused window and the app native AppKit; in Chromium, Electron and Catalyst "
    "apps, and for menus, use ax_act (set_value, press). The reply counts what was posted, "
    "without a receipt: confirm with snapshot(target=...). " + _REFUSED_NOTE
)

# MCP tool declarations (list_tools shape: name / description / input_schema).
_BASE_TOOLS: list[dict[str, object]] = [
    {
        "name": "release_control",
        "description": (
            "Release all your app and screen controls on this host, including a held mouse "
            "button. Calls that change the desktop take control automatically for 180 seconds "
            "of inactivity. Release when done or before controlling a different host."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "force": {
                    "type": "boolean",
                    "description": "Release all screen and app leases (`meiva computer release`).",
                },
                "task_id": {"type": "integer"},
            },
        },
    },
    {
        "name": "snapshot",
        "description": (
            "Capture the full main display, a main-display logical region={x,y,w,h}, "
            "or target={pid,window_id}. Full-screen PNG coordinates go directly to "
            "click/drag/move; the daemon converts their physical pixels to logical points. "
            "Region captures return a frame: pass it unchanged with screenshot-local "
            "pointer coordinates. target captures one window even while others cover it, and "
            "its frame works only with click, as a single left click that leaves the window in "
            "the background; for other pointer input call focus_app and capture the screen or a "
            "region. include_ax is available only for whole-screen "
            "geometry; include_ocr returns boxes in this capture's pixel space. "
            "OCR failure returns ocr:[] and ocr_error without failing the capture. "
            "The PNG is saved at the returned path; open it with your own image-reading tool to look at it (a Meiva Harness agent: meiva.self.attach). "
            "inline_image=true also attaches a downscaled JPEG and returns inline_frame. Every "
            "coordinate you read from the attached image, or from ax_tree in that reply, is in "
            "inline_frame: pass it unchanged as frame to click/move/drag. Without frame, "
            "coordinates mean full-resolution pixels and the click lands in the wrong place. "
            "max_edge caps the JPEG's longest edge (default 1568, small enough that no Claude model "
            "shrinks it again; up to 2576 for models with high-resolution vision). "
            "inline_image cannot be combined with include_ocr or include_ax. In execute_code the "
            "attached image is not shown: open path with meiva.self.attach. "
            "include_ax_tree=true (whole screen only) adds the front window's interactive elements "
            "as ax_tree, in full-resolution pixels unless inline_image is set; prefer ax_act on an "
            "eN id over a pixel click. "
            "To read small text or fine detail, capture just that area with region: a crop keeps "
            "the display's full native resolution (a whole-screen image is large, and a model "
            "provider may scale a large image down before it is read), and the returned frame "
            "maps its pixels straight into click/move/drag."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "region": {
                    "type": "object",
                    "properties": {
                        "x": {"type": "integer"},
                        "y": {"type": "integer"},
                        "w": {"type": "integer", "minimum": 1},
                        "h": {"type": "integer", "minimum": 1},
                    },
                    "required": ["x", "y", "w", "h"],
                    "additionalProperties": False,
                },
                "target": WindowTarget.schema(),
                "include_ax": {"type": "boolean", "default": False},
                "include_ocr": {"type": "boolean", "default": False},
                "inline_image": {"type": "boolean", "default": False},
                "max_edge": {"type": "integer", "minimum": MIN_EDGE, "maximum": MAX_EDGE},
                "include_ax_tree": {"type": "boolean", "default": False},
                "task_id": {"type": "integer"},
            },
        },
    },
    {
        "name": "find_text",
        "description": (
            "OCR the screen and find text, returning every matching box with "
            "physical-pixel geometry (x/y/w/h + center cx/cy — the click space). "
            "match=contains (substring) or exact, both case-insensitive; matches "
            "come top-to-bottom then left-to-right, each carrying its index for "
            "click_text. Fresh capture by default; snapshot_fresh=false searches "
            "the last OCR result instead (from a snapshot include_ocr or a prior "
            "find_text — result says fresh:false when reused). Errors (never an "
            "empty list) when OCR itself fails."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "match": {"type": "string", "enum": ["contains", "exact"], "default": "contains"},
                "snapshot_fresh": {"type": "boolean", "default": True},
                "task_id": {"type": "integer"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "click",
        "description": (
            "Click a mouse button at physical-pixel screen coordinates "
            "(the daemon converts with the measured scale, falling back to the "
            "helper's live report). button selects left/right/middle; click_count selects one to three presses. modifiers holds shift/ctrl/alt/cmd flags throughout; duration_ms holds each press up to 5000 ms. double=True remains supported. Pass a region snapshot frame to use screenshot-local pixel coordinates. "
            "With the frame or inline_frame of snapshot(target=...), the click presses the "
            "control at that point while its window stays in the background: the pointer does "
            "not move, no app is brought forward, and it never falls back to a foreground "
            "click. Only a single left click works there, without modifiers or duration_ms. "
            "Check role and label in the reply to see what was pressed. unanswered=true means "
            "the app did not answer in time and the press may have run: capture the window "
            "again before you click again. " + _REFUSED_NOTE + " For a text field or canvas "
            "(no_press_action) use ax_act set_value, or focus_app and a normal click."
        ),
        "input_schema": tool_schema(ClickInput),
    },
    {
        "name": "drag",
        "description": (
            "Drag a mouse button (button=left by default, or right/middle) from start_x/start_y "
            "to end_x/end_y in physical-pixel screen coordinates (the same space as snapshot "
            "and click; a region snapshot frame gives screenshot-local pixels). The daemon "
            "converts both endpoints with the measured scale. modifiers (shift/ctrl/alt/cmd) "
            "are held from before the press until after the release, also when the drag is "
            "stopped. Performs one short straight-line drag and releases the button before "
            "returning, so nothing stays pressed. For a drag that needs pauses or a custom path, "
            "use mouse_down, move and mouse_up."
        ),
        "input_schema": tool_schema(DragInput),
    },
    {
        "name": "mouse_down",
        "description": (
            "Press a mouse button (left by default, or right/middle) and KEEP it down across "
            "calls, at x/y (physical pixels, or screenshot-local pixels with a region frame) or "
            "at the pointer when x/y are omitted. modifiers (shift/ctrl/alt/cmd) are pressed "
            "first and stay down until mouse_up. Use it only for a hold that drag cannot do "
            "(a slider with pauses, press-and-hold, a path of several moves); drag is simpler "
            "and cannot be left pressed. A pressed button MUST be released: pair it with "
            "mouse_up in the same execute_code script, in a try/finally. While it is held, move "
            "and scroll act as drags of that button, click and drag are refused, and only one "
            "button can be held at a time (pressing again, or releasing a button that is not "
            "held, is an error). The helper lets go by itself, at the pointer, when no mouse "
            "call is made for 30 seconds, when the user parks the mouse in the top-left corner, "
            "and when you release_control; the next mouse call then carries auto_released "
            "(button, reason, where, message) and the press you made is over."
        ),
        "input_schema": tool_schema(MouseDownInput),
    },
    {
        "name": "mouse_up",
        "description": (
            "Release the button pressed by mouse_down, at x/y (physical pixels, or "
            "screenshot-local pixels with a region frame; the pointer is dragged there first) "
            "or where the pointer is when x/y are omitted. The modifiers given to mouse_down "
            "come up after the button. Fails, without side effects, when that button is not "
            "held; if the helper released it by itself, the error says why."
        ),
        "input_schema": tool_schema(MouseUpInput),
    },
    {
        "name": "click_text",
        "description": (
            "OCR the screen and click the center of the text box matching "
            "`text` (match=contains or exact, case-insensitive) — one action "
            "for the OCR -> locate -> click path. index picks among multiple "
            "matches in the same top-to-bottom, left-to-right order find_text "
            "returns. Always reads the screen fresh right before the click. "
            "Fails with a readable error when nothing matches or index is out "
            "of range — never clicks blind."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "match": {"type": "string", "enum": ["contains", "exact"], "default": "contains"},
                "index": {"type": "integer", "default": 0},
                "task_id": {"type": "integer"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "type_text",
        "description": (
            "Type a UTF-8 string into the focused field (handles CJK). " + _KEYBOARD_NOTE + " Such "
            f"text has 1 to {BACKGROUND_TEXT_MAX_CHARS} code points and no control characters "
            "but line breaks and tabs, which press Return and Tab; send longer text in parts."
        ),
        "input_schema": tool_schema(TypeTextInput),
    },
    {
        "name": "key",
        "description": (
            "Press one key with optional modifiers and duration_ms hold (0..10000 ms). Pass `key` as a name "
            "('return', 'escape', 'tab', 'space', 'up', 'down', 'left', 'right', "
            "'home', 'end', 'pageup', 'pagedown', 'backspace', 'delete', "
            "'F1'-'F12') or a single character ('a'-'z', '0'-'9'); or pass "
            "`keycode` for a raw macOS virtual keycode. " + _KEYBOARD_NOTE + " There a key takes "
            "only the shift and alt modifiers and no hold; for a menu shortcut use ax_act on "
            "the menu item."
        ),
        "input_schema": tool_schema(KeyInput),
    },
    {
        "name": "scroll",
        "description": (
            "Scroll by dx/dy pixels horizontally/vertically with optional modifiers. "
            "Optional x/y position the pointer first (physical pixels, or local pixels "
            "with a region frame); otherwise use the actual current cursor position."
        ),
        "input_schema": tool_schema(ScrollInput),
    },
    {
        "name": "move",
        "description": "Move the pointer without clicking; physical pixels or local region frame pixels.",
        "input_schema": tool_schema(MoveInput),
    },
    {
        "name": "clipboard_read",
        "description": (
            "Read the system clipboard: returns text (the plain text, or null when the clipboard "
            "holds none), types (every type currently on the clipboard), length (characters of "
            "the full text) and truncated (true when text was cut at 1,000,000 characters). "
            "Observation only: it never changes the clipboard. The clipboard may hold a "
            "password or other private data: read it only when the task needs it, and do not "
            "copy it anywhere the task does not call for. Its content is not recorded in the "
            "audit log, only its length."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "clipboard_write",
        "description": (
            "Replace the system clipboard with plain text (at most 1,000,000 characters); any "
            "other type on it is discarded. This overwrites what the user had copied, so use it "
            "only when the task needs it. Returns written (characters). The text is never echoed "
            "and never recorded in the audit log, only its length. To paste, write the text and "
            "press cmd+v with the key tool."
        ),
        "input_schema": tool_schema(ClipboardWriteInput),
    },
    {
        "name": "cursor_position",
        "description": "Read the actual pointer position in physical screen pixels using the current scale.",
        "input_schema": {"type": "object", "properties": {**COORDINATION_PROPERTIES}},
    },
    {
        "name": "list_apps",
        "description": "List running application PID, display name and bundle ID; nullable metadata stays null.",
        "input_schema": {"type": "object", "properties": {**COORDINATION_PROPERTIES}},
    },
    {
        "name": "list_windows",
        "description": "List window IDs, owning PIDs and logical geometry, including off-screen windows. Optional exact app name/bundle ID must be unique. Requires Screen Recording.",
        "input_schema": {
            "type": "object",
            "properties": {
                **COORDINATION_PROPERTIES,
                "app": {"type": "string", "minLength": 1},
            },
        },
    },
    {
        "name": "focus_app",
        "description": "Explicitly activate a running app selected by PID or unique bundle ID and confirm focused PID. Capture again afterwards; this changes the foreground app.",
        "input_schema": {
            "type": "object",
            "properties": {
                **COORDINATION_PROPERTIES,
                "target": AppTarget.schema(),
            },
            "required": ["target"],
        },
    },
    {
        "name": "window_info",
        "description": (
            "Geometry of an app's normal on-screen window. Omit owner to use the frontmost app."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "owner": {"type": "string"},
                "task_id": {"type": "integer"},
            },
        },
    },
    {
        "name": "session_info",
        "description": "Whether the login session is locked or off-console.",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
            },
        },
    },
    {
        "name": "frontmost_app",
        "description": "Display name of the frontmost application ( when none).",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
            },
        },
    },
    *ax_tools.TOOL_DECLARATIONS,
    *ax_act.TOOL_DECLARATIONS,
    BATCH_TOOL_DECLARATION,
]

TOOLS: list[dict[str, object]] = [_with_host_schema(declaration) for declaration in _BASE_TOOLS]
