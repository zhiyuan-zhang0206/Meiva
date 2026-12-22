from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

import pytest

from base.paths import computer_mcp_socket
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.cli.commands.agents.computer import cmd_computer_list
from meiva_meta_harness.host.tests.short_tmp import short_tmp as short_tmp


def test_computer_list_without_a_desktop_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cmd_computer_list(home=tmp_path, platform_system="linux") == 0
    assert capsys.readouterr().out == "No computer-use targets available. Start computer-mcp.\n"


def test_computer_list_reads_the_daemon_status_contract(
    short_tmp: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sock = computer_mcp_socket(short_tmp)
    sock.parent.mkdir(parents=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock))
    listener.listen(1)

    def serve() -> None:
        conn, _ = listener.accept()
        with conn:
            _ = conn.makefile("rb").readline()
            result = {"local_available": True, "holder": str(agent_uuid(101))}
            conn.sendall((json.dumps({"id": 1, "ok": True, "result": result}) + "\n").encode())

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        rc = cmd_computer_list(
            home=short_tmp,
            platform_system="darwin",
            local_machine="macbook",
            local_browser_available=False,
            json_output=True,
        )
    finally:
        thread.join(timeout=5)
        listener.close()

    assert rc == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows == [
        {
            "target": "local",
            "os": "macos",
            "status": "online",
            "held_by": f"agent:{agent_uuid(101)}",
            "notes": "local desktop (macbook)",
            "browser_status": "offline",
        }
    ]
