from hashlib import sha256
from random import SystemRandom

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI

from base.host.net.auth import new_session_id
from gateway.http.node_session import NodeSessions

_FIRST = "http://127.0.0.1:3000"
_SECOND = "http://127.0.0.1:18391"
_HTTPS = "https://fixture.example.test"
_BEARER = "node-fixture-browser-bearer"
_AUTH = "/api/node/auth"


def _headers(origin: str, *, bearer: str | None = None) -> dict[str, str]:
    result = {"X-Meiva-Browser-Origin": origin, "Origin": origin}
    if bearer is not None:
        result["Authorization"] = f"Bearer {bearer}"
    return result


def _gateway(clock: list[float]) -> FastAPI:
    sessions = NodeSessions(
        sha256(_BEARER.encode()).hexdigest(),
        (_FIRST, _SECOND, _HTTPS),
        lambda: clock[0],
        lambda: new_session_id(SystemRandom()),
    )
    app = FastAPI()
    app.include_router(sessions.router())
    gated = APIRouter(prefix="/api/node", dependencies=[Depends(sessions.authenticate)])

    @gated.get("/protected")
    @gated.post("/protected")
    async def reachable() -> dict[str, bool]:
        return {"ok": True}

    app.include_router(gated)
    return app


async def test_node_browser_session_is_bound_to_port_and_revoked_on_logout() -> None:
    transport = httpx.ASGITransport(app=_gateway([0]))
    async with httpx.AsyncClient(transport=transport, base_url=_FIRST) as browser:
        denied = await browser.post(f"{_AUTH}/login", headers=_headers(_FIRST, bearer="wrong"))
        assert denied.status_code == 401 and "set-cookie" not in denied.headers
        login = await browser.post(f"{_AUTH}/login", headers=_headers(_FIRST, bearer=_BEARER))
        assert login.status_code == 200 and login.headers["cache-control"] == "no-store"
        first = login.headers["set-cookie"]
        assert "HttpOnly" in first and "SameSite=strict" in first and "Path=/api/node" in first
        assert "Secure" not in first and _BEARER not in first
        check = await browser.get(f"{_AUTH}/check", headers={"X-Meiva-Browser-Origin": _FIRST})
        assert check.json() == {"authenticated": True}
        absent = await browser.get(f"{_AUTH}/check", headers=_headers(_SECOND))
        assert absent.json() == {"authenticated": False}
        second = await browser.post(f"{_AUTH}/login", headers=_headers(_SECOND, bearer=_BEARER))
        assert second.headers["set-cookie"].split("=", 1)[0] != first.split("=", 1)[0]
        assert (
            await browser.get("/api/node/protected", headers=_headers(_FIRST))
        ).status_code == 200
        assert (
            await browser.get("/api/node/protected", headers=_headers(_SECOND))
        ).status_code == 200
        response = await browser.post(f"{_AUTH}/logout", headers=_headers(_FIRST))
        assert response.status_code == 200 and "Max-Age=0" in response.headers["set-cookie"]
        replay = {**_headers(_FIRST), "Cookie": first.split(";", 1)[0]}
        assert (await browser.get("/api/node/protected", headers=replay)).status_code == 401
        assert (
            await browser.get("/api/node/protected", headers=_headers(_SECOND))
        ).status_code == 200


async def test_https_session_expires_and_bearer_cannot_be_substituted_by_a_cookie() -> None:
    clock = [0.0]
    transport = httpx.ASGITransport(app=_gateway(clock))
    async with httpx.AsyncClient(transport=transport, base_url=_HTTPS) as browser:
        logged = await browser.post(f"{_AUTH}/login", headers=_headers(_HTTPS, bearer=_BEARER))
        assert "__Secure-meiva-node-session-" in logged.headers["set-cookie"]
        assert "; Secure" in logged.headers["set-cookie"]
        refused = await browser.get("/api/node/protected", headers=_headers(_HTTPS, bearer="wrong"))
        assert refused.status_code == 401
        assert (
            await browser.post("/api/node/protected", headers=_headers(_HTTPS))
        ).status_code == 200
        clock[0] = 24 * 60 * 60
        result = await browser.get(f"{_AUTH}/check", headers=_headers(_HTTPS))
        assert result.json() == {"authenticated": False}
        assert (
            await browser.get("/api/node/protected", headers=_headers(_HTTPS))
        ).status_code == 401
        assert (
            await browser.get("/api/node/protected", headers={"Authorization": f"Bearer {_BEARER}"})
        ).status_code == 200


@pytest.mark.parametrize("origin", ("https://other.test", _SECOND, None))
async def test_cookie_writes_and_exchange_require_the_browser_origin(origin: str | None) -> None:
    transport = httpx.ASGITransport(app=_gateway([0]))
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
        assert (await browser.post("/api/node/protected", headers=headers)).status_code == 403
        assert (await browser.post(f"{_AUTH}/logout", headers=headers)).status_code == 403
