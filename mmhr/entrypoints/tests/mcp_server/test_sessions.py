from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Mapping
from contextlib import AsyncExitStack
from pathlib import Path

import psutil
import pytest
from mcp import ClientSession

import mmhr.entrypoints.mcp_server as daemon_mod
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping
from mmhr.entrypoints.tests.mcp_server.daemon_support import (
    ask,
    fixture_entry,
    served_connection,
    started_pids,
    write_servers,
)


# meiva:note
# True once no live process has `pid`: the daemon released its child (a zombie awaiting its parent counts as gone).
async def process_gone(pid: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status = psutil.Process(pid).status()
        except psutil.NoSuchProcess:
            return True
        if status == psutil.STATUS_ZOMBIE:
            return True
        await asyncio.sleep(0.05)
    return False


def _int_result(structured: object) -> int:
    assert is_object_dict(structured)
    value = structured["result"]
    assert isinstance(value, int) and not isinstance(value, bool)
    return value


def _response_pid(response: Mapping[str, object]) -> int:
    result = response["result"]
    assert is_object_dict(result)
    return _int_result(result["structuredContent"])


async def child_pid(session: daemon_mod.ManagedSession) -> int:
    result = await session.call_tool("pid", {})
    return _int_result(object_mapping(result.model_dump())["structured_content"])


# meiva:note
# First get connects the real server once; the second returns the cached session.
async def test_get_session_connects_lazily_and_caches(
    unit_home: Path, scope: daemon_mod.Scope
) -> None:
    spawn_log = unit_home / "spawns.log"
    write_servers(unit_home, {"fs": fixture_entry(fixture_spawn_log=spawn_log)})
    assert not spawn_log.exists()

    first = await daemon_mod.get_session("fs", scope)
    second = await daemon_mod.get_session("fs", scope)

    assert first is second
    assert scope.local.sessions["fs"] is first
    assert isinstance(scope.local.stacks["fs"], AsyncExitStack)
    assert started_pids(spawn_log) == [await child_pid(first)]
    await scope.local.close()


# meiva:note
# server not configured in mcp.json → ValueError immediately blows up (fail-fast, no silent
# connect).
async def test_get_session_raises_on_unknown_server(
    unit_home: Path, scope: daemon_mod.Scope
) -> None:
    write_servers(unit_home, {"fs": fixture_entry()})
    with pytest.raises(ValueError, match="nope"):
        await daemon_mod.get_session("nope", scope)
    assert scope.local.sessions == {}


# meiva:note
# Multiple concurrent get_session(same server) start one server child (lock convergence).
async def test_concurrent_get_session_calls_share_one_connect(
    unit_home: Path, scope: daemon_mod.Scope
) -> None:
    spawn_log = unit_home / "spawns.log"
    write_servers(unit_home, {"fs": fixture_entry(fixture_spawn_log=spawn_log)})

    first, second = await asyncio.gather(
        daemon_mod.get_session("fs", scope), daemon_mod.get_session("fs", scope)
    )

    assert first is second
    assert len(started_pids(spawn_log)) == 1
    await scope.local.close()


# meiva:note
# Two clients on the shared daemon each get their own server child: agent A's `fs` session is
# invisible to agent B.
async def test_connections_never_share_session_state(
    unit_home: Path, daemon_wide: daemon_mod.DaemonWide
) -> None:
    spawn_log = unit_home / "spawns.log"
    write_servers(unit_home, {"fs": fixture_entry(fixture_spawn_log=spawn_log)})

    async with served_connection(daemon_wide) as first, served_connection(daemon_wide) as second:
        pids: list[int] = []
        for peer in (first, second):
            response = await ask(peer, "call_tool", "fs", tool="pid")
            pids.append(_response_pid(response))

    assert pids[0] != pids[1]
    assert sorted(pids) == sorted(started_pids(spawn_log))
    assert daemon_wide.shared.sessions == {}
    assert all([await process_gone(pid) for pid in pids])


# meiva:note
# A dead agent must not leak its stdio children in the shared daemon.
async def test_closing_a_connection_releases_its_server_child(
    unit_home: Path, daemon_wide: daemon_mod.DaemonWide
) -> None:
    write_servers(unit_home, {"fs": fixture_entry()})
    async with served_connection(daemon_wide) as peer:
        response = await ask(peer, "call_tool", "fs", tool="pid")
        pid = _response_pid(response)
        assert psutil.pid_exists(pid)

    assert await process_gone(pid)


# meiva:note
# Two connections on a shared server reach one child; closing a connection does not release it (it
# outlives every connection and is released at daemon shutdown).
async def test_shared_connections_share_one_child_that_outlives_them(
    unit_home: Path, daemon_wide: daemon_mod.DaemonWide
) -> None:
    spawn_log = unit_home / "spawns.log"
    write_servers(unit_home, {"disc": fixture_entry(shared=True, fixture_spawn_log=spawn_log)})

    pids: list[int] = []
    for _ in range(2):
        async with served_connection(daemon_wide) as peer:
            response = await ask(peer, "call_tool", "disc", tool="pid")
            pids.append(_response_pid(response))

    assert pids[0] == pids[1]
    assert started_pids(spawn_log) == [pids[0]]
    assert psutil.pid_exists(pids[0])
    await daemon_wide.shared.close()
    assert await process_gone(pids[0])


async def test_invalidate_session_drops_the_cached_session_and_releases_its_child(
    unit_home: Path, scope: daemon_mod.Scope
) -> None:
    write_servers(unit_home, {"fs": fixture_entry()})
    session = await daemon_mod.get_session("fs", scope)
    pid = await child_pid(session)

    await daemon_mod.invalidate_session("fs", scope)

    assert scope.local.sessions == {} and scope.local.stacks == {}
    assert await process_gone(pid)


# meiva:note
# Close each stack and clear both dicts; a stack that fails to close does not stop the next.
async def test_buckets_close_releases_every_stack_even_when_one_fails() -> None:
    closed: list[str] = []

    async def closes(name: str) -> None:
        closed.append(name)

    async def fails_to_close() -> None:
        closed.append("b")
        raise RuntimeError("close fail")

    stacks = {name: AsyncExitStack() for name in "abc"}
    stacks["a"].push_async_callback(closes, "a")
    stacks["b"].push_async_callback(fails_to_close)
    stacks["c"].push_async_callback(closes, "c")
    # meiva:note
    # Only the stacks are exercised: `close()` walks them and clears both maps, so the session
    # values are never read, and an uninitialized `ClientSession` fills the map the field types.
    session = object.__new__(ClientSession)
    sessions: dict[str, daemon_mod.ManagedSession] = dict.fromkeys("abc", session)
    buckets = daemon_mod.Buckets(sessions=sessions, stacks=stacks)

    await buckets.close()

    assert closed == ["a", "b", "c"]
    assert buckets.sessions == {} and buckets.stacks == {}


# meiva:note
# Concurrent calls on a shared session are serialized under one lock: the inner session sees one
# in-flight call at a time.
async def test_serial_session_serializes_concurrent_calls() -> None:
    from base.host.net.mcp.desktop.browser import BrowserLineSession
    from base.host.net.mcp.desktop.tests.line_streams import line_pair

    entered = 0
    in_flight = 0
    max_in_flight = 0
    release = asyncio.Event()

    async with line_pair() as ((reader, writer), peer):

        async def serve_two() -> None:
            nonlocal entered, in_flight, max_in_flight
            for _ in range(2):
                req = await peer.receive()
                entered += 1
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                await release.wait()
                in_flight -= 1
                peer.send({"id": req["id"], "ok": True, "result": []})

        server_task = asyncio.create_task(serve_two())
        serial = daemon_mod.SerialSession(BrowserLineSession(reader, writer), asyncio.Lock())
        first = asyncio.create_task(serial.list_tools())
        await asyncio.sleep(0.01)
        second = asyncio.create_task(serial.list_tools())
        await asyncio.sleep(0.01)
        # meiva:note
        # the second call is blocked on the lock
        assert entered == 1
        release.set()
        await asyncio.gather(first, second, server_task)

        assert entered == 2
        # meiva:note
        # never two at once
        assert max_in_flight == 1


# meiva:note
# Each tool request checks that its server remains enabled before reusing a warm session: disabling
# (or corrupting the overlay of) a server rejects later requests without cancelling the work already
# done.
async def test_a_warm_session_is_rejected_after_the_overlay_changes(
    unit_home: Path, scope: daemon_mod.Scope
) -> None:
    effects = unit_home / "effects.log"
    write_servers(unit_home, {"fs": fixture_entry(shared=True, fixture_effect_log=effects)})
    request = {"id": 1, "method": "call_tool", "params": {"server": "fs", "tool": "bump"}}

    assert (await daemon_mod.dispatch_with_retry(request, scope))["ok"] is True
    (unit_home / "mcp_enabled.json").write_text('{"mcp_servers":{"fs":{"enabled":false}}}')
    response = await daemon_mod.dispatch_with_retry(request, scope)

    assert response["ok"] is False
    assert "not configured" in str(response["error"])
    assert len(effects.read_text().splitlines()) == 1
    assert "fs" in scope.shared.sessions
    await scope.local.close()
    await scope.shared.close()


async def test_an_invalid_overlay_or_a_disabled_server_never_starts_a_process(
    unit_home: Path, scope: daemon_mod.Scope
) -> None:
    spawn_log = unit_home / "spawns.log"
    write_servers(unit_home, {"fs": fixture_entry(fixture_spawn_log=spawn_log)})
    (unit_home / "mcp_enabled.json").write_text("{not json")

    response = await daemon_mod.dispatch_with_retry(
        {"id": 1, "method": "list_tools", "params": {"server": "fs"}}, scope
    )

    assert response["ok"] is False
    assert "mcp_enabled.json" in str(response["error"])
    assert not spawn_log.exists()
    assert scope.local.sessions == {} and scope.shared.sessions == {}
    # meiva:note
    # the response is wire-encodable
    assert json.dumps(response)
