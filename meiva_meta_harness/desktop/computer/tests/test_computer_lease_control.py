"""End-to-end control admission against a deterministic helper and manual clock."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Literal
from uuid import UUID

import pytest

from base.api_contracts.host.desktop_mcp import DesktopForwardRequest, DesktopPeerReply
from base.clock.tests.fakes import clock_over
from base.clock.tests.manual_timers import ManualTimers
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.peer_forward import DesktopForwardError
from meiva_meta_harness.host.permissions_helper.client import PermissionsHelperError, UserAbortError
from meiva_meta_harness.host.permissions_helper.wire import (
    AppsResult,
    OverlayHideResult,
    OverlayShowResult,
    PingResult,
    TypeResult,
)

from ..config import COMPUTER_USE_CONFIG, DEFAULT_LEASE_S
from ..mcp_daemon import ComputerMcpDaemon
from ..protocol import Response, WireRequest
from .slices import text_block
from .test_computer_ax_act import FakeAxApp

_ONE, _TWO, _THREE = agent_uuid(1), agent_uuid(2), agent_uuid(3)
_CLICK: dict[str, object] = {"x": 4, "y": 8}
_PRESS: dict[str, object] = {"id": "e2", "action": "press"}


class _Helper(FakeAxApp):
    def __init__(self) -> None:
        super().__init__()
        self.overlay: list[tuple[str, str, float] | None] = []
        self.overlay_error: Exception | None = None
        self.barrier: threading.Barrier | None = None
        self.abort = False
        self.typing = threading.Event()
        self.resume = threading.Event()

    def ping(self) -> PingResult:
        if self.barrier is not None:
            _ = self.barrier.wait(timeout=3)
        return super().ping()

    def list_apps(self) -> AppsResult:
        return {"apps": [{"pid": self.pid, "name": "Mail", "bundle_id": "org.test.mail"}]}

    def type_text(self, text: str) -> TypeResult:
        if self.abort:
            self.typing.set()
            assert self.resume.wait(timeout=3)
            raise UserAbortError("Stopped by the user")
        return super().type_text(text)

    def overlay_show(
        self, label: str, *, ttl_seconds: float, scope: Literal["screen", "app"] = "screen"
    ) -> OverlayShowResult:
        if self.overlay_error:
            raise self.overlay_error
        self.overlay.append((scope, label, ttl_seconds))
        return super().overlay_show(label, ttl_seconds=ttl_seconds, scope=scope)

    def overlay_hide(self) -> OverlayHideResult:
        if self.overlay_error:
            raise self.overlay_error
        self.overlay.append(None)
        return super().overlay_hide()


class _Forwarder:
    def __init__(self) -> None:
        self.lookups: list[UUID] = []
        self.forwarded: list[DesktopForwardRequest] = []
        self.started = asyncio.Event()
        self.proceed = asyncio.Event()
        self.error: str | None = None

    async def lookup_caller(self, agent_id: UUID) -> tuple[int | None, str | None]:
        self.lookups.append(agent_id)
        return (7, "Operator") if agent_id == _ONE else (8, "Peer")

    async def forward(self, request: DesktopForwardRequest) -> DesktopPeerReply:
        self.forwarded.append(request)
        self.started.set()
        await self.proceed.wait()
        if self.error:
            raise DesktopForwardError(self.error)
        return DesktopPeerReply(ok=True, result={"content": [], "isError": False})


class _Desktop:
    def __init__(self, home: Path, *, headless: bool = False) -> None:
        self.timers = ManualTimers()
        self.helper = _Helper()
        self.forwarder = _Forwarder()
        self.daemon = ComputerMcpDaemon(
            COMPUTER_USE_CONFIG,
            str(home / "unused.sock"),
            helper=None if headless else self.helper,
            clock=clock_over(self.timers),
            home=home,
            swiftc=None,
            local_host="local-test",
            forwarder=self.forwarder,
        )

    async def call(
        self,
        tool: str,
        args: Mapping[str, object] | None = None,
        who: UUID | None = _ONE,
        *,
        remote: bool = False,
    ) -> Response:
        request: WireRequest = {
            "id": 1,
            "method": "call_tool",
            "tool": tool,
            "args": dict(args or {}),
            "agent_id": str(who) if who else None,
        }
        if remote:
            request.update(source_host="peer-test", caller_alias=18, caller_label="Coordinator")
        return await self.daemon._dispatch(request)

    async def tree(self, pid: int, who: UUID) -> None:
        reply = await self.call("ax_tree", {"target": {"pid": pid}}, who)
        assert reply["ok"] is True, reply


@pytest.fixture
def desk(tmp_path: Path) -> _Desktop:
    return _Desktop(tmp_path)


def _payload(reply: Response) -> dict[str, object]:
    assert reply["ok"] is True and is_object_dict(reply["result"]), reply
    data = object_of(json.loads, text_block(reply["result"]))
    assert is_object_dict(data)
    return data


async def test_explicit_acquisition_is_removed(desk: _Desktop) -> None:
    assert DEFAULT_LEASE_S == COMPUTER_USE_CONFIG.computer_use_lease_s == 180.0
    for tool, args in (("acquire_control", {}), ("click", {**_CLICK, "acquire": True})):
        assert not (await desk.call(tool, args))["ok"]
    assert desk.helper.overlay == []


async def test_implicit_screen_lease_slides_only_on_writes(desk: _Desktop) -> None:
    assert "lease_reminder" not in _payload(await desk.call("click", _CLICK))
    assert desk.helper.overlay == [("screen", "Meiva · #7 · Operator", 180.0)]
    desk.timers.advance(179)
    assert (await desk.call("click", _CLICK))["ok"]
    assert desk.helper.overlay == [("screen", "Meiva · #7 · Operator", 180.0)] * 2
    desk.timers.advance(150)
    assert (await desk.call("cursor_position", who=_TWO))["ok"]
    assert (await desk.call("snapshot"))["ok"]
    assert len(desk.helper.overlay) == 2
    conflict = await desk.call("click", _CLICK, _TWO)
    assert conflict["ok"] is False
    assert f"#7 (Operator, {_ONE})" in conflict["error"] and "30s remaining" in conflict["error"]
    assert desk.timers.sleeps == [] and desk.forwarder.lookups == [_ONE, _ONE]
    desk.timers.advance(30)
    assert desk.daemon._state.screen.holder is None
    assert (await desk.call("click", _CLICK, _TWO))["ok"]


async def test_identity_is_required_for_control_and_force_is_strict(desk: _Desktop) -> None:
    assert (await desk.call("snapshot", who=None))["ok"]
    assert (await desk.call("click", _CLICK))["ok"]
    for tool, args in [("click", _CLICK), ("ax_act", _PRESS), ("release_control", {})]:
        reply = await desk.call(tool, args, None)
        assert reply["ok"] is False and "agent_id" in reply["error"]
    for bad in ("false", 1, None):
        assert not (await desk.call("release_control", {"force": bad}, _TWO))["ok"]
    assert desk.daemon._state.screen.holder == _ONE
    assert _payload(await desk.call("release_control", {"force": True}, None))["released"] == str(
        _ONE
    )
    assert not desk.daemon._agent_hosts
    assert desk.helper.overlay[-1] is None
    assert _payload(await desk.call("release_control", {"force": True}, None))["released"] is None


@pytest.mark.parametrize(
    "alias,label", [(True, None), (-1, None), ("7", None), (18, 123), (1, "a" * 257)]
)
async def test_remote_metadata_is_validated(desk: _Desktop, alias: object, label: object) -> None:
    reply = await desk.daemon._dispatch(
        {
            "id": 4,
            "method": "call_tool",
            "tool": "click",
            "args": _CLICK,
            "source_host": "peer-test",
            "caller_alias": alias,
            "caller_label": label,
            "agent_id": str(_ONE),
        }
    )
    assert not reply["ok"] and not desk.helper.clicks


async def test_screen_allows_peer_tree_but_refuses_its_action(desk: _Desktop) -> None:
    assert (await desk.call("click", _CLICK, remote=True))["ok"]
    assert desk.helper.overlay == [("screen", "Meiva · #18 · peer-test", 180)]
    await desk.tree(42, _TWO)
    denied = await desk.call("ax_act", _PRESS, _TWO)
    assert denied["ok"] is False
    assert f"screen held by #18 (Coordinator, {_ONE}, from peer-test)" in denied["error"]
    assert "on host local-test" in denied["error"] and "Coordinate with" in denied["error"]
    assert not desk.helper.acted and not desk.daemon._agent_hosts
    assert not desk.forwarder.lookups


async def test_live_app_ids_survive_peer_tree_and_write_attempts(desk: _Desktop) -> None:
    pid = desk.helper.pid
    await desk.tree(pid, _TWO)
    await desk.tree(pid, _ONE)
    assert (await desk.call("ax_act", _PRESS))["ok"]
    walks = desk.helper.next_raw
    for args in (
        {},
        {"app": "Mail"},
        {"target": {"pid": pid}},
        {"target": {"bundle_id": "org.test.mail"}},
    ):
        denied = await desk.call("ax_tree", args, _TWO)
        assert denied["ok"] is False and f"app Mail (pid={pid})" in denied["error"]
    denied = await desk.call("ax_act", _PRESS, _TWO)
    assert denied["ok"] is False and "screen busy" in denied["error"]
    assert desk.helper.next_raw == walks
    await desk.tree(43, _TWO)
    assert (await desk.call("ax_act", _PRESS))["ok"]
    assert len(desk.helper.acted) == 2


async def test_unrelated_app_lease_preserves_bundle_selector_for_scoped_walk(
    desk: _Desktop,
) -> None:
    await desk.tree(41, _TWO)
    assert (await desk.call("ax_act", _PRESS, _TWO))["ok"]
    selector = {"app": "org.test.mail"}
    assert (await desk.call("ax_tree", selector))["ok"]
    assert (await desk.call("ax_tree", {**selector, "scope": "e2"}))["ok"]
    assert (await desk.call("release_control", who=_TWO))["ok"]
    assert (await desk.call("ax_tree", {**selector, "scope": "e2"}))["ok"]


async def test_readers_and_an_unrelated_app_writer_can_overlap(desk: _Desktop) -> None:
    await desk.tree(40, _ONE)
    desk.helper.barrier = threading.Barrier(3)
    reads_and_write = await asyncio.gather(
        desk.tree(41, _TWO), desk.tree(42, _THREE), desk.call("ax_act", _PRESS)
    )
    assert reads_and_write[2]["ok"]


async def test_force_release_does_not_wait_for_an_anonymous_read(desk: _Desktop) -> None:
    assert (await desk.call("click", _CLICK))["ok"]
    async with desk.daemon._state.caller_lock(None):
        result = await asyncio.wait_for(desk.call("release_control", {"force": True}, None), 1)
    assert _payload(result)["released"] == str(_ONE)


async def test_distinct_pids_can_execute_simultaneously_and_block_every_screen_action(
    desk: _Desktop,
) -> None:
    await desk.tree(41, _ONE)
    await desk.tree(42, _TWO)
    desk.helper.barrier = threading.Barrier(2)
    replies = await asyncio.gather(
        desk.call("ax_act", _PRESS), desk.call("ax_act", _PRESS, _TWO, remote=True)
    )
    desk.helper.barrier = None
    assert all(r["ok"] for r in replies), replies
    overlay = desk.helper.overlay[-1]
    assert overlay and overlay[0] == "app" and overlay[2] == 180
    assert "#7 · Operator (Mail)" in overlay[1] and "#18 · peer-test (Mail)" in overlay[1]
    denied = await desk.call("click", _CLICK, _THREE)
    assert denied["ok"] is False
    for detail in (
        "pid=41",
        "pid=42",
        str(_ONE),
        str(_TWO),
        "peer-test",
        "180s",
        "release_control",
    ):
        assert detail in denied["error"]
    for args in (
        {"id": "e2", "action": "focus"},
        {"id": "e2", "action": "show_menu"},
        {"id": "e2", "action": "perform_action", "native_action": "AXRaise"},
        {"id": "px:1", "action": "press"},
    ):
        denied = await desk.call("ax_act", args)
        assert denied["ok"] is False and "pid=42" in denied["error"]


async def test_upgrade_subsumes_own_pids_and_ax_does_not_downgrade(desk: _Desktop) -> None:
    for who, pid in ((_ONE, 41), (_TWO, 42)):
        await desk.tree(pid, who)
        assert (await desk.call("ax_act", _PRESS, who, remote=who == _TWO))["ok"]
    desk.timers.advance(20)
    assert (await desk.call("release_control", who=_TWO, remote=True))["ok"]
    assert desk.helper.overlay[-1] == ("app", "Meiva · #7 · Operator (Mail)", 160)
    await desk.tree(43, _ONE)
    assert (await desk.call("ax_act", _PRESS))["ok"]
    assert (await desk.call("click", _CLICK))["ok"]
    assert list(desk.daemon._state.screen.active()) == [None]
    desk.timers.advance(150)
    assert (await desk.call("ax_act", _PRESS))["ok"]
    assert desk.helper.overlay[-1] == ("screen", "Meiva · #7 · Operator", 180)


async def test_force_releases_all_app_holders(desk: _Desktop) -> None:
    for who, pid in ((_ONE, 41), (_TWO, 42), (_TWO, 43)):
        await desk.tree(pid, who)
        assert (await desk.call("ax_act", _PRESS, who))["ok"]
    result = _payload(await desk.call("release_control", {"force": True}, None))
    assert result["released"] == [str(_ONE), str(_TWO)]
    assert not desk.daemon._agent_hosts and not desk.daemon._state.screen.active()
    assert desk.helper.overlay[-1] is None


async def test_abort_clears_control_and_local_lookup_is_cached(desk: _Desktop) -> None:
    assert (await desk.call("click", _CLICK))["ok"]
    desk.timers.advance(59)
    assert (await desk.call("click", _CLICK))["ok"]
    assert desk.forwarder.lookups == [_ONE]
    desk.helper.abort = True
    desk.helper.resume.set()
    refused = await desk.call("type_text", {"text": "stop"})
    assert refused["ok"] is False and "UserAbortError" in refused["error"]
    assert desk.helper.overlay[-1] is None and not desk.daemon._state.screen.active()
    assert not desk.daemon._agent_hosts


async def test_force_release_during_native_abort_preserves_user_stop(desk: _Desktop) -> None:
    desk.helper.abort = True
    action = asyncio.create_task(desk.call("type_text", {"text": "stop"}))
    try:
        assert await asyncio.to_thread(desk.helper.typing.wait, 2)
        assert (await desk.call("release_control", {"force": True}, None))["ok"]
    finally:
        desk.helper.resume.set()
    stopped = await action
    assert stopped["ok"] is False and "UserAbortError" in stopped["error"]
    assert not desk.daemon._agent_hosts and not desk.daemon._state.screen.active()
    assert desk.helper.overlay[-1] is None


@pytest.mark.parametrize("error", [PermissionsHelperError("old helper"), OSError("offline")])
async def test_decorative_failure_keeps_action_and_release_success(
    desk: _Desktop, error: Exception
) -> None:
    desk.helper.overlay_error = error
    assert (await desk.call("click", _CLICK))["ok"]
    assert desk.daemon._state.screen.holder == _ONE
    assert (await desk.call("release_control"))["ok"]
    assert not desk.daemon._state.screen.active()


async def test_outbound_reservation_precedes_forwarding_and_network_errors_keep_control(
    desk: _Desktop,
) -> None:
    remote = {**_CLICK, "host": "peer-test"}
    sending = asyncio.create_task(desk.call("click", remote))
    await asyncio.wait_for(desk.forwarder.started.wait(), 2)
    try:
        refused = await asyncio.wait_for(desk.call("click", _CLICK), 1)
        assert refused["ok"] is False and "peer-test" in refused["error"]
        assert not desk.helper.clicks
    finally:
        desk.forwarder.proceed.set()
    assert (await sending)["ok"]
    desk.forwarder.error = "host peer-test is unreachable"
    failed = await desk.call("release_control", {"host": "peer-test"})
    assert failed["ok"] is False and "unreachable" in failed["error"]
    assert not (await desk.call("click", _CLICK))["ok"]
    desk.timers.advance(180)
    assert (await desk.call("click", _CLICK))["ok"]
    refused = await desk.call("ax_act", {**_PRESS, "host": "peer-test"})
    assert refused["ok"] is False and 'release_control(host="local-test")' in refused["error"]
    assert len(desk.forwarder.forwarded) == 2


async def test_failed_remote_write_has_no_ghost_reservation(desk: _Desktop) -> None:
    desk.forwarder.proceed.set()
    desk.forwarder.error = "peer busy"
    assert not (await desk.call("click", {**_CLICK, "host": "peer-test"}))["ok"]
    assert (await desk.call("click", _CLICK))["ok"]


async def test_background_input_from_another_host_takes_only_its_app(desk: _Desktop) -> None:
    await desk.tree(41, _ONE)
    assert (await desk.call("ax_act", _PRESS))["ok"]
    for pid, ok in ((41, False), (42, True)):
        key = {"key": "return", "target": {"pid": pid, "window_id": 7}}
        assert (await desk.call("key", key, _TWO, remote=True))["ok"] is ok
    assert set(desk.daemon._state.screen.active()) == {41, 42}
    assert desk.helper.overlay[-1] == (
        "app",
        "Meiva · #7 · Operator (Mail), #18 · peer-test (pid 42)",
        180,
    )


async def test_background_input_for_another_host_is_checked_here_and_sent_unchanged(
    desk: _Desktop,
) -> None:
    desk.forwarder.proceed.set()
    window = {"pid": 42, "window_id": 7}
    held = {"key": "a", "target": window, "duration_ms": 5, "host": "peer-test"}
    refused = await desk.call("key", held)
    assert refused["ok"] is False
    assert refused["error"].startswith("background_refused/unsupported_input: ")
    assert desk.forwarder.forwarded == [] and not desk.daemon._agent_hosts
    typed: dict[str, object] = {"text": "a", "target": window}
    assert (await desk.call("type_text", {**typed, "host": "peer-test"}))["ok"]
    assert [(sent.tool, sent.args) for sent in desk.forwarder.forwarded] == [("type_text", typed)]
    # The agent now controls the other host, so it cannot act here too.
    assert "peer-test" in str(await desk.call("type_text", typed))
    assert not desk.daemon._state.screen.active() and desk.helper.overlay == []


async def test_a_host_without_a_desktop_leaves_no_ghost_lease(tmp_path: Path) -> None:
    desk = _Desktop(tmp_path, headless=True)
    key = {"key": "a", "target": {"pid": 42, "window_id": 7}}
    for tool, args in (("snapshot", {}), ("click", _CLICK), ("key", key)):
        refused = await desk.call(tool, args)
        assert refused["ok"] is False and "no local desktop" in refused["error"]
        assert not desk.daemon._agent_hosts and not desk.daemon._state.screen.active()
