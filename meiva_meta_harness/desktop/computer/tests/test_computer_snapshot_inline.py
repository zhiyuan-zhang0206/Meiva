"""`snapshot` with an attached image or element tree, from the daemon's request to its reply."""

from __future__ import annotations

import asyncio
import json
import threading
from base64 import b64decode
from io import BytesIO
from pathlib import Path
from uuid import UUID

import pytest
from mcp import types
from PIL import Image

from base.api_contracts.host.desktop_mcp import (
    DesktopForwardRequest,
    DesktopPeerReply,
    encode_file_payload,
)
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.paths import meiva_home
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.host.permissions_helper.wire import (
    AppInfo,
    AppsResult,
    FrontmostApp,
    ScreencaptureResult,
    ScreenSize,
    WindowCaptureResult,
)

from ..mcp_daemon import ComputerMcpDaemon
from ..protocol import Response
from ..targets import CaptureFrame
from .slices import AuditLog, FakeDesktopHelper, computer_use_config, text_block
from .slices import audit_log as audit_log
from .test_computer_ax_act import FakeAxApp

_ONE, _TWO = agent_uuid(1), agent_uuid(2)
_PRESS: dict[str, object] = {"id": "e2", "action": "press"}
_MAIL: AppInfo = {"pid": 4242, "name": "Mail", "bundle_id": "org.test.mail"}
_NOTES: AppInfo = {"pid": 51, "name": "Notes", "bundle_id": "org.test.notes"}


class _Mac(FakeAxApp):
    """A 2x main display with Mail in front. Captures are real PNGs of two pixels per point."""

    def __init__(self) -> None:
        super().__init__()
        self.screen: ScreenSize = {"x": 0.0, "y": 0.0, "w": 1512.0, "h": 982.0, "scale": 2.0}
        self.apps: list[AppInfo] = [_MAIL, _NOTES]
        self.front = "Mail"
        self.front_after_capture = "Mail"
        self.captures = 0
        self.capturing = threading.Event()
        self.finish_capture = threading.Event()
        self.finish_capture.set()

    def screen_size(self) -> ScreenSize:
        return self.screen

    def frontmost_app(self) -> FrontmostApp:
        return {"app": self.front}

    def list_apps(self) -> AppsResult:
        return {"apps": list(self.apps)}

    def _shoot(self, path: str, width: int, height: int) -> None:
        self.captures += 1
        self.capturing.set()
        assert self.finish_capture.wait(timeout=5)
        Image.linear_gradient("L").resize((width, height)).convert("RGBA").save(path, "PNG")
        self.front = self.front_after_capture

    def screencapture_region(
        self, x: int, y: int, w: int, h: int, path: str
    ) -> ScreencaptureResult:
        del x, y
        self._shoot(path, w * 2, h * 2)
        return {"path": path, "bytes": 42}

    def screencapture_window(self, pid: int, window_id: int, path: str) -> WindowCaptureResult:
        del pid, window_id
        self._shoot(path, 1600, 1200)
        return {
            "path": path,
            "bytes": 42,
            "width": 1600,
            "height": 1200,
            "origin": {"x": 30.0, "y": 40.0},
            "scale": 2.0,
        }

    def walked(self) -> list[object]:
        """What each tree walk selected, in order."""
        return [args["target"] for name, args in self.calls if name == "ax_tree"]


class _Peer:
    """Another host's reply to a forwarded snapshot."""

    def __init__(self, reply: DesktopPeerReply) -> None:
        self.reply = reply
        self.asked: list[DesktopForwardRequest] = []

    async def forward(self, request: DesktopForwardRequest) -> DesktopPeerReply:
        self.asked.append(request)
        return self.reply


def _daemon(helper: FakeDesktopHelper, peer: _Peer | None = None) -> ComputerMcpDaemon:
    return ComputerMcpDaemon(
        computer_use_config(),
        sock="/nonexistent-test.sock",
        helper=helper,
        clock=system_clock(),
        home=meiva_home(),
        swiftc=None,
        forwarder=peer,
    )


@pytest.fixture
def mac() -> _Mac:
    return _Mac()


@pytest.fixture
def daemon(mac: _Mac) -> ComputerMcpDaemon:
    return _daemon(mac)


async def _call(
    daemon: ComputerMcpDaemon, tool: str, args: dict[str, object], who: UUID = _ONE
) -> Response:
    return await daemon._dispatch(
        {"id": 1, "method": "call_tool", "tool": tool, "args": args, "agent_id": str(who)}
    )


def _result(reply: Response) -> dict[str, object]:
    assert reply["ok"] is True, reply
    result = reply["result"]
    assert is_object_dict(result)
    return result


def _body(reply: Response) -> dict[str, object]:
    body = object_of(json.loads, text_block(_result(reply)))
    assert is_object_dict(body)
    return body


def _error(reply: Response) -> str:
    assert reply["ok"] is False, reply
    return reply["error"]


def _attached(reply: Response) -> tuple[Image.Image, str]:
    """The decoded image block, which follows the one JSON block, and its base64."""
    content = _result(reply)["content"]
    assert is_object_list(content) and len(content) == 2
    text, image = content
    assert is_object_dict(text) and text["type"] == "text"
    assert is_object_dict(image) and set(image) == {"type", "data", "mimeType"}
    assert (image["type"], image["mimeType"]) == ("image", "image/jpeg")
    data = image["data"]
    assert isinstance(data, str)
    return Image.open(BytesIO(b64decode(data, validate=True))), data


def _tree(body: dict[str, object]) -> str:
    ax_tree = body["ax_tree"]
    assert is_object_dict(ax_tree)
    tree = ax_tree["tree"]
    assert isinstance(tree, str)
    return tree


# ── without the new arguments ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("selector", "after_path"),
    [
        (
            {},
            ' "source": "screen", "screen": {"width": 1512.0, "height": 982.0, "scale": 2.0},'
            ' "pixels": {"width": 3024, "height": 1964}}',
        ),
        (
            {"region": {"x": 100, "y": 150, "w": 200, "h": 100}},
            ' "source": "region", "frame": {"coordinate_space": "region_pixels",'
            ' "origin": {"x": 100, "y": 150}, "scale": 2.0,'
            ' "pixels": {"width": 400, "height": 200}},'
            ' "pixels": {"width": 400, "height": 200}}',
        ),
        (
            {"target": {"pid": 77, "window_id": 42}},
            ' "source": "window", "frame": {"coordinate_space": "window_pixels",'
            ' "origin": {"x": 30.0, "y": 40.0}, "scale": 2.0,'
            ' "pixels": {"width": 1600, "height": 1200},'
            ' "target": {"pid": 77, "window_id": 42}},'
            ' "pixels": {"width": 1600, "height": 1200}}',
        ),
    ],
)
@pytest.mark.parametrize(
    "switched_off", [{}, {"inline_image": False, "max_edge": None, "include_ax_tree": False}]
)
async def test_a_plain_snapshot_replies_as_it_did_before_the_new_arguments(
    daemon: ComputerMcpDaemon,
    mac: _Mac,
    selector: dict[str, object],
    after_path: str,
    switched_off: dict[str, object],
) -> None:
    reply = await _call(daemon, "snapshot", {**selector, **switched_off})
    text = f'{{"path": {json.dumps(_body(reply)["path"])},{after_path}'
    assert reply == {
        "id": 1,
        "ok": True,
        "result": {"content": [{"type": "text", "text": text}], "isError": False},
    }
    assert mac.walked() == []


# ── inline_image ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("args", "size"),
    [
        ({}, (1372, 891)),
        ({"max_edge": None}, (1372, 891)),
        ({"max_edge": 256}, (256, 166)),
        ({"max_edge": 2576}, (2380, 1545)),
        ({"include_ocr": False, "include_ax": False}, (1372, 891)),
    ],
)
async def test_the_attached_jpeg_has_the_size_its_frame_states(
    daemon: ComputerMcpDaemon, args: dict[str, object], size: tuple[int, int]
) -> None:
    reply = await _call(daemon, "snapshot", {"inline_image": True, **args})
    jpeg, _ = _attached(reply)
    assert (jpeg.format, jpeg.size) == ("JPEG", size)
    _ = types.CallToolResult.model_validate(_result(reply))

    body = _body(reply)
    assert list(body) == ["path", "source", "screen", "pixels", "inline_frame"]
    assert body["inline_frame"] == {
        "coordinate_space": "region_pixels",
        "origin": {"x": 0, "y": 0},
        "scale": pytest.approx(2 * size[0] / 3024),
        "pixels": {"width": size[0], "height": size[1]},
    }
    with Image.open(str(body["path"])) as png:
        assert (png.format, png.size) == ("PNG", (3024, 1964)), "path keeps the full capture"


async def test_an_inline_frame_places_a_click_and_leaves_the_global_scale_alone(
    daemon: ComputerMcpDaemon, mac: _Mac
) -> None:
    frame = _body(await _call(daemon, "snapshot", {"inline_image": True}))["inline_frame"]
    assert (await _call(daemon, "click", {"x": 686, "y": 445.5, "frame": frame}))["ok"]
    assert mac.clicks.pop() == pytest.approx((756.0, 445.5 * 3024 / 1372 / 2), abs=1e-9)
    assert not (await _call(daemon, "click", {"x": 1372, "y": 0, "frame": frame}))["ok"]
    assert (await _call(daemon, "click", {"x": 100, "y": 200}))["ok"]
    assert mac.clicks == [(50.0, 100.0)], "without a frame, pixels are the display's own"


async def test_a_region_at_a_negative_origin_maps_through_its_inline_frame(
    daemon: ComputerMcpDaemon, mac: _Mac
) -> None:
    mac.screen = {"x": -1512.0, "y": -100.0, "w": 1512.0, "h": 982.0, "scale": 2.0}
    region = {"x": -1400, "y": -50, "w": 400, "h": 300}
    reply = await _call(
        daemon, "snapshot", {"region": region, "inline_image": True, "max_edge": 256}
    )
    body = _body(reply)
    assert _attached(reply)[0].size == (256, 192)
    assert is_object_dict(body["frame"]) and body["frame"]["pixels"] == {
        "width": 800,
        "height": 600,
    }
    frame = body["inline_frame"]
    drag = {"start_x": 0, "start_y": 0, "end_x": 192, "end_y": 48, "frame": frame}
    assert _body(await _call(daemon, "drag", drag)) == {
        "start": {"x": -1400, "y": -50},
        "end": {"x": -1100, "y": 25},
    }
    assert (await _call(daemon, "click", {"x": 128, "y": 96, "frame": frame}))["ok"]
    assert mac.clicks == [(-1200, 100)]


async def test_a_window_inline_frame_names_its_window_and_never_moves_the_pointer(
    daemon: ComputerMcpDaemon, mac: _Mac
) -> None:
    target = {"pid": 77, "window_id": 42}
    reply = await _call(
        daemon, "snapshot", {"target": target, "inline_image": True, "max_edge": 800}
    )
    assert _attached(reply)[0].size == (800, 600)
    frame = _body(reply)["inline_frame"]
    assert frame == {
        "coordinate_space": "window_pixels",
        "origin": {"x": 30, "y": 40},
        "scale": 1,
        "pixels": {"width": 800, "height": 600},
        "target": target,
    }
    assert CaptureFrame.parse(frame).as_dict() == frame
    assert _body(await _call(daemon, "click", {"x": 1, "y": 1, "frame": frame})) == {
        "pressed": True,
        "frontmost_changed": False,
        **target,
    }
    assert mac.clicks == []


async def test_the_audit_event_names_the_capture_and_carries_no_image(
    daemon: ComputerMcpDaemon, audit_log: AuditLog
) -> None:
    reply = await _call(daemon, "snapshot", {"inline_image": True, "task_id": 5})
    _, data = _attached(reply)
    [row] = audit_log
    assert row["payload"] == {
        "action": "snapshot",
        "app": "Mail",
        "outcome": "ok",
        "error": None,
        "coords": None,
        "path": _body(reply)["path"],
        "task_id": 5,
    }
    assert len(data) > 1000 and data[:64] not in repr(row)


async def test_a_capture_that_cannot_be_encoded_is_one_audited_error(audit_log: AuditLog) -> None:
    # The base fake writes a PNG header with no image data: enough to measure, not to decode.
    daemon = _daemon(FakeDesktopHelper())
    assert (await _call(daemon, "snapshot", {}))["ok"]
    failed = _error(await _call(daemon, "snapshot", {"inline_image": True}))
    assert failed.startswith("UnidentifiedImageError: ")
    assert [row["payload"]["outcome"] for row in audit_log] == ["ok", "error"]
    assert audit_log[1]["payload"]["error"] == failed
    assert audit_log[1]["payload"]["path"] is None


async def test_a_remote_snapshot_keeps_its_image_and_saves_its_capture_here(mac: _Mac) -> None:
    remote = _result(await _call(_daemon(mac), "snapshot", {"inline_image": True}))
    remote_body = object_of(json.loads, text_block(remote))
    assert is_object_dict(remote_body)
    capture = Path(str(remote_body["path"]))
    peer = _Peer(
        DesktopPeerReply(
            ok=True,
            result=remote,
            artifact_file=encode_file_payload(capture.name, capture.read_bytes()),
            artifact_remote_path="/remote/capture.png",
            artifact_stamp="20261228T043000123456",
        )
    )
    reply = await _call(
        _daemon(FakeDesktopHelper(), peer), "snapshot", {"inline_image": True, "host": "peer"}
    )
    assert [request.args for request in peer.asked] == [{"inline_image": True}]
    body = _body(reply)
    saved = Path(str(body["path"]))
    assert body == {**remote_body, "path": str(saved), "remote_path": "/remote/capture.png"}
    assert saved != capture and saved.read_bytes() == capture.read_bytes()
    content, sent = _result(reply)["content"], remote["content"]
    assert is_object_list(content) and is_object_list(sent)
    assert len(content) == 2 and content[1] == sent[1]


async def test_a_capture_too_thin_to_downscale_fails_the_call(
    daemon: ComputerMcpDaemon, audit_log: AuditLog
) -> None:
    sliver = {"x": 0, "y": 0, "w": 1512, "h": 1}
    refused = await _call(
        daemon, "snapshot", {"region": sliver, "inline_image": True, "max_edge": 1000}
    )
    assert "too thin for inline_image" in _error(refused)
    assert [row["payload"]["outcome"] for row in audit_log] == ["error"]


# ── include_ax_tree ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("args", "button"),
    [
        ({}, '[e2] button "Send" @120,80 200x80 AXPress'),
        # 1372/3024 of those pixels: (120, 80) lands at (54.4, 36.3).
        ({"inline_image": True}, '[e2] button "Send" @54,36 91x36 AXPress'),
    ],
)
async def test_the_tree_is_in_the_pixels_of_the_image_the_reply_carries(
    daemon: ComputerMcpDaemon, mac: _Mac, args: dict[str, object], button: str
) -> None:
    body = _body(await _call(daemon, "snapshot", {"include_ax_tree": True, **args}))
    ax_tree = body["ax_tree"]
    assert is_object_dict(ax_tree)
    assert (ax_tree["app"], ax_tree["pid"], ax_tree["shown"]) == ("Mail", 4242, 4)
    assert button in [line.strip() for line in _tree(body).splitlines()]
    # The ids are the ones ax_act takes, with no ax_tree call between.
    assert (await _call(daemon, "ax_act", _PRESS))["ok"]
    assert mac.acted == [("send", "press", None)]


async def test_the_walk_stays_on_the_app_that_was_in_front_when_the_call_was_admitted(
    daemon: ComputerMcpDaemon, mac: _Mac
) -> None:
    mac.front_after_capture = "Notes"
    _ = _body(await _call(daemon, "snapshot", {"include_ax_tree": True}))
    assert mac.front == "Notes" and mac.walked() == [{"pid": 4242}]


async def test_a_peer_app_lease_refuses_the_walk_before_anything_is_read(
    daemon: ComputerMcpDaemon, mac: _Mac
) -> None:
    assert (await _call(daemon, "ax_tree", {"target": {"pid": 4242}}, _TWO))["ok"]
    assert (await _call(daemon, "ax_act", _PRESS, _TWO))["ok"]
    walks = mac.walked()

    for args in ({}, {"inline_image": True}):
        refused = _error(await _call(daemon, "snapshot", {"include_ax_tree": True, **args}))
        assert "screen busy" in refused and "app Mail (pid=4242)" in refused
    assert mac.walked() == walks and mac.captures == 0
    assert (await _call(daemon, "ax_act", _PRESS, _TWO))["ok"], "the holder's ids still work"

    assert (await _call(daemon, "snapshot", {"inline_image": True}))["ok"], "no tree, no conflict"
    assert (await _call(daemon, "snapshot", {"include_ax_tree": True}, _TWO))["ok"]
    mac.front = "Notes"
    assert (await _call(daemon, "snapshot", {"include_ax_tree": True}))["ok"]
    assert mac.walked()[-1] == {"pid": 51}


async def test_a_peer_write_waits_for_a_snapshot_walk_of_the_same_app(
    daemon: ComputerMcpDaemon, mac: _Mac
) -> None:
    assert (await _call(daemon, "ax_tree", {"target": {"pid": 4242}}, _TWO))["ok"]
    mac.finish_capture.clear()
    looking = asyncio.create_task(_call(daemon, "snapshot", {"include_ax_tree": True}))
    try:
        assert await asyncio.to_thread(mac.capturing.wait, 5)
        pressing = asyncio.create_task(_call(daemon, "ax_act", _PRESS, _TWO))
        done, _ = await asyncio.wait({pressing}, timeout=0.2)
        assert not done and mac.acted == []
    finally:
        mac.finish_capture.set()
    assert (await looking)["ok"]
    # The walk renumbered the elements, so the write is told to look again and presses nothing.
    assert "call ax_tree again" in _error(await pressing) and mac.acted == []
    assert [name for name, _ in mac.calls] == ["ax_tree", "ax_tree", "ax_act"]


@pytest.mark.parametrize(
    ("front", "apps", "reason"),
    [
        ("", [_MAIL], "no app is frontmost"),
        ("Mail", [_NOTES], "missing or ambiguous"),
        ("Mail", [_MAIL, {**_MAIL, "pid": 4243}], "missing or ambiguous"),
    ],
)
async def test_the_front_app_must_resolve_to_one_process(
    daemon: ComputerMcpDaemon, mac: _Mac, front: str, apps: list[AppInfo], reason: str
) -> None:
    mac.front, mac.apps = front, apps
    refused = _error(await _call(daemon, "snapshot", {"include_ax_tree": True}))
    assert refused.startswith("ComputerUseError: ") and reason in refused
    assert mac.captures == 0 and mac.walked() == []


async def test_a_failed_walk_fails_the_whole_snapshot(
    daemon: ComputerMcpDaemon, mac: _Mac, audit_log: AuditLog
) -> None:
    mac.caps["ax_pid_tables_v1"] = False
    refused = _error(
        await _call(daemon, "snapshot", {"include_ax_tree": True, "inline_image": True})
    )
    assert "predates ax_tree" in refused and mac.captures == 1
    assert [row["payload"]["outcome"] for row in audit_log] == ["error"]


async def test_an_unusable_tree_is_reported_as_data(daemon: ComputerMcpDaemon, mac: _Mac) -> None:
    mac.elements = []
    reply = await _call(daemon, "snapshot", {"include_ax_tree": True, "inline_image": True})
    ax_tree = _body(reply)["ax_tree"]
    assert is_object_dict(ax_tree) and ax_tree["tree"] == ""
    quality = ax_tree["quality"]
    assert is_object_dict(quality)
    assert (quality["ok"], quality["reason"]) == (False, "no_window")
    assert _attached(reply)[0].size == (1372, 891)
