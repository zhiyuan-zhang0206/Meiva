# meiva:note
# A scripted HTTP server on a loopback port, for the client side of a GET.
#
# `serve_json` stands up a real `ThreadingHTTPServer` on port 0 whose every GET answers
# one scripted status, JSON body and delay, and records the requests it saw. A client under
# test dials it through its real transport, so nothing about the client is replaced.
# `closed_port_url` is the other half: the URL of a loopback port nothing listens on, which
# refuses the connection. `serve_asgi` serves an assembled ASGI application the same way.


from __future__ import annotations

import json
import random
import socket
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TypeGuard

import uvicorn
from starlette.types import ASGIApp

from base.host.boundary.untyped import object_of
from base.host.env.tests import port_lease

__all__ = [
    "RecordedRequest",
    "ServedJson",
    "closed_port_url",
    "serve_asgi",
    "serve_hangup",
    "serve_json",
]


_GATE_LIMIT_S = 30.0


@dataclass(frozen=True)
class RecordedRequest:
    method: str
    path: str
    headers: dict[str, str]


# meiva:note
# The running server: its base URL, the requests it has received so far, and `arrived`, set when the
# first request reaches it (a test waits on it instead of sleeping).
@dataclass
class ServedJson:
    url: str
    requests: list[RecordedRequest] = field(default_factory=list[RecordedRequest])
    arrived: threading.Event = field(default_factory=threading.Event)


# meiva:note
# Serve `body` as JSON with `status` to every GET, after waiting `delay_s` and, when `gate` is
# given, until the test sets it: the request is held open the way a gateway that has stopped
# answering holds it, and the client under test is blocked in a real read until the test lets go.
@contextmanager
def serve_json(
    body: object,
    *,
    status: int = 200,
    delay_s: float = 0.0,
    gate: threading.Event | None = None,
) -> Generator[ServedJson]:
    payload = json.dumps(body).encode()
    served = ServedJson(url="")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            served.requests.append(
                RecordedRequest("GET", self.path, {k.lower(): v for k, v in self.headers.items()})
            )
            served.arrived.set()
            if gate is not None:
                gate.wait(_GATE_LIMIT_S)
            if delay_s:
                time.sleep(delay_s)
            with suppress(BrokenPipeError, ConnectionResetError):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    served.url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield served
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _is_object_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _bound_port(sock: socket.socket) -> int:
    address = object_of(sock.getsockname)
    assert _is_object_tuple(address) and len(address) >= 2 and isinstance(address[1], int)
    return address[1]


def _accept_socket(listener: socket.socket) -> socket.socket:
    accepted = object_of(listener.accept)
    assert (
        _is_object_tuple(accepted) and len(accepted) >= 1 and isinstance(accepted[0], socket.socket)
    )
    return accepted[0]


# meiva:note
# A loopback listener that accepts every connection and closes it without answering: a client's
# request is read and then the peer vanishes mid-exchange (`httpx.RemoteProtocolError`).
@contextmanager
def serve_hangup() -> Generator[str]:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(0.05)
    stopping = threading.Event()

    def accept_and_close() -> None:
        while not stopping.is_set():
            try:
                connection = _accept_socket(listener)
            except TimeoutError:
                continue
            connection.recv(65536)
            connection.close()

    thread = threading.Thread(target=accept_and_close)
    thread.start()
    try:
        yield f"http://127.0.0.1:{_bound_port(listener)}"
    finally:
        stopping.set()
        thread.join()
        listener.close()


# meiva:note
# A loopback URL whose port this session leases and nothing listens on: a dial of it is refused.
def closed_port_url() -> str:
    port = port_lease.lease_ports(1, rng=random.SystemRandom())[0]
    return f"http://127.0.0.1:{port}"


# meiva:note
# Serve an assembled ASGI application on a loopback port; yield its base URL.
#
# For a client under test that must dial a real listener whose answers are a real
# application's. The application's own startup has already run (a test client context
# entered by the caller), so this server runs without its own lifespan.
@contextmanager
def serve_asgi(app: ASGIApp) -> Generator[str]:
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", log_level="warning")
    )
    thread = threading.Thread(target=server.run)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            server.should_exit = True
            thread.join()
            raise RuntimeError("the ASGI test server did not start")
        time.sleep(0.01)
    port = _bound_port(server.servers[0].sockets[0])
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join()
