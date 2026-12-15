import asyncio
import json
import os
import stat
import sys
from collections.abc import AsyncIterator, Callable
from functools import partial
from pathlib import Path
from typing import BinaryIO

import httpx
from pydantic import JsonValue, TypeAdapter

from base.cluster.authority.peer_contract.tests.signing import AGENT, KEYS
from gateway.http.tests.node_fixture import (
    GATEWAY_TOKEN,
    configure_node,
    get_when,
    operator_key,
    serve_fixture,
)
from gateway.http.tests.node_operator_fixture import operator_grant

_VALUES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_BROWSER_ORIGIN = "http://127.0.0.1:3000"


def _configure_consolidated_host(home: Path, control_port: int, peer_port: int) -> Path:
    config_path = configure_node(home, control_port, legacy_aliases=True)
    keyfile = home / "node-key"
    _ = keyfile.write_text(KEYS["mini"].private_bytes_raw().hex(), encoding="ascii")
    keyfile.chmod(0o600)
    data = _VALUES.validate_json(config_path.read_bytes())
    data["peer"] = {
        "host": "127.0.0.1",
        "port": peer_port,
        "node_key_file": str(keyfile),
        "endpoints": {},
    }
    data["operator_peer_grants"] = [operator_grant("mini", ["timeline", "send", "cancel"])]
    _ = config_path.write_text(json.dumps(data), encoding="utf-8")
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
        sys.executable,
        "-m",
        "services.agent_runner.agent_host",
        "--home",
        str(home),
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
        "--browser-token-file",
        "gateway-token",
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
    async with client.stream(
        "GET",
        f"http://127.0.0.1:{browser_port}/api/node/agents/{AGENT}/stream?generation=0",
        timeout=10.0,
    ) as stream:
        assert stream.status_code == 200
        lines = stream.aiter_lines()
        assert await _next_event(lines, "reset") == "reset"
        send = await client.post(
            f"http://127.0.0.1:{browser_port}/api/node/agents/{AGENT}/inbox?generation=0",
            headers={"Origin": _BROWSER_ORIGIN},
            json={"operation_key": operator_key("consolidated-sse"), "content": "hello"},
        )
        assert send.status_code == 200
        assert await _next_event(lines, "timeline_head") == "timeline_head"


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
                f"http://127.0.0.1:{browser_port}/api/node/auth/check",
                lambda r: r.status_code == 200,
            )
            login = await client.post(
                f"http://127.0.0.1:{browser_port}/api/node/auth/login",
                headers={
                    "Origin": _BROWSER_ORIGIN,
                    "Authorization": f"Bearer {GATEWAY_TOKEN}",
                },
            )
            assert login.status_code == 200
            assert stat.S_IMODE(session_db.stat().st_mode) == 0o600
            roster = await client.get(f"http://127.0.0.1:{browser_port}/api/node/chat/live/agents")
            assert roster.status_code == 200
            agents = _VALUES.validate_json(roster.content)["agents"]
            assert isinstance(agents, list)
            assert any(isinstance(row, dict) and row.get("agent") == str(AGENT) for row in agents)
            await _verify_sse_stream(client, browser_port)

        async with serve_fixture(home, "agent-host-2.log", start):
            check = await get_when(
                client,
                f"http://127.0.0.1:{browser_port}/api/node/auth/check",
                lambda r: r.status_code == 200,
            )
            assert check.json() == {"authenticated": True}
            roster_after = await client.get(
                f"http://127.0.0.1:{browser_port}/api/node/chat/live/agents",
            )
            assert roster_after.status_code == 200
