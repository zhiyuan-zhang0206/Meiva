"""Unit tests for the computer-use MCP daemon (meiva_meta_harness/desktop/computer/mcp_daemon.py).

Covers tool dispatch against an isolated permissions helper, per-agent
observations, and the computer_action audit stream.
"""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import suppress
from pathlib import Path
from typing import TypedDict, Unpack
from uuid import UUID

import pytest

from base.api_contracts.host.desktop_mcp import DesktopForwardRequest, DesktopPeerReply
from base.clock import Clock
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.env.process_lifecycle import ProcessKind, SidecarKind
from base.host.env.processes import ProcessHomes, process_environment
from base.paths import computer_mcp_socket, desktop_peer_socket, meiva_home
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.mcp_socket_bridge import SocketLink, dial_unix_socket
from meiva_meta_harness.host.permissions_helper.client import UserAbortError
from meiva_meta_harness.host.permissions_helper.wire import (
    AxWindowInfo,
    ClickPoint,
    ClickResult,
    FrontmostApp,
    IndicatorStopResult,
    KeyResult,
    ScreencaptureResult,
    ScreenSize,
    ScrollResult,
    SessionInfo,
    TypeResult,
    WindowInfo,
)

from ..mcp_daemon import ComputerMcpDaemon
from ..ocr import OcrItem
from ..ocr import text as ocr_text_mod
from ..protocol import Response, WireRequest
from ..screen import DesktopHelper
from .slices import AuditLog, FakeDesktopHelper, FakeOcr, computer_use_config, short_sock_dir
from .slices import audit_log as audit_log

_AGENT = agent_uuid(7)


async def test_remote_call_uses_host_home_from_sidecar_environment() -> None:
    root, _, cleanup = short_sock_dir()
    homes = ProcessHomes(root, root / "host", root / "data")
    env = process_environment(
        ProcessKind.SIDECAR, environ={}, homes=homes, sidecar=SidecarKind.COMPUTER_MCP
    )
    assert env["MEIVA_NODE_HOME"] == str(homes.host_home)
    assert env["MEIVA_HOME"] == str(homes.meiva_home)
    seen: list[DesktopForwardRequest] = []
    result: dict[str, object] = {
        "content": [{"type": "text", "text": "remote cursor"}],
        "isError": False,
    }

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            seen.append(DesktopForwardRequest.model_validate_json(await reader.readline()))
            reply = DesktopPeerReply(ok=True, result=result)
            writer.write((reply.model_dump_json() + "\n").encode())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    try:
        peer_socket = homes.host_home / "run" / "desktop-peer.sock"
        peer_socket.parent.mkdir(parents=True)
        async with await asyncio.start_unix_server(answer, path=peer_socket):
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "meiva_meta_harness.desktop.computer.mcp_daemon",
                "--machine-name",
                "local",
                env=env,
            )
            try:
                reader, writer = await dial_unix_socket(
                    str(computer_mcp_socket(homes.meiva_home)), service_label="computer MCP daemon"
                )
                link = SocketLink(
                    reader,
                    writer,
                    service_label="computer MCP daemon",
                    timeout_reader=lambda: 5.0,
                    extra_fields={"agent_id": None},
                )
                try:
                    reply = await link.request(
                        {"method": "call_tool", "tool": "cursor_position", "args": {"host": "peer"}}
                    )
                    assert reply == result
                finally:
                    link.close()
            finally:
                with suppress(ProcessLookupError):
                    child.terminate()
                try:
                    _ = await asyncio.wait_for(child.wait(), 5.0)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        child.kill()
                    _ = await child.wait()
        assert seen == [
            DesktopForwardRequest(
                target_host="peer", service="computer", tool="cursor_position", args={}
            )
        ]
        assert not desktop_peer_socket(homes.meiva_home).exists()
    finally:
        cleanup(root)


class ConfigOverrides(TypedDict, total=False):
    computer_use_lease_s: float
    computer_use_loop_stall_s: float
    computer_use_shutdown_drain_s: float


def computer_daemon(
    *,
    helper: DesktopHelper | None = None,
    clock: Clock | None = None,
    home: Path | None = None,
    **config: Unpack[ConfigOverrides],
) -> ComputerMcpDaemon:
    return ComputerMcpDaemon(
        computer_use_config(**config),
        sock="/nonexistent-test.sock",
        helper=helper if helper is not None else FakeHelper(),
        clock=clock if clock is not None else system_clock(),
        home=meiva_home() if home is None else home,
        swiftc=None,
    )


def _req(
    method: str,
    *,
    tool: str | None = None,
    args: dict[str, object] | None = None,
    agent_id: UUID | None = _AGENT,
) -> WireRequest:
    return {
        "id": 1,
        "method": method,
        "tool": tool,
        "args": args or {},
        "agent_id": None if agent_id is None else str(agent_id),
    }


# ── helper fakes ────────────────────────────────────────────────────────────


class FakeHelper(FakeDesktopHelper):
    """Records calls; frontmost app + screen geometry are scriptable."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        # Errors the next clicks raise (one per call, in pop order), and the one every
        # indicator_stop raises: scripted failures need no patching of the fake.
        self.click_errors: list[Exception] = []
        self.indicator_stop_error: Exception | None = None
        self.frontmost = "Finder"
        self.cursor: ClickPoint = {"x": 321.0, "y": 123.0}
        self.screen: ScreenSize = {"x": 0.0, "y": 0.0, "w": 1512.0, "h": 982.0, "scale": 2.0}
        # PNG the fake screencapture produces (IHDR) — Retina 2x by default;
        # a stale-helper regression sets it to the 1x 1920x1080 shape.
        self.png_size: tuple[int, int] = (3024, 1964)

    def cursor_position(self) -> ClickPoint:
        self.calls.append(("cursor_position", {}))
        return self.cursor

    def screen_size(self) -> ScreenSize:
        self.calls.append(("screen_size", {}))
        return self.screen

    def frontmost_app(self) -> FrontmostApp:
        self.calls.append(("frontmost_app", {}))
        return {"app": self.frontmost}

    def screencapture_region(
        self, x: int, y: int, w: int, h: int, path: str
    ) -> ScreencaptureResult:
        self.calls.append(("screencapture_region", {"x": x, "y": y, "w": w, "h": h, "path": path}))
        pw, ph = self.png_size
        with Path(path).open("wb") as f:
            f.write(
                b"\x89PNG\r\n\x1a\n"
                + b"\x00\x00\x00\x0dIHDR"
                + pw.to_bytes(4, "big")
                + ph.to_bytes(4, "big")
                + b"\x08\x06\x00\x00\x00"
            )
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
        record: dict[str, object] = {"x": x, "y": y, "double": double}
        if button != "left":
            record["button"] = button
        if click_count is not None:
            record["click_count"] = click_count
        if modifiers is not None:
            record["modifiers"] = modifiers
        if duration_ms is not None:
            record["duration_ms"] = duration_ms
        self.calls.append(("click", record))
        if self.click_errors:
            raise self.click_errors.pop()
        return {"clicked": {"x": x, "y": y}, "double": double}

    def type_text(self, text: str) -> TypeResult:
        self.calls.append(("type_text", {"text": text}))
        return {"typed": len(text)}

    def key(
        self,
        code: int,
        *,
        cmd: bool = False,
        modifiers: list[str] | None = None,
        duration_ms: float | None = None,
    ) -> KeyResult:
        # Mirrors Input.swift's real echo shape {"key": code, "cmd": ...} — the
        # daemon maps it to the MCP "pressed" contract.
        record: dict[str, object] = {"code": code, "cmd": cmd}
        if modifiers is not None:
            record["modifiers"] = modifiers
        if duration_ms is not None:
            record["duration_ms"] = duration_ms
        self.calls.append(("key", record))
        return {"key": code, "cmd": cmd}

    def scroll(
        self,
        x: float,
        y: float,
        dy: int,
        *,
        dx: int | None = None,
        modifiers: list[str] | None = None,
    ) -> ScrollResult:
        del dx, modifiers
        self.calls.append(("scroll", {"x": x, "y": y, "dy": dy}))
        return {"scrolled": dy}

    def indicator_stop(self) -> IndicatorStopResult:
        self.calls.append(("indicator_stop", {}))
        if self.indicator_stop_error is not None:
            raise self.indicator_stop_error
        return {"stopped": False}

    def ax_window_info(self, app: str) -> AxWindowInfo:
        self.calls.append(("ax_window_info", {"app": app}))
        return {"app": app, "x": 0.0, "y": 0.0, "w": 800.0, "h": 600.0}

    def window_info(self, owner: str) -> WindowInfo:
        self.calls.append(("window_info", {"owner": owner}))
        return {"owner": owner, "x": 0.0, "y": 0.0, "w": 800.0, "h": 600.0}

    def session_info(self) -> SessionInfo:
        self.calls.append(("session_info", {}))
        return {"locked": False, "on_console": True}


@pytest.fixture
def fake_helper() -> FakeHelper:
    return FakeHelper()


async def call(
    daemon: ComputerMcpDaemon,
    tool: str,
    args: dict[str, object] | None = None,
    agent_id: UUID | None = _AGENT,
) -> Response:
    return await daemon._dispatch(_req("call_tool", tool=tool, args=args, agent_id=agent_id))


async def ok_result(
    daemon: ComputerMcpDaemon,
    tool: str,
    args: dict[str, object] | None = None,
    agent_id: UUID | None = _AGENT,
) -> dict[str, object]:
    """A successful call's semantic payload (the JSON text block of the
    CallToolResult dump, parsed back) — asserts ok so pyright narrows the
    union, and pins the response shape at the same time."""
    resp = await call(daemon, tool, args, agent_id)
    assert resp["ok"] is True
    res = resp["result"]
    assert isinstance(res, dict)
    content = res.get("content")
    assert is_object_list(content)
    assert len(content) == 1
    block = content[0]
    assert is_object_dict(block)
    assert block["type"] == "text"
    text = block["text"]
    assert isinstance(text, str)
    parsed = object_of(json.loads, text)
    assert is_object_dict(parsed)
    return parsed


# ── list_tools / ping ───────────────────────────────────────────────────────


# ── dispatch + execution ────────────────────────────────────────────────────


async def test_unknown_argument_is_rejected_before_anything_happens(
    fake_helper: FakeHelper,
) -> None:
    d = computer_daemon(helper=fake_helper)
    resp = await call(d, "click", {"x": 100, "y": 200, "bogus": "value"})
    assert resp["ok"] is False
    assert resp["error"] == "computer tool 'click' got unknown argument(s): bogus"
    for bad_host in ("", "   ", "bad\nhost", 123):
        bad_resp = await call(d, "click", {"x": 100, "y": 200, "host": bad_host})
        assert bad_resp["ok"] is False
        assert "host" in bad_resp["error"]
    assert fake_helper.calls == []
    assert d._state.screen.holder is None


async def test_click_executes_and_converts_coordinates(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = computer_daemon(helper=fake_helper)
    resp = await call(d, "click", {"x": 100, "y": 200})
    assert resp["ok"] is True
    # physical -> logical: divide by the 2x backing scale
    assert ("click", {"x": 50.0, "y": 100.0, "double": False}) in fake_helper.calls


async def test_user_abort_is_an_error_and_is_never_retried_or_replayed(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_helper.click_errors = [
        UserAbortError("Stopped by the user: the mouse is parked in the top-left corner")
    ]
    d = computer_daemon(helper=fake_helper)
    refused = await call(d, "click", {"x": 100, "y": 200})
    assert refused["ok"] is False
    assert "Stopped by the user" in refused["error"]
    assert refused["error"].startswith("UserAbortError")
    # One native attempt: no retry, no fallback, and the audit row says error.
    assert [c[0] for c in fake_helper.calls].count("click") == 1
    [row] = [ev for ev in audit_log if ev["event_type"] == "computer_action"]
    assert row["payload"]["outcome"] == "error"
    # Observation is unaffected by the refusal; a new request is a new decision.
    assert (await call(d, "cursor_position"))["ok"] is True
    assert [c[0] for c in fake_helper.calls].count("click") == 1
    assert (await call(d, "click", {"x": 100, "y": 200}))["ok"] is True
    assert [c[0] for c in fake_helper.calls].count("click") == 2


async def test_snapshot_and_click_measure_scale_not_helper_claim(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: the helper reported scale=2 on a 1x
    display, and the daemon divided click coords by it — every click landed
    at HALF the requested position. The snapshot must measure the scale from
    the captured PNG (1920x1080 over 1920x1080 = 1), report it, and then
    click/scroll must convert with that measured value."""
    fh = fake_helper
    fh.screen = {"x": 0.0, "y": 0.0, "w": 1920.0, "h": 1080.0, "scale": 2.0}  # stale claim
    fh.png_size = (1920, 1080)
    d = computer_daemon(helper=fake_helper)
    snap = await ok_result(d, "snapshot", {})
    assert snap["screen"] == {"width": 1920.0, "height": 1080.0, "scale": 1.0}
    assert snap["pixels"] == {"width": 1920, "height": 1080}

    # the probe: click at (81, 15) landed on the Apple menu at (40, 7.5).
    # the physical coords must pass through UNCHANGED on a 1x display.
    await call(d, "click", {"x": 81, "y": 15})
    assert ("click", {"x": 81.0, "y": 15.0, "double": False}) in fh.calls

    # scroll center: no re-division (1920x1080 → center 960,540).
    await call(d, "scroll", {"x": 81, "y": 15, "dy": -5})
    assert ("scroll", {"x": 81.0, "y": 15.0, "dy": -5}) in fh.calls


async def test_snapshot_measures_scale_on_2x_and_converts_ax(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A genuine Retina 2x capture keeps the measured scale at 2 and converts
    ax geometry into physical pixels (the click space)."""
    fh = fake_helper
    d = computer_daemon(helper=fake_helper)
    snap = await ok_result(d, "snapshot", {"include_ax": True})
    screen = snap["screen"]
    ax = snap["ax"]
    assert is_object_dict(screen) and is_object_dict(ax)
    assert screen["scale"] == 2.0
    assert snap["pixels"] == {"width": 3024, "height": 1964}
    assert ax["w"] == 1600.0
    assert ax["h"] == 1200.0

    # click AFTER the snapshot converts with the measured 2x.
    await call(d, "click", {"x": 100, "y": 200})
    assert ("click", {"x": 50.0, "y": 100.0, "double": False}) in fh.calls


async def test_click_before_any_snapshot_falls_back_to_helper_scale(
    fake_helper: FakeHelper, audit_log: AuditLog
) -> None:
    """Before the first snapshot the daemon has no measurement; it uses the
    helper's live screen report (also the only sane cold-start behavior)."""
    d = computer_daemon(helper=fake_helper)
    await call(d, "click", {"x": 100, "y": 200})
    assert ("click", {"x": 50.0, "y": 100.0, "double": False}) in fake_helper.calls


# meiva:note
# Regression: when an older helper reports `screen_size.scale=1` on a 2x Retina display
# (`CGDisplayPixelsWide` returning logical width), a cold-start region snapshot keeps its scale on
# `frame` without polluting global `_scale`, while a fresh whole-screen `find_text` records the
# measured 2x capture scale so a subsequent direct click converts at 2x.
async def test_cold_start_region_frame_stays_local_and_find_text_seeds_global_scale(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
) -> None:
    fake_helper.screen = {"x": 0.0, "y": 0.0, "w": 1710.0, "h": 1107.0, "scale": 1.0}
    fake_helper.png_size = (400, 200)
    d = computer_daemon(helper=fake_helper)
    region_snap = await ok_result(
        d, "snapshot", {"region": {"x": 100, "y": 150, "w": 200, "h": 100}}
    )
    frame = region_snap["frame"]
    assert is_object_dict(frame)
    assert frame["scale"] == 2.0
    await call(d, "click", {"x": 40, "y": 20, "frame": frame})
    assert ("click", {"x": 120.0, "y": 160.0, "double": False}) in fake_helper.calls

    fake_helper.calls.clear()
    fake_helper.png_size = (3420, 2214)
    FakeOcr([{"text": "Continue", "x": 380.0, "y": 290.0, "w": 40.0, "h": 20.0}])
    d2 = computer_daemon(helper=fake_helper)
    found = await ok_result(d2, "find_text", {"text": "Continue"})
    assert found["fresh"] is True and found["count"] == 1
    await call(d2, "click", {"x": 400, "y": 300})
    assert ("click", {"x": 200.0, "y": 150.0, "double": False}) in fake_helper.calls


async def test_snapshot_include_ocr_failure_degrades(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
) -> None:
    ocr = FakeOcr()
    ocr.error = "swiftc missing"
    d = computer_daemon(helper=fake_helper)
    result = await ok_result(d, "snapshot", {"include_ocr": True})
    assert result["ocr"] == []
    assert isinstance(result["ocr_error"], str)
    assert "swiftc missing" in result["ocr_error"]


# ── OCR text tools: find_text / click_text ─────────────────────────────────


# Physical-pixel OCR boxes over the default fake 1512x982pt @2x screen
# (3024x1964px capture): reading order is top-to-bottom, left-to-right.
_OCR_BOXES: list[OcrItem] = [
    {"text": "Hello", "x": 10.0, "y": 20.0, "w": 60.0, "h": 20.0},
    {"text": "Search", "x": 500.0, "y": 100.0, "w": 80.0, "h": 24.0},
    {"text": "search", "x": 100.0, "y": 200.0, "w": 80.0, "h": 24.0},
    {"text": "\u4f60\u597d", "x": 300.0, "y": 400.0, "w": 60.0, "h": 30.0},
    {"text": "\u4f60\u597d\u4e16\u754c", "x": 50.0, "y": 50.0, "w": 100.0, "h": 30.0},
]


@pytest.fixture
def fake_ocr() -> FakeOcr:
    return FakeOcr(_OCR_BOXES)


def _capture_count(fh: FakeHelper) -> int:
    """How many full-screen captures reached the helper."""
    return sum(1 for c in fh.calls if c[0] == "screencapture_region")


def test_match_ocr_boxes_contains_is_casefold_and_reading_order() -> None:
    """contains is a case-insensitive substring test; results come in reading
    order (top-to-bottom, then left-to-right) with a center and an index."""
    matches = ocr_text_mod.match_ocr_boxes(_OCR_BOXES, "search", "contains")
    assert [m["text"] for m in matches] == ["Search", "search"]
    assert [m["index"] for m in matches] == [0, 1]
    # "Search" box: x=500 y=100 w=80 h=24 → center (540, 112)
    assert matches[0]["cx"] == 540.0
    assert matches[0]["cy"] == 112.0
    assert matches[0]["x"] == 500.0 and matches[0]["w"] == 80.0
    # "search" box (y=200) is second
    assert matches[1]["cx"] == 140.0
    assert matches[1]["cy"] == 212.0


def test_match_ocr_boxes_exact_is_full_text_casefold() -> None:
    """exact must equal the WHOLE box text (case-insensitively) — a box that
    merely contains the query does not match."""
    needle = "\u4f60\u597d"  # "hello" in CJK
    exact = ocr_text_mod.match_ocr_boxes(_OCR_BOXES, needle, "exact")
    assert [m["text"] for m in exact] == [needle]
    contains = ocr_text_mod.match_ocr_boxes(_OCR_BOXES, needle, "contains")
    # reading order: the longer "hello world" box (y=50) precedes "hello" (y=400)
    assert [m["text"] for m in contains] == ["\u4f60\u597d\u4e16\u754c", needle]
    # exact is case-insensitive too: "hello" matches both "Hello" and "hello"
    casefolded = ocr_text_mod.match_ocr_boxes(_OCR_BOXES, "hello", "exact")
    assert [m["text"] for m in casefolded] == ["Hello"]


async def test_find_text_returns_matching_boxes(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
    fake_ocr: FakeOcr,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """find_text captures once, OCRs, and reports every match with
    physical-pixel geometry (the click space, no scale conversion)."""
    d = computer_daemon(helper=fake_helper)
    result = await ok_result(d, "find_text", {"text": "search"})
    assert result["query"] == "search"
    assert result["match"] == "contains"
    assert result["fresh"] is True
    assert result["count"] == 2
    matches = result["matches"]
    assert is_object_list(matches)
    assert [m["text"] for m in matches if is_object_dict(m)] == ["Search", "search"]
    assert fake_ocr.calls == 1
    assert _capture_count(fake_helper) == 1


async def test_find_text_reuses_last_ocr_when_asked(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
    fake_ocr: FakeOcr,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """snapshot_fresh=false searches the OCR the snapshot include_ocr just
    produced — no second capture, and the result says fresh:false."""
    d = computer_daemon(helper=fake_helper)
    snap = await ok_result(d, "snapshot", {"include_ocr": True})
    ocr_items = snap["ocr"]
    assert is_object_list(ocr_items)
    assert len(ocr_items) == 5
    result = await ok_result(d, "find_text", {"text": "hello", "snapshot_fresh": False})
    assert result["fresh"] is False
    assert result["count"] == 1
    matches = result["matches"]
    assert is_object_list(matches)
    assert [m["text"] for m in matches if is_object_dict(m)] == ["Hello"]
    assert fake_ocr.calls == 1
    assert _capture_count(fake_helper) == 1


async def test_interleaved_agents_search_only_their_own_ocr(fake_ocr: FakeOcr) -> None:
    daemon = computer_daemon()
    first, second = agent_uuid(1), agent_uuid(2)
    fake_ocr.boxes = [{"text": "earlier"}]
    _ = await ok_result(daemon, "snapshot", {"include_ocr": True}, first)
    fake_ocr.boxes = [{"text": "later"}]
    _ = await ok_result(daemon, "find_text", {"text": "later"}, second)
    for agent_id, word in ((first, "earlier"), (second, "later")):
        data = await ok_result(
            daemon, "find_text", {"text": word, "snapshot_fresh": False}, agent_id
        )
        assert data["fresh"] is False and data["count"] == 1
    assert fake_ocr.calls == 2 and not daemon._state.screen.active()


async def test_empty_ocr_is_an_observation_even_after_another_agent_reads(
    fake_ocr: FakeOcr,
) -> None:
    daemon = computer_daemon()
    fake_ocr.boxes = []
    _ = await ok_result(daemon, "snapshot", {"include_ocr": True}, agent_uuid(1))
    fake_ocr.boxes = [{"text": "later"}]
    _ = await ok_result(daemon, "snapshot", {"include_ocr": True}, agent_uuid(2))
    data = await ok_result(
        daemon, "find_text", {"text": "later", "snapshot_fresh": False}, agent_uuid(1)
    )
    assert data["fresh"] is False and data["count"] == 0
    assert fake_ocr.calls == 2


async def test_find_text_ocr_failure_is_an_error(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
    fake_ocr: FakeOcr,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """find_text is strict where snapshot is soft: a failed OCR is an error,
    never a silent empty list."""
    fake_ocr.error = "swiftc missing"
    d = computer_daemon(helper=fake_helper)
    resp = await call(d, "find_text", {"text": "search"})
    assert resp["ok"] is False
    assert "ocr failed" in resp["error"]
    assert audit_log[0]["payload"]["outcome"] == "error"


async def test_click_text_index_selects_among_matches(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
    fake_ocr: FakeOcr,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = computer_daemon(helper=fake_helper)
    # index 1 = the lower "search" box (y=200): center (140, 212) → (70, 106)
    result = await ok_result(d, "click_text", {"text": "search", "index": 1})
    assert result["text"] == "search"
    assert ("click", {"x": 70.0, "y": 106.0, "double": False}) in fake_helper.calls
    # exact mode narrows to the full-text CJK box
    cjk = await ok_result(d, "click_text", {"text": "\u4f60\u597d", "match": "exact"})
    assert cjk["text"] == "\u4f60\u597d"
    assert ("click", {"x": 165.0, "y": 207.5, "double": False}) in fake_helper.calls


async def test_click_text_failures_are_readable_and_never_click(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
    fake_ocr: FakeOcr,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = computer_daemon(helper=fake_helper)
    resp = await call(d, "click_text", {"text": "zzz"})
    assert resp["ok"] is False
    assert "no on-screen text matching 'zzz'" in resp["error"]
    resp2 = await call(d, "click_text", {"text": "search", "index": 5})
    assert resp2["ok"] is False
    assert "out of range" in resp2["error"]
    resp3 = await call(d, "click_text", {"text": "search", "index": -1})
    assert resp3["ok"] is False
    assert "index must be >= 0" in resp3["error"]
    resp4 = await call(d, "click_text", {"text": "search", "match": "regex"})
    assert resp4["ok"] is False
    assert "match must be 'contains' or 'exact'" in resp4["error"]
    # none of the failures reached the helper's click
    assert not any(c[0] == "click" for c in fake_helper.calls)


# ── audit stream ────────────────────────────────────────────────────────────


# ── serialization ───────────────────────────────────────────────────────────


# ── Phase 2: screen session coordination ────────────────────────────────────


SHORT_SESSION: ConfigOverrides = {"computer_use_lease_s": 1.0}
