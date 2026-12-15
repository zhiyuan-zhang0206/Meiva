import argparse
import json
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from base.host.boundary.options import options
from base.host.boundary.untyped import object_of
from cli.commands.agents.parsers import add_agents_parser, node_connection


def test_configure_sends_authenticated_owner_request(tmp_path: Path) -> None:
    received: list[tuple[str, str | None, object]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append(
                (self.path, self.headers.get("Authorization"), object_of(lambda: json.loads(body)))
            )
            self.send_response(200)
            self.end_headers()
            _ = self.wfile.write(b"{}")

    token_file = tmp_path / "owner-token"
    _ = token_file.write_text("a" * 40)
    token_file.chmod(0o600)
    with ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as server:
        runner = Thread(target=server.serve_forever)
        runner.start()
        try:
            _ = (tmp_path / "node.json").write_text(
                json.dumps(
                    {
                        "port": server.server_port,
                        "local_token_file": str(token_file),
                    }
                )
            )
            _run(
                tmp_path,
                "--model",
                "gpt-6.3-astra",
                "--harness",
                "codex",
                "--reasoning-effort",
                "xhigh",
            )
            _run(tmp_path, "--clear")
        finally:
            server.shutdown()
            runner.join(5)
    assert received == [
        (
            "/owner-local/agents/runtime",
            "Bearer " + "a" * 40,
            {
                "agent": 405,
                "override": {
                    "harness": "codex",
                    "model": "gpt-6.3-astra",
                    "reasoning_effort": "xhigh",
                },
            },
        ),
        ("/owner-local/agents/runtime", "Bearer " + "a" * 40, {"agent": 405, "override": None}),
    ]


@dataclass(frozen=True)
class _HandlerOptions:
    func: Callable[[argparse.Namespace], int]


def _run(home: Path, *flags: str) -> None:
    connection = node_connection(
        ["agents", "configure", "405", *flags],
        {"MEIVA_NODE_HOME": str(home)},
        user_home=home,
    )
    assert connection is not None
    parser = argparse.ArgumentParser()
    add_agents_parser(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(connection[0])
    assert options(args, _HandlerOptions).func(args) == 0


@dataclass(frozen=True)
class _OwnerConfigOptions:
    owner_config: Path


def test_configure_parser_accepts_host_config_and_owner_config(tmp_path: Path) -> None:
    parser = argparse.ArgumentParser()
    add_agents_parser(parser.add_subparsers(dest="cmd"))

    host_cfg = tmp_path / "host-node.json"
    owner_cfg = tmp_path / "owner-node.json"

    host_args = parser.parse_args(
        ["agents", "configure", "405", "--host-config", str(host_cfg), "--model", "gpt-5"]
    )
    owner_args = parser.parse_args(
        ["agents", "configure", "405", "--owner-config", str(owner_cfg), "--model", "gpt-5"]
    )

    assert options(host_args, _OwnerConfigOptions).owner_config == host_cfg
    assert options(owner_args, _OwnerConfigOptions).owner_config == owner_cfg

    preserved = node_connection(
        ["agents", "configure", "405", "--host-config", str(host_cfg), "--model", "gpt-5"],
        {"MEIVA_NODE_HOME": str(tmp_path)},
        user_home=tmp_path,
    )
    assert preserved == (
        ["agents", "configure", "405", "--host-config", str(host_cfg), "--model", "gpt-5"],
        None,
    )
    equals_preserved = node_connection(
        ["agents", "configure", "405", f"--host-config={host_cfg}", "--model", "gpt-5"],
        {"MEIVA_NODE_HOME": str(tmp_path)},
        user_home=tmp_path,
    )
    assert equals_preserved == (
        ["agents", "configure", "405", f"--host-config={host_cfg}", "--model", "gpt-5"],
        None,
    )
