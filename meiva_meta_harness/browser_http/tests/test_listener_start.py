"""The browser listener that cannot listen."""

from __future__ import annotations

import socket
from typing import TypeGuard

import pytest
import uvicorn

from base.host.boundary.untyped import object_of
from meiva_meta_harness.browser_http.server import EmbeddedUvicornServer


def _is_object_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _bound_port(sock: socket.socket) -> int:
    address = object_of(sock.getsockname)
    assert _is_object_tuple(address) and len(address) >= 2 and isinstance(address[1], int)
    return address[1]


async def test_a_port_in_use_is_an_error_and_not_an_exit_of_the_process() -> None:
    async def app(scope: object, receive: object, send: object) -> None: ...

    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = _bound_port(taken)
        server = EmbeddedUvicornServer(
            uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off")
        )
        with pytest.raises(RuntimeError, match=f"127.0.0.1:{port}; another program may use"):
            await server.serve()
