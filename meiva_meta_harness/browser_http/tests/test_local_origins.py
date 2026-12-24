from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from fastapi import APIRouter

from base.clock.tests.fakes import system_clock
from meiva_meta_harness.browser_http.server import (
    build_browser_listener,
    build_browser_listener_app,
)

_PORT = 18280
_LOCAL = (f"http://127.0.0.1:{_PORT}", f"http://localhost:{_PORT}")
_CONFIGURED = "https://fixture.example.test"
_BEARER = "local-origin-fixture-bearer"


async def _login(
    state: Path,
    selected: str,
    *,
    presented: str | None = None,
    configured: tuple[str, ...] = (_CONFIGURED,),
    port: int = _PORT,
    tls: bool = False,
) -> int:
    browser = build_browser_listener(
        host="127.0.0.1",
        port=port,
        token_digest=sha256(_BEARER.encode()).hexdigest(),
        mint_session=lambda: "s" * 43,
        browser_origins=configured,
        session_db_path=state / "sessions.sqlite3",
        tls_cert_file=state / "cert.pem" if tls else None,
        tls_key_file=state / "key.pem" if tls else None,
    )
    app = build_browser_listener_app(
        browser,
        {},
        mcp_router=APIRouter(),
        clock=system_clock(),
    )
    # The request is addressed to the name whose page claims to send it.
    base = selected if selected == _CONFIGURED else f"http://127.0.0.1:{port}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
        reply = await client.post(
            "/api/auth/login",
            headers={
                "X-Meiva-Browser-Origin": selected,
                "Origin": selected if presented is None else presented,
                "Authorization": f"Bearer {_BEARER}",
            },
        )
    return reply.status_code


@pytest.mark.parametrize("origin", _LOCAL)
@pytest.mark.parametrize("configured", ((), (_CONFIGURED,), _LOCAL))
async def test_the_listener_signs_in_at_its_own_local_addresses(
    origin: str, configured: tuple[str, ...], tmp_path: Path
) -> None:
    assert await _login(tmp_path, origin, configured=configured) == 200


async def test_configured_origins_still_sign_in(tmp_path: Path) -> None:
    assert await _login(tmp_path, _CONFIGURED) == 200


async def test_the_http_default_port_is_left_out_as_a_browser_does(tmp_path: Path) -> None:
    assert await _login(tmp_path, "http://localhost", port=80) == 200


@pytest.mark.parametrize(
    "origin",
    (
        f"http://127.0.0.1:{_PORT + 1}",
        f"http://localhost:{_PORT + 1}",
        "http://localhost",
        f"https://localhost:{_PORT}",
        f"http://127.0.0.2:{_PORT}",
        f"http://localhost.example.test:{_PORT}",
        f"http://other.test:{_PORT}",
        "https://other.test",
    ),
)
async def test_other_origins_still_have_to_be_configured(origin: str, tmp_path: Path) -> None:
    assert await _login(tmp_path, origin) == 403


@pytest.mark.parametrize("presented", (_LOCAL[1], "https://other.test", "null"))
async def test_a_local_address_does_not_excuse_a_different_origin_header(
    presented: str, tmp_path: Path
) -> None:
    assert await _login(tmp_path, _LOCAL[0], presented=presented) == 403


@pytest.mark.parametrize("origin", _LOCAL)
async def test_a_tls_listener_adds_no_plain_http_address(origin: str, tmp_path: Path) -> None:
    assert await _login(tmp_path, origin, tls=True) == 403
