"""The one front door: who each request is from, and which routes that opens."""

from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Final

from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import PlainTextResponse
from starlette.requests import HTTPConnection
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from base.api_contracts.external_bridge.wire import MAX_BRIDGE_BODY_BYTES
from meiva_meta_harness.host.net.browser_origins import Admission, Door

type Admit = Callable[[str, str | None, Iterable[tuple[str, str]]], Admission | None]

_ADMISSION = "meiva.admission"
# A route's body is read before its own login check runs, so this is what a caller nobody signed in
# can make the Host hold. The Bridge's event batch is the largest body any route takes.
_MAX_BODY_BYTES: Final = MAX_BRIDGE_BODY_BYTES
_NOT_SERVED = (
    "This Host does not answer to that address. Open it at localhost or 127.0.0.1, or list the "
    "HTTPS origin in `deploy.host.browser_origins` in host.json."
)


def admission_of(connection: HTTPConnection) -> Admission:
    admission = connection.scope.get(_ADMISSION)
    if not isinstance(admission, Admission):
        raise TypeError("This request did not come through the Host's door")
    return admission


def _limited(receive: Receive) -> Receive:
    """`receive`, until the request has sent more than `_MAX_BODY_BYTES`."""
    size = 0

    async def read() -> Message:
        nonlocal size
        message = await receive()
        body: object = message.get("body")
        if isinstance(body, bytes):
            size += len(body)
        if size > _MAX_BODY_BYTES:
            raise HTTPException(413, "The request body is too large")
        return message

    return read


class _Gate:
    """Refuses an address this Host does not answer to, and hides every route not opened to it."""

    def __init__(
        self,
        app: ASGIApp,
        admit: Admit,
        routes: Sequence[BaseRoute],
        opened: Mapping[int, frozenset[Door]],
    ) -> None:
        self._app = app
        self._admit = admit
        self._routes = routes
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
            await self._app(scope, _limited(receive), send)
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
        # The first full match is the route the app runs, so only its mount counts.
        for route in self._routes:
            if route.matches(scope)[0] is Match.FULL:
                return not admission.doors.isdisjoint(self._opened.get(id(route), ()))
        return False


class Doors:
    """Mounts routers on `app`. A route is open to this computer only, unless its mount says more."""

    def __init__(self, app: FastAPI, admit: Admit) -> None:
        self._app = app
        # What each mounted entry of the app's own route table is open to, by its identity.
        self._opened: dict[int, frozenset[Door]] = {}
        # For the route inventory test.
        app.state.opened = self._opened
        app.add_middleware(_Gate, admit=admit, routes=app.router.routes, opened=self._opened)

    def mount(self, router: APIRouter, *doors: Door) -> None:
        before = len(self._app.router.routes)
        self._app.include_router(router)
        for route in self._app.router.routes[before:]:
            self._opened[id(route)] = frozenset(doors)
