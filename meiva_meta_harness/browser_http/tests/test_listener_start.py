"""The browser listener that cannot listen."""

from __future__ import annotations

import socket

import pytest
import uvicorn

from meiva_meta_harness.browser_http.server import EmbeddedUvicornServer


async def test_a_port_in_use_is_an_error_and_not_an_exit_of_the_process() -> None:
    async def app(scope: object, receive: object, send: object) -> None: ...

    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
        server = EmbeddedUvicornServer(
            uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off")
        )
        with pytest.raises(RuntimeError, match=f"127.0.0.1:{port}; another program may use"):
            await server.serve()
