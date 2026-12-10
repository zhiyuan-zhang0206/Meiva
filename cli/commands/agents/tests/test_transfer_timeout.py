from __future__ import annotations

import socket
import threading

import pytest

from base.cluster.machine import GatewayAccess
from cli.commands.agents.control import cmd_agents_transfer


def test_a_transfer_that_outlasts_the_clients_wait_says_how_to_read_its_outcome(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with socket.create_server(("127.0.0.1", 0)) as silent:
        accepted: list[socket.socket] = []
        threading.Thread(target=lambda: accepted.append(silent.accept()[0]), daemon=True).start()
        access = GatewayAccess(
            gateway_url=f"http://127.0.0.1:{silent.getsockname()[1]}",
            cluster_secret="test-secret",  # noqa: S106
            remote_plane=False,
            machine_token=None,
            launcher_profile=None,
            gateway_home=False,
        )

        status = cmd_agents_transfer(
            access,
            9413,
            to_machine="main-mini",
            operation_key="move-9413",
            message=None,
            timeout_s=0.3,
        )

    assert status == 1
    err = capsys.readouterr().err
    assert "may still finish" in err
    assert "--operation-key move-9413" in err
    for conn in accepted:
        conn.close()
