"""The one front door: who each request is from, and which routes that opens."""

from collections.abc import Callable, Iterable, Mapping

from fastapi import APIRouter, FastAPI
from fastapi.responses import PlainTextResponse
from starlette.requests import HTTPConnection
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Receive, Scope, Send

from meiva_meta_harness.host.net.browser_origins import Admission, Door

type Admit = Callable[[str, str | None, Iterable[tuple[str, str]]], Admission | None]

_ADMISSION = "meiva.admission"
_NOT_SERVED = (
    "This Host does not answer to that address. Open it at localhost or 127.0.0.1, or list the "
    "HTTPS origin in `deploy.host.browser_origins` in host.json."
)


def admission_of(connection: HTTPConnection) -> Admission:
    admission = connection.scope.get(_ADMISSION)
    if not isinstance(admission, Admission):
        raise TypeError("This request did not come through the Host's door")
    return admission


class _Gate:
    """Refuses an address this Host does not answer to, and hides every route not opened to it."""

    def __init__(
        self, app: ASGIApp, admit: Admit, opened: Mapping[Door, Iterable[BaseRoute]]
    ) -> None:
        self._app = app
        self._admit = admit
        self._opened = opened

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        connection = HTTPConnection(scope)
        peer = None if connection.client is None else connection.client.host
        admission = self._admit(connection.url.scheme, peer, connection.headers.items())
        if admission is not None and self._opens(admission, scope):
            scope[_ADMISSION] = admission
            await self._app(scope, receive, send)
        elif scope["type"] == "http":
            text, status = (_NOT_SERVED, 403) if admission is None else ("Not Found", 404)
            refusal = PlainTextResponse(
                text, status_code=status, headers={"Cache-Control": "no-store"}
            )
            await refusal(scope, receive, send)
        else:
            await send({"type": "websocket.close", "code": 1008})

    def _opens(self, admission: Admission, scope: Scope) -> bool:
        if Door.LOCAL in admission.doors:
            return True
        return any(
            route.matches(scope)[0] is Match.FULL
            for door in admission.doors
            for route in self._opened[door]
        )


class Doors:
    """Mounts routers on `app`. A route is open to this computer only, unless its mount says more."""

    def __init__(self, app: FastAPI, admit: Admit) -> None:
        self._app = app
        self._opened: dict[Door, list[BaseRoute]] = {door: [] for door in Door}
        # What each mount declared, for the route inventory test.
        app.state.opened = self._opened
        app.add_middleware(_Gate, admit=admit, opened=self._opened)

    def mount(self, router: APIRouter, *doors: Door) -> None:
        self._app.include_router(router)
        for door in doors:
            self._opened[door].extend(router.routes)
