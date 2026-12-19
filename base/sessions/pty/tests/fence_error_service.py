from __future__ import annotations

import socket
import threading
from collections.abc import Generator
from contextlib import contextmanager

from base.sessions.pty import protocol
from base.sessions.pty.tests.pty_service import service_socket


# meiva:note
# A pty-sessions endpoint whose fence RPC refuses with `error`; other methods are
# unexpected in a test that checks fence refusal propagation.
@contextmanager
def fence_error_service(error: str) -> Generator[list[str]]:
    path = service_socket()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    calls: list[str] = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen()
        listener.settimeout(0.1)
        stop = threading.Event()

        def serve() -> None:
            while not stop.is_set():
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    continue
                with conn:
                    line = protocol.read_line(conn)
                    assert line is not None
                    req = protocol.decode_object(line)
                    method = str(req["method"])
                    calls.append(method)
                    assert method == "fence_agent_shells", method
                    conn.sendall(
                        protocol.encode(protocol.err(req["id"], protocol.BAD_REQUEST, error))
                    )

        thread = threading.Thread(target=serve)
        thread.start()
        try:
            yield calls
        finally:
            stop.set()
            thread.join(timeout=5)
            path.unlink(missing_ok=True)
