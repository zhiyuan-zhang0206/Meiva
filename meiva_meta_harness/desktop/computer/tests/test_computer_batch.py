"""`batch` from the daemon's request to its reply: what is refused, run, reported and audited."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

import pytest
from mcp import types
from PIL import Image

from base.api_contracts.host.desktop_mcp import (
    HOST_PARAM_NAME,
    DesktopForwardRequest,
    DesktopPeerReply,
    encode_file_payload,
)
from base.clock.tests.fakes import clock_over
from base.clock.tests.manual_timers import ManualTimers
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.paths import meiva_home
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.host.permissions_helper.client import PermissionsHelperError
from meiva_meta_harness.host.permissions_helper.wire import (
    AppInfo,
    AppsResult,
    AxActResult,
    AxTreeResult,
    BgClickResult,
    BgKeyResult,
    BgTypeResult,
    ClickResult,
    FocusAppResult,
    FrontmostApp,
    KeyResult,
    MouseReleaseAllResult,
    OverlayHideResult,
    OverlayShowResult,
    PingResult,
    ScreencaptureResult,
    ScreenSize,
    TypeResult,
)

from ..batch import FAILURE_TEXT_BYTES
from ..config import COMPUTER_USE_CONFIG
from ..execute import TOOLS
from ..mcp_daemon import ComputerMcpDaemon
from ..protocol import Response
from .slices import AuditLog, FakeOcr
from .slices import audit_log as audit_log
from .test_computer_ax_act import FakeAxApp, el

ONE = agent_uuid(1)
MAIL: AppInfo = {"pid": 4242, "name": "Mail", "bundle_id": "org.test.mail"}
FOCUS: dict[str, object] = {"tool": "focus_app", "args": {"target": {"pid": 4242}}}
RETURN: dict[str, object] = {"tool": "key", "args": {"key": "return"}}
PRESS: dict[str, object] = {"tool": "ax_act", "args": {"id": "e2", "action": "press"}}


def typing(text: str) -> dict[str, object]:
    return {"tool": "type_text", "args": {"text": text}}


def clicking(**args: object) -> dict[str, object]:
    return {"tool": "click", "args": {"x": 10, "y": 20, **args}}


def waiting(wait_ms: object) -> dict[str, object]:
    return {"wait_ms": wait_ms}


class PausingTimers(ManualTimers):
    """A manual clock whose async sleep first waits for the test, while `gate` is clear."""

    def __init__(self) -> None:
        super().__init__()
        self.sleeping = asyncio.Event()
        self.gate = asyncio.Event()
        self.gate.set()

    async def asleep(self, seconds: float) -> None:
        self.sleeping.set()
        _ = await self.gate.wait()
        await super().asleep(seconds)


class Mac(FakeAxApp):
    """Mail (pid 4242) in front. `log` holds each action and capture, in the order they came.

    `on` maps a log entry, "overlay", "list_apps" or "ax_tree" to what happens when it comes, such
    as raising an error.
    `asked` holds the questions a call may ask first, and `calls` of the base class the tree walks.
    `overlay` holds each change of the control overlay, and `border` the label it shows now."""

    def __init__(self) -> None:
        super().__init__()
        self.front = "Mail"
        self.apps: list[AppInfo] = [MAIL]
        self.asked: list[str] = []
        self.log: list[str] = []
        self.on: dict[str, Callable[[], None]] = {}
        self.overlay: list[str | None] = []
        self.border: str | None = None
        self.asked_on_the_loop: list[bool] = []

    @property
    def untouched(self) -> bool:
        return not (self.log or self.asked or self.calls or self.overlay)

    @property
    def walks(self) -> int:
        return sum(1 for name, _ in self.calls if name == "ax_tree")

    def _came(self, entry: str) -> None:
        self.log.append(entry)
        self.on.get(entry, lambda: None)()

    def fail(self, entry: str, error: Exception) -> None:
        def raise_it() -> None:
            raise error

        self.on[entry] = raise_it

    def ping(self) -> PingResult:
        self.asked.append("ping")
        return super().ping()

    def screen_size(self) -> ScreenSize:
        self.asked.append("screen_size")
        return super().screen_size()

    def frontmost_app(self) -> FrontmostApp:
        self.asked.append("frontmost_app")
        self.asked_on_the_loop.append(threading.current_thread() is threading.main_thread())
        return {"app": self.front}

    def list_apps(self) -> AppsResult:
        self.asked.append("list_apps")
        self.on.get("list_apps", lambda: None)()
        return {"apps": self.apps}

    def mouse_release_all(self) -> MouseReleaseAllResult:
        self.asked.append("mouse_release_all")
        return super().mouse_release_all()

    def focus_app(self, target: dict[str, object]) -> FocusAppResult:
        self._came("focus")
        return super().focus_app(target)

    def type_text(self, text: str) -> TypeResult:
        self._came(f"type {text}")
        return super().type_text(text)

    def key(
        self,
        code: int,
        *,
        cmd: bool = False,
        modifiers: list[str] | None = None,
        duration_ms: float | None = None,
    ) -> KeyResult:
        self._came(f"key {code}")
        return super().key(code, cmd=cmd, modifiers=modifiers, duration_ms=duration_ms)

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
        self._came("click")
        return super().click(x, y)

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
        del max_nodes, max_depth, budget_ms, timeout_ms, enable_ax
        self.on.get("ax_tree", lambda: None)()
        return super().ax_tree(app, target=target, scope=scope, scope_fp=scope_fp)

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
        del expected_width, expected_height, size_tolerance
        self._came(f"bg_click {pid}")
        return super().bg_click(pid, window_id, x, y)

    def bg_type(self, pid: int, window_id: int, text: str) -> BgTypeResult:
        self._came(f"bg_type {pid}")
        return super().bg_type(pid, window_id, text)

    def bg_key(
        self, pid: int, window_id: int, key: int, *, modifiers: list[str] | None = None
    ) -> BgKeyResult:
        self._came(f"bg_key {pid}")
        return super().bg_key(pid, window_id, key, modifiers=modifiers)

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
        del native_action, text, prefix, suffix, selection_type, timeout_ms
        self._came(action)
        return super().ax_act(app, raw_id, action, pid=pid, value=value)

    def screencapture_region(
        self, x: int, y: int, w: int, h: int, path: str
    ) -> ScreencaptureResult:
        del x, y
        self._came("capture")
        Image.linear_gradient("L").resize((w * 2, h * 2)).convert("RGBA").save(path, "PNG")
        return {"path": path, "bytes": 42}

    def overlay_show(
        self, label: str, *, ttl_seconds: float, scope: str = "screen"
    ) -> OverlayShowResult:
        self.on.get("overlay", lambda: None)()
        self.overlay.append(f"{scope} {ttl_seconds:g}")
        self.border = label
        return {"shown": True, "window_id": 1, "expires_in": ttl_seconds}

    def overlay_hide(self) -> OverlayHideResult:
        self.on.get("overlay", lambda: None)()
        self.overlay.append(None)
        self.border = None
        return super().overlay_hide()


class Peer:
    """Another host, which answers every forwarded call with `reply`."""

    def __init__(self, reply: DesktopPeerReply) -> None:
        self.reply = reply
        self.asked: list[DesktopForwardRequest] = []

    async def forward(self, request: DesktopForwardRequest) -> DesktopPeerReply:
        self.asked.append(request)
        return self.reply


class Desk:
    def __init__(self, peer: Peer | None = None) -> None:
        self.timers = PausingTimers()
        self.mac = Mac()
        self.daemon = ComputerMcpDaemon(
            COMPUTER_USE_CONFIG,
            "/nonexistent-test.sock",
            helper=self.mac,
            clock=clock_over(self.timers),
            home=meiva_home(),
            swiftc=None,
            local_host="here",
            forwarder=peer,
        )

    async def call(self, tool: str, args: dict[str, object], who: UUID | None = ONE) -> Response:
        return await self.daemon._dispatch(
            {
                "id": 1,
                "method": "call_tool",
                "tool": tool,
                "args": args,
                "agent_id": None if who is None else str(who),
            }
        )

    async def batch(self, *steps: object, who: UUID | None = ONE, **args: object) -> Response:
        return await self.call("batch", {"steps": list(steps), **args}, who)

    async def tree(self, pid: int = 4242, who: UUID = ONE) -> None:
        reply = await self.call("ax_tree", {"target": {"pid": pid}}, who)
        assert reply["ok"] is True, reply

    def leases(self) -> list[tuple[UUID | None, int | None]]:
        """Each control lease in force, as its agent and its PID (None is the screen)."""
        held = self.daemon._state.screen.active()
        return [(lease.caller.agent_id, pid) for pid, lease in held.items()]


@pytest.fixture
def desk() -> Desk:
    return Desk()


def failure(reply: Response) -> str:
    assert reply["ok"] is False, reply
    return reply["error"]


def blocks(reply: Response) -> list[dict[str, object]]:
    """The content blocks of a batch that ran, checked against the MCP result type."""
    assert reply["ok"] is True, reply
    result = reply["result"]
    assert is_object_dict(result)
    _ = types.CallToolResult.model_validate(result)
    content = result["content"]
    assert is_object_list(content)
    found = [block for block in content if is_object_dict(block)]
    assert len(found) == len(content)
    assert result["isError"] is not decoded(found[0])["ok"]
    return found


def decoded(block: dict[str, object]) -> dict[str, object]:
    body = object_of(json.loads, str(block["text"]))
    assert is_object_dict(body)
    return body


def report(reply: Response) -> dict[str, object]:
    return decoded(blocks(reply)[0])


def actions(audit: AuditLog) -> list[tuple[object, object]]:
    return [(row["payload"]["action"], row["payload"]["outcome"]) for row in audit]


# ── what is refused before anything runs ────────────────────────────────────


@pytest.mark.parametrize(
    ("step", "why"),
    [
        (clicking(colour="red"), "steps[1] click: computer tool 'click' got unknown argument(s)"),
        (clicking(x="left"), "steps[1] click: "),
        ({"tool": "click", "args": {"x": 1}}, "steps[1] click: "),
        (clicking(host="there"), "steps[1].args takes no host"),
        (clicking(frame={"origin": 3}), "steps[1] click: "),
        ({"tool": "type_text", "args": {"text": 5}}, "steps[1] type_text: 1 validation error"),
        ({"tool": "key", "args": {"key": "no-such-key"}}, "steps[1] key: unknown key name"),
        ({"tool": "drag", "args": {"start_x": 1, "start_y": 2}}, "steps[1] drag: "),
        ({"tool": "scroll", "args": {"x": 1, "y": 2}}, "steps[1] scroll: "),
        ({"tool": "focus_app", "args": {}}, "steps[1] focus_app: "),
        ({"tool": "ax_act", "args": {"id": "2", "action": "press"}}, "steps[1] ax_act: "),
        ({"tool": "ax_act", "args": {"id": "px:1", "action": "focus"}}, "steps[1] ax_act: "),
        (
            {"tool": "ax_act", "args": {"id": "e2", "action": "press", "app": "Notes"}},
            "steps[1] ax_act: computer tool 'ax_act' got unknown argument(s): app",
        ),
        (waiting(True), "steps[1].wait_ms must be an integer"),
        (waiting(1.5), "steps[1].wait_ms must be an integer"),
        (waiting(0), "steps[1].wait_ms must be from 1 to 12000"),
        (waiting(12_001), "steps[1].wait_ms must be from 1 to 12000"),
        ({**RETURN, "wait_ms": 5}, "steps[1] must contain exactly tool and args, or only wait_ms"),
        ({"tool": "key"}, "steps[1] must contain exactly tool and args, or only wait_ms"),
        ({"tool": "key", "args": [1]}, "steps[1].args must be an object"),
        ("return", "steps[1] must contain exactly tool and args, or only wait_ms"),
        *(
            ({"tool": tool, "args": {}}, "steps[1].tool must be one of click, move, drag")
            for tool in (
                *("mouse_down", "mouse_up", "snapshot", "ax_tree", "find_text", "click_text"),
                *("batch", "release_control", "clipboard_write", "no_such_tool"),
            )
        ),
    ],
)
async def test_one_invalid_step_means_no_step_runs(
    desk: Desk, audit_log: AuditLog, step: object, why: str
) -> None:
    refused = failure(await desk.batch(typing("a"), step, snapshot={}, task_id=7))
    assert refused.startswith(why)
    assert desk.mac.untouched and desk.leases() == [] and desk.timers.sleeps == []
    [row] = audit_log
    payload = row["payload"]
    assert (payload["action"], payload["outcome"]) == ("batch", "error")
    assert (payload["error"], payload["task_id"]) == (refused, 7)


@pytest.mark.parametrize(
    ("args", "why"),
    [
        ({}, "steps must be a list of 1 to 20 steps"),
        ({"steps": []}, "steps must be a list of 1 to 20 steps"),
        ({"steps": [RETURN] * 21}, "steps must be a list of 1 to 20 steps"),
        ({"steps": RETURN}, "steps must be a list of 1 to 20 steps"),
        ({"steps": [RETURN], "acquire": True}, "computer tool 'batch' got unknown argument(s)"),
        ({"steps": [RETURN], "task_id": True}, "task_id must be an integer"),
        ({"steps": [RETURN], "task_id": "7"}, "task_id must be an integer"),
        ({"steps": [RETURN], "snapshot": True}, "snapshot must be an object"),
        ({"steps": [RETURN], "snapshot": {"host": "there"}}, "snapshot takes no host"),
        ({"steps": [RETURN], "snapshot": {"size": 3}}, "snapshot: computer tool 'snapshot' got"),
        ({"steps": [RETURN], "snapshot": {"max_edge": 900}}, "snapshot: max_edge needs"),
        ({"steps": [RETURN], "snapshot": {"include_ocr": "yes"}}, "snapshot: include_ocr must be"),
        ({"steps": [RETURN], "snapshot": {"region": {"x": 1}}}, "snapshot: "),
        ({"steps": [RETURN], "snapshot": {"target": {"pid": 4242}}}, "snapshot: "),
    ],
)
async def test_an_invalid_batch_runs_no_step(
    desk: Desk, audit_log: AuditLog, args: dict[str, object], why: str
) -> None:
    refused = failure(await desk.call("batch", args))
    assert refused.startswith(why)
    assert desk.mac.untouched and desk.leases() == []
    assert actions(audit_log) == [("batch", "error")]


@pytest.mark.parametrize(
    ("steps", "planned"),
    [
        ([waiting(6000), waiting(5999)], None),
        ([waiting(6000), waiting(6000)], 12_000),
        ([clicking(duration_ms=4000, click_count=3)], 12_000),
        ([clicking(duration_ms=5000, double=True), waiting(2000)], 12_000),
        ([{"tool": "key", "args": {"key": "a", "duration_ms": 10_000}}, waiting(2500)], 12_500),
    ],
)
async def test_the_time_a_batch_asks_for_must_stay_under_12_s(
    desk: Desk, steps: list[object], planned: int | None
) -> None:
    reply = await desk.batch(*steps)
    if planned is None:
        assert report(reply)["ok"] is True
        return
    assert f"add up to {planned} ms; they must stay under 12000 ms" in failure(reply)
    assert desk.mac.untouched and desk.timers.sleeps == []


async def test_a_batch_that_acts_needs_an_agent_and_one_that_waits_does_not(desk: Desk) -> None:
    assert failure(await desk.batch(RETURN, who=None)) == "batch requires an agent_id"
    assert desk.mac.untouched
    assert report(await desk.batch(waiting(5), who=None))["completed_steps"] == 1


def test_the_declared_batch_takes_a_host_only_at_the_top() -> None:
    [schema] = [tool["input_schema"] for tool in TOOLS if tool["name"] == "batch"]
    assert is_object_dict(schema) and is_object_dict(schema["properties"])
    assert set(schema["properties"]) == {"steps", "snapshot", "task_id", HOST_PARAM_NAME}
    assert HOST_PARAM_NAME not in json.dumps(schema["properties"]["steps"])


# ── what runs, and what is reported ─────────────────────────────────────────


async def test_steps_run_in_order_and_the_snapshot_follows_the_report(desk: Desk) -> None:
    await desk.tree()
    snapshot = {"inline_image": True, "include_ax_tree": True}
    reply = await desk.batch(FOCUS, typing("a"), waiting(250), PRESS, RETURN, snapshot=snapshot)
    assert desk.mac.log == ["focus", "type a", "press", "key 36", "capture"]
    assert desk.timers.sleeps == [0.25]

    text, shot, image = blocks(reply)
    body = decoded(text)
    assert list(body) == ["ok", "completed_steps", "results"]
    assert (body["ok"], body["completed_steps"]) == (True, 5)
    results = body["results"]
    assert is_object_list(results) and len(results) == 4
    assert results[1] == {"typed": 1}
    captured = decoded(shot)
    assert Path(str(captured["path"])).is_file() and "inline_frame" in captured
    assert is_object_dict(captured["ax_tree"]) and "Send" in str(captured["ax_tree"]["tree"])
    assert (image["type"], image["mimeType"]) == ("image", "image/jpeg")


async def test_each_action_and_the_snapshot_is_one_audit_event(
    desk: Desk, audit_log: AuditLog
) -> None:
    tagged: dict[str, object] = {"tool": "key", "args": {"key": "return", "task_id": 9}}
    snapshot = {"inline_image": True}
    reply = await desk.batch(typing("a"), waiting(5), tagged, snapshot=snapshot, task_id=7)
    rows = [row["payload"] for row in audit_log]
    assert [(row["action"], row["outcome"], row["task_id"]) for row in rows] == [
        ("type_text", "ok", 7),
        ("key", "ok", 9),
        ("snapshot", "ok", 7),
    ]
    # Each event asks which app is in front, which may block for as long as a helper call.
    assert desk.mac.asked_on_the_loop == [False, False, False]
    _, shot, image = blocks(reply)
    assert rows[-1]["path"] == decoded(shot)["path"]
    data = str(image["data"])
    assert len(data) > 1000 and data[:64] not in repr(rows)


async def test_a_failed_step_ends_the_batch_and_the_snapshot_still_comes(
    desk: Desk, audit_log: AuditLog
) -> None:
    ocr = FakeOcr([{"text": "Inbox"}])
    desk.mac.fail("type b", PermissionsHelperError("no focused field"))
    reply = await desk.batch(
        typing("a"),
        RETURN,
        typing("b"),
        typing("c"),
        snapshot={"include_ax_tree": True, "include_ocr": True},
    )
    assert desk.mac.log == ["type a", "key 36", "type b", "capture"]
    text, shot = blocks(reply)
    assert decoded(text) == {
        "ok": False,
        "completed_steps": 2,
        "failed_step_index": 2,
        "error": "PermissionsHelperError: no focused field",
        "results": [{"typed": 1}, {"pressed": 36, "cmd": False}],
    }
    captured = decoded(shot)
    assert Path(str(captured["path"])).is_file()
    assert not {"ax_tree", "ocr"} & captured.keys()
    assert desk.mac.walks == 0 and ocr.calls == 0
    assert actions(audit_log) == [
        ("type_text", "ok"),
        ("key", "ok"),
        ("type_text", "error"),
        ("snapshot", "ok"),
    ]


async def test_a_failed_batch_keeps_the_image_it_was_asked_for(desk: Desk) -> None:
    desk.mac.fail("type a", PermissionsHelperError("no focused field"))
    snapshot = {"inline_image": True, "include_ax_tree": True}
    text, shot, image = blocks(await desk.batch(typing("a"), snapshot=snapshot))
    assert decoded(text)["failed_step_index"] == 0
    assert "inline_frame" in decoded(shot) and image["type"] == "image"


@pytest.mark.parametrize(
    ("region", "why"),
    [
        (None, "PermissionsHelperError: display asleep"),
        ({"x": 0, "y": 0, "w": 1512, "h": 1}, "too thin for inline_image"),
    ],
)
async def test_a_failed_snapshot_leaves_the_steps_successful(
    desk: Desk, audit_log: AuditLog, region: dict[str, object] | None, why: str
) -> None:
    snapshot: dict[str, object] = {"inline_image": True, "max_edge": 1000}
    if region is None:
        desk.mac.fail("capture", PermissionsHelperError("display asleep"))
    else:
        snapshot["region"] = region
    [text] = blocks(await desk.batch(RETURN, snapshot=snapshot))
    body = decoded(text)
    assert (body["ok"], body["completed_steps"]) == (True, 1)
    assert why in str(body["snapshot_error"]) and "snapshot_skipped" not in body
    assert actions(audit_log) == [("key", "ok"), ("snapshot", "error")]
    assert audit_log[1]["payload"]["error"] == body["snapshot_error"]
    assert desk.leases() == [(ONE, None)]


# ── the size of a failure ───────────────────────────────────────────────────


def _text_bytes(content: list[dict[str, object]]) -> int:
    return sum(len(str(block.get("text", "")).encode()) for block in content)


def _press_nth(index: int) -> dict[str, object]:
    return {"tool": "ax_act", "args": {"id": f"e{index + 2}", "action": "press"}}


async def _fail_the_last_of_20(desk: Desk, message: str) -> Response:
    """19 presses whose results are about 400 bytes each, then a step that fails."""
    window = el("win", "AXWindow", None, "Compose")
    buttons = [
        el(f"b{n}", "AXButton", "win", f"{n:02d} " + "€" * 100, actions=["AXPress"])
        for n in range(19)
    ]
    desk.mac.elements = [window, *buttons]
    desk.mac.fail("type z", PermissionsHelperError(message))
    await desk.tree()
    return await desk.batch(*map(_press_nth, range(19)), typing("z"), snapshot={})


async def test_a_long_failure_drops_its_earliest_results(desk: Desk) -> None:
    content = blocks(await _fail_the_last_of_20(desk, "no focused field"))
    body = decoded(content[0])
    results = body["results"]
    assert is_object_list(results)
    kept = [str(result["label"])[:2] for result in results if is_object_dict(result)]
    assert 0 < len(kept) < 19 and body["results_omitted"] == 19 - len(kept)
    assert kept == [f"{n:02d}" for n in range(19)][-len(kept) :]
    assert (body["completed_steps"], body["failed_step_index"]) == (19, 19)
    assert body["error"] == "PermissionsHelperError: no focused field"
    one_result = len(json.dumps(results[0], ensure_ascii=False).encode())
    assert FAILURE_TEXT_BYTES - one_result - 2 < _text_bytes(content) <= FAILURE_TEXT_BYTES
    assert Path(str(decoded(content[1])["path"])).is_file()


async def test_a_failure_with_a_long_message_still_fits(desk: Desk) -> None:
    content = blocks(await _fail_the_last_of_20(desk, '€"\n' * 5000))
    body = decoded(content[0])
    assert (body["results"], body["results_omitted"]) == ([], 19)
    assert str(body["error"]).startswith('PermissionsHelperError: €"\n€')
    assert str(body["error"]).endswith("...")
    assert _text_bytes(content) <= FAILURE_TEXT_BYTES
    assert Path(str(decoded(content[1])["path"])).is_file()


async def test_a_long_success_is_reported_in_full(desk: Desk) -> None:
    text = "a" * 5000
    desk.mac.elements[1]["title"] = text
    await desk.tree()
    results = report(await desk.batch(PRESS, PRESS))["results"]
    assert is_object_list(results) and len(results) == 2
    assert all(is_object_dict(result) and result["label"] == text for result in results)


# ── on another host ─────────────────────────────────────────────────────────


def _reply_from_there(result: dict[str, object], capture: Path) -> DesktopPeerReply:
    return DesktopPeerReply(
        ok=True,
        result=result,
        artifact_file=encode_file_payload(capture.name, capture.read_bytes()),
        artifact_remote_path="/remote/" + "deep/" * 40 + "capture.png",
        artifact_stamp="20261228T043000123456",
    )


@pytest.mark.parametrize("fails", [False, True])
async def test_a_remote_batch_saves_its_capture_here(desk: Desk, fails: bool) -> None:
    snapshot = {"inline_image": True}
    if fails:
        there = await _fail_the_last_of_20(desk, "no focused field")
    else:
        there = await desk.batch(RETURN, snapshot=snapshot)
    sent = blocks(there)
    capture = Path(str(decoded(sent[1])["path"]))
    assert there["ok"] is True and is_object_dict(there["result"])
    peer = Peer(_reply_from_there(there["result"], capture))

    here = Desk(peer)
    steps = [clicking(), waiting(5)]
    content = blocks(await here.batch(*steps, snapshot=snapshot, host="there"))
    assert [(asked.tool, asked.args) for asked in peer.asked] == [
        ("batch", {"steps": steps, "snapshot": snapshot})
    ]
    assert here.mac.untouched
    captured = decoded(content[1])
    saved = Path(str(captured["path"]))
    assert saved != capture and saved.read_bytes() == capture.read_bytes()
    assert captured == {
        **decoded(sent[1]),
        "path": str(saved),
        "remote_path": peer.reply.artifact_remote_path,
    }
    assert content[2:] == sent[2:]
    if not fails:
        assert content[2]["type"] == "image" and content[0] == sent[0]
        return
    # The longer snapshot block pushed out one more result.
    assert _text_bytes(content) <= FAILURE_TEXT_BYTES
    before, after = decoded(sent[0]), decoded(content[0])
    assert after["results_omitted"] == int(str(before["results_omitted"])) + 1
    assert after["error"] == before["error"]
