"""API methods outside the browser inventory cannot reach the host."""

from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from fastapi import Response

from meiva_meta_harness.browser_http.app import build_browser_fastapi_app
from meiva_meta_harness.browser_http.contracts.routes import BROWSER_API_ROUTES
from meiva_meta_harness.browser_http.tests.door_fakes import signed_in_web

_BEARER = "node-fixture-browser-bearer-route-inventory"
_AGENT = "0190a000-0000-7000-8000-00000000f00d"
_ATTACHMENT = "00000000-0000-4000-9000-00000000f019"
_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
_PARAMS = {
    "agent": _AGENT,
    "attachment": _ATTACHMENT,
    "turn_id": "turn-1",
    "kind": "to-user",
    "mode": "list",
    "token": "invalid",
    "rel_path": "index.html",
}


def _app(session_db: Path, calls: list[str] | None = None):
    async def call_host(action: str, _payload: dict[str, object]) -> Response:
        if calls is not None:
            calls.append(action)
        return Response(b"{}", media_type="application/json")

    return build_browser_fastapi_app(
        call_host,
        gateway_token_digest=sha256(_BEARER.encode()).hexdigest(),
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        mint_session=lambda: "unused",
        session_db_path=session_db,
        admit=signed_in_web(),
    )


def _path(template: str) -> str:
    return template.replace(":path", "").format(**_PARAMS)


_ALLOWED_METHODS_BY_TEMPLATE: dict[str, frozenset[str]] = {
    template: frozenset(m for m, t in BROWSER_API_ROUTES if t == template)
    for _, template in BROWSER_API_ROUTES
}


@pytest.mark.parametrize(("method", "template"), BROWSER_API_ROUTES)
async def test_a_method_outside_the_inventory_never_reaches_the_host(
    method: str, template: str, tmp_path: Path
) -> None:
    del method
    calls: list[str] = []
    app = _app(tmp_path / "sessions.sqlite3", calls)
    path = _path(template)
    allowed = _ALLOWED_METHODS_BY_TEMPLATE[template]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        for candidate in _METHODS:
            if candidate in allowed:
                continue
            response = await client.request(
                candidate,
                path,
                headers={"Authorization": f"Bearer {_BEARER}"},
                content=b"{}",
            )
            assert response.status_code in {404, 405}, (candidate, path, response.status_code)
    assert calls == []
