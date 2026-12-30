from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

_HOSTED = "0198c1a0-0000-7000-8000-000000000001"
_BRIDGED = "0198c1a0-0000-7000-8000-000000000002"
_REMOTE = "0198c1a0-0000-7000-8000-000000000003"
_CLOUD = "0198c1a0-0000-7000-8000-000000000004"


@pytest.fixture
def path_gateway(tmp_path: Path) -> Iterator[Path]:
    def row(agent: str, alias: int, node: str, harness: str, workspace: bool) -> dict[str, object]:
        return {
            "agent": agent,
            "alias": alias,
            "node": node,
            "harness": harness,
            "has_workspace": workspace,
            "display_to_user": True,
            "label": None,
            "last_active_at": None,
        }

    roster = {
        "agents": [
            row(_HOSTED, 42, "macmini", "meiva", True),
            row(_BRIDGED, 43, "macmini", "codex", True),
            row(_REMOTE, 44, "company-mini", "codex", True),
            row(_CLOUD, 45, "macmini", "codex", False),
        ],
        "unavailable_hosts": [],
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if (
                self.path != "/api/agents"
                or self.headers.get("Authorization") != "Bearer " + "a" * 40
            ):
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            _ = self.wfile.write(json.dumps(roster).encode())

    host = tmp_path / "host"
    host.mkdir()
    token = host / "meiva.token"
    _ = token.write_text("a" * 40)
    token.chmod(0o600)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        deploy = {
            "python_bin": "/usr/bin/python3",
            "uv_bin": "/usr/local/bin/uv",
            "host_label": "meiva.agent-host",
            "browser_port": server.server_port,
            "meiva_home": str(tmp_path / "agent data"),
            "host": {"browser_session_db": str(host / "sessions.sqlite3")},
        }
        _ = (host / "host.json").write_text(json.dumps({"node": "macmini", "deploy": deploy}))
        runner = Thread(target=server.serve_forever)
        runner.start()
        try:
            yield host
        finally:
            server.shutdown()
            runner.join()


def _run_path(host: Path, target: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed interpreter and fixture arguments
        [sys.executable, "-m", "mmhr.cli.main", "agents", "path", target],
        env={
            "HOME": str(host.parent),
            "MEIVA_NODE_HOME": str(host),
            "MEIVA_HOME": str(host.parent / "caller-home"),
            "MEIVA_WORKSPACE": str(host.parent / "spoofed"),
        },
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


@pytest.mark.parametrize(
    ("target", "agent"),
    [("42", _HOSTED), (_HOSTED, _HOSTED), ("43", _BRIDGED), (_BRIDGED, _BRIDGED)],
)
def test_agents_path_prints_the_local_workspace(
    path_gateway: Path, target: str, agent: str
) -> None:
    result = _run_path(path_gateway, target)
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{path_gateway.parent}/agent data/workspaces/{agent}\n"
    assert not result.stderr


@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ("44", f"Agent #44 ({_REMOTE}) is on host company-mini, not this host (macmini)."),
        (_CLOUD, f"Agent #45 ({_CLOUD}) has no local workspace (registered on host macmini)."),
        ("4", "no agent matches 4"),
    ],
)
def test_agents_path_refuses_a_target_without_a_local_workspace(
    path_gateway: Path, target: str, reason: str
) -> None:
    result = _run_path(path_gateway, target)
    assert result.returncode == 1
    assert not result.stdout
    assert result.stderr == f"meiva agents: {reason}\n"
