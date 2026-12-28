"""Typed result shapes of the signed permissions helper JSON protocol."""

from __future__ import annotations

from typing import NotRequired, TypedDict

# Per-method `result` shapes. Each mirrors the object the Swift daemon's matching handler returns
# (`dispatch` in `meiva_meta_harness/desktop/permissions_helper/helper/Server.swift` names it); they
# are the typed face of `_call`'s dynamic JSON so callers index fields, not a bare dict.


class PingResult(TypedDict):
    pong: bool
    pid: NotRequired[int]
    preflight_screen: bool  # Screen Recording grant held
    ax_trusted: bool  # Accessibility grant held
    ax_tree_v1: NotRequired[bool]  # the helper serves `ax_tree`
    ax_pid_tables_v1: NotRequired[bool]  # independent element tables per process
    ax_act_v1: NotRequired[bool]  # the helper serves `ax_act`
    ax_act_v2: NotRequired[bool]  # reported actions and exact text selection
    ax_target_v1: NotRequired[bool]  # explicit process selection and observed-PID actions
    native_input_v1: NotRequired[bool]  # buttons/counts/modifiers/atomic holds
    corner_failsafe_v1: NotRequired[bool]  # input stops while the mouse is at the top-left corner
    capture_indicator_v1: NotRequired[
        bool
    ]  # marks the window each input lands on; serves `indicator_stop`
    control_overlay_v1: NotRequired[bool]  # overlay_show / overlay_hide
    clipboard_v1: NotRequired[bool]  # serves `clipboard_read` / `clipboard_write`
    request_grants_v1: NotRequired[bool]
    mouse_hold_v1: NotRequired[
        bool
    ]  # serves `mouse_down` / `mouse_up` / `mouse_release_all`; `drag` takes button + modifiers
    bg_input_v1: NotRequired[bool]  # serves `bg_click` / `bg_type` / `bg_key`


class IndicatorStopResult(TypedDict):
    stopped: bool  # False when no indicator stream was running


class OverlayShowResult(TypedDict):
    shown: bool
    window_id: int
    expires_in: float


class OverlayHideResult(TypedDict):
    hidden: bool


class ScreencaptureResult(TypedDict):
    path: str
    bytes: int  # PNG size on disk, or -1 if it could not be stat'd


class ClipboardReadResult(TypedDict):
    text: str | None  # None when the clipboard holds no plain text
    types: list[str]  # every type currently on the clipboard
    length: int  # code points in the full text; 0 when there is none
    truncated: bool  # `text` was cut at the helper's length bound


class ClipboardWriteResult(TypedDict):
    length: int  # code points written; the text itself is never echoed


class ClickPoint(TypedDict):
    x: float
    y: float


class AutoRelease(TypedDict):
    """A held button the helper let go of by itself; reported once, on the next mouse call."""

    button: str
    reason: str  # "idle_timeout" or "failsafe"
    x: float  # where the button came up, logical points
    y: float
    held_seconds: float
    message: str


class ClickResult(TypedDict):
    clicked: ClickPoint
    double: bool
    button: NotRequired[str]
    click_count: NotRequired[int]
    auto_released: NotRequired[list[AutoRelease]]


class MoveResult(TypedDict):
    moved: ClickPoint
    auto_released: NotRequired[list[AutoRelease]]


class DragResult(TypedDict):
    start: ClickPoint
    end: ClickPoint
    button: NotRequired[str]
    auto_released: NotRequired[list[AutoRelease]]


class MouseDownResult(TypedDict):
    pressed: ClickPoint
    button: str
    modifiers: list[str]
    auto_released: NotRequired[list[AutoRelease]]


class MouseUpResult(TypedDict):
    released: ClickPoint
    button: str
    held_ms: int
    auto_released: NotRequired[list[AutoRelease]]


class MouseReleaseAllResult(TypedDict):
    released: list[str]  # the buttons that were held; empty when none was


class TypeResult(TypedDict):
    typed: int  # characters sent


class KeyResult(TypedDict):
    key: int  # the virtual keycode pressed
    cmd: bool


class BackgroundResult(TypedDict):
    """What every background input reports besides its own outcome."""

    frontmost_changed: bool  # another app was in front right after the action
    pid: int
    window_id: int


class BgClickResult(BackgroundResult):
    """`unanswered` means the app did not answer in time; the press may still have run. `role` and
    `label` name the pressed control, when the app exposes them."""

    pressed: bool
    unanswered: NotRequired[bool]
    role: NotRequired[str]
    label: NotRequired[str]


class BgTypeResult(BackgroundResult):
    posted: int  # key presses sent; macOS gives no receipt, so not "typed"


class BgKeyResult(BackgroundResult):
    posted_key: int  # the virtual keycode sent, without a receipt
    modifiers: list[str]


class ScrollResult(TypedDict):
    scrolled: int  # dy pixels applied
    dx: NotRequired[int]
    auto_released: NotRequired[list[AutoRelease]]


class AppInfo(TypedDict):
    pid: int
    name: str | None
    bundle_id: str | None


class AppsResult(TypedDict):
    apps: list[AppInfo]


class FocusAppResult(TypedDict):
    focused: bool
    pid: int


class WindowGeometry(TypedDict):
    x: float
    y: float
    w: float
    h: float


class AxWindowInfo(WindowGeometry):
    app: str


class WindowInfo(WindowGeometry):
    owner: str


class WindowRow(WindowGeometry):
    window_id: int
    pid: int
    owner: str | None
    title: str | None
    on_screen: bool


class WindowsResult(TypedDict):
    windows: list[WindowRow]


class WindowCaptureResult(ScreencaptureResult):
    origin: ClickPoint
    scale: float
    width: int
    height: int


class AxNode(TypedDict):
    """One raw accessibility element; geometry is logical points. Absent keys
    mean the app did not expose that attribute."""

    id: int  # raw id: valid for `ax_act` / `scope` until a later walk replaces the table
    fp: str  # path fingerprint: the same element keeps it across walks
    depth: int
    n: int  # children the app listed (visible ones for list-like roles)
    parent: NotRequired[int]
    role: NotRequired[str]
    subrole: NotRequired[str]
    title: NotRequired[str]
    desc: NotRequired[str]
    value: NotRequired[str]
    ident: NotRequired[str]
    x: NotRequired[float]
    y: NotRequired[float]
    w: NotRequired[float]
    h: NotRequired[float]
    enabled: NotRequired[bool]
    focused: NotRequired[bool]
    selected: NotRequired[bool]
    actions: NotRequired[list[str]]


class AxActResult(TypedDict):
    """Outcome of one `ax_act`. `stale` means the raw id is gone or its element
    changed (nothing was done); `unanswered` means the app did not answer in time
    (the action may still have run). Geometry is logical points."""

    completed: bool
    stale: NotRequired[bool]
    unanswered: NotRequired[bool]
    action: NotRequired[str]
    role: NotRequired[str]
    label: NotRequired[str]
    x: NotRequired[float]
    y: NotRequired[float]
    w: NotRequired[float]
    h: NotRequired[float]


class AxTreeResult(TypedDict):
    app: str
    pid: int
    windows: int
    framework: str  # "electron" / "cef" / "chromium" when the bundle ships one, else ""
    ax_enable: NotRequired[
        str
    ]  # Chromium switch: n/a | off | set | already | failed (older helpers omit it)
    nodes: list[AxNode]
    visited: int
    truncated: bool  # the node or depth cap cut the walk
    timed_out: bool  # the time budget cut the walk
    unreadable: int  # elements whose attributes could not be read
    elapsed_ms: int


class SessionInfo(TypedDict):
    locked: bool
    on_console: bool


class SessionProc(TypedDict):
    name: str
    pid: int
    alive: bool


class SpawnResult(TypedDict):
    pid: int
    reused: bool
    create_time: float  # kernel process start time; PID + this value is the child identity


class SessionListResult(TypedDict):
    sessions: list[SessionProc]


class AliveResult(TypedDict):
    alive: bool


class SignalResult(TypedDict):
    sent: bool


class ScreenSize(TypedDict):
    x: float
    y: float
    w: float
    h: float
    scale: float  # backing scale factor


class FrontmostApp(TypedDict):
    app: str  # display name, or "" when nothing is focused


class RequestGrantsResult(TypedDict):
    screen_recording: bool
    accessibility: bool
