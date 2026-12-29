from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest

from base.daemon.pty import client
from base.daemon.pty.wire import protocol
from mmhr.host.tests.short_tmp import short_tmp as short_tmp


def test_a_zero_wait_gives_up_at_the_first_refusal(short_tmp: Path) -> None:
    with pytest.raises(client.ServiceDownError):
        client.request("ping", socket_path=short_tmp / "service.sock")


def test_a_service_that_comes_up_inside_the_wait_answers(short_tmp: Path) -> None:
    ready = threading.Event()
    served: list[str] = []

    def serve() -> None:
        time.sleep(0.3)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.settimeout(10.0)
            listener.bind(str(short_tmp / "service.sock"))
            listener.listen(1)
            ready.set()
            accepted: tuple[socket.socket, object] = listener.accept()
            conn = accepted[0]
            with conn:
                line = protocol.read_line(conn, limit=1 << 20)
                assert line is not None
                served.append(str(protocol.decode_object(line)["method"]))
                conn.sendall(protocol.encode({"id": 1, "ok": True, "data": {"up": True}}))

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        data = client.request("ping", socket_path=short_tmp / "service.sock", wait=5.0)
    finally:
        thread.join(timeout=10)
    assert ready.is_set()
    assert data == {"up": True}
    assert served == ["ping"]
