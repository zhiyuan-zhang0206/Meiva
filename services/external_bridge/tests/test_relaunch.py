import asyncio
import json
import logging
import os
import plistlib
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.rpc import AntigravityServer, wait_for_antigravity_server
from services.agent_runner.host_deploy.plist import discover_bridge_labels
from services.external_bridge.cli import BridgeCliContext, build_parser, run_cli

_OBJ = TypeAdapter(dict[str, object])
_CASCADE = "fixture-cascade"
_BINDING = "a" * 32
_AGENT = "fixture-agent"
_ANCHOR = 4
type Reply = tuple[int, dict[str, object]]
type Handler = Callable[[str, dict[str, str], dict[str, object]], Awaitable[Reply]]


@asynccontextmanager
async def _serve(handler: Handler) -> AsyncGenerator[int]:
    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").splitlines()
            method, path, _ = head[0].split()
            fields = dict(line.lower().split(": ", 1) for line in head[1:] if line)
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
    def __init__(self, ticket: str, *, reveal: bool) -> None:
        self.ticket = ticket
        self.reveal = reveal
        self.send_status = 200
        self.on_send: Callable[[], None] | None = None
        self.witness_errors = 0
        self.witness_misses = 0
        self.incomplete_reads = 0
        self.witness_copies = 1
        self.appended_steps = 4
        self.large_step_bytes = 0
        self.witness_reads = 0
        self.sent: list[str] = []
        self.witness: str | None = None
        self.received = asyncio.Event()

    async def rpc(self, path: str, headers: dict[str, str], body: dict[str, object]) -> Reply:
        assert headers.get("x-codeium-csrf-token") == self.ticket
        if path.endswith("/GetConversationMetadata"):
            assert body == {"conversationId": _CASCADE}
            return 200, {
                "trajectoryId": "fixture-trajectory",
                "numSteps": _ANCHOR + (self.appended_steps if self.witness else 0),
            }
        if path.endswith("/SendUserCascadeMessage"):
            key = body["clientMessageId"]
            assert isinstance(key, str)
            self.sent.append(key)
            if self.send_status == 200:
                self.witness = key
            if self.on_send is not None:
                self.on_send()
            self.received.set()
            return self.send_status, {}
        assert path.endswith("/GetCascadeTrajectorySteps")
        assert body["stepOffset"] == _ANCHOR
        return self.steps_response()

    def steps_response(self) -> Reply:
        self.witness_reads += 1
        if self.witness_reads <= self.witness_errors:
            return 503, {}
        if self.witness_reads <= self.witness_errors + self.incomplete_reads:
            return 200, {"steps": [{}]}
        steps: list[dict[str, object]] = [
            {} for _ in range(self.appended_steps if self.witness else 0)
        ]
        misses = self.witness_errors + self.incomplete_reads + self.witness_misses
        if self.witness and self.reveal and self.witness_reads > misses:
            steps[: self.witness_copies] = [
                {"userInput": {"clientMessageId": self.witness}} for _ in range(self.witness_copies)
            ]
        if self.large_step_bytes:
            steps[-1] = {"userInput": {"items": [{"text": "x" * self.large_step_bytes}]}}
        return 200, {"steps": steps}


class _Home:
    def __init__(self) -> None:
        self.running = False
        self.ack_reached = asyncio.Event()
        self.release_old_ack = asyncio.Event()
        self.ready = asyncio.Event()
        self.ack_keys: list[object] = []

    async def rpc(self, _path: str, _headers: dict[str, str], body: dict[str, object]) -> Reply:
        request = _OBJ.validate_python(body["params"])
        args = _OBJ.validate_python(request["arguments"])
        result: dict[str, object] = {}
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
                self.ack_reached.set()
                if not self.running:
                    _ = await self.release_old_ack.wait()
                    return 503, {}
                self.ack_keys.append(args["native_key"])
                result["acked"] = 1
                self.ready.set()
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
            "services.external_bridge",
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


def _stage(home: Path) -> tuple[Path, Path]:
    record = home / _CASCADE / ".system_generated" / "logs" / "transcript_full.jsonl"
    record.parent.mkdir(parents=True)
    record.touch()
    _ = (home / "token").write_text("fixture-bearer")
    _ = (home / "pairing").write_text("fixture-pairing")
    return record, home / "sender" / "send-slot.json"


async def _wait_for_ack(home: _Home, slot: Path) -> None:
    _ = await asyncio.wait_for(home.ready.wait(), 6)
    async with asyncio.timeout(3):
        while slot.exists():
            await asyncio.sleep(0.02)


@pytest.mark.parametrize(
    ("phase", "appended_steps", "large_step_bytes"),
    [
        ("accepted", 4, 0),
        ("submitting", 4, 0),
        ("submitting", 129, 0),
        ("submitting", 2, 4 * 1024 * 1024),
    ],
    ids=["accepted", "late-witness", "129-steps", "over-4-mib"],
)
async def test_relaunch_settles_existing_slot_with_rotated_credentials(
    tmp_path: Path, phase: str, appended_steps: int, large_step_bytes: int
) -> None:
    home = _Home()
    first = _App("fixture-first", reveal=phase == "accepted")
    second = _App("fixture-second", reveal=True)
    second.appended_steps = appended_steps
    second.large_step_bytes = large_step_bytes
    record, slot = _stage(tmp_path)
    async with (
        _serve(home.rpc) as mcp_port,
        _serve(first.rpc) as before,
        _serve(second.rpc) as after,
    ):
        _register_endpoint(tmp_path, before, first.ticket)
        async with _bridge(tmp_path, mcp_port, record):
            reached = home.ack_reached if phase == "accepted" else first.received
            _ = await asyncio.wait_for(reached.wait(), 6)
        home.release_old_ack.set()
        (key,) = first.sent
        stored = _OBJ.validate_json(slot.read_bytes())
        assert (stored["phase"], stored["native_key"], stored["cascade_id"]) == (
            phase,
            key,
            _CASCADE,
        )
        assert stored["step_anchor"] == _ANCHOR

        _register_endpoint(tmp_path, after, second.ticket)
        second.witness = key
        late_witness = phase == "submitting" and appended_steps == 4
        if late_witness:
            second.witness_errors = 1
            second.witness_misses = 1
        home.running = True
        async with _bridge(tmp_path, mcp_port, record):
            await _wait_for_ack(home, slot)
        assert home.ack_keys == [key]
        assert not second.sent
        assert second.witness_reads == (3 if late_witness else int(phase == "submitting"))


@pytest.mark.parametrize(
    ("retry_status", "already_admitted"),
    [(200, False), (503, False), (200, True)],
    ids=["503-then-healthy", "503-twice", "503-with-witness"],
)
async def test_wake_rediscovery_checks_and_reuses_the_original_key(
    tmp_path: Path, retry_status: int, already_admitted: bool
) -> None:
    home = _Home()
    home.running = True
    first = _App("fixture-first", reveal=False)
    second = _App("fixture-second", reveal=True)
    first.send_status = 503
    second.send_status = retry_status
    record, slot = _stage(tmp_path)
    async with (
        _serve(home.rpc) as mcp_port,
        _serve(first.rpc) as before,
        _serve(second.rpc) as after,
    ):
        _register_endpoint(tmp_path, before, first.ticket)

        def rotate() -> None:
            _register_endpoint(tmp_path, after, second.ticket)
            if already_admitted:
                second.witness = first.sent[0]
                second.witness_copies = 2
                second.incomplete_reads = 1

        first.on_send = rotate
        async with _bridge(tmp_path, mcp_port, record) as bridge:
            if retry_status == 200:
                await _wait_for_ack(home, slot)
                assert bridge.returncode is None
            else:
                assert await asyncio.wait_for(bridge.wait(), 6) != 0

    (key,) = first.sent
    assert second.sent == ([] if already_admitted else [key])
    assert second.witness_reads == (2 if retry_status == 200 else 1)
    assert home.ack_keys == ([key] if retry_status == 200 else [])
    assert slot.exists() is (retry_status == 503)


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
        "services.external_bridge",
        "--",
    ]
    assert program[7:] == bridge_args
    assert object_of(getattr, build_parser().parse_args(program[7:]), "agent_uuid") == agent
    assert payload["KeepAlive"] is True and payload["RunAtLoad"] is True
    assert discover_bridge_labels(agents_dir, home, default_home=home) == (label,)
    assert (state / "logs").is_dir()

    env_options = BridgeCliContext(
        environ={"MEIVA_NODE_HOME": str(home)},
        home_dir=tmp_path,
        python_executable=python,
    )
    assert run_cli([*bridge_args, "--install-launchd", "19"], ctx=env_options) == 0
    env_plist = agents_dir / "io.meiva.bridge.antigravity.19.plist"
    env_payload = _OBJ.validate_python(object_of(plistlib.loads, env_plist.read_bytes()))
    env_program = TypeAdapter(list[str]).validate_python(env_payload["ProgramArguments"])
    assert env_program[:5] == [str(python), str(entry), "--home", str(home.resolve()), "--module"]
