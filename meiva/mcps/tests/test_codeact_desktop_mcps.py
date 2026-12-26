from __future__ import annotations

import asyncio
import json
import tempfile
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import cast

from base.host.env.agent_env import (
    AGENT_ID_ENV,
    CHROME_MCP_SOCKET_ENV,
    COMPUTER_MCP_SOCKET_ENV,
    HOST_SDK_SOCKET_ENV,
)
from meiva import mcps
from meiva.support.context.tests.agents import agent_uuid


def _build_reply(req: dict[str, object], tools: list[dict[str, object]]) -> dict[str, object]:
    req_id = req.get("id")
    method = req.get("method")
    if method == "list_tools":
        return {"id": req_id, "ok": True, "result": tools}
    if method == "call_tool":
        tool_name = req.get("tool")
        agent_id = req.get("agent_id")
        return {
            "id": req_id,
            "ok": True,
            "result": {
                "content": [{"type": "text", "text": f"called {tool_name} by agent={agent_id}"}],
                "isError": False,
            },
        }
    return {"id": req_id, "ok": False, "error": f"unknown {method}"}


@contextmanager
def _line_socket_server(
    sock_path: Path,
    *,
    tools: list[dict[str, object]],
    seen: list[dict[str, object]],
) -> Generator[Path]:
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    ready = threading.Event()
    stop_holder: list[asyncio.Event] = []
    loop_holder: list[asyncio.AbstractEventLoop] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while line := await reader.readline():
                req = cast(dict[str, object], json.loads(line))
                seen.append(req)
                resp = _build_reply(req, tools)
                writer.write((json.dumps(resp) + "\n").encode())
                await writer.drain()
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    def runner() -> None:
        loop = asyncio.new_event_loop()
        loop_holder.append(loop)
        asyncio.set_event_loop(loop)
        ev = asyncio.Event()
        stop_holder.append(ev)

        async def serve() -> None:
            server = await asyncio.start_unix_server(handle, path=str(sock_path))
            ready.set()
            await ev.wait()
            server.close()
            await server.wait_closed()

        try:
            loop.run_until_complete(serve())
        finally:
            loop.close()

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    assert ready.wait(timeout=5.0)
    try:
        yield sock_path
    finally:
        if loop_holder and stop_holder:
            _ = loop_holder[0].call_soon_threadsafe(stop_holder[0].set)
        thread.join(timeout=5.0)


def test_codeact_meiva_mcps_chrome_and_computer_use_direct_calls() -> None:
    with tempfile.TemporaryDirectory(prefix="mh-ca-", dir="/tmp") as td:
        run_dir = Path(td) / "run"
        chrome_sock = run_dir / "chrome-mcp.9222.sock"
        computer_sock = run_dir / "computer-mcp.sock"
        chrome_seen: list[dict[str, object]] = []
        computer_seen: list[dict[str, object]] = []
        chrome_tools: list[dict[str, object]] = [
            {
                "name": "list_pages",
                "description": "List Chrome tabs",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ]
        computer_tools: list[dict[str, object]] = [
            {
                "name": "snapshot",
                "description": "Capture screen",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ]

        with (
            _line_socket_server(chrome_sock, tools=chrome_tools, seen=chrome_seen),
            _line_socket_server(computer_sock, tools=computer_tools, seen=computer_seen),
        ):
            env = {
                HOST_SDK_SOCKET_ENV: str(run_dir / "host-sdk.sock"),
                CHROME_MCP_SOCKET_ENV: str(chrome_sock),
                COMPUTER_MCP_SOCKET_ENV: str(computer_sock),
                AGENT_ID_ENV: str(agent_uuid(305)),
            }
            chrome_proxy = mcps.direct_desktop_proxy("chrome", env)
            computer_proxy = mcps.direct_desktop_proxy("computer_use", env)
            assert chrome_proxy is not None
            assert computer_proxy is not None

            assert chrome_proxy.list_pages() == f"called list_pages by agent={agent_uuid(305)}"
            assert computer_proxy.snapshot() == f"called snapshot by agent={agent_uuid(305)}"

            assert any(
                req.get("method") == "call_tool" and req.get("agent_id") == str(agent_uuid(305))
                for req in chrome_seen
            )
            assert any(
                req.get("method") == "call_tool" and req.get("agent_id") == str(agent_uuid(305))
                for req in computer_seen
            )

            discovered_env = {
                HOST_SDK_SOCKET_ENV: str(run_dir / "host-sdk.sock"),
                AGENT_ID_ENV: str(agent_uuid(306)),
            }
            discovered_chrome = mcps.direct_desktop_proxy("chrome", discovered_env)
            discovered_comp = mcps.direct_desktop_proxy("computer_use", discovered_env)
            assert discovered_chrome is not None
            assert discovered_comp is not None
            assert discovered_chrome.list_pages() == f"called list_pages by agent={agent_uuid(306)}"
            assert discovered_comp.snapshot() == f"called snapshot by agent={agent_uuid(306)}"


def _assert_optional_host_kwarg(fn: Callable[..., object], seen: list[dict[str, object]]) -> None:
    import inspect

    from base.host.boundary.untyped import object_of

    sig = inspect.signature(fn)
    assert "host" in sig.parameters
    assert sig.parameters["host"].kind is inspect.Parameter.KEYWORD_ONLY
    assert object_of(getattr, sig.parameters["host"], "default") is None
    assert any(req.get("method") == "call_tool" for req in seen)


def test_codeact_desktop_mcps_expose_and_forward_optional_host_parameter() -> None:
    with tempfile.TemporaryDirectory(prefix="mh-host-", dir="/tmp") as td:
        run_dir = Path(td) / "run"
        chrome_sock = run_dir / "chrome-mcp.9222.sock"
        computer_sock = run_dir / "computer-mcp.sock"
        chrome_seen: list[dict[str, object]] = []
        computer_seen: list[dict[str, object]] = []
        host_prop = {
            "type": "string",
            "description": "Optional target machine name in the Meiva fleet.",
        }
        chrome_tools: list[dict[str, object]] = [
            {
                "name": "list_pages",
                "description": "List Chrome tabs",
                "inputSchema": {"type": "object", "properties": {"host": host_prop}},
            }
        ]
        computer_tools: list[dict[str, object]] = [
            {
                "name": "click",
                "description": "Click screen coordinates",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "x": {"type": "number"},
                        "y": {"type": "number"},
                        "host": host_prop,
                    },
                    "required": ["x", "y"],
                },
            }
        ]

        with (
            _line_socket_server(chrome_sock, tools=chrome_tools, seen=chrome_seen),
            _line_socket_server(computer_sock, tools=computer_tools, seen=computer_seen),
        ):
            env = {
                HOST_SDK_SOCKET_ENV: str(run_dir / "host-sdk.sock"),
                CHROME_MCP_SOCKET_ENV: str(chrome_sock),
                COMPUTER_MCP_SOCKET_ENV: str(computer_sock),
                AGENT_ID_ENV: str(agent_uuid(307)),
            }
            chrome_proxy = mcps.direct_desktop_proxy("chrome", env)
            computer_proxy = mcps.direct_desktop_proxy("computer_use", env)
            assert chrome_proxy is not None
            assert computer_proxy is not None

            assert (
                chrome_proxy.list_pages(host="host-b")
                == f"called list_pages by agent={agent_uuid(307)}"
            )
            assert (
                computer_proxy.click(x=10, y=20, host="host-b")
                == f"called click by agent={agent_uuid(307)}"
            )
            _assert_optional_host_kwarg(chrome_proxy.list_pages, chrome_seen)
            _assert_optional_host_kwarg(computer_proxy.click, computer_seen)

            chrome_calls = [req for req in chrome_seen if req.get("method") == "call_tool"]
            comp_calls = [req for req in computer_seen if req.get("method") == "call_tool"]
            assert chrome_calls[-1]["args"] == {"host": "host-b"}
            assert comp_calls[-1]["args"] == {"x": 10, "y": 20, "host": "host-b"}
