from __future__ import annotations

import contextlib
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import TypeGuard

import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva.support.sessions.pty import client, protocol
from meiva.support.sessions.pty.client import PtyClientConfig
from meiva_meta_harness.pty_sessions.tests.client import pty_shells as support
from meiva_meta_harness.pty_sessions.tests.pty_service import PtyServiceProcess, service_socket
from meiva_meta_harness.pty_sessions.tests.pty_service import pty_service as pty_service

pytestmark = pytest.mark.usefixtures("pty_service")


def _is_object_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _accept_socket(server: socket.socket) -> socket.socket:
    accepted = object_of(server.accept)
    assert (
        _is_object_tuple(accepted) and len(accepted) >= 1 and isinstance(accepted[0], socket.socket)
    )
    return accepted[0]


def _raw(home: Path, payload: bytes) -> dict[str, object]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(10)
        conn.connect(str(service_socket(home)))
        conn.sendall(payload)
        line = protocol.read_line(conn)
    assert line is not None
    return protocol.decode_object(line)


def test_ping_echoes_the_request_id(pty_service: PtyServiceProcess, unit_home: Path) -> None:
    response = _raw(unit_home, b'{"id": 4711, "method": "ping"}\n')
    assert response["id"] == 4711
    assert response["ok"] is True
    data = response["data"]
    assert is_object_dict(data) and data["pid"] == pty_service.pid


@pytest.mark.parametrize(
    ("payload", "needle"),
    [
        (b'{"id": 1, "method": "teleport"}\n', "unknown method"),
        (
            b'{"id": 4, "method": "new", "name": "Bad_Name", "cwd": "/tmp"}\n',
            "invalid session name",
        ),
        (b"[" * 200_000 + b"\n", "bad request"),
        (
            b'{"id": 5, "method": "close_all", "grace_s": NaN, "kill_s": 1}\n',
            "grace_s must be a finite non-negative number",
        ),
        (
            b'{"id": 6, "method": "close_all", "grace_s": 1, "kill_s": Infinity}\n',
            "kill_s must be a finite non-negative number",
        ),
        (
            b'{"id": 7, "method": "kill", "name": "nobody", "graceful": "no"}\n',
            "graceful must be a boolean",
        ),
        (
            b'{"id": 8, "method": "new", "name": "lost", "cwd": "/tmp", "cmd": "cat \\udc80"}\n',
            "cmd cannot be typed",
        ),
        (
            b'{"id": 9, "method": "new", "name": "lost", "cwd": "/tmp", "env": {"LANG": "\\ud800"}}\n',
            "cannot be forwarded",
        ),
    ],
    ids=["method", "name", "nesting", "nan", "infinity", "flag", "cmd", "env"],
)
def test_a_bad_request_is_answered_and_the_service_keeps_serving(
    unit_home: Path, payload: bytes, needle: str
) -> None:
    response = _raw(unit_home, payload)
    assert response["ok"] is False
    error = response["error"]
    assert isinstance(error, str) and needle in error
    assert client.request("ping", socket_path=service_socket(unit_home))["pid"]


def test_an_oversize_request_is_cut_off_without_wedging_the_service(unit_home: Path) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(10)
        conn.connect(str(service_socket(unit_home)))
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            conn.sendall(b"x" * (protocol.MAX_REQUEST_BYTES + 70000))
    assert client.request("ping", socket_path=service_socket(unit_home))["pid"]


def test_a_client_that_hangs_up_mid_request_does_not_hurt_the_service(unit_home: Path) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.connect(str(service_socket(unit_home)))
        conn.sendall(b'{"id": 9, "meth')
    assert client.request("ping", socket_path=service_socket(unit_home))["pid"]


def test_the_client_rejects_an_answer_to_another_request(
    pty_service: PtyServiceProcess, unit_home: Path
) -> None:
    pty_service.stop()
    path = service_socket(unit_home)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as fake:
        fake.bind(str(path))
        fake.listen(1)

        def answer_wrongly() -> None:
            conn = _accept_socket(fake)
            with conn:
                protocol.read_line(conn)
                conn.sendall(protocol.encode(protocol.ok("not-the-request-id")))

        responder = threading.Thread(target=answer_wrongly)
        responder.start()
        with pytest.raises(client.ServiceUnavailableError, match="answered request"):
            client.request("ping", socket_path=service_socket(unit_home))
        responder.join(timeout=10)
    path.unlink(missing_ok=True)


def test_queries_read_a_missing_service_as_no_sessions(unit_home: Path) -> None:
    assert client.has_session("meiva-test-anything", socket_path=service_socket(unit_home)) is False
    assert client.list_sessions(socket_path=service_socket(unit_home)) == []


def test_a_mutating_request_without_a_service_raises(
    pty_service: PtyServiceProcess,
    unit_home: Path,
) -> None:
    pty_service.stop()
    with pytest.raises(client.ServiceUnavailableError):
        support.new(
            unit_home,
            "meiva-test-nobody-home",
            unit_home,
            config=PtyClientConfig(connect_wait_s=0.2, socket_path=service_socket(unit_home)),
        )


def test_a_mutating_request_waits_for_a_service_that_is_still_starting(
    pty_service: PtyServiceProcess, unit_home: Path
) -> None:
    pty_service.stop()
    starter = threading.Timer(0.5, pty_service.start)
    starter.start()
    try:
        assert support.new(unit_home, "meiva-test-early-bird", unit_home) is True
    finally:
        starter.join()


def test_a_second_service_refuses_to_start_over_a_live_one(
    pty_service: PtyServiceProcess, unit_home: Path
) -> None:
    from meiva_meta_harness.pty_sessions.tests.pty_service import REPO

    env = {
        "MEIVA_NODE_HOME": str(pty_service.home),
        "MEIVA_HOME": str(pty_service.home / "meiva"),
        "PATH": "/usr/bin:/bin",
    }
    result = subprocess.run(
        [sys.executable, "-m", "meiva_meta_harness.pty_sessions.daemon"],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 1
    assert "another pty-sessions service holds" in result.stderr
    assert (
        client.request("ping", socket_path=service_socket(unit_home))["pid"] == pty_service.pid
    ), "the live service was disturbed"
