"""What one client or one shell does must not stop the service from serving, or from stopping."""

from __future__ import annotations

import os
import signal
import socket
from pathlib import Path

from meiva.support.sessions.pty import client, protocol
from meiva_meta_harness.pty_sessions.tests.client.pty_shells import new, wait_for
from meiva_meta_harness.pty_sessions.tests.pty_service import PtyServiceProcess, service_socket
from meiva_meta_harness.pty_sessions.tests.pty_service import pty_service as pty_service


def test_an_initial_command_its_shell_does_not_read_yet_leaves_the_service_answering(
    pty_service: PtyServiceProcess, unit_home: Path
) -> None:
    """The profile's last line looks like a prompt, so the command is typed while the profile
    still runs and reads nothing: more lines of it than the terminal holds."""
    del pty_service
    os.mkfifo(unit_home / "gate")
    profile = unit_home / ".bash_profile"
    _ = profile.write_text(f"printf 'loading #'; read -r _ < {unit_home}/gate\n")
    _ = new(
        unit_home, "meiva-test-early-cmd", unit_home, cmd="\n".join(["echo " + "x" * 70] * 1500)
    )

    def typing() -> bool:
        _ = client.request("ping", socket_path=service_socket(unit_home), timeout=5)
        return "xxxx" in client.capture(
            "meiva-test-early-cmd", 200, scrollback=True, socket_path=service_socket(unit_home)
        )

    try:
        assert wait_for(typing), "the command was not typed while the profile ran"
        _ = client.request("ping", socket_path=service_socket(unit_home), timeout=5)
    finally:
        os.close(os.open(unit_home / "gate", os.O_RDWR))


def test_a_client_that_never_reads_its_answer_does_not_hold_up_the_stop(
    pty_service: PtyServiceProcess, unit_home: Path
) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as deaf:
        deaf.connect(str(service_socket(unit_home)))
        # The refusal names the method, so the answer is as large as the request: far more than
        # the socket holds.
        deaf.sendall(protocol.encode({"id": 1, "method": "x" * 900_000}))
        assert deaf.recv(1), "the answer has begun"
        pty_service.signal(signal.SIGTERM)
        assert pty_service.wait(timeout=15) == 0
