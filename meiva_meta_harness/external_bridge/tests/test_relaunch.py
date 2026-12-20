import asyncio
import json
import logging
import os
import plistlib
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of
from meiva_meta_harness.browser_http.external_mcp.client_inbox import INBOX_HINT
from meiva_meta_harness.external_bridge.cli import (
    BridgeCliContext,
    build_parser,
    make_token_provider,
    run_cli,
)
from meiva_meta_harness.harness.antigravity.rpc import (
    AntigravityServer,
    wait_for_antigravity_server,
)
from meiva_meta_harness.host_deploy.plist import discover_bridge_labels

_OBJ = TypeAdapter(dict[str, object])
_CASCADE = "fixture-cascade"
_BINDING = "a" * 32
_AGENT = "fixture-agent"
type Reply = tuple[int, dict[str, object]]
type Handler = Callable[[str, dict[str, str], dict[str, object]], Awaitable[Reply]]


@asynccontextmanager
async def _serve(handler: Handler, *, inbox_hints: bool = False) -> AsyncGenerator[int]:
    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").splitlines()
            method, path, _ = head[0].split()
            fields = dict(line.lower().split(": ", 1) for line in head[1:] if line)
            if method == "GET" and inbox_hints:
                wire = f"data: {json.dumps({'event_type': INBOX_HINT})}\n\n".encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
                    + wire
                )
                await writer.drain()
                return
            if method == "POST":
                body = await reader.readexactly(int(fields["content-length"]))
                status, reply = await handler(path, fields, _OBJ.validate_json(body))
            else:
                status, reply = 503, {}
            wire = json.dumps(reply).encode()
            writer.write(
                f"HTTP/1.1 {status} Test\r\nContent-Length: {len(wire)}\r\nConnection: close\r\n\r\n".encode()
                + wire
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    listener = await asyncio.start_server(respond, "127.0.0.1", 0)
    async with listener:
        address = object_of(listener.sockets[0].getsockname)
        _, port = TypeAdapter(tuple[str, int]).validate_python(address)
        yield port


class _App:
    def __init__(self, ticket: str) -> None:
        self.ticket = ticket
        self.sent: list[str] = []

    async def rpc(self, path: str, headers: dict[str, str], body: dict[str, object]) -> Reply:
        assert headers.get("x-codeium-csrf-token") == self.ticket
        if path.endswith("/GetConversationMetadata"):
            assert body == {"conversationId": _CASCADE}
            return 200, {"trajectoryId": "fixture-trajectory"}
        assert path.endswith("/SendUserCascadeMessage")
        key = body["clientMessageId"]
        assert isinstance(key, str)
        self.sent.append(key)
        return 200, {}


class _Home:
    def __init__(self) -> None:
        self.ack_keys: list[object] = []
        self.acked = asyncio.Event()

    async def rpc(self, _path: str, _headers: dict[str, str], body: dict[str, object]) -> Reply:
        request = _OBJ.validate_python(body["params"])
        args = _OBJ.validate_python(request["arguments"])
        result: dict[str, object] = {"agent_uuid": _AGENT}
        match request["name"]:
            case "get_inbox":
                result["messages"] = (
                    []
                    if self.ack_keys
                    else [
                        {
                            "id": 1,
                            "operation_id": "b" * 64,
                            "content": "fixture",
                            "delivery": "steer",
                        }
                    ]
                )
            case "ack_inbox":
                self.ack_keys.append(args["native_key"])
                result["acked"] = 1
                self.acked.set()
            case unexpected:
                raise AssertionError(unexpected)
        return 200, {"result": {"structuredContent": result}}


def _register_endpoint(home: Path, port: int, ticket: str) -> None:
    registry = home / ".gemini" / "antigravity" / "daemon" / "hub_fixture.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    _ = registry.write_text(json.dumps({"httpPort": port, "csrfToken": ticket}))


@asynccontextmanager
async def _bridge(
    home: Path, port: int, record: Path
) -> AsyncGenerator[asyncio.subprocess.Process]:
    with (home / "bridge-test.log").open("wb") as output:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "meiva_meta_harness.external_bridge",
            "--mcp-url",
            f"http://127.0.0.1:{port}/mcp",
            "--token-file",
            str(home / "token"),
            "--pairing-file",
            str(home / "pairing"),
            "--agent-uuid",
            _AGENT,
            "--binding-id",
            _BINDING,
            "--session-id",
            _CASCADE,
            "--transcript-path",
            str(record),
            "--state-dir",
            str(home / "sender"),
            env={
                "HOME": str(home),
                "PATH": os.defpath,
                "MEIVA_HOME": str(home),
                "MEIVA_CONFIG_FETCH": "skip",
            },
            stdout=output,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            yield proc
        except BaseException as error:
            error.add_note((home / "bridge-test.log").read_text()[-4000:])
            raise
        finally:
            if proc.returncode is None:
                proc.terminate()
                _ = await asyncio.wait_for(proc.wait(), 5)


def _stage(home: Path) -> Path:
    record = home / _CASCADE / ".system_generated" / "logs" / "transcript_full.jsonl"
    record.parent.mkdir(parents=True)
    record.touch()
    _ = (home / "token").write_text("fixture-bearer")
    _ = (home / "pairing").write_text("fixture-pairing")
    (home / "sender").mkdir()
    return record


async def test_attached_bridge_sends_one_keyed_message_and_acks(tmp_path: Path) -> None:
    home = _Home()
    app = _App("fixture-ticket")
    record = _stage(tmp_path)
    async with _serve(home.rpc, inbox_hints=True) as mcp_port, _serve(app.rpc) as app_port:
        _register_endpoint(tmp_path, app_port, app.ticket)
        async with _bridge(tmp_path, mcp_port, record):
            _ = await asyncio.wait_for(home.acked.wait(), 6)
    expected = sha256(
        "\0".join(("antigravity", _CASCADE, _BINDING, "b" * 64)).encode()
    ).hexdigest()[:32]
    assert app.sent == [expected]
    assert home.ack_keys == [expected]
    assert not (tmp_path / "sender" / "send-slot.json").exists()


async def test_closed_app_waits_at_the_legacy_cadence_until_it_reopens(
    caplog: pytest.LogCaptureFixture,
) -> None:
    reopened = AntigravityServer("127.0.0.1:4102", "fixture-reopened")
    sleeps: list[float] = []

    async def discover() -> AntigravityServer:
        if len(sleeps) < 2:
            raise RuntimeError("No app in fixture")
        return reopened

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    caplog.set_level(logging.INFO)
    assert await wait_for_antigravity_server(discover, sleep=sleep) == reopened
    assert sleeps == [30, 30]
    assert sum("waiting for the Antigravity app" in row.message for row in caplog.records) == 1


def test_installed_bridge_unit_uses_the_release_entrypoint_and_paired_args(tmp_path: Path) -> None:
    home = tmp_path / "host"
    entry = home / "bin" / "node_entry.py"
    entry.parent.mkdir(parents=True)
    entry.touch()
    python = Path("/opt/meiva/toolchain/bin/python3")
    options = BridgeCliContext(environ={}, home_dir=tmp_path, python_executable=python)
    agent = "0190a000-0000-7000-8000-000000000001"
    bearer, pairing, state = (tmp_path / name for name in ("bearer", "pairing", "sender"))
    bridge_args = [
        "--mcp-url",
        "https://mcp.example.test/mcp",
        "--token-file",
        str(bearer),
        "--agent-uuid",
        agent,
        "--binding-id",
        _BINDING,
        "--pairing-file",
        str(pairing),
        "--session-id",
        _CASCADE,
        "--state-dir",
        str(state),
    ]

    assert (
        run_cli([*bridge_args, "--install-launchd", "18", "--host-home", str(home)], ctx=options)
        == 0
    )
    label = "io.meiva.bridge.antigravity.18"
    agents_dir = tmp_path / "Library" / "LaunchAgents"
    plist = agents_dir / f"{label}.plist"
    payload = _OBJ.validate_python(object_of(plistlib.loads, plist.read_bytes()))
    program = TypeAdapter(list[str]).validate_python(payload["ProgramArguments"])
    assert program[:7] == [
        str(python),
        str(entry),
        "--home",
        str(home.resolve()),
        "--module",
        "meiva_meta_harness.external_bridge",
        "--",
    ]
    assert program[7:] == bridge_args
    assert object_of(getattr, build_parser().parse_args(program[7:]), "agent_uuid") == agent
    assert (payload["KeepAlive"], payload["RunAtLoad"], payload["ThrottleInterval"]) == (
        True,
        True,
        5,
    )
    environment = TypeAdapter(dict[str, str]).validate_python(payload["EnvironmentVariables"])
    assert environment["HOME"] == str(tmp_path.resolve())
    assert environment["MEIVA_NODE_HOME"] == str(home.resolve())
    assert environment["MEIVA_HOME"] == str((tmp_path / ".meiva").resolve())
    assert environment["PYTHONUNBUFFERED"] == "1"
    assert "PATH" in environment
    assert discover_bridge_labels(agents_dir, home, default_home=home) == (label,)
    assert (state / "logs").is_dir()


def test_installed_bridge_unit_uses_host_home_from_env(tmp_path: Path) -> None:
    home = tmp_path / "host"
    entry = home / "bin" / "node_entry.py"
    entry.parent.mkdir(parents=True)
    entry.touch()
    python = Path("/opt/meiva/toolchain/bin/python3")
    agent = "0190a000-0000-7000-8000-000000000001"
    bearer, pairing, state = (tmp_path / name for name in ("bearer", "pairing", "sender"))
    bridge_args = [
        "--mcp-url",
        "https://mcp.example.test/mcp",
        "--token-file",
        str(bearer),
        "--agent-uuid",
        agent,
        "--binding-id",
        _BINDING,
        "--pairing-file",
        str(pairing),
        "--session-id",
        _CASCADE,
        "--state-dir",
        str(state),
    ]
    env_options = BridgeCliContext(
        environ={"MEIVA_NODE_HOME": str(home)},
        home_dir=tmp_path,
        python_executable=python,
    )
    assert run_cli([*bridge_args, "--install-launchd", "19"], ctx=env_options) == 0
    env_plist = tmp_path / "Library" / "LaunchAgents" / "io.meiva.bridge.antigravity.19.plist"
    env_payload = _OBJ.validate_python(object_of(plistlib.loads, env_plist.read_bytes()))
    env_program = TypeAdapter(list[str]).validate_python(env_payload["ProgramArguments"])
    assert env_program[:5] == [str(python), str(entry), "--home", str(home.resolve()), "--module"]


def test_bridge_auth_requires_an_explicit_token_and_ignores_the_environment() -> None:
    with pytest.raises(ValueError, match="--token-file or --token"):
        _ = make_token_provider(None, None)
    assert make_token_provider(None, "literal")() == "literal"
