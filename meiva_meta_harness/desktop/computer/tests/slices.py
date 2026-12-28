from __future__ import annotations

import os
import shutil
import stat
import struct
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Literal, TypedDict
from uuid import UUID

import pytest

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.paths import meiva_home
from base.telemetry.tests.capture.event_capture import EmittedEvents, capturing_events
from meiva_meta_harness.desktop.computer import ocr as ocr_mod
from meiva_meta_harness.desktop.computer.config import COMPUTER_USE_CONFIG, ComputerUseConfig
from meiva_meta_harness.host.permissions_helper.wire import (
    AppsResult,
    AxActResult,
    AxTreeResult,
    AxWindowInfo,
    BgClickResult,
    BgKeyResult,
    BgTypeResult,
    ClickPoint,
    ClickResult,
    ClipboardReadResult,
    ClipboardWriteResult,
    DragResult,
    FocusAppResult,
    FrontmostApp,
    IndicatorStopResult,
    KeyResult,
    MouseDownResult,
    MouseReleaseAllResult,
    MouseUpResult,
    MoveResult,
    OverlayHideResult,
    OverlayShowResult,
    PingResult,
    ScreencaptureResult,
    ScreenSize,
    ScrollResult,
    SessionInfo,
    TypeResult,
    WindowCaptureResult,
    WindowInfo,
    WindowsResult,
)


# meiva:note
# The text of the one text block of a daemon `call_tool` result (the `CallToolResult` dump).
def text_block(result: dict[str, object]) -> str:
    content = result["content"]
    assert is_object_list(content)
    block = content[0]
    assert is_object_dict(block)
    text = block["text"]
    assert isinstance(text, str)
    return text


def computer_use_config(
    *,
    computer_use_lease_s: float = COMPUTER_USE_CONFIG.computer_use_lease_s,
    computer_use_loop_stall_s: float = COMPUTER_USE_CONFIG.computer_use_loop_stall_s,
    computer_use_shutdown_drain_s: float = COMPUTER_USE_CONFIG.computer_use_shutdown_drain_s,
) -> ComputerUseConfig:
    return ComputerUseConfig(
        computer_use_lease_s=computer_use_lease_s,
        computer_use_loop_stall_s=computer_use_loop_stall_s,
        computer_use_shutdown_drain_s=computer_use_shutdown_drain_s,
    )


def short_sock_dir() -> tuple[Path, Path, Callable[[Path], None]]:
    d = Path(tempfile.mkdtemp(prefix="meiva-cmcp-", dir="/tmp"))
    return d, d / "computer-mcp.sock", shutil.rmtree


def write_png(path: str | Path, width: int, height: int) -> None:
    Path(path).write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x06\x00\x00\x00"
    )


class AuditRow(TypedDict):
    event_type: str
    agent_id: UUID | None
    source: str
    payload: dict[str, object]


@pytest.fixture
def audit_log() -> Iterator[AuditLog]:
    with capturing_events() as events:
        yield AuditLog(events)


class AuditLog:
    """Read the real computer-action telemetry using the test assertions' row shape."""

    def __init__(self, events: EmittedEvents) -> None:
        self._events = events

    def _rows(self) -> list[AuditRow]:
        return [
            AuditRow(
                event_type=event.event_name,
                agent_id=event.agent_id,
                source=event.source,
                payload=event.attributes,
            )
            for event in self._events.named("computer_action")
        ]

    def __iter__(self) -> Iterator[AuditRow]:
        return iter(self._rows())

    def __len__(self) -> int:
        return len(self._rows())

    def __getitem__(self, index: int) -> AuditRow:
        return self._rows()[index]


class FakeOcr:
    def __init__(
        self,
        boxes: Sequence[Mapping[str, object]] | None = None,
        *,
        error: str | None = None,
    ) -> None:
        self._binary = ocr_mod.bin_path(home=meiva_home())
        self._binary.parent.mkdir(parents=True, exist_ok=True)
        self._tsv_path = self._binary.with_name("ocr.tsv")
        self._err_path = self._binary.with_name("ocr.err")
        self._calls_path = self._binary.with_name("ocr.calls")
        for p in (self._tsv_path, self._err_path, self._calls_path):
            p.unlink(missing_ok=True)
        self._boxes: list[Mapping[str, object]] = []
        self._error: str | None = None
        self.boxes = list(boxes or [])
        self.error = error
        script = (
            "#!/bin/sh\n"
            'printf \'%s\\n\' "$1" >> "$0.calls"\n'
            'if [ -f "$0.err" ]; then\n'
            '    cat "$0.err" >&2\n'
            "    exit 1\n"
            "fi\n"
            'cat "$0.tsv"\n'
        )
        self._binary.write_text(script)
        self._binary.chmod(self._binary.stat().st_mode | stat.S_IXUSR)
        fresh = max(time.time(), ocr_mod.SOURCE.stat().st_mtime) + 60.0
        os.utime(self._binary, (fresh, fresh))

    @property
    def boxes(self) -> list[Mapping[str, object]]:
        return self._boxes

    @boxes.setter
    def boxes(self, value: Sequence[Mapping[str, object]]) -> None:
        self._boxes = list(value)
        lines = [
            f"{item['text']}\t{item.get('x', 0.0)}\t{item.get('y', 0.0)}\t"
            f"{item.get('w', 10.0)}\t{item.get('h', 10.0)}"
            for item in self._boxes
        ]
        self._tsv_path.write_text("\n".join(lines) + ("\n" if lines else ""))

    @property
    def error(self) -> str | None:
        return self._error

    @error.setter
    def error(self, value: str | None) -> None:
        self._error = value
        if value is None:
            self._err_path.unlink(missing_ok=True)
        else:
            self._err_path.write_text(value)

    @property
    def calls(self) -> int:
        return len(self.called_paths)

    @property
    def called_paths(self) -> list[str]:
        if not self._calls_path.exists():
            return []
        return self._calls_path.read_text().splitlines()


class FakeDesktopHelper:
    def ping(self) -> PingResult:
        return {
            "pong": True,
            "preflight_screen": True,
            "ax_trusted": True,
            "ax_tree_v1": True,
            "ax_pid_tables_v1": True,
            "control_overlay_v1": True,
            "ax_act_v1": True,
            "ax_act_v2": True,
            "ax_target_v1": True,
        }

    def frontmost_app(self) -> FrontmostApp:
        return {"app": "Finder"}

    def cursor_position(self) -> ClickPoint:
        return {"x": 0.0, "y": 0.0}

    def screen_size(self) -> ScreenSize:
        return {"x": 0.0, "y": 0.0, "w": 1512.0, "h": 982.0, "scale": 2.0}

    def screencapture_region(
        self, x: int, y: int, w: int, h: int, path: str
    ) -> ScreencaptureResult:
        del x, y, w, h
        write_png(path, 3024, 1964)
        return {"path": path, "bytes": 42}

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
        del button, click_count, modifiers, duration_ms
        return {"clicked": {"x": x, "y": y}, "double": double}

    def move(self, x: float, y: float, *, modifiers: list[str] | None = None) -> MoveResult:
        del modifiers
        return {"moved": {"x": x, "y": y}}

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
        del button, modifiers
        return {"start": {"x": start_x, "y": start_y}, "end": {"x": end_x, "y": end_y}}

    def mouse_down(
        self,
        x: float | None = None,
        y: float | None = None,
        *,
        button: str = "left",
        modifiers: list[str] | None = None,
    ) -> MouseDownResult:
        return {
            "pressed": {"x": x if x is not None else 0.0, "y": y if y is not None else 0.0},
            "button": button,
            "modifiers": list(modifiers) if modifiers is not None else [],
        }

    def mouse_up(
        self,
        x: float | None = None,
        y: float | None = None,
        *,
        button: str = "left",
    ) -> MouseUpResult:
        return {
            "released": {"x": x if x is not None else 0.0, "y": y if y is not None else 0.0},
            "button": button,
            "held_ms": 0,
        }

    def mouse_release_all(self) -> MouseReleaseAllResult:
        return {"released": []}

    def type_text(self, text: str) -> TypeResult:
        return {"typed": len(text)}

    def key(
        self,
        code: int,
        *,
        cmd: bool = False,
        modifiers: list[str] | None = None,
        duration_ms: float | None = None,
    ) -> KeyResult:
        del modifiers, duration_ms
        return {"key": code, "cmd": cmd}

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
        del x, y, expected_width, expected_height, size_tolerance
        return {"pressed": True, "frontmost_changed": False, "pid": pid, "window_id": window_id}

    def bg_type(self, pid: int, window_id: int, text: str) -> BgTypeResult:
        return {
            "posted": len(text),
            "frontmost_changed": False,
            "pid": pid,
            "window_id": window_id,
        }

    def bg_key(
        self, pid: int, window_id: int, key: int, *, modifiers: list[str] | None = None
    ) -> BgKeyResult:
        return {
            "posted_key": key,
            "modifiers": list(modifiers or []),
            "frontmost_changed": False,
            "pid": pid,
            "window_id": window_id,
        }

    def scroll(
        self,
        x: float,
        y: float,
        dy: int,
        *,
        dx: int | None = None,
        modifiers: list[str] | None = None,
    ) -> ScrollResult:
        del x, y, dx, modifiers
        return {"scrolled": dy}

    def clipboard_read(self) -> ClipboardReadResult:
        return {"text": None, "types": [], "length": 0, "truncated": False}

    def clipboard_write(self, text: str) -> ClipboardWriteResult:
        return {"length": len(text)}

    def overlay_show(
        self, label: str, *, ttl_seconds: float, scope: Literal["screen", "app"] = "screen"
    ) -> OverlayShowResult:
        return {"shown": True, "window_id": 1, "expires_in": ttl_seconds}

    def overlay_hide(self) -> OverlayHideResult:
        return {"hidden": True}

    def indicator_stop(self) -> IndicatorStopResult:
        return {"stopped": False}

    def list_apps(self) -> AppsResult:
        return {"apps": []}

    def list_windows(self, app: str | None = None) -> WindowsResult:
        del app
        return {"windows": []}

    def focus_app(self, target: dict[str, object]) -> FocusAppResult:
        del target
        return {"focused": True, "pid": 1}

    def screencapture_window(self, pid: int, window_id: int, path: str) -> WindowCaptureResult:
        del pid, window_id
        write_png(path, 800, 600)
        return {
            "path": path,
            "bytes": 42,
            "width": 800,
            "height": 600,
            "origin": {"x": 0.0, "y": 0.0},
            "scale": 2.0,
        }

    def ax_window_info(self, app: str) -> AxWindowInfo:
        return {"app": app, "x": 0.0, "y": 0.0, "w": 800.0, "h": 600.0}

    def window_info(self, owner: str) -> WindowInfo:
        return {"owner": owner, "x": 0.0, "y": 0.0, "w": 800.0, "h": 600.0}

    def session_info(self) -> SessionInfo:
        return {"locked": False, "on_console": True}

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
        del app, target, scope, scope_fp, max_nodes, max_depth, budget_ms, timeout_ms, enable_ax
        raise NotImplementedError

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
        del (
            app,
            raw_id,
            action,
            pid,
            value,
            native_action,
            text,
            prefix,
            suffix,
            selection_type,
            timeout_ms,
        )
        raise NotImplementedError
