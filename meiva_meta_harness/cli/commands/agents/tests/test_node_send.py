from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from meiva_meta_harness.cli.commands.agents.node_client import run_node_command
from meiva_meta_harness.cli.commands.agents.node_questions import node_operation_key
from meiva_meta_harness.cli.commands.agents.parsers import add_agents_parser, node_connection

_OBJECT: TypeAdapter[dict[str, object]] = TypeAdapter(dict[str, object])


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    add_agents_parser(parser.add_subparsers(dest="cmd"))
    return parser.parse_args(argv)


def _serve(tmp_path: Path, received: list[object]) -> tuple[ThreadingHTTPServer, Thread, Path]:
    token_file = tmp_path / "meiva.token"
    _ = token_file.write_text("a" * 40)
    token_file.chmod(0o600)

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = _OBJECT.validate_json(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, body))
            reply = {
                "agent": "0190a000-0000-7000-8000-000000000001",
                "operation_key": body["operation_key"],
                "digest": "a" * 64,
                "inbox_id": 7,
                "inbox_operation_id": "b" * 64,
                "inserted": True,
            }
            self.send_response(200)
            self.end_headers()
            _ = self.wfile.write(json.dumps(reply).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    runner = Thread(target=server.serve_forever)
    runner.start()
    config = tmp_path / "connection.json"
    _ = config.write_text(
        json.dumps({"url": f"http://127.0.0.1:{server.server_port}", "token_file": str(token_file)})
    )
    return server, runner, config


def test_agents_send_defaults_to_steer_and_queue_flag_requests_queue(tmp_path: Path) -> None:
    received: list[object] = []
    server, runner, config = _serve(tmp_path, received)
    try:
        for extra in ([], ["--queue"]):
            args = _parse(
                [
                    "agents",
                    "--node-config",
                    str(config),
                    "send",
                    "42",
                    "hello",
                    "--client-message-id",
                    "op-1",
                    *extra,
                ]
            )
            args.node_operation_id = None
            assert run_node_command(args) == 0
    finally:
        server.shutdown()
        runner.join(5)
    assert received == [
        (
            "/api/agents/42/inbox",
            {"operation_key": "op-1", "content": "hello", "delivery": "steer"},
        ),
        (
            "/api/agents/42/inbox",
            {"operation_key": "op-1", "content": "hello", "delivery": "queue"},
        ),
    ]


def test_a_send_that_does_not_finish_names_the_key_to_try_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    operation = UUID("00000000-0000-4000-8000-000000000001")
    server, runner, config = _serve(tmp_path, [])
    server.shutdown()
    runner.join(5)
    server.server_close()
    args = _parse(["agents", "--node-config", str(config), "send", "42", "hello"])
    args.node_operation_id = operation
    assert run_node_command(args) != 0
    assert f"--client-message-id {node_operation_key(operation)}\n" in capsys.readouterr().err


def test_host_discovery_uses_host_json_token_and_browser_port(tmp_path: Path) -> None:
    received: list[object] = []
    server, runner, _config = _serve(tmp_path, received)
    host_home = tmp_path / "host"
    host_home.mkdir()
    token_file = host_home / "meiva.token"
    _ = token_file.write_text("a" * 40)
    token_file.chmod(0o600)
    _ = (host_home / "host.json").write_text(
        json.dumps(
            {
                "deploy": {
                    "python_bin": "/usr/bin/python3",
                    "uv_bin": "/usr/local/bin/uv",
                    "host_label": "meiva.agent-host",
                    "browser_port": server.server_port,
                    "host": {"browser_session_db": str(host_home / "state" / "sessions.sqlite3")},
                },
            }
        )
    )
    env = {"MEIVA_NODE_HOME": str(host_home)}
    try:
        connection = node_connection(["agents", "send", "42", "hello"], env, user_home=tmp_path)
        assert connection is not None
        parser = argparse.ArgumentParser()
        add_agents_parser(parser.add_subparsers(dest="cmd"))
        args = parser.parse_args(
            [
                *connection[0],
                "--client-message-id",
                "op-1",
            ]
        )
        args.node_connection = connection[1]
        args.node_operation_id = None
        assert run_node_command(args) == 0
    finally:
        server.shutdown()
        runner.join(5)
    assert received == [
        (
            "/api/agents/42/inbox",
            {"operation_key": "op-1", "content": "hello", "delivery": "steer"},
        )
    ]
