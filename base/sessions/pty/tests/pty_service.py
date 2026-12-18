"""A real pty-sessions service under the test's home: the `pty_service` fixture.

Registered by the packages whose tests run real shells; tests elsewhere that
need one import the names from here. The service is a subprocess exactly as
root launches it (`python -m services.agent_runner.pty_sessions.daemon`), pinned to the
test's `MEIVA_HOME`, so a session survives its creating *test process's clients*
the way it survives an agent host, and a service crash is a real SIGKILL. The
service's `HOME` is the test home too: its login shells read no operator
profile.
"""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from base.paths import meiva_home, run_dir
from base.sessions.pty import client, protocol
from base.sessions.pty.paths import fallback_dir, service_socket_path

REPO = Path(__file__).resolve().parents[4]

_READY_TIMEOUT_S = 20.0
_STOP_TIMEOUT_S = 30.0


# meiva:note
# The run directory and service socket of the test process's own home: what a test that
# dials the service its fixture started under `MEIVA_HOME` hands the client.
def service_run() -> Path:
    return run_dir(meiva_home())


def service_socket() -> Path:
    return service_socket_path(service_run())


# meiva:note
# A test's service socket lives in the test's own directory, never in the user's shared
# `/tmp/meiva-pty-<uid>` fallback that live services also use; a home short enough keeps
# it there (`short_unit_home`, `short_tmp`).
def _assert_not_shared(socket_path: Path) -> None:
    assert socket_path.parent != fallback_dir(), (
        f"{socket_path} is in the shared pty fallback directory: give the test a short home "
        "(base.paths.tests.homes.short_unit_home, or base.host.tests.short_tmp)"
    )


class PtyServiceProcess:
    """The service subprocess of one test home; `start` it again after a crash."""

    def __init__(self, home: Path, env: dict[str, str] | None = None) -> None:
        self.home = home
        self.extra_env = env or {}
        self.log = home / "pty-sessions-service.log"
        self.process: subprocess.Popen[bytes] | None = None

    @property
    def pid(self) -> int:
        assert self.process is not None, "the service was never started"
        return self.process.pid

    def start(self) -> None:
        assert self.process is None or self.process.poll() is not None, "already running"
        _assert_not_shared(service_socket_path(run_dir(self.home)))
        env = {**os.environ, "MEIVA_HOME": str(self.home), "HOME": str(self.home), **self.extra_env}
        with self.log.open("ab") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "services.agent_runner.pty_sessions.daemon"],
                cwd=REPO,
                env=env,
                stdout=log,
                stderr=log,
            )
        deadline = time.monotonic() + _READY_TIMEOUT_S
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise AssertionError(f"pty-sessions exited at startup:\n{self.output()}")
            with contextlib.suppress(client.ServiceUnavailableError):
                client.request("ping", socket_path=service_socket_path(run_dir(self.home)))
                return
            time.sleep(0.02)
        raise AssertionError(f"pty-sessions never answered a ping:\n{self.output()}")

    def output(self) -> str:
        return self.log.read_text(errors="replace") if self.log.exists() else ""

    def signal(self, sig: int) -> None:
        assert self.process is not None
        self.process.send_signal(sig)

    def wait(self, timeout: float = _STOP_TIMEOUT_S) -> int:
        assert self.process is not None
        return self.process.wait(timeout=timeout)

    def stop(self) -> None:
        """SIGTERM the service (it closes its sessions first); SIGKILL if it hangs."""
        proc = self.process
        if proc is None or proc.poll() is not None:
            return
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=_STOP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


class FakePtyService:
    """A stand-in pty-sessions service: answers every request with a fixed session list.

    For tests of read-only scans that must not start (or create a home for) a real
    service; bound at the path the scan computes for the home's run directory.
    """

    def __init__(self, path: Path, sessions: list[dict[str, Any]]) -> None:
        _assert_not_shared(path)
        path.unlink(missing_ok=True)
        self._path = path
        self._sessions = sessions
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(path))
        self._server.listen(8)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            with conn:
                line = protocol.read_line(conn)
                if line is None:
                    continue
                request = protocol.decode_object(line)
                conn.sendall(
                    protocol.encode(protocol.ok(request["id"], {"sessions": self._sessions}))
                )

    def close(self) -> None:
        self._server.close()
        self._thread.join(timeout=5)
        with contextlib.suppress(OSError):
            self._path.unlink()


# meiva:note
# A one-request proxy keeps a client request outside the daemon until a test
# explicitly releases it. It proves boundaries where a client loses the reply
# or a daemon generation changes while the transport still owns a valid `new`.
class DelayedNewProxy:
    def __init__(self, path: Path, upstream: Path) -> None:
        path.unlink(missing_ok=True)
        self._path = path
        self._upstream = upstream
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(path))
        self._listener.listen(1)
        self.accepted = threading.Event()
        self.release = threading.Event()
        self.completed = threading.Event()
        self.error: BaseException | None = None
        self.response: dict[str, object] | None = None
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        try:
            conn, _address = self._listener.accept()
            with conn:
                line = protocol.read_line(conn)
                assert line is not None
                self.accepted.set()
                assert self.release.wait(timeout=5.0), "test did not release delayed PTY request"
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as upstream:
                    upstream.connect(str(self._upstream))
                    upstream.sendall(line + b"\n")
                    response = protocol.read_line(upstream)
                assert response is not None
                self.response = protocol.decode_object(response)
                with contextlib.suppress(OSError):
                    conn.sendall(protocol.encode(self.response))
        except BaseException as exc:
            self.error = exc
        finally:
            self.completed.set()

    def close(self) -> None:
        self.release.set()
        self._listener.close()
        self._thread.join(timeout=5.0)
        self._path.unlink(missing_ok=True)


@pytest.fixture
def pty_service(unit_home: Path) -> Iterator[PtyServiceProcess]:
    """A running pty-sessions service in this test's home; its sessions die with the test."""
    service = PtyServiceProcess(unit_home)
    service.start()
    yield service
    with contextlib.suppress(client.ServiceUnavailableError, client.ServiceError):
        client.close_all(grace_s=0.5, kill_s=2.0, socket_path=service_socket())
    service.stop()
    service_socket().unlink(missing_ok=True)
