from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

import pytest

from base.api_contracts.host.status import RemoteBridgeHealth
from base.paths import computer_mcp_socket
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.cli.commands.agents.computer import cmd_computer_list, cmd_computer_release
from meiva_meta_harness.host.tests.short_tmp import short_tmp as short_tmp

_SAMPLE_TOML = """
[hosts.win-desktop]
os = "windows"
ssh_host = "win-desktop"
helper_port = 18792
local_port = 18792
token_file = "/secret/path/win-desktop.token"
notes = "Win11 · RTX 2060 · CC4 / Headshot"

[hosts.winlab]
os = "windows"
ssh_host = "winlab"
notes = "On-demand lab box"
"""


_REMOTE_HEALTH = {
    "ok": True,
    "session": {"pid": 10, "session_id": 1, "desktop_name": "Default", "desktop_interactive": True},
    "session_aborted": False,
    "overlay_visible": True,
    "lease_holder": "meiva-agent-7507",
}


def _fake_ssh_probe(url: str) -> RemoteBridgeHealth | None:
    if url == "http://127.0.0.1:18792":
        return RemoteBridgeHealth.model_validate(_REMOTE_HEALTH)
    return None


def test_computer_list_table_hides_secrets_and_self(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _ = (tmp_path / "remote_hosts.toml").write_text(_SAMPLE_TOML, encoding="utf-8")
    rc = cmd_computer_list(
        home=tmp_path,
        platform_system="linux",
        local_machine="ubuntu",
        ssh_health_probe=_fake_ssh_probe,
        json_output=False,
    )
    assert rc == 0
    table_out = capsys.readouterr().out
    for expected in (
        "TARGET",
        "HELD_BY",
        "ssh://win-desktop",
        "meiva-agent-7507",
        "ssh://winlab",
        "configured (on-demand ssh)",
    ):
        assert expected in table_out
    for forbidden in ("win-desktop.token", "/secret/path"):
        assert forbidden not in table_out


def test_computer_list_json_output_schema(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _ = (tmp_path / "remote_hosts.toml").write_text(_SAMPLE_TOML, encoding="utf-8")
    rc_json = cmd_computer_list(
        home=tmp_path,
        platform_system="linux",
        local_machine="ubuntu",
        ssh_health_probe=_fake_ssh_probe,
        json_output=True,
    )
    assert rc_json == 0
    raw_json = capsys.readouterr().out
    assert "win-desktop.token" not in raw_json
    rows = json.loads(raw_json)
    by_target = {r["target"]: r for r in rows}
    assert set(by_target) == {"ssh://win-desktop", "ssh://winlab"}
    assert by_target["ssh://win-desktop"] == {
        "target": "ssh://win-desktop",
        "os": "windows",
        "status": "online",
        "held_by": "meiva-agent-7507",
        "notes": "Win11 · RTX 2060 · CC4 / Headshot",
        "browser_status": "unprobed (SSH)",
    }
    assert by_target["ssh://winlab"]["held_by"] is None


def test_computer_release_forwards_optional_host(
    short_tmp: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sock = computer_mcp_socket(short_tmp)
    sock.parent.mkdir(parents=True)
    seen: list[dict[str, object]] = []
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock))
    listener.listen(1)

    def serve() -> None:
        conn, _ = listener.accept()
        with conn:
            seen.append(json.loads(conn.makefile("rb").readline()))
            payload = json.dumps({"released": 7507})
            conn.sendall(
                (
                    json.dumps({"ok": True, "result": {"content": [{"text": payload}]}}) + "\n"
                ).encode()
            )

    t = threading.Thread(target=serve)
    t.start()
    try:
        rc = cmd_computer_release(home=short_tmp, host="ssh://win-desktop")
    finally:
        t.join(timeout=5)
        listener.close()

    assert rc == 0
    assert seen == [
        {
            "id": 1,
            "method": "call_tool",
            "tool": "release_control",
            "args": {"force": True, "host": "ssh://win-desktop"},
        }
    ]
    assert capsys.readouterr().out == "released the screen from an agent\n"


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
            result = {
                "local_available": True,
                "holder": str(agent_uuid(101)),
                "holders": {"local": str(agent_uuid(101))},
            }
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
