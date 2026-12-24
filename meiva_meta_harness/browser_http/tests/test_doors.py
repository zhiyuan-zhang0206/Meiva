"""The door asks about the route the app will run, not about any route that matches."""

from collections.abc import Iterable

import httpx
from fastapi import APIRouter, FastAPI

from meiva_meta_harness.browser_http.doors import Doors
from meiva_meta_harness.host.net.browser_origins import Admission, Door


def _admit(scheme: str, peer: str | None, headers: Iterable[tuple[str, str]]) -> Admission:
    local = dict(headers)["host"] == "localhost"
    return Admission(frozenset({Door.LOCAL if local else Door.PUBLIC_WEB}), None, frozenset())


async def test_an_earlier_undeclared_route_is_not_opened_by_a_later_one() -> None:
    app = FastAPI()
    doors = Doors(app, _admit)
    private, public = APIRouter(), APIRouter()

    @private.get("/api/x/secret")
    def secret() -> str:
        return "secret"

    @public.get("/api/x/{name}")
    def named(name: str) -> str:
        return name

    doors.mount(private)
    doors.mount(public, Door.PUBLIC_WEB)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://web.example.test") as client:
        assert (await client.get("/api/x/secret")).status_code == 404
        assert (await client.get("/api/x/other")).json() == "other"
        assert (await client.get("/api/x/secret", headers={"Host": "localhost"})).json() == "secret"
