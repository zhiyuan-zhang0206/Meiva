import argparse
import json
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from base.host.boundary.options import options
from base.host.boundary.untyped import object_of
from base.host.host_bootstrap import default_local_token_file
from cli.commands.agents.parsers import add_agents_parser, node_connection


def test_configure_sends_authenticated_host_request(tmp_path: Path) -> None:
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

    token_file = tmp_path / "host-token"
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
            "/host-local/agents/runtime",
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
        ("/host-local/agents/runtime", "Bearer " + "a" * 40, {"agent": 405, "override": None}),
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
class _HostConfigOptions:
    host_config: Path


def test_configure_parser_accepts_host_config_only(tmp_path: Path) -> None:
    parser = argparse.ArgumentParser()
    add_agents_parser(parser.add_subparsers(dest="cmd"))

    host_cfg = tmp_path / "host-node.json"

    host_args = parser.parse_args(
        ["agents", "configure", "405", "--host-config", str(host_cfg), "--model", "gpt-5"]
    )

    assert options(host_args, _HostConfigOptions).host_config == host_cfg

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


def test_reconcile_sends_authenticated_host_request(tmp_path: Path) -> None:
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

    token_file = tmp_path / "host-token"
    _ = token_file.write_text("b" * 40)
    token_file.chmod(0o600)
    with ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as server:
        runner = Thread(target=server.serve_forever)
        runner.start()
        try:
            _ = (tmp_path / "node.json").write_text(
                json.dumps({"port": server.server_port, "local_token_file": str(token_file)})
            )
            _run_agents(
                tmp_path,
                "reconcile",
                "405",
                "--inbox-id",
                "12",
                "--generation",
                "3",
                "--dry-run",
            )
            _run_agents(
                tmp_path,
                "reconcile",
                "405",
                "--inbox-id",
                "12",
                "--generation",
                "3",
                "--session-id",
                "sess-1",
                "--provider-turn-id",
                "turn-9",
            )
        finally:
            server.shutdown()
            runner.join(5)
    assert received == [
        (
            "/host-local/reconcile",
            "Bearer " + "b" * 40,
            {"agent": 405, "inbox_id": 12, "generation": 3, "dry_run": True},
        ),
        (
            "/host-local/reconcile",
            "Bearer " + "b" * 40,
            {
                "agent": 405,
                "inbox_id": 12,
                "generation": 3,
                "dry_run": False,
                "session_id": "sess-1",
                "provider_turn_id": "turn-9",
            },
        ),
    ]


def test_settle_accepts_generation_zero_and_posts_to_the_settle_route(tmp_path: Path) -> None:
    received: list[tuple[str, object]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, object_of(lambda: json.loads(body))))
            self.send_response(200)
            self.end_headers()
            _ = self.wfile.write(b"{}")

    # No `local_token_file`: the CLI reads the home's conventional token file.
    token_file = default_local_token_file(tmp_path)
    _ = token_file.write_text("c" * 40)
    token_file.chmod(0o600)
    with ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as server:
        runner = Thread(target=server.serve_forever)
        runner.start()
        try:
            _ = (tmp_path / "node.json").write_text(json.dumps({"port": server.server_port}))
            _run_agents(tmp_path, "settle", "405", "--inbox-id", "12", "--generation", "0")
        finally:
            server.shutdown()
            runner.join(5)
    assert received == [
        (
            "/host-local/settle",
            {"agent": 405, "inbox_id": 12, "generation": 0, "dry_run": False},
        )
    ]


def test_reconcile_accepts_generation_zero_and_rejects_negative(tmp_path: Path) -> None:
    received: list[object] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append(object_of(lambda: json.loads(body)))
            self.send_response(200)
            self.end_headers()
            _ = self.wfile.write(b"{}")

    token_file = default_local_token_file(tmp_path)
    _ = token_file.write_text("d" * 40)
    token_file.chmod(0o600)
    with ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as server:
        runner = Thread(target=server.serve_forever)
        runner.start()
        try:
            _ = (tmp_path / "node.json").write_text(json.dumps({"port": server.server_port}))
            base = ("reconcile", "405", "--inbox-id", "12", "--generation")
            assert _agents_exit_code(tmp_path, *base, "0", "--dry-run") == 0
            assert _agents_exit_code(tmp_path, *base, "0") == 0
            assert _agents_exit_code(tmp_path, *base, "-1") == 1
        finally:
            server.shutdown()
            runner.join(5)
    assert received == [
        {"agent": 405, "inbox_id": 12, "generation": 0, "dry_run": True},
        {"agent": 405, "inbox_id": 12, "generation": 0, "dry_run": False},
    ]


def _run_agents(home: Path, command: str, agent_id: str, *flags: str) -> None:
    assert _agents_exit_code(home, command, agent_id, *flags) == 0


def _agents_exit_code(home: Path, command: str, agent_id: str, *flags: str) -> int:
    connection = node_connection(
        ["agents", command, agent_id, *flags],
        {"MEIVA_NODE_HOME": str(home)},
        user_home=home,
    )
    assert connection is not None
    parser = argparse.ArgumentParser()
    add_agents_parser(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(connection[0])
    return options(args, _HandlerOptions).func(args)
