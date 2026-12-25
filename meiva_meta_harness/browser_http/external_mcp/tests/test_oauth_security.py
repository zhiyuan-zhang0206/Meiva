"""OAuth PKCE, code/token lifecycle, redirect validation, and JSON-RPC security boundaries."""

from __future__ import annotations

import base64
import hashlib
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI

from meiva_meta_harness.browser_http.contracts.routes import MCP_LOCAL
from meiva_meta_harness.browser_http.external_mcp import McpService, create_local_mcp_router

from ._fakes import OBJ, TEST_TOKEN, init_session, issue_oauth_tokens, make_unit_app

_REDIRECT = "https://claude.ai/api/mcp/auth_callback"
_VERIFIER = "fixture-verifier-0123456789abcdef0123456789abcdef"


def _s256(verifier: str) -> str:
    return (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .decode("ascii")
        .rstrip("=")
    )


async def _register_and_authorize(
    client: httpx.AsyncClient,
    *,
    redirect_uri: str = _REDIRECT,
    challenge: str | None = None,
) -> tuple[str, str]:
    reg = await client.post(
        "/oauth/register",
        json={"client_name": "Security Client", "redirect_uris": [redirect_uri]},
    )
    assert reg.status_code == 201
    client_id = str(OBJ.validate_python(reg.json())["client_id"])
    auth = await client.post(
        "/oauth/authorize",
        data={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": "mcp:cluster",
            "state": "st",
            "code_challenge": _s256(_VERIFIER) if challenge is None else challenge,
            "code_challenge_method": "S256",
            "gateway_token": TEST_TOKEN,
            "decision": "approve",
        },
        follow_redirects=False,
    )
    assert auth.status_code == 302
    code = parse_qs(urlparse(auth.headers["location"]).query)["code"][0]
    return client_id, code


@pytest.mark.parametrize(
    "uri",
    [
        "http://evil.example/cb",
        "http://127.0.0.1.evil.example/cb",
        "javascript:alert(1)",
        "ftp://example.com/cb",
        "https:///no-host",
    ],
)
async def test_oauth_rejects_disallowed_redirect_uris(uri: str) -> None:
    app, _now, _backend = make_unit_app()
    async with httpx.AsyncClient(
        base_url="https://net.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        res = await client.post(
            "/oauth/register", json={"client_name": "Bad", "redirect_uris": [uri]}
        )
    assert res.status_code == 400


@pytest.mark.parametrize(
    "uri",
    ["http://127.0.0.1:8080/cb", "http://localhost/cb", "http://[::1]:9000/cb"],
)
async def test_oauth_accepts_loopback_http_and_rejects_unregistered_redirect(uri: str) -> None:
    app, _now, _backend = make_unit_app()
    async with httpx.AsyncClient(
        base_url="https://net.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        reg = await client.post(
            "/oauth/register", json={"client_name": "Local", "redirect_uris": [uri]}
        )
        assert reg.status_code == 201
        client_id = str(OBJ.validate_python(reg.json())["client_id"])
        get_bad = await client.get(
            "/oauth/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": "https://other.example/cb",
                "response_type": "code",
                "code_challenge": _s256(_VERIFIER),
                "code_challenge_method": "S256",
            },
        )
        assert get_bad.status_code == 400
        post_bad = await client.post(
            "/oauth/authorize",
            data={
                "client_id": client_id,
                "redirect_uri": "https://other.example/cb",
                "code_challenge": _s256(_VERIFIER),
                "code_challenge_method": "S256",
                "gateway_token": TEST_TOKEN,
                "decision": "approve",
            },
        )
        assert post_bad.status_code == 400


async def test_oauth_pkce_rejections_and_non_ascii_verifier() -> None:
    app, _now, _backend = make_unit_app()
    async with httpx.AsyncClient(
        base_url="https://net.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        client_id, code = await _register_and_authorize(client)

        bad_method_get = await client.get(
            "/oauth/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": _REDIRECT,
                "response_type": "code",
                "code_challenge": _s256(_VERIFIER),
                "code_challenge_method": "plain",
            },
        )
        assert bad_method_get.status_code == 400
        bad_method_post = await client.post(
            "/oauth/authorize",
            data={
                "client_id": client_id,
                "redirect_uri": _REDIRECT,
                "code_challenge": _s256(_VERIFIER),
                "code_challenge_method": "plain",
                "gateway_token": TEST_TOKEN,
                "decision": "approve",
            },
        )
        assert bad_method_post.status_code == 400
        short_challenge_post = await client.post(
            "/oauth/authorize",
            data={
                "client_id": client_id,
                "redirect_uri": _REDIRECT,
                "code_challenge": "too-short",
                "code_challenge_method": "S256",
                "gateway_token": TEST_TOKEN,
                "decision": "approve",
            },
        )
        assert short_challenge_post.status_code == 400

        missing_verifier = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": _REDIRECT,
            },
        )
        assert missing_verifier.status_code == 400
        assert missing_verifier.json() == {"error": "invalid_request"}

        wrong_verifier = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": _REDIRECT,
                "code_verifier": "wrong-verifier-0123456789abcdef0123456789abcdef",
            },
        )
        assert wrong_verifier.status_code == 400
        assert wrong_verifier.json() == {"error": "invalid_grant"}

        # A wrong PKCE attempt burns the code so even the true verifier cannot redeem it.
        after_wrong = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": _REDIRECT,
                "code_verifier": _VERIFIER,
            },
        )
        assert after_wrong.status_code == 400
        assert after_wrong.json() == {"error": "invalid_grant"}

        client_id2, code2 = await _register_and_authorize(client)
        non_ascii = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id2,
                "code": code2,
                "redirect_uri": _REDIRECT,
                "code_verifier": "héllo-non-ascii-verifier",
            },
        )
        assert non_ascii.status_code == 400
        assert non_ascii.json() == {"error": "invalid_grant"}


async def test_oauth_auth_code_single_use_expiry_and_bindings() -> None:
    app, now_box, _backend = make_unit_app()
    async with httpx.AsyncClient(
        base_url="https://net.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        client_id, code = await _register_and_authorize(client)
        first = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": _REDIRECT,
                "code_verifier": _VERIFIER,
            },
        )
        assert first.status_code == 200
        replay = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": _REDIRECT,
                "code_verifier": _VERIFIER,
            },
        )
        assert replay.status_code == 400 and replay.json() == {"error": "invalid_grant"}

        client_id_exp, code_exp = await _register_and_authorize(client)
        now_box[0] = now_box[0] + timedelta(seconds=301)
        expired = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id_exp,
                "code": code_exp,
                "redirect_uri": _REDIRECT,
                "code_verifier": _VERIFIER,
            },
        )
        assert expired.status_code == 400 and expired.json() == {"error": "invalid_grant"}

        client_id_bind, code_bind = await _register_and_authorize(client)
        wrong_client = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": "mcp-someone-else",
                "code": code_bind,
                "redirect_uri": _REDIRECT,
                "code_verifier": _VERIFIER,
            },
        )
        assert wrong_client.status_code == 400 and wrong_client.json() == {"error": "invalid_grant"}
        wrong_redirect = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id_bind,
                "code": code_bind,
                "redirect_uri": "https://other.example/cb",
                "code_verifier": _VERIFIER,
            },
        )
        assert wrong_redirect.status_code == 400
        assert wrong_redirect.json() == {"error": "invalid_grant"}


async def test_oauth_refresh_revocation_client_mismatch_and_expired_access() -> None:
    app, now_box, _backend = make_unit_app()
    async with httpx.AsyncClient(
        base_url="https://net.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        client_id, access, refresh, resource_uri = await issue_oauth_tokens(client)

        mismatch = await client.post(
            "/oauth/token",
            json={
                "grant_type": "refresh_token",
                "client_id": "mcp-other",
                "refresh_token": refresh,
                "resource": resource_uri,
            },
        )
        assert mismatch.status_code == 400 and mismatch.json() == {"error": "invalid_grant"}

        rotated = await client.post(
            "/oauth/token",
            json={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh,
                "resource": resource_uri,
            },
        )
        assert rotated.status_code == 200

        reused = await client.post(
            "/oauth/token",
            json={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh,
                "resource": resource_uri,
            },
        )
        assert reused.status_code == 400 and reused.json() == {"error": "invalid_grant"}

        now_box[0] = now_box[0] + timedelta(seconds=3601)
        expired_access = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": f"Bearer {access}"},
        )
        assert expired_access.status_code == 401


async def test_mcp_malformed_batch_nested_json_and_unauth_rejections() -> None:
    app, _now, backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://net.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        assert (await client.get("/mcp")).status_code == 401
        assert (await client.delete("/mcp")).status_code == 401
        assert (
            await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={"Authorization": f"Basic {TEST_TOKEN}"},
            )
        ).status_code == 401

        session = await init_session(client, hdrs)
        for raw, expected_code in (
            (b"\xff\xfe", -32700),
            (b"{not json", -32700),
            ((b"[" * 10000) + (b"]" * 10000), -32700),
            (b'[{"jsonrpc":"2.0","id":1,"method":"ping"}]', -32600),
            (b'"primitive"', -32600),
        ):
            resp = await client.post(
                "/mcp",
                content=raw,
                headers={**session, "Content-Type": "application/json"},
            )
            assert resp.status_code == 400
            assert OBJ.validate_python(resp.json()["error"])["code"] == expected_code

        for raw_token_body in (b"{bad", (b"[" * 10000) + (b"]" * 10000)):
            tok_resp = await client.post(
                "/oauth/token",
                content=raw_token_body,
                headers={"Content-Type": "application/json"},
            )
            assert tok_resp.status_code == 400
            assert tok_resp.json() == {"error": "invalid_request"}

    local_app = FastAPI()

    async def admits(token: str) -> bool:
        return token == TEST_TOKEN

    local_app.include_router(create_local_mcp_router(McpService(backend, tools=()), admits=admits))
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1", transport=httpx.ASGITransport(app=local_app)
    ) as local_client:
        assert (
            await local_client.post(MCP_LOCAL, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        ).status_code == 401
        assert (
            await local_client.post(
                MCP_LOCAL,
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={"Authorization": "Bearer wrong"},
            )
        ).status_code == 401
        ok = await local_client.post(
            MCP_LOCAL,
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )
        assert ok.status_code == 200 and ok.json()["result"] == {}
