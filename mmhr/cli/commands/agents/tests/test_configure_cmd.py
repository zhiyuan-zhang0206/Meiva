import argparse
import json
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from base.host.boundary.options import options
from base.host.boundary.untyped import object_of
from mmhr.cli.commands.agents.parsers import add_agents_parser, node_connection


def test_configure_sends_authenticated_host_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    received: list[tuple[str, str | None, object]] = []
    waiting = {"harness": "codex", "model": "gpt-6.3-astra", "reasoning_effort": "xhigh"}
    replies = iter([{"pending_runtime": waiting}, {"pending_runtime": None}])
    said: list[bool] = []

    def run(*flags: str) -> None:
        _run(tmp_path, *flags)
        said.append("takes effect when the running turn ends" in capsys.readouterr().err)

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append(
                (self.path, self.headers.get("Authorization"), object_of(json.loads, body))
            )
            self.send_response(200)
            self.end_headers()
            _ = self.wfile.write(json.dumps(next(replies)).encode())

    token_file = tmp_path / "meiva.token"
    _ = token_file.write_text("a" * 40)
    token_file.chmod(0o600)
    with ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as server:
        runner = Thread(target=server.serve_forever)
        runner.start()
        try:
            _ = (tmp_path / "host.json").write_text(json.dumps({"port": server.server_port}))
            run(
                "--model",
                "gpt-6.3-astra",
                "--reasoning-effort",
                "xhigh",
                "--message",
                "Resume with the results",
            )
            run("--clear", "--message", "Use the birth settings")
        finally:
            server.shutdown()
            runner.join(5)
    assert said == [True, False]
    assert received == [
        (
            "/host-local/agents/runtime",
            "Bearer " + "a" * 40,
            {
                "agent": 305,
                "override": {
                    "harness": None,
                    "model": "gpt-6.3-astra",
                    "reasoning_effort": "xhigh",
                },
                "message": "Resume with the results",
            },
        ),
        (
            "/host-local/agents/runtime",
            "Bearer " + "a" * 40,
            {"agent": 305, "override": None, "message": "Use the birth settings"},
        ),
    ]


@dataclass(frozen=True)
class _HandlerOptions:
    func: Callable[[argparse.Namespace], int]


def _run(home: Path, *flags: str) -> None:
    connection = node_connection(
        ["agents", "configure", "305", *flags],
        {"MEIVA_NODE_HOME": str(home)},
        user_home=home,
    )
    assert connection is not None
    parser = argparse.ArgumentParser()
    add_agents_parser(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(connection[0])
    assert options(args, _HandlerOptions).func(args) == 0
