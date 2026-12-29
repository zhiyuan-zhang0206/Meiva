# meiva:note
# A real Unix-socket listener speaking the host SDK wire, for tests of an SDK call that reaches
# the host. The test scripts the answer per request and asserts the requests the listener
# received; the client under test dials the socket through its real transport.

from __future__ import annotations

import socket
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    HOST_SDK_REQUEST,
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
)
from base.host.env.agent_env import HOST_SCHEDULE_SDK_SOCKET_ENV, HOST_SDK_SOCKET_ENV

# None hangs up without a reply, as a host does when the connection is lost.
type HostSDKAnswer = Callable[[HostSDKRequest], HostSDKResult | HostSDKRefusal | None]


@dataclass(slots=True)
class HostSDKStub:
    path: Path
    requests: list[HostSDKRequest] = field(default_factory=list[HostSDKRequest])

    @property
    def environ(self) -> dict[str, str]:
        return {HOST_SDK_SOCKET_ENV: str(self.path)}

    # The environment of a host schedule process, whose SDK calls dial the schedule socket.
    @property
    def schedule_environ(self) -> dict[str, str]:
        return {HOST_SCHEDULE_SDK_SOCKET_ENV: str(self.path)}


def _serve(
    server: socket.socket, stub: HostSDKStub, answer: HostSDKAnswer, stop: threading.Event
) -> None:
    while not stop.is_set():
        try:
            conn = server.accept()[0]
        except TimeoutError:
            continue
        except OSError:
            return
        conn.settimeout(5)
        with conn, conn.makefile("rb") as reader:
            request = HOST_SDK_REQUEST.validate_json(reader.readline())
            stub.requests.append(request)
            reply = answer(request)
            if reply is not None:
                conn.sendall(reply.model_dump_json().encode() + b"\n")


@contextmanager
def host_sdk_stub(answer: HostSDKAnswer) -> Generator[HostSDKStub]:
    # A Unix socket path is limited to about 100 bytes, so the listener lives under /tmp.
    with TemporaryDirectory(prefix="meiva-sdk-stub-", dir="/tmp") as directory:
        path = Path(directory) / "host.sock"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(path))
        server.listen(4)
        server.settimeout(0.05)
        stub, stop = HostSDKStub(path), threading.Event()
        thread = threading.Thread(target=_serve, args=(server, stub, answer, stop), daemon=True)
        thread.start()
        try:
            yield stub
        finally:
            stop.set()
            thread.join(timeout=3)
            server.close()
