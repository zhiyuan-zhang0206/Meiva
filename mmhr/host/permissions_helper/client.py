"""Client for the macOS permissions helper daemon.

Connects to this cluster's helper and exchanges one line-delimited JSON
request/response per call over a Unix socket. Skills that drive the macOS
desktop (screen capture, clicks, keystrokes, window geometry) call these
functions instead of shelling out to screencapture / posting CGEvents
themselves -- so the privileged, permission-granted work happens in the one
signed helper process, not in every caller.
"""

from __future__ import annotations

import json
import socket
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal, overload

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.net.resilience import Policy, retry, retry_sleep
from base.native_process.os_platform import Platform
from base.paths import permissions_helper_socket

from .client_stateful import StatefulCalls
from .wire import (
    AliveResult as AliveResult,
)
from .wire import (
    AppsResult as AppsResult,
)
from .wire import (
    AxActResult as AxActResult,
)
from .wire import (
    AxNode as AxNode,
)
from .wire import (
    AxTreeResult as AxTreeResult,
)
from .wire import (
    AxWindowInfo as AxWindowInfo,
)
from .wire import (
    BgClickResult as BgClickResult,
)
from .wire import (
    BgKeyResult as BgKeyResult,
)
from .wire import (
    BgTypeResult as BgTypeResult,
)
from .wire import (
    ClickPoint as ClickPoint,
)
from .wire import (
    ClickResult as ClickResult,
)
from .wire import (
    DragResult as DragResult,
)
from .wire import (
    FocusAppResult as FocusAppResult,
)
from .wire import (
    FrontmostApp as FrontmostApp,
)
from .wire import (
    IndicatorStopResult as IndicatorStopResult,
)
from .wire import (
    KeyResult as KeyResult,
)
from .wire import (
    MoveResult as MoveResult,
)
from .wire import (
    OverlayHideResult as OverlayHideResult,
)
from .wire import (
    OverlayShowResult as OverlayShowResult,
)
from .wire import (
    PingResult as PingResult,
)
from .wire import (
    RequestGrantsResult as RequestGrantsResult,
)
from .wire import (
    ScreencaptureResult as ScreencaptureResult,
)
from .wire import (
    ScreenSize as ScreenSize,
)
from .wire import (
    ScrollResult as ScrollResult,
)
from .wire import (
    SessionInfo as SessionInfo,
)
from .wire import (
    SessionListResult as SessionListResult,
)
from .wire import (
    SessionProc as SessionProc,
)
from .wire import (
    SignalResult as SignalResult,
)
from .wire import (
    SpawnResult as SpawnResult,
)
from .wire import (
    TypeResult as TypeResult,
)
from .wire import (
    WindowCaptureResult as WindowCaptureResult,
)
from .wire import (
    WindowGeometry as WindowGeometry,
)
from .wire import (
    WindowInfo as WindowInfo,
)
from .wire import (
    WindowsResult as WindowsResult,
)

LINE_LIMIT = (
    64 * 1024 * 1024
)  # client-side cap on one response line; metadata stays small but keep headroom
_CONNECT_ATTEMPTS = 5
CONNECT_DELAY_S = 0.2
CALL_TIMEOUT_S = 30.0  # bound a connected read so a stalled helper surfaces as an error, not a hang


class PermissionsHelperError(RuntimeError):
    """A permissions helper call failed, or the daemon was unreachable."""


class UserAbortError(PermissionsHelperError):
    """The helper refused or stopped a desktop action: the user parked the mouse at the
    main display's top-left corner. The action must not be retried or replayed."""


class BackgroundRefusedError(PermissionsHelperError):
    """The helper refused a background action before performing or posting anything, so another
    way to do it is safe to try. The message is `background_refused/<reason>: <hint>`."""


def connect(path: str, *, sleep: Callable[[float], None] = retry_sleep) -> socket.socket:
    """Open the helper's Unix socket, retrying briefly while it is absent or refusing."""
    phase = ["socket"]
    policy = Policy(
        max_attempts=_CONNECT_ATTEMPTS,
        backoff=lambda attempt: CONNECT_DELAY_S,  # noqa: ARG005 — Backoff keyword name
        jitter="none",
        jitter_span=1.0,
        classify=lambda exc: (
            phase[0] == "connect" and isinstance(exc, (FileNotFoundError, ConnectionRefusedError))
        ),
        idempotent=True,
        respect_retry_after=False,
        on_final_failure=None,
    )

    def once() -> socket.socket:
        phase[0] = "socket"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        phase[0] = "connect"
        try:
            s.connect(path)
            return s
        except PermissionError:
            # Not an unreachability signal — the socket exists and answers, but
            # this caller's ACLs are wrong. Surface it raw instead of closing
            # the socket and relabeling it "not reachable": that message would
            # send a user chasing a dead helper instead of a permissions fix.
            raise
        except OSError:
            phase[0] = "close"
            s.close()
            phase[0] = "connect"
            raise

    last: OSError | None = None
    try:
        return retry(policy, sleep=sleep)(once)
    except PermissionError:
        raise
    except OSError as exc:
        if phase[0] != "connect":
            raise
        last = exc
    raise PermissionsHelperError(f"permissions helper not reachable at {path}: {last}")


def _exchange(
    s: socket.socket,
    method: str,
    req: dict[str, object],
    *,
    call_timeout_s: float = CALL_TIMEOUT_S,
) -> Mapping[str, object]:
    """Send one request line on a connected socket, read one reply, close it."""
    s.settimeout(call_timeout_s)
    try:
        s.sendall((json.dumps(req) + "\n").encode())
        buf = bytearray()
        while not buf.endswith(b"\n"):
            chunk = s.recv(1 << 20)
            if not chunk:
                break
            buf += chunk
            if len(buf) > LINE_LIMIT:
                raise PermissionsHelperError("permissions helper response exceeded line limit")
    except TimeoutError as e:
        raise PermissionsHelperError(
            f"permissions helper did not respond to {method!r} within {call_timeout_s}s"
        ) from e
    finally:
        s.close()
    return parse_reply(bytes(buf), method)


@overload
def parse_reply(buf: bytes, method: Literal["ping"]) -> PingResult: ...


@overload
def parse_reply(buf: bytes, method: str) -> Mapping[str, object]: ...


# meiva:note
# The helper's JSON-line reply contract.
def parse_reply(buf: bytes, method: str) -> Mapping[str, object]:
    if not buf:
        raise PermissionsHelperError(f"permissions helper closed without a response to {method!r}")
    if not buf.endswith(b"\n"):
        raise PermissionsHelperError(f"permissions helper response to {method!r} was truncated")
    resp = object_of(json.loads, buf)
    if not is_object_dict(resp):
        raise PermissionsHelperError(f"permissions helper response to {method!r} is not an object")
    # meiva:note
    # ok / error / result are contract-guaranteed by the daemon's dispatch; index
    # with [] so a wire-format break blows up here instead of being masked.
    if not resp["ok"]:
        # meiva:note
        # `error_code` is optional: the user-abort stop and a refused background action set it.
        if resp.get("error_code") == "user_abort":
            raise UserAbortError(str(resp["error"]))
        if resp.get("error_code") == "background_refused":
            raise BackgroundRefusedError(str(resp["error"]))
        raise PermissionsHelperError(str(resp["error"]))
    result = resp["result"]
    if not is_object_dict(result):
        raise PermissionsHelperError(f"permissions helper result for {method!r} is not an object")
    return result


class PermissionsHelperClient(StatefulCalls):
    """The calls to one permissions helper, over the Unix socket it listens on.

    The socket is fixed at construction: the composition root that owns the helper's
    cluster (``helper_client`` for the usual per-cluster helper)
    decides which helper a caller talks to, and every call below dials that one.
    """

    def __init__(
        self,
        sock_path: str | Path,
        *,
        call_timeout_s: float = CALL_TIMEOUT_S,
        sleep: Callable[[float], None] = retry_sleep,
    ) -> None:
        self._sock_path = Path(sock_path)
        self._call_timeout_s = call_timeout_s
        self._sleep = sleep

    @property
    def sock_path(self) -> Path:
        return self._sock_path

    # meiva:note
    # One JSON-line request/response over this helper's Unix socket (one request per fresh connection).
    def _call_raw(self, method: str, **args: object) -> Mapping[str, object]:
        req = {"id": 1, "method": method, **args}
        return _exchange(
            connect(str(self._sock_path), sleep=self._sleep),
            method,
            req,
            call_timeout_s=self._call_timeout_s,
        )

    def ping(self) -> PingResult:
        """Report the helper's liveness and whether it holds the desktop grants."""
        return self.call("ping")

    def screencapture_region(
        self, x: int, y: int, w: int, h: int, path: str
    ) -> ScreencaptureResult:
        """Capture the screen rectangle (x, y, w, h) to a PNG at `path`."""
        return self.call("screencapture_region", x=x, y=y, w=w, h=h, path=path)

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
        """Click at a logical global screen point, optionally with modifiers and a hold."""
        args: dict[str, object] = {}
        if button != "left":
            args["button"] = button
        if click_count is not None:
            args["click_count"] = click_count
        if modifiers is not None:
            args["modifiers"] = modifiers
        if duration_ms is not None:
            args["duration_ms"] = duration_ms
        if args:
            self._require_native_input()
        return self.call("click", x=x, y=y, double=double, **args)

    def _require_native_input(self) -> None:
        if self.ping().get("native_input_v1") is not True:
            raise PermissionsHelperError(
                "permissions helper lacks native_input_v1; update it before using extended input"
            )

    def move(self, x: float, y: float, *, modifiers: list[str] | None = None) -> MoveResult:
        """Move the pointer without pressing a button (logical global coordinates)."""
        return self.call("move", x=x, y=y, modifiers=[] if modifiers is None else modifiers)

    def cursor_position(self) -> ClickPoint:
        """Read the actual global pointer position in logical points."""
        return self.call("cursor_position")

    def require_capability(self, capability: str, use: str) -> None:
        """Refuse `use` on a running helper that does not advertise `capability`.

        A helper built before a feature would ignore its options or not know its methods, so the
        client says what is missing instead of letting the call half-work."""
        if self.ping().get(capability) is not True:
            raise PermissionsHelperError(
                f"permissions helper lacks {capability}; update it before using {use}"
            )

    def drag(
        self,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        *,
        button: str | None = None,
        modifiers: list[str] | None = None,
    ) -> DragResult:
        """Drag a mouse button (left unless `button` names another) between global screen points
        (logical coordinates), with `modifiers` held from before the press until after the release."""
        args: dict[str, object] = {}
        if button is not None:
            args["button"] = button
        if modifiers is not None:
            args["modifiers"] = modifiers
        if args:
            self.require_capability("mouse_hold_v1", "drag options")
        return self.call(
            "drag",
            start_x=start_x,
            start_y=start_y,
            end_x=end_x,
            end_y=end_y,
            **args,
        )

    def type_text(self, text: str) -> TypeResult:
        """Type `text` as keyboard input into the focused field (handles CJK)."""
        return self.call("type", text=text)

    def key(
        self,
        code: int,
        *,
        cmd: bool = False,
        modifiers: list[str] | None = None,
        duration_ms: float | None = None,
    ) -> KeyResult:
        """Press and release one virtual key, optionally holding it with modifiers."""
        args: dict[str, object] = {}
        if modifiers is not None:
            args["modifiers"] = modifiers
        if duration_ms is not None:
            args["duration_ms"] = duration_ms
        if args:
            self._require_native_input()
        return self.call("key", code=code, cmd=cmd, **args)

    def bg_click(
        self,
        pid: int,
        window_id: int,
        x: float,
        y: float,
        *,
        expected_width: float | None = None,
        expected_height: float | None = None,
        size_tolerance: float | None = None,
    ) -> BgClickResult:
        """Press the control at a point of one window (logical points from its top-left corner)
        while it stays in the background. Give the size the window was seen at to refuse one that
        was resized since, by more than `size_tolerance` points (1 by default)."""
        self.require_capability("bg_input_v1", "background input")
        args: dict[str, object] = {}
        for name, value in (
            ("expected_width", expected_width),
            ("expected_height", expected_height),
            ("size_tolerance", size_tolerance),
        ):
            if value is not None:
                args[name] = value
        return self.call("bg_click", pid=pid, window_id=window_id, x=x, y=y, **args)

    def bg_type(self, pid: int, window_id: int, text: str) -> BgTypeResult:
        """Send `text` as key presses to its app's focused window while that stays in the
        background. macOS gives no receipt, so check the window afterwards."""
        self.require_capability("bg_input_v1", "background input")
        return self.call("bg_type", pid=pid, window_id=window_id, text=text)

    def bg_key(
        self, pid: int, window_id: int, key: int, *, modifiers: list[str] | None = None
    ) -> BgKeyResult:
        """Send one virtual key, with shift and/or alt at most, to its app's focused window while
        that stays in the background."""
        self.require_capability("bg_input_v1", "background input")
        args: dict[str, object] = {} if modifiers is None else {"modifiers": modifiers}
        return self.call("bg_key", pid=pid, window_id=window_id, key=key, **args)

    def scroll(
        self,
        x: float,
        y: float,
        dy: int,
        *,
        dx: int | None = None,
        modifiers: list[str] | None = None,
    ) -> ScrollResult:
        """Scroll by signed vertical/horizontal pixel deltas at a logical global point."""
        args: dict[str, object] = {}
        if dx is not None:
            args["dx"] = dx
        if modifiers is not None:
            args["modifiers"] = modifiers
        if args:
            self._require_native_input()
        return self.call("scroll", x=x, y=y, dy=dy, **args)

    def _require_control_overlay(self) -> None:
        self.require_capability("control_overlay_v1", "the control overlay")

    def overlay_show(
        self, label: str, *, ttl_seconds: float, scope: Literal["screen", "app"] = "screen"
    ) -> OverlayShowResult:
        """Show the controller on the main display or renew its expiry (1 to 3600 seconds)."""
        self._require_control_overlay()
        return self.call("overlay_show", label=label, ttl_seconds=ttl_seconds, scope=scope)

    def overlay_hide(self) -> OverlayHideResult:
        """Hide the controller and report whether the overlay was visible."""
        self._require_control_overlay()
        return self.call("overlay_hide")

    def _require_capture_indicator(self) -> None:
        if self.ping().get("capture_indicator_v1") is not True:
            raise PermissionsHelperError(
                "permissions helper lacks capture_indicator_v1; update it before using the capture indicator"
            )

    def indicator_stop(self) -> IndicatorStopResult:
        """End the capture badge now; a no-op when none is showing.

        The helper shows the badge itself, on the window each input lands on, and ends it after
        ten idle seconds; this is for handing the screen over sooner.
        """
        self._require_capture_indicator()
        return self.call("indicator_stop")

    def list_apps(self) -> AppsResult:
        """List running GUI applications by process and bundle identity."""
        return self.call("list_apps")

    def list_windows(self, app: str | None = None) -> WindowsResult:
        """List live window-server identities, optionally for one exact application."""
        args: dict[str, object] = {} if app is None else {"app": app}
        return self.call("list_windows", **args)

    def focus_app(self, target: dict[str, object]) -> FocusAppResult:
        """Explicitly activate a running app selected by pid or unique bundle identity."""
        return self.call("focus_app", **target)

    def screencapture_window(self, pid: int, window_id: int, path: str) -> WindowCaptureResult:
        """Capture the identified window, verifying its live owning process."""
        return self.call("screencapture_window", pid=pid, window_id=window_id, path=path)

    def ax_window_info(self, app: str) -> AxWindowInfo:
        """Report the on-screen geometry of `app`'s focused window via accessibility."""
        return self.call("ax_window_info", app=app)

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
        """Read the selected process's focused-window accessibility tree (or the subtree under the
        raw id `scope`, whose fingerprint is `scope_fp`), bounded by node, depth and
        time limits. `target` selects PID or unique bundle ID without activation;
        an `app` name must match exactly one running process."""
        req: dict[str, object] = {
            "max_nodes": max_nodes,
            "max_depth": max_depth,
            "budget_ms": budget_ms,
            "timeout_ms": timeout_ms,
            "enable_ax": enable_ax,
        }
        if scope is not None:
            req["scope"] = scope
            req["scope_fp"] = scope_fp
        if target is not None:
            if app is not None:
                raise ValueError("ax_tree takes exactly one of app or target")
            req.update(target)
        elif app is not None:
            req["app"] = app
        return self.call("ax_tree", **req)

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
        """Perform `action` (press / show_menu / focus / set_value) on the element
        the latest walk numbered `raw_id`. `pid` pins the observed process, while
        `app` remains display metadata. `value` is written, never echoed."""
        req: dict[str, object] = {"timeout_ms": timeout_ms}
        if pid is not None:
            req["pid"] = pid
        if value is not None:
            req["value"] = value
        for name, supplied in (
            ("native_action", native_action),
            ("text", text),
            ("prefix", prefix),
            ("suffix", suffix),
            ("selection_type", selection_type),
        ):
            if supplied is not None:
                req[name] = supplied
        return self.call("ax_act", app=app, id=raw_id, action=action, **req)

    def window_info(self, owner: str) -> WindowInfo:
        """Report the geometry of `owner`'s normal on-screen window via the window list."""
        return self.call("window_info", owner=owner)

    def session_info(self) -> SessionInfo:
        """Report whether the login session is locked or off-console."""
        return self.call("session_info")

    def spawn_process(
        self,
        name: str,
        argv: list[str],
        env: dict[str, str],
        cwd: str,
        stdout: str,
        stderr: str,
    ) -> SpawnResult:
        """Spawn or reuse a named direct child; returns its PID, start time and reuse flag."""
        result: SpawnResult = self.call(
            "spawn",
            name=name,
            argv=argv,
            env=env,
            cwd=cwd,
            stdout=stdout,
            stderr=stderr,
        )
        return result

    def session_list(self, prefix: str = "") -> list[SessionProc]:
        """List helper-owned process sessions whose names start with `prefix`."""
        result: SessionListResult = self.call("session_list", prefix=prefix)
        return result["sessions"]

    def session_has(self, name: str) -> bool:
        """Report whether the named helper-owned process session is alive."""
        result: AliveResult = self.call("session_has", name=name)
        return result["alive"]

    def signal_session(
        self,
        *,
        name: str | None = None,
        pid: int | None = None,
        sig: int = 15,
    ) -> bool:
        """Send `sig` to the named child's process group or to one explicit PID."""
        if (name is None) == (pid is None):
            raise ValueError("exactly one of name or pid is required")
        if name is not None:
            result: SignalResult = self.call("signal", name=name, sig=sig)
        else:
            result = self.call("signal", pid=pid, sig=sig)
        return result["sent"]

    def screen_size(self) -> ScreenSize:
        """Report the main display's geometry in logical points + backing scale.

        Computer-use callers use this to map screenshot pixels (physical) to
        click coordinates (logical): divide by `scale`."""
        return self.call("screen_size")

    def frontmost_app(self) -> FrontmostApp:
        """Report the frontmost application's display name ("" when none)."""
        return self.call("frontmost_app")

    def request_grants(self) -> RequestGrantsResult:
        self.require_capability("request_grants_v1", "grant requests")
        result: RequestGrantsResult = self.call("request_grants")
        return result


HelperFactory = Callable[[], PermissionsHelperClient]
"""How a caller reaches its permissions helper: a composition root hands this to the code that
needs the helper, and nothing below it builds a client of its own (so a host that cannot run a
helper never reads the helper's port)."""


# meiva:note
# The client for this cluster's permissions helper: the composition root's one way to reach it. The socket is keyed by the cluster's helper `port` and sits under `home`.
def helper_client(*, home: Path, port: int) -> PermissionsHelperClient:
    return PermissionsHelperClient(permissions_helper_socket(home, port))


def helper_for(platform: Platform, *, home: Path, port: Callable[[], int]) -> HelperFactory | None:
    """The permissions-helper factory a platform runs with, or None where it has no helper.

    macOS service ancestry is mandatory there, so darwin always gets the real factory: no
    setting, environment variable or flag turns it off. Linux has no helper and gets None. The
    composition root calls this once; None means only "this platform has no helper" and is never
    a way to opt out of one. `port` names the cluster's helper port and is called each time the
    factory builds a client, so a root that has not read its configuration yet reads it only when
    a macOS code path asks for a client."""
    if platform.system == "darwin":
        return lambda: helper_client(home=home, port=port())
    if platform.system == "linux":
        return None
    raise ValueError(f"no permissions-helper decision for platform {platform.system!r}")
