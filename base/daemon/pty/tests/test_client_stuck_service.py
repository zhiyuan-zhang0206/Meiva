"""A service that is alive but takes no connection is not a service that is down.

Its listen backlog is full. Linux then holds back a connect, and macOS refuses it with the same
error as a socket file whose service is gone.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from base.daemon.pty import client
from base.daemon.pty.wire import protocol
from base.paths.tests.homes import short_unit_home as short_unit_home

_ANSWERS: dict[str, dict[str, object]] = {
    "ping": {"pid": 1},
    "has": {"alive": True},
    "list": {
        "sessions": [
            {
                "name": "meiva-test-alive",
                "pid": 4242,
                "create_time": 12.5,
                "starttime": None,
                "cmd": "bash -l -i",
                "cwd": "/",
                "started_at": 13.5,
            }
        ]
    },
    "kill": {"mode": "forced", "interrupted": True},
}

_QUERIES: list[tuple[Callable[[Path], object], object]] = [
    (lambda path: client.has_session("meiva-test-alive", socket_path=path), True),
    (
        lambda path: [info.name for info in client.list_sessions(socket_path=path)],
        ["meiva-test-alive"],
    ),
    (lambda path: client.service_available(socket_path=path), True),
    (
        lambda path: client.kill("meiva-test-alive", graceful=False, socket_path=path),
        client.KillVerdict("forced", interrupted=True),
    ),
]


class StuckService:
    """A listener whose backlog is full, until `serve` takes the connections."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(path))
        self._listener.listen(1)
        self._waiting: list[socket.socket] = []
        while self._fill():
            pass

    def _fill(self) -> bool:
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._waiting.append(conn)
        conn.setblocking(False)
        return conn.connect_ex(str(self.path)) == 0

    def _hang_up(self) -> None:
        for conn in self._waiting:
            conn.close()

    def serve(self) -> None:
        """Drop the connections that filled the backlog, then answer one request."""
        self._hang_up()
        self._listener.settimeout(5)
        while True:
            accepted: tuple[socket.socket, object] = self._listener.accept()
            with accepted[0] as conn:
                line = protocol.read_line(conn)
                if line is None:
                    continue
                request = protocol.decode_object(line)
                answer = _ANSWERS[str(request["method"])]
                conn.sendall(protocol.encode(protocol.ok(request["id"], answer)))
                return

    def close(self) -> None:
        self._hang_up()
        self._listener.close()


@pytest.fixture
def stuck(unit_home: Path) -> Iterator[StuckService]:
    service = StuckService(unit_home / "service.sock")
    yield service
    service.close()


def test_a_request_to_a_stuck_service_fails_within_its_timeout(stuck: StuckService) -> None:
    raised: list[Exception] = []

    def ask() -> None:
        try:
            _ = client.request("ping", socket_path=stuck.path, timeout=0.2)
        except client.ServiceUnavailableError as exc:
            raised.append(exc)

    # A connect without a limit is not one the test can interrupt.
    asking = threading.Thread(target=ask, daemon=True)
    asking.start()
    asking.join(timeout=10)
    assert not asking.is_alive(), "the client still waits for the service"
    assert [type(exc) for exc in raised] == [client.ServiceUnavailableError]


@pytest.mark.parametrize(("query", "answer"), _QUERIES, ids=["has", "list", "available", "kill"])
def test_a_query_waits_for_a_busy_service_instead_of_reading_it_as_absent(
    stuck: StuckService, query: Callable[[Path], object], answer: object
) -> None:
    serving = threading.Timer(0.3, stuck.serve)
    serving.start()
    try:
        assert query(stuck.path) == answer
    finally:
        serving.join(timeout=15)


def test_a_socket_file_whose_service_died_holds_no_sessions(unit_home: Path) -> None:
    path = unit_home / "service.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen(1)
    assert path.is_socket()
    with pytest.raises(client.ServiceDownError):
        _ = client.request("ping", socket_path=path)
    assert client.has_session("meiva-test-gone", socket_path=path) is False
    assert client.list_sessions(socket_path=path) == []
    assert client.service_available(socket_path=path) is False
    assert client.kill("meiva-test-gone", graceful=True, socket_path=path).mode == "noop"
