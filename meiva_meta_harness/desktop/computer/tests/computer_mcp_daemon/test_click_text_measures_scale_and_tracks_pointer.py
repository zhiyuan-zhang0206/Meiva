"""Computer mcp daemon cases: click text measures scale and tracks pointer."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress

import pytest

from base.clock.tests.fakes import system_clock
from base.log.tests.log_records import loguru_records as loguru_records
from base.paths import meiva_home
from meiva.support.context.tests.agents import agent_uuid

from ... import mcp_daemon as daemon_mod
from ...protocol import Response
from ..slices import AuditLog, FakeOcr, computer_use_config, short_sock_dir
from ..test_computer_mcp_daemon import (
    SHORT_SESSION,
    FakeHelper,
    call,
    computer_daemon,
    ok_result,
)
from ..test_computer_mcp_daemon import (
    audit_log as audit_log,
)
from ..test_computer_mcp_daemon import (
    fake_helper as fake_helper,
)
from ..test_computer_mcp_daemon import (
    fake_ocr as fake_ocr,
)


async def test_click_text_measures_scale_and_tracks_pointer(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
    fake_ocr: FakeOcr,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stale-helper regression, applied to click_text: a capture on a 1x
    display (helper claims 2x) must pass click coordinates through UNCHANGED,
    and a later click must convert with the scale click_text measured."""
    fh = fake_helper
    fh.screen = {"x": 0.0, "y": 0.0, "w": 1920.0, "h": 1080.0, "scale": 2.0}  # stale claim
    fh.png_size = (1920, 1080)  # the truth: 1x
    d = computer_daemon(helper=fake_helper)
    result = await ok_result(d, "click_text", {"text": "search"})
    assert result["scale"] == 1.0
    assert ("click", {"x": 540.0, "y": 112.0, "double": False}) in fh.calls
    # A user may move the cursor after click_text: read its live logical position.
    await ok_result(d, "scroll", {"dy": -10})
    assert ("scroll", {"x": 321.0, "y": 123.0, "dy": -10}) in fh.calls
    # a plain click converts with the 1x scale click_text measured, not the
    # helper's stale 2x claim
    await call(d, "click", {"x": 81, "y": 15})
    assert ("click", {"x": 81.0, "y": 15.0, "double": False}) in fh.calls


async def test_success_result_is_call_tool_result_dump(
    fake_helper: FakeHelper, audit_log: AuditLog
) -> None:
    """The daemon's call_tool result validates as an MCP CallToolResult —
    the exact contract the per-agent wrapper and the direct dial enforce, and
    the shape acceptance caught missing."""
    from mcp import types

    d = computer_daemon(helper=fake_helper)
    resp = await call(d, "frontmost_app")
    assert resp["ok"] is True
    result = types.CallToolResult.model_validate(resp["result"])
    assert result.is_error is False
    assert [b.type for b in result.content] == ["text"]
    block = result.content[0]
    assert isinstance(block, types.TextContent)
    assert json.loads(block.text) == {"app": "Finder"}


async def test_missing_required_argument_fails_cleanly(
    fake_helper: FakeHelper, audit_log: AuditLog
) -> None:
    """A missing required argument is a readable tool error, not a bare
    KeyError leaking from the helper call."""
    d = computer_daemon(helper=fake_helper)
    resp = await call(d, "click", {"y": 2})
    assert resp["ok"] is False
    assert "click requires argument 'x'" in resp["error"]
    assert audit_log[0]["payload"]["outcome"] == "error"
    resp2 = await call(d, "scroll", {"x": 1, "y": 2})
    assert resp2["ok"] is False
    assert "scroll requires dx or dy" in resp2["error"]
    assert audit_log[1]["payload"]["outcome"] == "error"


async def test_key_unknown_name_fails_cleanly(fake_helper: FakeHelper, audit_log: AuditLog) -> None:
    d = computer_daemon(helper=fake_helper)
    resp = await call(d, "key", {"key": "wibble"})
    assert resp["ok"] is False
    assert "unknown key name" in resp["error"]
    assert audit_log[0]["payload"]["outcome"] == "error"
    resp2 = await call(d, "key")
    assert resp2["ok"] is False
    assert "key requires exactly one" in resp2["error"]


async def test_scroll_uses_live_cursor_after_click(
    fake_helper: FakeHelper, audit_log: AuditLog
) -> None:
    """Scroll follows a cursor moved since the last synthetic click."""
    d = computer_daemon(helper=fake_helper)
    await ok_result(d, "click", {"x": 100, "y": 200})
    result = await ok_result(d, "scroll", {"dy": -10})
    assert result == {"scrolled": -10}
    assert ("scroll", {"x": 321.0, "y": 123.0, "dy": -10}) in fake_helper.calls


async def test_audit_emitted_on_success(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = computer_daemon(helper=fake_helper)
    await call(d, "click", {"x": 100, "y": 200, "task_id": 42})
    [ev] = audit_log
    assert ev["event_type"] == "computer_action"
    assert ev["agent_id"] == agent_uuid(7)
    assert ev["source"] == f"agent:{agent_uuid(7)}"
    assert ev["payload"]["action"] == "click"
    assert ev["payload"]["outcome"] == "ok"
    assert ev["payload"]["coords"] == "100,200"
    assert ev["payload"]["task_id"] == 42
    assert ev["payload"]["app"] == "Finder"


async def test_screen_busy_blocks_second_agent(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = computer_daemon(**SHORT_SESSION, helper=fake_helper)
    # agent 7 takes the screen with a click
    assert (await call(d, "click", {"x": 1, "y": 2}, agent_id=agent_uuid(7)))["ok"] is True
    # agent 8's action waits past the tiny queue timeout and fails busy
    resp = await call(d, "click", {"x": 3, "y": 4}, agent_id=agent_uuid(8))
    assert resp["ok"] is False
    assert "screen busy" in resp["error"]
    assert fake_helper.calls.count(("click", {"x": 1.5, "y": 2.0, "double": False})) == 0


async def test_release_control_hands_over(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = computer_daemon(**SHORT_SESSION, helper=fake_helper)
    await call(d, "click", {"x": 1, "y": 2}, agent_id=agent_uuid(7))

    async def waiter() -> Response:
        return await call(d, "click", {"x": 3, "y": 4}, agent_id=agent_uuid(8))

    t = asyncio.create_task(waiter())
    await asyncio.sleep(0.02)  # agent 8 queues up
    rel = await call(d, "release_control", {}, agent_id=agent_uuid(7))
    assert rel["ok"] is True
    queued = await t
    assert queued["ok"] is True  # Error responses are truthy too.
    assert any(c[0] == "click" and c[1]["x"] == 1.5 for c in fake_helper.calls)


async def test_release_control_by_non_holder_fails(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = computer_daemon(**SHORT_SESSION, helper=fake_helper)
    await call(d, "click", {"x": 1, "y": 2}, agent_id=agent_uuid(7))
    resp = await call(d, "release_control", {}, agent_id=agent_uuid(8))
    assert resp["ok"] is False
    assert "not the screen holder" in resp["error"]


async def test_user_force_release_without_identity(
    fake_helper: FakeHelper,
    audit_log: AuditLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = computer_daemon(**SHORT_SESSION, helper=fake_helper)
    await call(d, "click", {"x": 1, "y": 2}, agent_id=agent_uuid(7))
    # CLI path: no agent_id, force=true — releases whoever holds the screen
    resp = await call(d, "release_control", {"force": True}, agent_id=None)
    assert resp["ok"] is True
    # screen is free again: a fresh agent acts immediately
    resp2 = await call(d, "click", {"x": 5, "y": 6}, agent_id=agent_uuid(9))
    assert resp2["ok"] is True


async def test_run_raises_stream_limit_for_large_snapshots() -> None:
    d, sock, cleanup = short_sock_dir()
    server = asyncio.create_task(
        daemon_mod.run(
            sock=str(sock),
            helper=FakeHelper(),
            clock=system_clock(),
            home=meiva_home(),
            swiftc=None,
            config=computer_use_config(),
        )
    )
    try:
        while not sock.exists():
            await asyncio.sleep(0.01)
        reader, writer = await asyncio.open_unix_connection(str(sock))
        try:
            writer.write(
                (json.dumps({"id": 1, "method": "ping", "pad": "x" * 100_000}) + "\n").encode()
            )
            await writer.drain()
            raw = await reader.readline()
            assert json.loads(raw) == {"id": 1, "ok": True, "result": "pong"}
            assert daemon_mod.LINE_LIMIT == 64 * 1024 * 1024
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()
    finally:
        server.cancel()
        with suppress(asyncio.CancelledError):
            await server
        cleanup(d)


async def test_socket_in_use_false_when_nobody_listens() -> None:
    """A stale (or absent) socket is not "in use" — the daemon may unlink it."""
    d, sock, cleanup = short_sock_dir()
    try:
        assert await daemon_mod.socket_in_use(sock) is False
    finally:
        cleanup(d)


async def test_socket_in_use_true_when_listener_present() -> None:
    """A socket with a live listener is "in use" — a second daemon must refuse
    to start instead of unlink-stealing it (which would orphan the first daemon)."""
    d, sock, cleanup = short_sock_dir()
    server = await asyncio.start_unix_server(lambda _r, w: w.close(), path=str(sock))
    try:
        assert await daemon_mod.socket_in_use(sock) is True
    finally:
        server.close()
        await server.wait_closed()
        cleanup(d)


async def test_shutdown_cancels_active_clients() -> None:
    """run()'s shutdown path cancels tracked client handlers, so a client that
    holds its connection open cannot hang server.wait_closed() and orphan the
    daemon process (which is how two daemons end up running)."""
    d, sock, cleanup = short_sock_dir()
    try:
        daemon = daemon_mod.ComputerMcpDaemon(
            computer_use_config(),
            sock=str(sock),
            helper=FakeHelper(),
            clock=system_clock(),
            home=meiva_home(),
            swiftc=None,
        )
        # A client handler that never returns unless cancelled — the persistent
        # SDK connection equivalent (a real client sits in handle()'s readline).
        started = asyncio.Event()

        async def stuck_client(*_a: object) -> None:
            started.set()
            with suppress(Exception):
                await asyncio.Event().wait()  # never completes on its own

        daemon.handle = stuck_client  # type: ignore[method-assign]
        async with asyncio.TaskGroup() as clients:
            # tracked_client registers the done_callback that removes the task from
            # daemon._clients — the same wiring run() uses.
            daemon_mod.tracked_client(daemon, clients, None, None)  # type: ignore[arg-type]
            await started.wait()

            # run()'s shutdown path: cancel every tracked client, then gather.
            for t in list(daemon._clients):
                t.cancel()
            # gather(return_exceptions=True) swallows the handler's CancelledError —
            # awaiting the task again would re-raise it (suppress(Exception) can't).
            await asyncio.gather(*daemon._clients, return_exceptions=True)
            assert daemon._clients == set()
    finally:
        cleanup(d)
