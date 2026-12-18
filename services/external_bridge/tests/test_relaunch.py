import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of

_OBJ = TypeAdapter(dict[str, object])
_CASCADE = "fixture-cascade"
_BINDING = "a" * 32
_AGENT = "fixture-agent"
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
        self.revoked = False
        self.sent: list[str] = []
        self.witness: str | None = None
        self.received = asyncio.Event()

    async def rpc(self, path: str, headers: dict[str, str], body: dict[str, object]) -> Reply:
        assert headers.get("x-codeium-csrf-token") == self.ticket
        if self.revoked:
            return 401, {}
        if path.endswith("/GetConversationMetadata"):
            assert body == {"conversationId": _CASCADE}
            return 200, {"trajectoryId": "fixture-trajectory"}
        if path.endswith("/SendUserCascadeMessage"):
            key = body["clientMessageId"]
            assert isinstance(key, str)
            self.sent.append(key)
            self.witness = key
            self.received.set()
            return 200, {}
        if path.endswith("/GetAllCascadeTrajectories"):
            return 200, {"trajectorySummaries": {_CASCADE: {"status": "CASCADE_RUN_STATUS_IDLE"}}}
        assert path.endswith("/GetCascadeTrajectory")
        steps = (
            [{"userInput": {"clientMessageId": self.witness}}]
            if self.witness and self.reveal
            else []
        )
        return 200, {"status": "CASCADE_RUN_STATUS_IDLE", "trajectory": {"steps": steps}}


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
                    else [{"id": 1, "operation_id": "b" * 64, "content": "fixture"}]
                )
            case "ack_inbox":
                self.ack_reached.set()
                if not self.running:
                    _ = await self.release_old_ack.wait()
                    return 503, {}
                self.ack_keys.append(args["native_key"])
                result["acked"] = 1
                self.ready.set()
            case "report_runtime_state":
                assert args["status"] == "idle"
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


@pytest.mark.parametrize("phase", ["accepted", "submitting"])
async def test_relaunch_settles_existing_slot_with_rotated_credentials(
    tmp_path: Path, phase: str
) -> None:
    home = _Home()
    first = _App("fixture-first", reveal=phase == "accepted")
    second = _App("fixture-second", reveal=True)
    record = tmp_path / _CASCADE / ".system_generated" / "logs" / "transcript_full.jsonl"
    record.parent.mkdir(parents=True)
    record.touch()
    _ = (tmp_path / "token").write_text("fixture-bearer")
    _ = (tmp_path / "pairing").write_text("fixture-pairing")
    slot = tmp_path / "sender" / "send-slot.json"
    async with (
        _serve(home.rpc) as mcp_port,
        _serve(first.rpc) as before,
        _serve(second.rpc) as after,
    ):
        _register_endpoint(tmp_path, before, first.ticket)
        async with _bridge(tmp_path, mcp_port, record) as bridge:
            reached = home.ack_reached if phase == "accepted" else first.received
            _ = await asyncio.wait_for(reached.wait(), 6)
            first.revoked = True
            assert await asyncio.wait_for(bridge.wait(), 6) != 0
        home.release_old_ack.set()
        (key,) = first.sent
        stored = _OBJ.validate_json(slot.read_bytes())
        assert (stored["phase"], stored["native_key"], stored["cascade_id"]) == (
            phase,
            key,
            _CASCADE,
        )

        _register_endpoint(tmp_path, after, second.ticket)
        second.witness = key
        home.running = True
        async with _bridge(tmp_path, mcp_port, record):
            _ = await asyncio.wait_for(home.ready.wait(), 6)
            async with asyncio.timeout(3):
                while slot.exists():
                    await asyncio.sleep(0.02)
        assert home.ack_keys == [key]
        assert second.sent == []
