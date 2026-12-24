from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from meiva_meta_harness.browser_http.contracts.receipts import CompactQueuedReceipt, SendReceipt
from meiva_meta_harness.cli.commands.agents.node_client import run_node_command
from meiva_meta_harness.cli.commands.agents.node_questions import node_operation_key
from meiva_meta_harness.cli.commands.agents.parsers import add_agents_parser
from meiva_meta_harness.host.host_bootstrap import LocalHostConnection

_AGENT = UUID("0190a000-0000-7000-8000-000000000001")
_OBJECT: TypeAdapter[dict[str, object]] = TypeAdapter(dict[str, object])


def _parse(argv: list[str], connection: LocalHostConnection) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    add_agents_parser(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(argv)
    args.node_connection = connection
    return args


def _serve(
    tmp_path: Path, received: list[object]
) -> tuple[ThreadingHTTPServer, Thread, LocalHostConnection]:
    token_file = tmp_path / "meiva.token"
    _ = token_file.write_text("a" * 40)
    token_file.chmod(0o600)

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = _OBJECT.validate_json(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, body))
            key = str(body["operation_key"])
            compact = body["content"] == "/compact"
            reply = (
                CompactQueuedReceipt(kind="compact_queued", agent=_AGENT, operation_key=key)
                if compact
                else SendReceipt(
                    agent=_AGENT,
                    operation_key=key,
                    digest="a" * 64,
                    inbox_id=7,
                    inbox_operation_id="b" * 64,
                    inserted=True,
                )
            )
            self.send_response(202 if compact else 200)
            self.end_headers()
            _ = self.wfile.write(reply.model_dump_json().encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    runner = Thread(target=server.serve_forever)
    runner.start()
    return server, runner, LocalHostConnection(token_file, server.server_port)


def test_agents_send_defaults_to_steer_and_queue_flag_requests_queue(tmp_path: Path) -> None:
    received: list[object] = []
    server, runner, connection = _serve(tmp_path, received)
    try:
        for extra in ([], ["--queue"]):
            args = _parse(
                ["agents", "send", "42", "hello", "--client-message-id", "op-1", *extra],
                connection,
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


def test_a_compact_command_is_reported_as_queued(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server, runner, connection = _serve(tmp_path, [])
    try:
        args = _parse(
            ["agents", "send", "42", "/compact", "--client-message-id", "op-1"], connection
        )
        args.node_operation_id = None
        assert run_node_command(args) == 0
    finally:
        server.shutdown()
        runner.join(5)
    printed = CompactQueuedReceipt.model_validate_json(capsys.readouterr().out)
    assert (printed.agent, printed.operation_key) == (_AGENT, "op-1")


def test_a_send_that_does_not_finish_names_the_key_to_try_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    operation = UUID("00000000-0000-4000-8000-000000000001")
    server, runner, connection = _serve(tmp_path, [])
    server.shutdown()
    runner.join(5)
    server.server_close()
    args = _parse(["agents", "send", "42", "hello"], connection)
    args.node_operation_id = operation
    assert run_node_command(args) != 0
    assert f"--client-message-id {node_operation_key(operation)}\n" in capsys.readouterr().err
