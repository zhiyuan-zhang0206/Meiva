"""Who the Host's listener gives the shared Chrome to."""

import tempfile
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from base.host.env.port_table import FIXED_PORTS
from base.paths import chrome_mcp_socket, ensure_mcp_socket_parent
from meiva_meta_harness.browser_http.contracts.routes import AUTH_LOGIN


def short_chrome_home(request: pytest.FixtureRequest) -> tuple[Path, Path]:
    """A home and the daemon socket in it, short enough for a Unix socket path."""
    short = tempfile.TemporaryDirectory(dir="/tmp")
    request.addfinalizer(short.cleanup)
    home = Path(short.name).resolve()
    socket = chrome_mcp_socket(home, FIXED_PORTS["browser"])
    _ = ensure_mcp_socket_parent(socket)
    return home, socket


async def assert_chrome_is_this_computer_only(
    app: FastAPI,
    local: httpx.AsyncClient,
    *,
    public_origin: str,
    bearer: dict[str, str],
    local_bearer: dict[str, str],
    caller: UUID,
) -> None:
    """The shared Chrome is signed in as the user: no one from elsewhere may see or use it."""
    listing: dict[str, object] = {"jsonrpc": "2.0", "id": 4, "method": "tools/list"}
    call: dict[str, object] = {
        "jsonrpc": "2.0",
        "id": 5,
        "method": "tools/call",
        "params": {"name": "chrome_take_screenshot", "arguments": {"caller": str(caller)}},
    }
    listed = await local.post("/mcp/local", headers=local_bearer, json=listing)
    assert "chrome_take_screenshot" in listed.text
    async with httpx.AsyncClient(
        base_url=public_origin, transport=httpx.ASGITransport(app=app)
    ) as public:
        login = await public.post(
            AUTH_LOGIN,
            headers={**bearer, "Origin": public_origin, "X-Meiva-Browser-Origin": public_origin},
        )
        assert login.status_code == 200 and public.cookies, login.text
        for client in (local, public):
            listed = await client.post("/mcp", headers=bearer, json=listing)
            assert "list_agents" in listed.text and "chrome_" not in listed.text
            called = await client.post("/mcp", headers=bearer, json=call)
            assert "Unknown tool" in called.text
        for body in (listing, call):
            refused = await public.post("/mcp/local", headers=local_bearer, json=body)
            assert refused.status_code != 200 and "chrome_" not in refused.text
