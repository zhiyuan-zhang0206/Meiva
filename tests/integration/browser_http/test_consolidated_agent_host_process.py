import asyncio
import os
import signal
import stat
from collections.abc import AsyncIterator, Callable
from functools import partial
from pathlib import Path
from typing import BinaryIO

import httpx
import psutil
import pytest
from pydantic import JsonValue, TypeAdapter

from base.native_process.stop_timing import STOP_UNIT_GRACE_S
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_stop import (
    HARNESS_KILL_S,
    HOST_EXIT_S,
)
from meiva_meta_harness.deploy_tools.composition.tests.watched_host import SLOW_OPENS, watched_host
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    LIVE_LIST,
    configure_node,
    get_when,
    read_agent_list,
    save_node_config,
    serve_fixture,
    start_host,
    user_key,
)

_VALUES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_BROWSER_ORIGIN = "http://127.0.0.1:3000"
_AGENT_ROUTE = f"/api/agents/{AGENT}"


def _configure_consolidated_host(home: Path, control_port: int, peer_port: int) -> Path:
    config_path = configure_node(home, control_port, numbered=True)
    data = _VALUES.validate_json(config_path.read_bytes())
    data["peer"] = {
        "host": "127.0.0.1",
        "port": peer_port,
        "endpoints": {},
    }
    save_node_config(home, config_path, data)
    return config_path


async def _start_consolidated_agent_host(
    home: Path,
    config: Path,
    browser_port: int,
    session_db: Path,
    env: dict[str, str],
    log: BinaryIO,
) -> asyncio.subprocess.Process:
    child_env = dict(env)
    if pythonpath := os.environ.get("PYTHONPATH"):
        child_env["PYTHONPATH"] = pythonpath
    return await asyncio.create_subprocess_exec(
        *watched_host(home),
        "--config",
        str(config),
        "--browser-host",
        "127.0.0.1",
        "--browser-port",
        str(browser_port),
        "--browser-origin",
        _BROWSER_ORIGIN,
        "--browser-session-db",
        str(session_db),
        stdout=log,
        stderr=log,
        env=child_env,
    )


def _browser_headers(*, with_origin: bool = False) -> dict[str, str]:
    headers = {"X-Meiva-Browser-Origin": _BROWSER_ORIGIN, "Sec-Fetch-Site": "same-origin"}
    if with_origin:
        headers["Origin"] = _BROWSER_ORIGIN
    return headers


async def _next_event(lines: AsyncIterator[str], target: str) -> str:
    async for line in lines:
        if line.startswith("event: "):
            event = line.removeprefix("event: ")
            if event == target:
                return event
    raise AssertionError(f"Expected SSE event {target!r}")


async def _verify_sse_stream(client: httpx.AsyncClient, browser_port: int) -> None:
    url = f"http://127.0.0.1:{browser_port}/api/agents/{AGENT}"
    assert (await client.get(f"{url}/stream?cursor=0")).status_code == 400
    assert (await client.get(f"{url}/stream", headers={"Last-Event-ID": "bad"})).status_code == 400
    async with client.stream("GET", f"{url}/stream?after_rev=0", timeout=10.0) as stream:
        assert stream.status_code == 200
        lines = stream.aiter_lines()
        send = await client.post(
            f"{url}/view",
            headers={"Origin": _BROWSER_ORIGIN},
            json={"action": "mark_chat_unread"},
        )
        assert send.status_code == 200
        posted = await client.post(
            f"{url}/inbox",
            headers={"Origin": _BROWSER_ORIGIN},
            json={
                "operation_key": "node-send-v2:11111111-1111-4111-8111-111111111111",
                "content": "sse check",
            },
        )
        assert posted.status_code == 200
        assert await _next_event(lines, "item_upsert") == "item_upsert"


async def test_single_process_agent_host_serves_browser_http_sse_and_persists_sessions(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve() / "mini"
    home.mkdir()
    control_port, peer_port, browser_port = (unused_tcp_port_factory() for _ in range(3))
    config = _configure_consolidated_host(home, control_port, peer_port)
    session_db = home / "state" / "node-browser-sessions.sqlite3"
    start = partial(_start_consolidated_agent_host, home, config, browser_port, session_db)

    async with httpx.AsyncClient(headers=_browser_headers(), trust_env=False) as client:
        async with serve_fixture(home, "agent-host-1.log", start):
            health = await get_when(
                client,
                f"http://127.0.0.1:{control_port}/healthz",
                lambda r: r.status_code == 200,
            )
            assert health.status_code == 200
            _ = await get_when(
                client,
                f"http://127.0.0.1:{browser_port}/api/auth/check",
                lambda r: r.status_code == 200,
            )
            login = await client.post(
                f"http://127.0.0.1:{browser_port}/api/auth/login",
                headers={
                    "Origin": _BROWSER_ORIGIN,
                    "Authorization": f"Bearer {HOST_TOKEN}",
                },
            )
            assert login.status_code == 200
            assert stat.S_IMODE(session_db.stat().st_mode) == 0o600
            roster = await read_agent_list(client, f"http://127.0.0.1:{browser_port}{LIVE_LIST}")
            assert roster.status_code == 200
            agents = _VALUES.validate_json(roster.content)["agents"]
            assert isinstance(agents, list)
            assert any(isinstance(row, dict) and row.get("agent") == str(AGENT) for row in agents)
            await _verify_sse_stream(client, browser_port)

        async with serve_fixture(home, "agent-host-2.log", start):
            check = await get_when(
                client,
                f"http://127.0.0.1:{browser_port}/api/auth/check",
                lambda r: r.status_code == 200,
            )
            assert check.json() == {"authenticated": True}
            roster_after = await read_agent_list(
                client, f"http://127.0.0.1:{browser_port}{LIVE_LIST}"
            )
            assert roster_after.status_code == 200


@pytest.mark.parametrize("stuck", [False, True])
async def test_a_host_ends_before_launchd_would_kill_it(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int], stuck: bool
) -> None:
    """It is told to stop during a turn. When `stuck`, a database open that does not return holds the
    commit gate of the Host, so its lanes can neither end the turn nor their sessions."""
    home = tmp_path.resolve()
    port, browser_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, port)

    async def start(env: dict[str, str], log: BinaryIO) -> asyncio.subprocess.Process:
        return await start_host(home, config, env, log, browser_port=browser_port)

    async with (
        serve_fixture(home, "host.log", start) as host,
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{browser_port}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
            timeout=30,
        ) as client,
    ):
        _ = await get_when(
            client, f"{_AGENT_ROUTE}/timeline", lambda reply: reply.status_code == 200
        )
        prompt = "fixture interruptible wait"
        body = {"operation_key": user_key("wait"), "content": prompt}
        sent = await client.post(f"{_AGENT_ROUTE}/inbox", json=body)
        assert sent.is_success, sent.text
        _ = await get_when(
            client, f"{_AGENT_ROUTE}/timeline", lambda reply: '"run_status":"running"' in reply.text
        )
        [cli] = [
            child
            for child in psutil.Process(host.pid).children(recursive=True)
            if "claude_fixture.py" in " ".join(child.cmdline())
        ]
        if stuck:
            _ = (home / SLOW_OPENS).write_text("600", encoding="utf-8")
        clock = asyncio.get_running_loop().time
        began = clock()
        host.send_signal(signal.SIGTERM)
        async with asyncio.timeout(STOP_UNIT_GRACE_S):
            while cli.is_running() and cli.status() != psutil.STATUS_ZOMBIE:
                await asyncio.sleep(0.05)
            killed = clock() - began
            code = await host.wait()
        took = clock() - began
    log = (home / "logs" / "host.jsonl").read_text(encoding="utf-8")
    assert ("The Host still had work" in log) is stuck
    assert code == stuck
    if stuck:
        assert HARNESS_KILL_S <= killed < HOST_EXIT_S <= took
    else:
        assert took < HARNESS_KILL_S
