"""Only a claimed session on this host can control its desktop tools."""

import tempfile
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from pydantic import TypeAdapter

from base.host.env.port_table import FIXED_PORTS
from base.paths import chrome_mcp_socket, computer_mcp_socket, ensure_mcp_socket_parent
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.tests.desktop_daemon import (
    IMAGE,
    fake_desktop_daemon,
)
from meiva_meta_harness.browser_http.contracts.routes import AUTH_LOGIN
from meiva_meta_harness.desktop.computer.execute import TOOLS, mcp_result

_OBJ = TypeAdapter(dict[str, object])
_LISTING = {"jsonrpc": "2.0", "id": 4, "method": "tools/list"}


def short_desktop_sockets(request: pytest.FixtureRequest) -> tuple[Path, Path]:
    """Socket paths short enough for a Unix socket on macOS."""
    short = tempfile.TemporaryDirectory(dir="/tmp")
    request.addfinalizer(short.cleanup)
    home = Path(short.name).resolve()
    chrome = chrome_mcp_socket(home, FIXED_PORTS["browser"])
    computer = computer_mcp_socket(home)
    for path in (chrome, computer):
        _ = ensure_mcp_socket_parent(path)
    return chrome, computer


def _call(name: str, arguments: Mapping[str, object]) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": 5,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


async def assert_desktop_access(
    app: FastAPI,
    local: httpx.AsyncClient,
    *,
    public_origin: str,
    bearer: dict[str, str],
    local_bearer: dict[str, str],
    caller: UUID,
    revoked: UUID,
    chrome_socket: Path,
    computer_socket: Path,
    browser: bool,
    computer: bool,
) -> None:
    snapshot = mcp_result({"width": 480, "height": 640})
    async with (
        fake_desktop_daemon(chrome_socket) as chrome_seen,
        fake_desktop_daemon(computer_socket, tools=TOOLS, result=snapshot) as computer_seen,
        httpx.AsyncClient(base_url=public_origin, transport=httpx.ASGITransport(app=app)) as public,
    ):
        login = await public.post(
            AUTH_LOGIN,
            headers={**bearer, "Origin": public_origin, "X-Meiva-Browser-Origin": public_origin},
        )
        assert login.status_code == 200 and public.cookies, login.text
        listed = await local.post("/mcp/local", headers=local_bearer, json=_LISTING)
        assert "claim_identity" in listed.text
        assert ("chrome_take_screenshot" in listed.text) == browser
        assert ("computer_snapshot" in listed.text) == computer
        for enabled, name, seen, args, result in (
            (
                browser,
                "chrome_take_screenshot",
                chrome_seen,
                {"format": "png"},
                {"content": [IMAGE], "isError": False},
            ),
            (
                computer,
                "computer_snapshot",
                computer_seen,
                {"host": "peer", "include_ocr": True},
                snapshot,
            ),
        ):
            call = _call(name, {"caller": str(caller), **args})
            await _assert_local_only(local, public, bearer, local_bearer, name, call)
            for invalid in ({}, {"caller": str(revoked)}):
                denied = await local.post(
                    "/mcp/local", headers=local_bearer, json=_call(name, invalid)
                )
                assert _OBJ.validate_python(denied.json()["result"])["isError"] is True
            mismatch = await local.post(
                "/mcp/local",
                headers={**local_bearer, "X-Meiva-Agent-UUID": str(revoked)},
                json=call,
            )
            assert _OBJ.validate_python(mismatch.json()["result"])["isError"] is True
            reply = await local.post("/mcp/local", headers=local_bearer, json=call)
            if not enabled:
                assert "Unknown tool" in reply.text and not seen
                continue
            assert _OBJ.validate_python(reply.json()["result"]) == result
            listing, action = seen
            assert listing["method"] == "list_tools"
            assert (action["tool"], action["agent_id"], action["args"]) == (
                name.split("_", 1)[1],
                str(caller),
                args,
            )


async def _assert_local_only(
    local: httpx.AsyncClient,
    public: httpx.AsyncClient,
    bearer: dict[str, str],
    local_bearer: dict[str, str],
    name: str,
    call: dict[str, object],
) -> None:
    for client in (local, public):
        hello = await client.post("/mcp", headers=bearer, json={**_LISTING, "method": "initialize"})
        instructions = str(_OBJ.validate_python(hello.json()["result"])["instructions"])
        assert "chrome_*" not in instructions and "computer_*" not in instructions
        cloud = await client.post("/mcp", headers=bearer, json=_LISTING)
        assert "list_agents" in cloud.text
        assert "chrome_" not in cloud.text and "computer_" not in cloud.text
        called = await client.post("/mcp", headers=bearer, json=call)
        assert "Unknown tool" in called.text
    for body in (_LISTING, call):
        refused = await public.post("/mcp/local", headers=local_bearer, json=body)
        assert refused.status_code != 200 and name not in refused.text
