"""Input a caller can send is answered with the protocol's own error, not with a server error."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI

from meiva_meta_harness.browser_http.external_mcp import McpService, create_local_mcp_router
from meiva_meta_harness.browser_http.external_mcp.protocol import McpTool, McpToolContext

from ._fakes import OBJ, TEST_TOKEN, make_unit_app

_REDIRECT = "https://claude.ai/api/mcp/auth_callback"
_HALF_EMOJI = "\ud83d"
_LONG_NUMBER = b'{"id":' + b"1" * 5000 + b"}"


def _client() -> httpx.AsyncClient:
    app, _now, _backend = make_unit_app()
    return httpx.AsyncClient(
        base_url="https://net.ts.net",
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
    )


async def test_a_number_too_long_to_read_is_a_parse_error() -> None:
    async with _client() as client:
        rpc = await client.post(
            "/mcp", content=_LONG_NUMBER, headers={"Authorization": f"Bearer {TEST_TOKEN}"}
        )
    assert rpc.status_code == 400
    assert OBJ.validate_python(rpc.json()["error"])["code"] == -32700


@pytest.mark.parametrize(
    "body",
    [_LONG_NUMBER, rb'{"grant_type":"refresh_token","refresh_token":"\ud83d"}'],
    ids=["long-number", "half-emoji"],
)
async def test_the_token_endpoint_refuses_json_it_cannot_use(body: bytes) -> None:
    async with _client() as client:
        reply = await client.post(
            "/oauth/token", content=body, headers={"Content-Type": "application/json"}
        )
    assert reply.status_code == 400
    assert reply.json() == {"error": "invalid_request"}


@pytest.mark.parametrize(
    "uri",
    ["https://[bad", "https://\u4f8b.example.test/cb", "https://claude.ai/" + "a" * 2048],
    ids=["malformed", "not-ascii", "too-long"],
)
async def test_registration_refuses_a_redirect_uri_that_can_never_work(uri: str) -> None:
    async with _client() as client:
        reply = await client.post(
            "/oauth/register", json={"client_name": "Fixture", "redirect_uris": [uri]}
        )
    assert reply.status_code in {400, 422}


async def test_a_code_challenge_outside_ascii_never_matches() -> None:
    async with _client() as client:
        registered = await client.post(
            "/oauth/register", json={"client_name": "Fixture", "redirect_uris": [_REDIRECT]}
        )
        grant = {
            "client_id": str(OBJ.validate_python(registered.json())["client_id"]),
            "redirect_uri": _REDIRECT,
        }
        approved = await client.post(
            "/oauth/authorize",
            data={**grant, "code_challenge": "\u00e9" * 43, "gateway_token": TEST_TOKEN},
        )
        code = parse_qs(urlparse(approved.headers["location"]).query)["code"][0]
        reply = await client.post(
            "/oauth/token",
            data={
                **grant,
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": "v" * 43,
            },
        )
    assert reply.status_code == 400
    assert reply.json() == {"error": "invalid_grant"}


async def test_half_an_emoji_in_a_tool_result_does_not_lose_the_result() -> None:
    _app, _now, backend = make_unit_app()

    async def page_text(_args: object, _context: McpToolContext) -> dict[str, object]:
        return {"content": [{"type": "text", "text": f"before {_HALF_EMOJI} after"}]}

    async def admits(_token: str) -> bool:
        return True

    tool = McpTool("page_text", {}, page_text, reply=lambda result: result)
    app = FastAPI()
    app.include_router(create_local_mcp_router(McpService(backend, tools=(tool,)), admits=admits))
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1",
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        headers={"Authorization": "Bearer fixture"},
    ) as client:
        reply = await client.post(
            "/mcp/local",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool.name}},
        )
    assert reply.status_code == 200
    assert reply.json()["result"] == {"content": [{"type": "text", "text": "before ? after"}]}
