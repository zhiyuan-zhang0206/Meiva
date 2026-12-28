from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from random import SystemRandom

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI, Response
from starlette.types import ASGIApp

from base.host.net.auth import new_session_id
from meiva_meta_harness.browser_http.app import build_browser_fastapi_app, with_release_header
from meiva_meta_harness.browser_http.contracts.user_capability import HostLocalAction
from meiva_meta_harness.browser_http.doors import Doors
from meiva_meta_harness.browser_http.session import (
    SESSION_IDLE_TTL_S,
    SESSION_TTL_S,
    NodeSessions,
)
from meiva_meta_harness.browser_http.tests.door_fakes import signed_in_web
from meiva_meta_harness.host.net.browser_origins import Door
from meiva_meta_harness.storage.schemas.browser_sessions import BROWSER_SESSIONS_DB

_FIRST = "http://127.0.0.1:3000"
_SECOND = "http://127.0.0.1:18391"
_HTTPS = "https://fixture.example.test"
_BEARER = "node-fixture-browser-bearer"
_AUTH = "/api/auth"


def _headers(origin: str, *, bearer: str | None = None) -> dict[str, str]:
    result = {"X-Meiva-Browser-Origin": origin, "Origin": origin}
    if bearer is not None:
        result["Authorization"] = f"Bearer {bearer}"
    return result


def _gateway(clock: list[float], db_path: Path, wall: list[float] | None = None) -> FastAPI:
    sessions = NodeSessions(
        sha256(_BEARER.encode()).hexdigest(),
        (_FIRST, _SECOND, _HTTPS),
        lambda: clock[0],
        lambda: new_session_id(SystemRandom()),
        session_db_path=db_path,
        wall_clock=lambda: (clock if wall is None else wall)[0],
    )
    app = FastAPI()
    doors = Doors(app, signed_in_web((_FIRST, _SECOND, _HTTPS)))
    doors.mount(sessions.router(), Door.PUBLIC_WEB)
    gated = APIRouter(prefix="/api", dependencies=[Depends(sessions.authenticate)])

    @gated.get("/protected")
    @gated.post("/protected")
    async def reachable() -> dict[str, bool]:
        return {"ok": True}

    doors.mount(gated, Door.PUBLIC_WEB)
    return app


async def test_node_browser_session_is_bound_to_port_and_revoked_on_logout(
    tmp_path: Path,
) -> None:
    transport = httpx.ASGITransport(app=_gateway([0], tmp_path / "sessions.sqlite3"))
    async with httpx.AsyncClient(transport=transport, base_url=_FIRST) as browser:
        denied = await browser.post(f"{_AUTH}/login", headers=_headers(_FIRST, bearer="wrong"))
        assert denied.status_code == 401 and "set-cookie" not in denied.headers
        login = await browser.post(f"{_AUTH}/login", headers=_headers(_FIRST, bearer=_BEARER))
        assert login.status_code == 200 and login.headers["cache-control"] == "no-store"
        first = login.headers["set-cookie"]
        assert (
            "HttpOnly" in first
            and "SameSite=strict" in first
            and "Path=/api" in first
            and "Path=/api/node" not in first
            and f"Max-Age={SESSION_TTL_S}" in first
            and SESSION_TTL_S == 2_592_000
        )
        assert "Secure" not in first and _BEARER not in first
        check = await browser.get(f"{_AUTH}/check", headers={"X-Meiva-Browser-Origin": _FIRST})
        assert check.json() == {"authenticated": True}
        absent = await browser.get(f"{_AUTH}/check", headers=_headers(_SECOND))
        assert absent.json() == {"authenticated": False}
        second = await browser.post(f"{_AUTH}/login", headers=_headers(_SECOND, bearer=_BEARER))
        assert second.headers["set-cookie"].split("=", 1)[0] != first.split("=", 1)[0]
        assert (await browser.get("/api/protected", headers=_headers(_FIRST))).status_code == 200
        assert (await browser.get("/api/protected", headers=_headers(_SECOND))).status_code == 200
        response = await browser.post(f"{_AUTH}/logout", headers=_headers(_FIRST))
        assert response.status_code == 200 and "Max-Age=0" in response.headers["set-cookie"]
        replay = {**_headers(_FIRST), "Cookie": first.split(";", 1)[0]}
        assert (await browser.get("/api/protected", headers=replay)).status_code == 401
        assert (await browser.get("/api/protected", headers=_headers(_SECOND))).status_code == 200


async def test_https_session_expires_and_bearer_cannot_be_substituted_by_a_cookie(
    tmp_path: Path,
) -> None:
    clock = [0.0]
    transport = httpx.ASGITransport(app=_gateway(clock, tmp_path / "sessions.sqlite3"))
    async with httpx.AsyncClient(transport=transport, base_url=_HTTPS) as browser:
        logged = await browser.post(f"{_AUTH}/login", headers=_headers(_HTTPS, bearer=_BEARER))
        assert "__Secure-meiva-node-session-" in logged.headers["set-cookie"]
        assert "; Secure" in logged.headers["set-cookie"]
        refused = await browser.get("/api/protected", headers=_headers(_HTTPS, bearer="wrong"))
        assert refused.status_code == 401
        assert (await browser.post("/api/protected", headers=_headers(_HTTPS))).status_code == 200
        clock[0] = 12 * 60 * 60
        still_alive = await browser.get(f"{_AUTH}/check", headers=_headers(_HTTPS))
        assert still_alive.json() == {"authenticated": True}
        # Last touch was at 12h; expiring at 12h + SESSION_IDLE_TTL_S verifies the sliding idle window.
        clock[0] += SESSION_IDLE_TTL_S
        result = await browser.get(f"{_AUTH}/check", headers=_headers(_HTTPS))
        assert result.json() == {"authenticated": False}
        assert (await browser.get("/api/protected", headers=_headers(_HTTPS))).status_code == 401
        assert (
            await browser.get("/api/protected", headers={"Authorization": f"Bearer {_BEARER}"})
        ).status_code == 200


@pytest.mark.parametrize("origin", ("https://other.test", _SECOND, None))
async def test_cookie_writes_and_exchange_require_the_browser_origin(
    origin: str | None, tmp_path: Path
) -> None:
    transport = httpx.ASGITransport(app=_gateway([0], tmp_path / "sessions.sqlite3"))
    async with httpx.AsyncClient(transport=transport, base_url=_FIRST) as browser:
        headers = {"X-Meiva-Browser-Origin": _FIRST}
        if origin is not None:
            headers["Origin"] = origin
        denied = await browser.post(
            f"{_AUTH}/login",
            headers={
                **headers,
                "Authorization": f"Bearer {_BEARER}",
            },
        )
        assert denied.status_code == 403 and "set-cookie" not in denied.headers
        _ = await browser.post(f"{_AUTH}/login", headers=_headers(_FIRST, bearer=_BEARER))
        assert (await browser.post("/api/protected", headers=headers)).status_code == 403
        assert (await browser.post(f"{_AUTH}/logout", headers=headers)).status_code == 403


@pytest.mark.parametrize("idle", [True, False])
async def test_session_expirations_are_durable_at_the_exact_deadline(
    tmp_path: Path, idle: bool
) -> None:
    db_path = tmp_path / "sessions.sqlite3"
    wall = [1_800_000_000.0]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_gateway([40.0], db_path, wall)), base_url=_FIRST
    ) as browser:
        login = await browser.post(f"{_AUTH}/login", headers=_headers(_FIRST, bearer=_BEARER))
        cookie = login.headers["set-cookie"].split(";", 1)[0]

    token = cookie.split("=", 1)[1]
    with BROWSER_SESSIONS_DB.read(db_path, timeout_s=3) as conn:
        assert conn.execute("SELECT token_sha256 FROM browser_sessions").fetchone() == (
            sha256(token.encode()).hexdigest(),
        )
    assert token.encode() not in db_path.read_bytes()
    assert _BEARER.encode() not in db_path.read_bytes()
    assert db_path.stat().st_mode & 0o777 == 0o600

    headers = {**_headers(_FIRST), "Cookie": cookie}
    day_s = 24 * 60 * 60
    if not idle:
        for elapsed_days in (10, 20, 29):
            wall[0] = 1_800_000_000.0 + elapsed_days * day_s
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=_gateway([0.0], db_path, wall)), base_url=_FIRST
            ) as browser:
                assert (await browser.get(f"{_AUTH}/check", headers=headers)).json() == {
                    "authenticated": True
                }
        wall[0] = 1_800_000_000.0 + SESSION_TTL_S
    else:
        wall[0] += SESSION_IDLE_TTL_S
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_gateway([0.0], db_path, wall)), base_url=_FIRST
    ) as browser:
        assert (await browser.get(f"{_AUTH}/check", headers=headers)).json() == {
            "authenticated": False
        }
    with BROWSER_SESSIONS_DB.read(db_path, timeout_s=3) as conn:
        assert conn.execute("SELECT COUNT(*) FROM browser_sessions").fetchone() == (0,)


async def test_clock_rollback_does_not_extend_an_active_process_session(tmp_path: Path) -> None:
    clock = [0.0]
    wall = [1_800_000_000.0]
    transport = httpx.ASGITransport(app=_gateway(clock, tmp_path / "sessions.sqlite3", wall))
    async with httpx.AsyncClient(transport=transport, base_url=_FIRST) as browser:
        _ = await browser.post(f"{_AUTH}/login", headers=_headers(_FIRST, bearer=_BEARER))
        wall[0] -= 3600
        clock[0] += SESSION_IDLE_TTL_S
        assert (await browser.get(f"{_AUTH}/check", headers=_headers(_FIRST))).json() == {
            "authenticated": False
        }


async def test_cross_origin_notification_poll_is_refused_without_a_cors_wildcard(
    tmp_path: Path,
) -> None:
    clock = [0.0]
    transport = httpx.ASGITransport(app=_gateway(clock, tmp_path / "sessions.sqlite3"))
    async with httpx.AsyncClient(transport=transport, base_url=_FIRST) as browser:
        login = await browser.post(f"{_AUTH}/login", headers=_headers(_FIRST, bearer=_BEARER))
        first_cookie = login.headers["set-cookie"].split(";", 1)[0]
        second = await browser.post(f"{_AUTH}/login", headers=_headers(_SECOND, bearer=_BEARER))
        second_cookie = second.headers["set-cookie"].split(";", 1)[0]
        cross = await browser.get(
            "/api/protected",
            headers={
                "Cookie": second_cookie,
                "X-Meiva-Browser-Origin": _SECOND,
                "Origin": _SECOND,
                "Sec-Fetch-Site": "same-site",
            },
        )
        assert cross.status_code == 403
        assert "access-control-allow-origin" not in cross.headers
        preflight = await browser.options(
            "/api/protected",
            headers={
                "X-Meiva-Browser-Origin": _SECOND,
                "Origin": _SECOND,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "x-meiva-browser-origin",
            },
        )
        assert preflight.status_code != 200
        assert "access-control-allow-origin" not in preflight.headers
        same_origin = await browser.get(
            "/api/protected",
            headers={
                "Cookie": first_cookie,
                "X-Meiva-Browser-Origin": _FIRST,
                "Origin": _FIRST,
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert same_origin.status_code == 200


async def test_session_cookie_survives_app_restart_and_fails_on_token_rotation(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "node-browser-sessions.sqlite3"
    wall = [1_800_000_000.0]

    async def call_host(_action: HostLocalAction, _payload: dict[str, object]) -> Response:
        return Response(b'{"commands":[]}', status_code=200, media_type="application/json")

    def build_app(*, bearer: str, commit_sha: str, monotonic_s: float) -> ASGIApp:
        return with_release_header(
            build_browser_fastapi_app(
                call_host,
                gateway_token_digest=sha256(bearer.encode()).hexdigest(),
                monotonic=lambda: monotonic_s,
                wall_clock=lambda: wall[0],
                mint_session=lambda: new_session_id(SystemRandom()),
                browser_origins=(_FIRST,),
                session_db_path=db_path,
                commit_sha=commit_sha,
                admit=signed_in_web((_FIRST,)),
            ),
            f"rel-{commit_sha}",
        )

    before_restart = build_app(bearer=_BEARER, commit_sha="1111111111", monotonic_s=500.0)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=before_restart), base_url=_FIRST
    ) as browser:
        login = await browser.post(f"{_AUTH}/login", headers=_headers(_FIRST, bearer=_BEARER))
        assert login.status_code == 200
        cookie = login.headers["set-cookie"].split(";", 1)[0]

    # Simulate a release update / process restart: fresh ASGI app, new release SHA, reset monotonic.
    wall[0] += 15.0
    after_restart = build_app(bearer=_BEARER, commit_sha="2222222222", monotonic_s=1.0)
    headers = {**_headers(_FIRST), "Cookie": cookie}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=after_restart), base_url=_FIRST
    ) as browser:
        check = await browser.get(f"{_AUTH}/check", headers=headers)
        assert check.status_code == 200
        assert check.json() == {"authenticated": True}
        assert check.headers["x-meiva-release"] == "rel-2222222222"
        protected = await browser.get("/api/commands", headers=headers)
        assert protected.status_code == 200

    # Rotating meiva.token invalidates persisted sessions (fail-closed).
    after_rotation = build_app(
        bearer="rotated-fixture-bearer", commit_sha="3333333333", monotonic_s=1.0
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=after_rotation), base_url=_FIRST
    ) as browser:
        check = await browser.get(f"{_AUTH}/check", headers=headers)
        assert check.status_code == 200
        assert check.json() == {"authenticated": False}
        assert (await browser.get("/api/commands", headers=headers)).status_code == 401


@asynccontextmanager
async def _media_browser(tmp_path: Path, *origins: str) -> AsyncGenerator[httpx.AsyncClient]:
    sessions = NodeSessions(
        sha256(_BEARER.encode()).hexdigest(),
        origins,
        lambda: 0.0,
        lambda: new_session_id(SystemRandom()),
        session_db_path=tmp_path / "sessions.sqlite3",
        wall_clock=lambda: 0.0,
    )
    app = FastAPI()
    doors = Doors(app, signed_in_web(origins))
    doors.mount(sessions.router(), Door.PUBLIC_WEB)
    files = APIRouter()

    @files.get("/api/media", dependencies=[Depends(sessions.authenticate_media)])
    async def media() -> dict[str, bool]:
        return {"ok": True}

    doors.mount(files, Door.PUBLIC_WEB)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=origins[0]) as browser:
        yield browser


async def test_a_file_address_is_read_with_the_same_site_cookie_alone(tmp_path: Path) -> None:
    async with _media_browser(tmp_path, _FIRST) as browser:
        assert (await browser.get("/api/media")).status_code == 401
        _ = await browser.post(f"{_AUTH}/login", headers=_headers(_FIRST, bearer=_BEARER))
        # A media element or a download link sends the cookie and no header of ours.
        for headers, status in (
            ({}, 200),
            ({"Sec-Fetch-Site": "same-origin"}, 200),
            ({"Sec-Fetch-Site": "none"}, 200),
            ({"Sec-Fetch-Site": "same-site"}, 403),
            ({"Sec-Fetch-Site": "cross-site"}, 403),
            ({"Origin": "https://other.test"}, 401),
        ):
            assert (await browser.get("/api/media", headers=headers)).status_code == status, headers
        _ = browser.cookies.clear()
        bearer = {"Authorization": f"Bearer {_BEARER}"}
        assert (await browser.get("/api/media", headers=bearer)).status_code == 200


async def test_a_file_is_read_only_with_the_session_of_the_address_it_was_asked_at(
    tmp_path: Path,
) -> None:
    here, port, public = "http://127.0.0.1:8290", "http://127.0.0.1:3000", "https://meiva.test"
    async with _media_browser(tmp_path, here, port, public) as browser:

        async def status(url: str, **forwarded: str) -> int:
            headers = {f"X-Forwarded-{name}": value for name, value in forwarded.items()}
            return (await browser.get(f"{url}/api/media", headers=headers)).status_code

        # Cookies ignore the port, so a browser sends this session to every port of the host.
        login = await browser.post(f"{_AUTH}/login", headers=_headers(here, bearer=_BEARER))
        browser.headers["Cookie"] = login.headers["set-cookie"].split(";", 1)[0]
        assert await status(here) == 200
        assert await status(port) == 401
        assert await status("http://127.0.0.1:9999") == 401
        # The web server and a TLS front pass on the address the browser used.
        backend = "http://127.0.0.1:8280"
        assert await status(backend, Host="127.0.0.1:8290") == 200
        assert await status(backend, Host="127.0.0.1:3000") == 401
        assert await status(backend, Host="127.0.0.1:8290", Proto="https") == 401

        login = await browser.post(f"{_AUTH}/login", headers=_headers(public, bearer=_BEARER))
        browser.headers["Cookie"] = login.headers["set-cookie"].split(";", 1)[0]
        assert await status(backend, Host="meiva.test", Proto="https") == 200
        assert await status("http://meiva.test", Proto="https") == 200
        assert await status("http://meiva.test") == 401
        assert await status(here) == 401
