import sys
import time
from pathlib import Path

from base.paths import meiva_home
from meiva.support.sessions.backend import get_shell_backend
from meiva.support.sessions.pty import client
from meiva_meta_harness.pty_sessions.tests.pty_service import service_socket


def _stay_alive() -> None:
    sys.stdout.write("created\n")
    sys.stdout.flush()
    while True:
        time.sleep(1)


if __name__ == "__main__":
    scenario = sys.argv[1]
    if scenario == "agent_host":
        client.create_session(
            sys.argv[2],
            sys.argv[3],
            {},
            sys.argv[4],
            config=client.PtyClientConfig(socket_path=service_socket(meiva_home())),
        )
        _stay_alive()
    elif scenario == "backend_host":
        home = Path(sys.argv[3])
        assert get_shell_backend(home=home).new_session(sys.argv[2], "", home, env={})
        _stay_alive()
    elif scenario == "send":
        client.send(
            sys.argv[2], sys.argv[3].encode() + b"\r", socket_path=service_socket(meiva_home())
        )
    else:
        raise SystemExit(f"unknown scenario {scenario!r}")
