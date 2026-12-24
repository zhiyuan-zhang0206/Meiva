"""The local entry needs no login and serves only this computer; a public entry always does.

A tunnel or front proxy on the same computer connects from loopback too, so every case here comes
from the same peer and differs only in the entry it reaches and what the request says.
"""

import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import iter_route_contexts

from base.clock.tests.fakes import system_clock
from meiva_meta_harness.browser_http.contracts.routes import (
    BROWSER_API_ROUTES,
    LOCAL_ONLY_ROUTES,
)
from meiva_meta_harness.browser_http.server import (
    BrowserListenerConfig,
    build_browser_listener,
    build_browser_listener_app,
)

_PORT = 18280
_HERE = f"localhost:{_PORT}"
_ORIGIN = f"http://{_HERE}"
_PUBLIC = "public.example.test"
_PUBLIC_ORIGIN = f"https://{_PUBLIC}"
_MEDIA = "/api/agents/1/files/media?path=a.png"
_MARK = "X-Meiva-Browser-Origin"
_BEARER = "local-login-fixture"


def _local_only_stubs() -> APIRouter:
    router = APIRouter()

    async def reached() -> dict[str, bool]:
        return {"ok": True}

    for path in LOCAL_ONLY_ROUTES:
        router.add_api_route(path, reached, methods=["POST"])
    return router


def _listener(
    state: Path,
    *,
    port: int = _PORT,
    public_port: int | None = _PORT + 1,
    origins: tuple[str, ...] = (_PUBLIC_ORIGIN,),
    tls: bool = False,
) -> BrowserListenerConfig:
    return build_browser_listener(
        host="127.0.0.1",
        port=port,
        token_digest=sha256(_BEARER.encode()).hexdigest(),
        mint_session=lambda: "s" * 43,
        browser_origins=origins,
        session_db_path=state / "sessions.sqlite3",
        public_port=public_port,
        tls_cert_file=state / "cert.pem" if tls else None,
        tls_key_file=state / "key.pem" if tls else None,
    )


def _app(browser: BrowserListenerConfig, *, public: bool = False) -> FastAPI:
    return build_browser_listener_app(
        browser,
        {},
        mcp_router=APIRouter(),
        local_mcp_router=_local_only_stubs(),
        clock=system_clock(),
        public=public,
    )


@asynccontextmanager
async def _browser(app: FastAPI, base: str = _ORIGIN) -> AsyncGenerator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
        yield client


async def _statuses(
    client: httpx.AsyncClient, headers: list[tuple[str, str]], page: str = _ORIGIN
) -> list[int]:
    """`auth/check`, an API route, a file's bytes and `healthz` with these headers."""
    named = [*headers, (_MARK, _ORIGIN)]
    return [
        (await client.get("/api/auth/check", headers=named)).status_code,
        (await client.get("/api/agents", headers=named)).status_code,
        (await client.get(_MEDIA, headers=[*headers, ("Referer", f"{page}/")])).status_code,
        (await client.get("/healthz", headers=headers)).status_code,
    ]


@pytest.mark.parametrize(
    ("headers", "page"),
    (
        ([("Host", _HERE)], _ORIGIN),
        ([("Host", f"127.0.0.1:{_PORT}")], f"http://127.0.0.1:{_PORT}"),
        ([("Host", f"[::1]:{_PORT}")], f"http://[::1]:{_PORT}"),
        # The second hop of the web server's rewrite.
        ([("Host", f"127.0.0.1:{_PORT}"), ("X-Forwarded-Host", _HERE)], _ORIGIN),
    ),
)
async def test_this_computer_needs_no_login(
    headers: list[tuple[str, str]], page: str, tmp_path: Path
) -> None:
    async with _browser(_app(_listener(tmp_path))) as client:
        # Past the login there is no Host behind this app.
        assert await _statuses(client, headers, page) == [200, 503, 503, 200]


@pytest.mark.parametrize(
    "headers",
    (
        [("Host", _PUBLIC)],
        [("Host", _PUBLIC), ("X-Forwarded-Host", _HERE), ("X-Forwarded-Proto", "http")],
        [("Host", _PUBLIC), ("Forwarded", f"host={_HERE};proto=http")],
        # DNS rebinding.
        [("Host", f"evil.example:{_PORT}")],
        [("Host", f"evil.example:{_PORT}"), ("X-Forwarded-Host", _HERE)],
        [("Host", _HERE), ("Host", _PUBLIC)],
        [("Host", f"evil.example@{_HERE}")],
        [("Host", "localhost:1")],
        # The web server's rewrite, for a request that came from elsewhere or named nothing.
        [("Host", _HERE), ("X-Forwarded-Host", _PUBLIC)],
        [("Host", _HERE), ("X-Forwarded-Host", "")],
        [("Host", _HERE), ("X-Forwarded-Host", f"{_PUBLIC}, {_HERE}")],
        [("Host", _HERE), ("X-Forwarded-Host", _HERE), ("X-Forwarded-Host", _PUBLIC)],
        # A front proxy that replaces `Host` still says who it forwards for.
        [("Host", _HERE), ("X-Forwarded-Proto", "https")],
        [("Host", _HERE), ("X-Forwarded-For", "203.0.113.7")],
    ),
)
async def test_the_local_entry_refuses_every_other_address(
    headers: list[tuple[str, str]], tmp_path: Path
) -> None:
    async with _browser(_app(_listener(tmp_path))) as client:
        assert await _statuses(client, headers) == [403] * 4


async def test_a_tls_listener_requires_a_login_and_mounts_no_local_route(tmp_path: Path) -> None:
    origin = f"https://{_HERE}"
    app = _app(_listener(tmp_path, public_port=None, origins=(origin,), tls=True))
    async with _browser(app, origin) as client:
        check = await client.get("/api/auth/check", headers={_MARK: origin})
        assert check.json() == {"authenticated": False}
        assert (await client.get("/api/agents", headers={_MARK: origin})).status_code == 401
        for path in LOCAL_ONLY_ROUTES:
            assert (await client.post(path)).status_code == 404


@pytest.mark.parametrize(
    ("headers", "status"),
    (
        # A form or a `no-cors` fetch cannot set our header.
        ({"Origin": "https://other.test"}, 401),
        ({_MARK: _ORIGIN, "Origin": "https://other.test"}, 403),
        ({_MARK: _ORIGIN, "Origin": "null"}, 403),
        ({_MARK: _ORIGIN, "Origin": "http://localhost:9999"}, 403),
        ({_MARK: _ORIGIN, "Origin": _ORIGIN, "Sec-Fetch-Site": "same-site"}, 403),
    ),
)
async def test_another_page_cannot_act_on_this_computer(
    headers: dict[str, str], status: int, tmp_path: Path
) -> None:
    async with _browser(_app(_listener(tmp_path))) as client:
        reply = await client.post("/api/agents/1/label", headers=headers, json={"label": "x"})
        assert reply.status_code == status


@pytest.mark.parametrize(
    ("headers", "status"),
    (
        ({"Sec-Fetch-Site": "same-origin"}, 503),
        ({"Sec-Fetch-Site": "cross-site", "Referer": f"{_ORIGIN}/"}, 403),
        ({"Sec-Fetch-Site": "same-site"}, 403),
        # A browser without `Sec-Fetch-Site` shows another page's address, or none.
        ({}, 401),
        ({"Referer": "http://localhost:9999/"}, 401),
        ({"Referer": "https://other.test/"}, 401),
        ({"Sec-Fetch-Site": "none"}, 401),
        ({"Sec-Fetch-Site": "none", "Referer": f"{_ORIGIN}/"}, 401),
    ),
)
async def test_only_this_computers_page_reads_a_file_without_a_cookie(
    headers: dict[str, str], status: int, tmp_path: Path
) -> None:
    async with _browser(_app(_listener(tmp_path))) as client:
        assert (await client.get(_MEDIA, headers=headers)).status_code == status


_OPEN_WITHOUT_SESSION = {"/api/auth/check", "/api/auth/logout", "/healthz"}


@pytest.mark.parametrize(
    "forged",
    (
        {},
        {"Host": _HERE},
        {"Host": _HERE, "X-Forwarded-Host": _HERE, "X-Forwarded-Proto": "http"},
        {"Host": _HERE, _MARK: _ORIGIN, "Origin": _ORIGIN, "Sec-Fetch-Site": "same-origin"},
        {"Sec-Fetch-Site": "same-origin", "Referer": f"{_ORIGIN}/"},
    ),
)
async def test_no_header_gets_past_the_login_on_the_public_entry(
    forged: dict[str, str], tmp_path: Path
) -> None:
    app = _app(_listener(tmp_path), public=True)
    mounted = [
        (m, route.path) for route in iter_route_contexts(app.routes) for m in route.methods or ()
    ]
    # The routes of programs on this computer are not there at all.
    assert sorted(mounted) == sorted(BROWSER_API_ROUTES)
    async with _browser(app, _PUBLIC_ORIGIN) as client:
        for method, template in BROWSER_API_ROUTES:
            path = re.sub(r"\{[^}]+\}", "1", template)
            headers = {_MARK: _PUBLIC_ORIGIN, "Origin": _PUBLIC_ORIGIN, **forged}
            status = (await client.request(method, path, headers=headers)).status_code
            if template not in _OPEN_WITHOUT_SESSION:
                assert status in (401, 403), (method, template, status)
        check = await client.get("/api/auth/check", headers={_MARK: _PUBLIC_ORIGIN, **forged})
        assert check.status_code == 403 or check.json() == {"authenticated": False}


async def test_the_public_entry_signs_in_with_the_token(tmp_path: Path) -> None:
    async with _browser(_app(_listener(tmp_path), public=True), _PUBLIC_ORIGIN) as client:
        headers = {_MARK: _PUBLIC_ORIGIN, "Origin": _PUBLIC_ORIGIN}
        login = await client.post(
            "/api/auth/login", headers={**headers, "Authorization": f"Bearer {_BEARER}"}
        )
        assert login.status_code == 200
        check = await client.get("/api/auth/check", headers=headers)
        assert check.json() == {"authenticated": True}


def test_a_public_origin_without_a_public_port_stops_the_start(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="public_port"):
        _ = _listener(tmp_path, public_port=None)
    with pytest.raises(ValueError):
        _ = _listener(tmp_path, public_port=_PORT)
