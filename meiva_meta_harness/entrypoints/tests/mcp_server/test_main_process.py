from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import psutil

from base.clock import SYSTEM_TIMERS
from meiva.mcps.clients import McpClients
from meiva.mcps.guards import socket_is_live
from meiva.mcps.tests.line_streams import leftover_socket
from meiva.mcps.tests.line_streams import short_dir as short_dir
from meiva_meta_harness.entrypoints.tests.mcp_server.daemon_support import (
    fixture_entry,
    started_pids,
    write_servers,
)

# meiva:note
# The daemon as it runs in production: `python -m meiva_meta_harness.entrypoints.mcp_server` in a process of its own, with a home of its own. It runs from a scratch working directory, so the stale-daemon reaper (which matches the project root or the home) never touches another test's daemon.


def daemon_command(*args: str) -> list[str]:
    return [sys.executable, "-m", "meiva_meta_harness.entrypoints.mcp_server", *args]


def daemon_env(home: Path) -> dict[str, str]:
    return {
        **os.environ,
        "MEIVA_HOME": str(home),
        "MEIVA_NODE_HOME": str(home.with_name("host")),
        "MEIVA_TEST_UNLISTED": "ambient-only",
        "HTTPS_PROXY": "http://proxy.invalid:8443",
    }


# meiva:note
# Start the daemon process; its stderr goes to `<cwd>/daemon.err`. It is killed if the test leaves it running.
@contextmanager
def running_daemon(home: Path, cwd: Path, *args: str) -> Generator[subprocess.Popen[bytes]]:
    with (cwd / "daemon.err").open("wb") as err:
        proc = subprocess.Popen(  # noqa: S603
            daemon_command(*args), env=daemon_env(home), cwd=cwd, stderr=err
        )
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()


def wait_until_live(socket_path: str, proc: subprocess.Popen[bytes], timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        assert proc.poll() is None, "the daemon exited during startup"
        if socket_is_live(socket_path, timeout_seconds=0.5):
            return
        time.sleep(0.1)
    raise AssertionError(f"nothing answered a ping on {socket_path}")


# meiva:note
# No argument binds the per-machine shared socket under the home; SIGTERM is the graceful exit: the
# server closes, the shared children are released and the socket file is removed.
def test_the_daemon_serves_the_shared_socket_and_stops_on_sigterm(short_dir: Path) -> None:
    home = short_dir / "h"
    home.mkdir()
    env_log = home / "child-environment.json"
    write_servers(home, {"fs": fixture_entry(fixture_env_log=env_log)})
    host_home = home.with_name("host")
    host_home.mkdir()
    write_servers(host_home, {"other": fixture_entry()})
    clients = McpClients.for_home(home, 30.0, timers=SYSTEM_TIMERS)
    socket_path = str(clients.socket_path)

    with running_daemon(home, short_dir) as proc:
        wait_until_live(socket_path, proc)
        try:
            tools = clients.list_tools("fs", timeout_seconds=30.0, agent_id=None)
        finally:
            clients.close()
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=15) == 0

    assert [tool["name"] for tool in tools][:2] == ["echo", "pid"]
    assert json.loads(env_log.read_text(encoding="utf-8")) == {
        "HOME": str(Path.home()),
        "MEIVA_HOME": str(home),
        "MEIVA_NODE_HOME": str(home.with_name("host")),
        "HTTPS_PROXY": "http://proxy.invalid:8443",
        "MEIVA_TEST_UNLISTED": None,
    }
    assert not Path(socket_path).exists()


def test_a_launch_with_two_arguments_fails_fast(short_dir: Path) -> None:
    with running_daemon(short_dir / "h", short_dir, "/srv/a.sock", "/srv/b.sock") as proc:
        assert proc.wait(timeout=30) == 1
    assert (
        "Usage: python -m meiva_meta_harness.entrypoints.mcp_server [socket_path]"
        in (short_dir / "daemon.err").read_text()
    )


# meiva:note
# A leftover (dead) socket file does not block startup: only a LIVE one does.
def test_a_launch_over_a_dead_socket_file_takes_it_over(short_dir: Path) -> None:
    path = leftover_socket(short_dir / "stale.sock")
    with running_daemon(short_dir / "h", short_dir, str(path)) as proc:
        wait_until_live(str(path), proc)
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=15) == 0


# meiva:note
# Agents keep their connection open for as long as they live, so a stop must not wait for them to leave: launchd would kill the daemon after its exit timeout and the children would stay behind.
def test_the_daemon_stops_while_an_agent_is_still_connected(short_dir: Path) -> None:
    home = short_dir / "h"
    home.mkdir()
    spawn_log = short_dir / "spawns.log"
    write_servers(home, {"fs": fixture_entry(fixture_spawn_log=spawn_log)})
    clients = McpClients.for_home(home, 30.0, timers=SYSTEM_TIMERS)
    with running_daemon(home, short_dir) as proc:
        wait_until_live(str(clients.socket_path), proc)
        try:
            _ = clients.list_tools("fs", timeout_seconds=30.0, agent_id=None)
            [child] = started_pids(spawn_log)
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=15) == 0
        finally:
            clients.close()
    assert not psutil.pid_exists(child)
    assert not clients.socket_path.exists()


# meiva:note
# A stray launch must not steal the socket from the serving daemon.
async def test_a_launch_over_a_live_socket_refuses_and_leaves_it_alone(short_dir: Path) -> None:
    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while await reader.readline():
            writer.write(b'{"id": 0, "ok": true, "result": "pong"}\n')
            await writer.drain()
        writer.close()

    path = short_dir / "live.sock"
    server = await asyncio.start_unix_server(answer, path=str(path))
    try:
        inode = path.stat().st_ino
        process = await asyncio.create_subprocess_exec(
            *daemon_command(str(path)),
            env=daemon_env(short_dir / "h"),
            cwd=short_dir,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(process.communicate(), 60)
        assert process.returncode == 1
        assert f"already serving {path}" in stderr.decode()
        assert path.stat().st_ino == inode
        assert await asyncio.to_thread(socket_is_live, str(path), timeout_seconds=2.0) is True
    finally:
        server.close()
        await server.wait_closed()
