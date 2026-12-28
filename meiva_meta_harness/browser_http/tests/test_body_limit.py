"""A body is read before the route's own checks, so the door bounds what one request can send."""

from collections.abc import AsyncGenerator
from typing import Annotated

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI, Form, HTTPException, Request
from pydantic import BaseModel

from base.api_contracts.external_bridge.wire import MAX_BRIDGE_BODY_BYTES
from meiva_meta_harness.browser_http.doors import Doors
from meiva_meta_harness.browser_http.tests.door_fakes import signed_in_web
from meiva_meta_harness.host.net.browser_origins import Door

_MIB = 1 << 20
_LIMIT_MIB = MAX_BRIDGE_BODY_BYTES // _MIB


class _Body(BaseModel):
    text: str


def _refuse() -> None:
    raise HTTPException(401)


def _app() -> FastAPI:
    app = FastAPI()
    router = APIRouter()

    @router.post("/json", dependencies=[Depends(_refuse)])
    def json_body(body: _Body) -> int:
        return len(body.text)

    @router.post("/form", dependencies=[Depends(_refuse)])
    def form_body(text: Annotated[str, Form()]) -> int:
        return len(text)

    @router.post("/raw")
    async def raw_body(request: Request) -> int:
        return len(await request.body())

    Doors(app, signed_in_web()).mount(router, Door.PUBLIC_WEB)
    return app


class _Upload:
    """A client that sends `mib` MiB and counts how much of it was taken."""

    def __init__(self, mib: int, head: bytes = b"") -> None:
        self.taken = 0
        self._mib = mib
        self._head = head

    async def chunks(self) -> AsyncGenerator[bytes]:
        if self._head:
            yield self._head
        for _ in range(self._mib):
            self.taken += 1
            yield b"a" * _MIB


async def _post(path: str, upload: _Upload, content_type: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="https://web.example.test"
    ) as client:
        return await client.post(
            path, content=upload.chunks(), headers={"Content-Type": content_type}
        )


@pytest.mark.parametrize(
    ("path", "content_type", "head"),
    [
        ("/json", "application/json", b""),
        (
            "/form",
            "multipart/form-data; boundary=b",
            b'--b\r\nContent-Disposition: form-data; name="text"; filename="f"\r\n\r\n',
        ),
        ("/raw", "application/octet-stream", b""),
    ],
    ids=["json", "multipart", "raw"],
)
async def test_a_body_over_the_limit_is_refused_and_not_read_to_its_end(
    path: str, content_type: str, head: bytes
) -> None:
    upload = _Upload(3 * _LIMIT_MIB, head)
    response = await _post(path, upload, content_type)
    assert response.status_code == 413
    assert upload.taken <= _LIMIT_MIB + 1


async def test_a_body_at_the_limit_is_read_whole() -> None:
    response = await _post("/raw", _Upload(_LIMIT_MIB), "application/octet-stream")
    assert response.status_code == 200
    assert response.json() == MAX_BRIDGE_BODY_BYTES
