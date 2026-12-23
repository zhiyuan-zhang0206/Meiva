# meiva:note
# The suite must not act on the deployment that started it. An agent session carries the socket
# of its live Host, so a test that means "no host connection" would otherwise open real shells
# and send real requests there.

from __future__ import annotations

import os
import socket
import sys
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from base.host.env import agent_env
from base.host.proc import run_bounded
from tests.fixtures.env_bootstrap import RUNNER_SWITCHES

_REPO = Path(__file__).resolve().parents[3]
_PROBE = Path(__file__).with_name("child_env_bootstrap_launcher_env.py")

# These call the SDK expecting no Host, so they dial whatever socket the environment names.
_HOSTLESS_TESTS = (
    "tests/components/meiva/sdk/tests/namespaces/agents/test_schedule_process_refusals.py",
    "tests/components/meiva/sdk/tests/namespaces/shell/test_validation_shell.py"
    "::TestShellSessionsNeedTheAgentHost",
)


def _launcher_env(extra: Mapping[str, str]) -> dict[str, str]:
    """This process's environment without its own pytest run, plus what a launcher adds."""
    kept = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_CORE_"))}
    return {**kept, **extra}


def test_no_launcher_variable_reaches_the_suite_or_its_children() -> None:
    names = (
        agent_env.AGENT_ID_ENV,
        agent_env.HOST_SDK_SOCKET_ENV,
        "MEIVA_NODE_HOME",
        "MEIVA_API_TOKEN",
        "MEIVA_A_NAME_NOBODY_LISTED",
    )
    invented = {name: f"/invented/{name}" for name in (*names, *RUNNER_SWITCHES)}
    result = run_bounded(
        [sys.executable, str(_PROBE)],
        env=_launcher_env(invented),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    inherited = [entry.partition("=") for entry in result.stdout.split("\0")]
    survived = {name for name, _, value in inherited if value.startswith("/invented/")}
    assert survived == RUNNER_SWITCHES


@contextmanager
def _recording_socket() -> Generator[tuple[Path, list[int]]]:
    connections: list[int] = []
    # A Unix socket path is limited to about 100 bytes, so the listener lives under /tmp.
    with TemporaryDirectory(prefix="meiva-live-host-", dir="/tmp") as directory:
        path = Path(directory) / "host.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(path))
            server.listen()

            def record() -> None:
                while True:
                    connection = server.accept()[0]
                    with connection:
                        if connection.recv(1) == b"q":
                            return
                        connections.append(1)

            listener = Thread(target=record, daemon=True)
            listener.start()
            try:
                yield path, connections
            finally:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as last:
                    last.connect(str(path))
                    last.sendall(b"q")
                listener.join(timeout=10)
                assert not listener.is_alive()


def test_a_run_started_inside_an_agent_session_never_dials_its_host() -> None:
    with _recording_socket() as (path, connections):
        sockets: dict[str, str] = dict.fromkeys(
            (
                agent_env.HOST_SDK_SOCKET_ENV,
                agent_env.HOST_SCHEDULE_SDK_SOCKET_ENV,
                agent_env.CHROME_MCP_SOCKET_ENV,
                agent_env.COMPUTER_MCP_SOCKET_ENV,
            ),
            str(path),
        )
        result = run_bounded(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *_HOSTLESS_TESTS],
            env=_launcher_env(sockets),
            cwd=_REPO,
            capture_output=True,
            text=True,
            timeout=120,
        )
    assert result.returncode == 0, result.stdout + result.stderr
    assert connections == []
