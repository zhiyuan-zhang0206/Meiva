"""Unit tests for mmhr.entrypoints.mcp_daemon.oauth — token storage, callback server, client assembly.

The authorization flow itself (discovery → register → redirect → token
exchange) lives in the SDK's OAuthClientProvider (an httpx2.Auth); these tests
cover our parts: file persistence, the loopback callback capture, and the
provider wiring. An end-to-end flow against a real server is a manual/CI
smoke, not a unit test.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from mcp.client.auth import OAuthFlowError
from mcp.client.auth.oauth2 import OAuthContext
from mcp.shared.auth import OAuthClientInformationFull, OAuthMetadata, OAuthToken

import mmhr.entrypoints.mcp_daemon.oauth as oauth_mod

# ─── FileTokenStorage ─────────────────────────────────────────────────────


def test_token_storage_roundtrip(tmp_path: Path) -> None:
    """Tokens and client info survive a write/read cycle at 0600."""
    storage = oauth_mod.FileTokenStorage("exa", home=tmp_path)
    assert storage._path == tmp_path / "mcp_oauth" / "exa.json"

    token = OAuthToken(
        access_token="at-1",  # noqa: S106
        token_type="Bearer",  # noqa: S106
        expires_in=3600,
        refresh_token="rt-1",  # noqa: S106
        scope="user",
    )
    client_info = OAuthClientInformationFull(client_id="abc", client_secret=None, redirect_uris=[])

    asyncio.run(storage.set_tokens(token))
    asyncio.run(storage.set_client_info(client_info))

    got_token = asyncio.run(storage.get_tokens())
    assert got_token is not None
    assert got_token.access_token == "at-1"  # noqa: S105
    assert got_token.refresh_token == "rt-1"  # noqa: S105

    got_info = asyncio.run(storage.get_client_info())
    assert got_info is not None
    assert got_info.client_id == "abc"


def test_token_storage_file_permissions(tmp_path: Path) -> None:
    """Tokens are a secret: the file must be owner-only."""
    storage = oauth_mod.FileTokenStorage("exa", home=tmp_path)
    token = OAuthToken(
        access_token="at",  # noqa: S106
        token_type="Bearer",  # noqa: S106
        expires_in=60,
    )
    asyncio.run(storage.set_tokens(token))
    # Created 0600 from the start (os.open mode), not write-then-chmod — the
    # mode must never depend on umask (audit round-2 security P3).
    assert (storage._path.stat().st_mode & 0o777) == 0o600


# ─── CallbackServer ───────────────────────────────────────────────────────


async def test_callback_server_captures_code() -> None:
    """A real HTTP request to the loopback redirect URI yields the code/state/iss."""
    cb = oauth_mod.CallbackServer(port=8932)
    task = asyncio.create_task(cb.wait_for_callback())

    # Give the server a moment to bind, then hit the redirect URI. (No socket
    # probe — a stray connect would be eaten by the handler as a non-callback.)
    await asyncio.sleep(0.3)

    import httpx

    async with httpx.AsyncClient() as client:
        resp = await client.get(
            "http://127.0.0.1:8932/callback?code=the-code&state=st&iss=https%3A%2F%2Fissuer",
            timeout=5.0,
        )
    assert resp.status_code == 200

    result = await asyncio.wait_for(task, timeout=5)
    assert result.code == "the-code"
    assert result.state == "st"
    assert result.iss == "https://issuer"


# ─── issuer normalization shim ────────────────────────────────────────────


def _google_metadata() -> OAuthMetadata:
    from pydantic import AnyHttpUrl

    return OAuthMetadata(
        issuer=AnyHttpUrl("https://accounts.google.com/"),
        authorization_endpoint=AnyHttpUrl("https://accounts.google.com/o/oauth2/v2/auth"),
        token_endpoint=AnyHttpUrl("https://oauth2.googleapis.com/token"),
    )


# meiva:note
# Polluter first, victim second: the test below installs the patch, the one after it expects the SDK's
# strict validator back (the autouse guard unwraps between tests). Installing twice keeps one layer.
def test_issuer_normalization_installs_on_the_flows_copy_without_stacking() -> None:
    import mcp.client.auth.oauth2 as sdk_oauth2

    sdk_original = sdk_oauth2.validate_metadata_issuer  # pyright: ignore[reportPrivateImportUsage]
    with pytest.raises(OAuthFlowError, match="issuer mismatch"):
        sdk_original(_google_metadata(), "https://accounts.google.com")

    oauth_mod.install_issuer_normalization()
    oauth_mod.install_issuer_normalization()

    patched = sdk_oauth2.validate_metadata_issuer  # pyright: ignore[reportPrivateImportUsage]
    assert vars(patched)["__wrapped__"] is sdk_original
    patched(_google_metadata(), "https://accounts.google.com")


@pytest.mark.parametrize(
    ("advertised", "expected"),
    [
        ("https://issuer.test/tenant/", "https://issuer.test/tenant"),
        ("https://issuer.test/tenant-b", "https://issuer.test/tenant-a"),
    ],
)
def test_issuer_paths_and_multiple_slashes_are_not_normalized(
    advertised: str, expected: str
) -> None:
    from mcp.client.auth.exceptions import OAuthFlowError
    from mcp.shared.auth import OAuthMetadata
    from pydantic import AnyHttpUrl

    metadata = OAuthMetadata(
        issuer=AnyHttpUrl(advertised),
        authorization_endpoint=AnyHttpUrl("https://issuer.test/auth"),
        token_endpoint=AnyHttpUrl("https://issuer.test/token"),
    )

    with pytest.raises(OAuthFlowError, match="issuer mismatch"):
        oauth_mod.normalized_validate_issuer(metadata, expected)


# ─── client identity in token requests ─────────────────────────────────────────────────

_CLIENT_SECRET = "sec"  # noqa: S105 — test fixture, never a real secret


def _make_oauth_context[C: OAuthContext](kind: type[C], home: Path) -> C:
    """A minimal live context of `kind` (dataclass: server_url, metadata, storage)."""
    from mcp.shared.auth import OAuthClientMetadata
    from pydantic import AnyUrl

    return kind(
        server_url="https://mcp.notion.com/mcp",
        client_metadata=OAuthClientMetadata(
            client_name="t",
            redirect_uris=[AnyUrl(f"http://127.0.0.1:{oauth_mod.OAUTH_CALLBACK_PORT}/callback")],
        ),
        storage=oauth_mod.FileTokenStorage("t", home=home),
        redirect_handler=None,
        callback_handler=None,
    )


def _client_info(method: str, secret: str | None) -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id="cid",
        client_secret=secret,
        redirect_uris=[],
        token_endpoint_auth_method=method,
    )


def test_a_basic_header_request_carries_no_body_client_id(tmp_path: Path) -> None:
    """Notion: /register returns client_secret_basic + a real secret; the SDK
    still puts client_id in the token-request body, and the endpoint rejects
    the duplicate with the Basic header (HTTP 400). Our context drops it.

    The first assertion pins the SDK's own shape, so the subclass's necessity
    stays visible: when an SDK upgrade makes it fail, the subclass can go."""
    base_data = {
        "grant_type": "authorization_code",
        "code": "the-code",
        "client_id": "cid",
        "code_verifier": "cv",
    }
    base_headers = {"Content-Type": "application/x-www-form-urlencoded"}
    info = _client_info("client_secret_basic", _CLIENT_SECRET)

    sdk = _make_oauth_context(OAuthContext, tmp_path)
    sdk.client_info = info
    data, _ = sdk.prepare_token_auth(dict(base_data), dict(base_headers))
    assert "client_id" in data

    ctx = _make_oauth_context(oauth_mod.BasicHeaderOAuthContext, tmp_path)
    ctx.client_info = info
    data, headers = ctx.prepare_token_auth(dict(base_data), dict(base_headers))
    # the client identity rides only in the Basic header (RFC 6749 §2.3.1)
    assert "client_id" not in data
    assert headers["Authorization"].startswith("Basic ")
    # the other body fields survive untouched
    assert data["grant_type"] == "authorization_code"
    assert data["code"] == "the-code"
    assert data["code_verifier"] == "cv"


def test_a_client_secret_post_body_keeps_the_client_identity(tmp_path: Path) -> None:
    """client_secret_post is the RFC path where the body carries the client identity."""
    ctx = _make_oauth_context(oauth_mod.BasicHeaderOAuthContext, tmp_path)
    ctx.client_info = _client_info("client_secret_post", _CLIENT_SECRET)

    data, headers = ctx.prepare_token_auth(
        {"grant_type": "authorization_code", "code": "c", "client_id": "cid"},
        {"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert data["client_id"] == "cid"
    assert data["client_secret"] == _CLIENT_SECRET
    assert "Authorization" not in headers


async def test_oauth_http_client_wires_injected_open_browser(tmp_path: Path) -> None:
    from mcp.client.auth import OAuthClientProvider

    opened: list[str] = []

    def record(url: str) -> bool:
        opened.append(url)
        return True

    def fail(url: str) -> bool:
        raise RuntimeError(f"cannot open {url}")

    client = await oauth_mod.oauth_http_client(
        "https://mcp.example.test/mcp",
        "example",
        {},
        tmp_path,
        open_browser=record,
    )
    try:
        assert isinstance(client.auth, OAuthClientProvider)
        assert isinstance(client.auth.context, oauth_mod.BasicHeaderOAuthContext)
        handler = client.auth.context.redirect_handler
        assert handler is not None
        await handler("https://issuer.test/auth")
        assert opened == ["https://issuer.test/auth"]
    finally:
        await client.aclose()

    failing = await oauth_mod.oauth_http_client(
        "https://mcp.example.test/mcp",
        "example",
        {},
        tmp_path,
        open_browser=fail,
    )
    try:
        assert isinstance(failing.auth, OAuthClientProvider)
        handler = failing.auth.context.redirect_handler
        assert handler is not None
        await handler("https://issuer.test/auth")
    finally:
        await failing.aclose()
