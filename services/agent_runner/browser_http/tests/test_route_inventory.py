"""The mounted browser FastAPI routes and the owned route table prove each other."""

from hashlib import sha256

import httpx
import pytest
from fastapi import Response
from pydantic import TypeAdapter

from base.api_contracts.web.routes import BROWSER_ROUTES
from base.host.boundary.untyped import object_of
from services.agent_runner.browser_http.app import build_browser_fastapi_app

_BEARER = "node-fixture-browser-bearer-route-inventory"
_AGENT = "0190a000-0000-7000-8000-00000000f00d"
_ATTACHMENT = "00000000-0000-4000-9000-00000000f019"
_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
_PARAMS = {
    "agent": _AGENT,
    "attachment": _ATTACHMENT,
    "inbox_id": "1",
    "kind": "to-user",
    "mode": "list",
}


def _app(calls: list[str] | None = None):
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
    )


def _path(template: str) -> str:
    return template.format(**_PARAMS)


def test_the_real_fastapi_routes_match_the_owned_route_table_in_both_directions() -> None:
    document = TypeAdapter(dict[str, object]).validate_python(object_of(_app().openapi))
    paths = TypeAdapter(dict[str, dict[str, object]]).validate_python(document["paths"])
    mounted = {
        (method.upper(), path)
        for path, operations in paths.items()
        for method in operations
        if method in {"get", "post"}
    }
    expected = {(method, path) for method, path in BROWSER_ROUTES}
    assert mounted == expected
    assert len(expected) == len(BROWSER_ROUTES)


@pytest.mark.parametrize(("method", "template"), BROWSER_ROUTES)
async def test_a_method_outside_the_inventory_never_reaches_the_host(
    method: str, template: str
) -> None:
    calls: list[str] = []
    app = _app(calls)
    path = _path(template)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        for candidate in _METHODS:
            if candidate == method or (candidate == "HEAD" and method == "GET"):
                continue
            response = await client.request(
                candidate,
                path,
                headers={"Authorization": f"Bearer {_BEARER}"},
                content=b"{}",
            )
            assert response.status_code in {404, 405}, (candidate, path, response.status_code)
    assert calls == []
