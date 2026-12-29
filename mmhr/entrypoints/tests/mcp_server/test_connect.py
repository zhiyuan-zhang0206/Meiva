from __future__ import annotations

import asyncio
import json
import os
import random
import sys
import time
from dataclasses import replace
from pathlib import Path

import psutil
import pytest
from mcp.shared.auth import OAuthToken
from mcp.types import TextContent

import base.host.net.mcp.desktop.browser as browser_mod
import mmhr.entrypoints.mcp_server as daemon_mod
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.tests import port_lease
from base.host.net.mcp.desktop.tests.line_streams import short_dir as short_dir
from base.host.net.mcp.transport import MCPError
from base.paths import chrome_mcp_socket, computer_mcp_socket
from meiva.support.context.tests.agents import agent_uuid
from mmhr.entrypoints.mcp_daemon.oauth import FileTokenStorage
from mmhr.entrypoints.mcp_daemon.planning.policy import DaemonConfig
from mmhr.entrypoints.tests.mcp_server.daemon_support import (
    CDP_PORT,
    IDLE_PROCESS,
    ask,
    daemon_config,
    fixture_entry,
    served_connection,
    write_servers,
)
from mmhr.entrypoints.tests.mcp_server.http_server import http_mcp_server

OAUTH_CHILD = Path(__file__).with_name("oauth_connect_child.py")
REPO_ROOT = Path(__file__).resolve().parents[4]


async def test_an_unmet_requirement_is_reported_before_anything_starts(
    unit_home: Path, config: DaemonConfig
) -> None:
    spawn_log = unit_home / "spawns.log"
    entry = fixture_entry(fixture_spawn_log=spawn_log)
    write_servers(unit_home, {"chrome": {**entry, "requires": {"display": True}}})

    with pytest.raises(MCPError, match="requires a display"):
        await daemon_mod.connect_server("chrome", replace(config, display_available=False), {})

    assert not spawn_log.exists()


async def test_an_invalid_requirement_declaration_fails_before_the_host_is_asked(
    unit_home: Path, config: DaemonConfig
) -> None:
    write_servers(unit_home, {"chrome": {**fixture_entry(), "requires": {"gpu": True}}})
    with pytest.raises(MCPError, match="unknown requires key"):
        await daemon_mod.connect_server("chrome", config, {})


async def test_a_stdio_server_connects_and_its_stack_releases_the_child(
    unit_home: Path, config: DaemonConfig
) -> None:
    spawn_log = unit_home / "spawns.log"
    write_servers(unit_home, {"fs": fixture_entry(fixture_spawn_log=spawn_log)})

    session, stack = await daemon_mod.connect_server("fs", config, {})
    tools = await session.list_tools()
    pid = int(spawn_log.read_text().split()[0])
    assert psutil.pid_exists(pid)
    await stack.aclose()

    assert [tool.name for tool in tools.tools][:2] == ["echo", "pid"]
    deadline = time.monotonic() + 10
    while psutil.pid_exists(pid) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert not psutil.pid_exists(pid)


async def test_stdio_refuses_an_explicit_host_credential(
    unit_home: Path, config: DaemonConfig
) -> None:
    spawn_log = unit_home / "spawns.log"
    spec = fixture_entry(fixture_spawn_log=spawn_log, openai_api_key=1)
    write_servers(unit_home, {"fs": spec})

    with pytest.raises(ValueError, match=r"reserved environment names.*OPENAI_API_KEY"):
        await daemon_mod.connect_server("fs", config, {})
    assert not spawn_log.exists()


# meiva:note
# The two budgets this test hands the same blackholed connect, the least difference in spent time
# they must show, and the guard that only catches a hang. Both budgets are this test's own input
# (the daemon's default lives in `DaemonConfig.connect_timeout_seconds`).
_BUDGET_S = 0.5
# meiva:note
# Only ends a connect that ignores its budget.
_HANG_GUARD_S = 15.0


async def test_a_server_that_never_handshakes_times_out_and_leaves_no_child(
    unit_home: Path, config: DaemonConfig
) -> None:
    marker = "handshake-never-completes-marker"
    write_servers(
        unit_home,
        {"mute": {"command": sys.executable, "args": [str(IDLE_PROCESS), marker]}},
    )

    async with asyncio.timeout(_HANG_GUARD_S) as guard:
        with pytest.raises(TimeoutError):
            await daemon_mod.connect_server(
                "mute", replace(config, connect_timeout_seconds=_BUDGET_S), {}
            )
    assert not guard.expired(), "the connect ignored its budget"
    await _assert_no_child_carries(marker)


# meiva:note
# No process that carries this marker may outlive the failed connect that spawned it.
async def _assert_no_child_carries(marker: str) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not any(
            marker in " ".join(p.info["cmdline"] or []) for p in psutil.process_iter(["cmdline"])
        ):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the half-started child outlived the failed connect")


async def test_a_url_server_connects_over_http(unit_home: Path, config: DaemonConfig) -> None:
    async with http_mcp_server() as remote:
        write_servers(unit_home, {"remote": {"url": remote.url}})
        session, stack = await daemon_mod.connect_server("remote", config, {})
        tools = await session.list_tools()
        reply = await session.call_tool("echo", {"text": "over http"})
        await stack.aclose()
    assert [tool.name for tool in tools.tools] == ["echo"]
    block = reply.content[0]
    assert isinstance(block, TextContent) and block.text == "over http"


async def test_static_headers_ride_on_every_http_request(
    unit_home: Path, config: DaemonConfig
) -> None:
    async with http_mcp_server() as remote:
        write_servers(
            unit_home,
            {"remote": {"url": remote.url, "headers": {"Authorization": "Bearer k"}}},
        )
        _, stack = await daemon_mod.connect_server("remote", config, {})
        await stack.aclose()
    assert remote.seen_headers
    assert all(headers.get("authorization") == "Bearer k" for headers in remote.seen_headers)


# meiva:note
# A server later in the same process still streams after an earlier one shut down. sse_starlette
# keeps one process-global shutdown flag and ends an SSE response as soon as it is set, so a server
# that lets uvicorn keep the process's SIGTERM handler hands that flag the previous server's
# shutdown — the flake, where a connect under load got `MCPError(-32000, ...)`. The pause
# is one watcher poll (0.5 s): it gives the shutdown the same window a loaded runner gives it.
# meiva:link mmhr/entrypoints/tests/mcp_server/http_server.py
async def test_a_later_server_streams_after_an_earlier_one_in_this_process_shut_down(
    unit_home: Path, config: DaemonConfig
) -> None:
    async with http_mcp_server() as first:
        write_servers(unit_home, {"remote": {"url": first.url}})
        _, stack = await daemon_mod.connect_server("remote", config, {})
        await stack.aclose()
    await asyncio.sleep(0.6)
    async with http_mcp_server() as second:
        write_servers(unit_home, {"remote": {"url": second.url}})
        session, stack = await daemon_mod.connect_server("remote", config, {})
        tools = await session.list_tools()
        await stack.aclose()
    assert [tool.name for tool in tools.tools] == ["echo"]


# meiva:note
# Start `oauth_connect_child.py` connecting to the server `server` of the home, which is where the
# child reads the server entries and tokens from. `timeout_seconds=None` leaves the connect timeout
# as the configuration names it: the tests that expect a connection pass no bound of their own.
# meiva:link mmhr/entrypoints/mcp_server.py
async def _start_connect_child(
    home: Path,
    server: str,
    timeout_seconds: float | None = None,
    config_home: Path | None = None,
) -> asyncio.subprocess.Process:
    env = {key: value for key, value in os.environ.items() if not key.startswith("MEIVA_")}
    env["MEIVA_HOME"] = str(home)
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-X",
        "utf8",
        str(OAUTH_CHILD),
        str(REPO_ROOT),
        server,
        "-" if timeout_seconds is None else str(timeout_seconds),
        *([] if config_home is None else [str(config_home)]),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


# meiva:note
# What the connect child printed once it finished.
async def _connect_outcome(child: asyncio.subprocess.Process) -> dict[str, object]:
    stdout, stderr = await child.communicate()
    assert child.returncode == 0, stderr.decode()[-700:]
    parsed = object_of(json.loads, stdout.decode().strip().splitlines()[-1])
    assert is_object_dict(parsed)
    return parsed


# meiva:note
# An `oauth` URL entry takes its credentials from the OAuth provider, not from static headers: with
# a token already stored for the server (no authorization flow, no browser) every request to the
# real HTTP server carries it, and the per-server flow lock is created for the connect.
async def test_an_oauth_url_server_connects_with_the_token_stored_for_it(unit_home: Path) -> None:
    await FileTokenStorage("remote", home=unit_home).set_tokens(
        OAuthToken(access_token="at-stored", token_type="Bearer", expires_in=3600)  # noqa: S106
    )
    async with http_mcp_server() as remote:
        write_servers(unit_home, {"remote": {"url": remote.url, "oauth": True}})
        outcome = await _connect_outcome(await _start_connect_child(unit_home, "remote"))
    assert outcome == {"outcome": "connected", "tools": ["echo"], "locks": ["remote"]}
    assert remote.seen_headers
    assert all(
        headers.get("authorization") == "Bearer at-stored" for headers in remote.seen_headers
    )


# meiva:note
# The token file is read from the home the daemon configuration names, not from the environment's
# home: the two differ here, and the token exists only under the configuration's home, so a
# connect that reads the environment's home would start the authorization flow and fail.
async def test_an_oauth_connect_reads_the_token_of_the_configurations_home(
    unit_home: Path, tmp_path: Path
) -> None:
    config_home = tmp_path / "config-home"
    await FileTokenStorage("remote", home=config_home).set_tokens(
        OAuthToken(access_token="at-config", token_type="Bearer", expires_in=3600)  # noqa: S106
    )
    async with http_mcp_server() as remote:
        write_servers(config_home, {"remote": {"url": remote.url, "oauth": True}})
        outcome = await _connect_outcome(
            await _start_connect_child(unit_home, "remote", None, config_home)
        )
    assert outcome == {"outcome": "connected", "tools": ["echo"], "locks": ["remote"]}
    assert remote.seen_headers
    assert all(
        headers.get("authorization") == "Bearer at-config" for headers in remote.seen_headers
    )


# meiva:note
# An OAuth connect may take as long as a user needs to click through a browser, so the generic
# connect timeout does not bound it. Both entries point at a listener that accepts and never
# answers: the plain entry gives up at the 0.5 s limit, while the OAuth entry is still waiting well
# after it.
async def test_an_oauth_connect_is_not_bounded_by_the_connect_timeout(unit_home: Path) -> None:
    async def never_answers(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        writer.close()

    listener = await asyncio.start_server(never_answers, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{listener.sockets[0].getsockname()[1]}/mcp"
    write_servers(unit_home, {"plain": {"url": url}, "authorized": {"url": url, "oauth": True}})
    await FileTokenStorage("authorized", home=unit_home).set_tokens(
        OAuthToken(access_token="at-stored", token_type="Bearer", expires_in=3600)  # noqa: S106
    )
    authorized = await _start_connect_child(unit_home, "authorized", 0.5)
    try:
        plain = await _connect_outcome(await _start_connect_child(unit_home, "plain", 0.5))
        await asyncio.sleep(2.0)
        still_waiting = authorized.returncode is None
    finally:
        if authorized.returncode is None:
            authorized.kill()
        await authorized.wait()
        listener.close()
        await listener.wait_closed()
    assert plain["outcome"] == "failed"
    assert still_waiting


# meiva:note
# A dead endpoint raises (no retry here) and leaves no HTTP client behind.
async def test_a_dead_endpoint_fails_fast(unit_home: Path, config: DaemonConfig) -> None:
    port = port_lease.lease_ports(1, rng=random.SystemRandom())[0]
    write_servers(unit_home, {"remote": {"url": f"http://127.0.0.1:{port}/mcp"}})
    with pytest.raises(ExceptionGroup) as error:
        await daemon_mod.connect_server("remote", replace(config, connect_timeout_seconds=5.0), {})
    assert [type(e).__name__ for e in error.value.exceptions] == ["ConnectError"]


# meiva:note
# Serve a line-protocol service on `path` that answers every request with an empty ok result after `delay_s`, recording what it received.
async def line_service(
    path: Path, received: list[dict[str, object]], *, delay_s: float = 0.0
) -> asyncio.AbstractServer:
    path.parent.mkdir(parents=True, exist_ok=True)

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while line := await reader.readline():
                request = object_of(json.loads, line)
                assert is_object_dict(request)
                received.append(request)
                await asyncio.sleep(delay_s)
                result: object = (
                    [] if request["method"] == "list_tools" else {"content": [], "isError": False}
                )
                writer.write(
                    (
                        json.dumps({"id": request["id"], "ok": True, "result": result}) + "\n"
                    ).encode()
                )
                await writer.drain()
        finally:
            writer.close()

    return await asyncio.start_unix_server(serve, path=str(path))


# meiva:note
# A `"shared": "browser"` server needs no stdio child: connect_server dials the service.
async def test_a_browser_server_is_dialed_directly(unit_home: Path, short_dir: Path) -> None:
    config = daemon_config(short_dir)
    write_servers(unit_home, {"chrome": {"command": "must-not-run", "shared": "browser"}})
    received: list[dict[str, object]] = []
    server = await line_service(chrome_mcp_socket(short_dir, CDP_PORT), received)
    try:
        session, stack = await daemon_mod.connect_server("chrome", config, {})
        assert isinstance(session, browser_mod.BrowserLineSession)
        assert (await session.list_tools()).tools == []
        await stack.aclose()
    finally:
        server.close()
        await server.wait_closed()
    assert [request["method"] for request in received] == ["list_tools"]


# meiva:note
# Two connections calling the browser server concurrently both succeed.
#
# Regression for the id-desync bug (browser-mcp daemon response id N != request N+2, permanently):
# the browser session used to live in the daemon-wide buckets, so concurrent connections multiplexed
# on ONE socket with ONE shared id counter and corrupted each other's response stream. Each
# connection must dial its own socket.
async def test_browser_connections_each_keep_their_own_socket(
    unit_home: Path, short_dir: Path
) -> None:
    daemon = daemon_mod.DaemonWide(config=daemon_config(short_dir))
    write_servers(unit_home, {"chrome": {"command": "must-not-run", "shared": "browser"}})
    received: list[dict[str, object]] = []
    server = await line_service(chrome_mcp_socket(short_dir, CDP_PORT), received, delay_s=0.05)

    async def one_connection() -> dict[str, object]:
        async with served_connection(daemon) as peer:
            return await ask(
                peer, "call_tool", "chrome", tool="navigate", args={"url": "https://x"}
            )

    try:
        first, second = await asyncio.gather(one_connection(), one_connection())
    finally:
        server.close()
        await server.wait_closed()
    assert first["ok"] is True and second["ok"] is True
    # meiva:note
    # per-connection sockets, none shared
    assert daemon.shared.sessions == {}


# meiva:note
# The agent id of the client's request is stamped onto the computer session before every call_tool,
# so the computer daemon can gate and audit per agent (the line payload carries it).
async def test_the_computer_service_hears_which_agent_called(
    unit_home: Path, short_dir: Path
) -> None:
    daemon = daemon_mod.DaemonWide(config=daemon_config(short_dir))
    write_servers(unit_home, {"computer_use": {"command": "x", "shared": "computer_use"}})
    received: list[dict[str, object]] = []
    server = await line_service(Path(computer_mcp_socket(short_dir)), received)
    try:
        async with served_connection(daemon) as peer:
            peer.send(
                {
                    "id": 1,
                    "method": "call_tool",
                    "params": {"server": "computer_use", "tool": "click", "args": {"x": 1}},
                    "agent_id": str(agent_uuid(42)),
                }
            )
            response = await peer.receive(timeout=30)
    finally:
        server.close()
        await server.wait_closed()
    assert response["ok"] is True
    assert [(r["tool"], r["agent_id"]) for r in received] == [("click", str(agent_uuid(42)))]


# meiva:note
# A client that sent no agent id (the service then keys page affinity per connection) carries none
# on the wire.
async def test_a_request_without_an_agent_id_reaches_the_browser_service_without_one(
    unit_home: Path, short_dir: Path
) -> None:
    daemon = daemon_mod.DaemonWide(config=daemon_config(short_dir))
    write_servers(unit_home, {"chrome": {"command": "x", "shared": "browser"}})
    received: list[dict[str, object]] = []
    server = await line_service(chrome_mcp_socket(short_dir, CDP_PORT), received)
    try:
        async with served_connection(daemon) as peer:
            await ask(peer, "call_tool", "chrome", tool="navigate")
    finally:
        server.close()
        await server.wait_closed()
    assert "agent_id" not in received[0]
