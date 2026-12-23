from __future__ import annotations

import asyncio
import os
import stat
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from base.clock.tests.fakes import system_clock
from base.lm.harness.antigravity.config import AntigravityConfig
from base.lm.harness.antigravity.transport import AgyTransport
from base.lm.harness.session.acp.transport import StdioMcpServer

FIXTURE = b"isolated Antigravity MCP fixture\n"
PEER = Path(__file__).with_name("peer.py")


@dataclass(frozen=True)
class Grant:
    agent_id: UUID
    generation: UUID

    def as_argument(self) -> str:
        return f"{self.agent_id}/{self.generation}"


class FixtureOwner:
    def __init__(self, workspace: Path, agent_id: UUID) -> None:
        self.workspace = workspace
        self.agent_id = agent_id
        self.active: Grant | None = None
        self.used = False

    def arm(self) -> Grant:
        grant = Grant(self.agent_id, uuid4())
        self.active = grant
        return grant

    def withdraw(self) -> None:
        self.active = None

    def _read(self, claimed: bytes) -> bool:
        if (
            self.active is None
            or self.used
            or claimed != self.active.as_argument().encode() + b"\n"
        ):
            return False
        self.used = True
        directory = os.open(self.workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fixture = os.open(
                "fixture.txt", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
            try:
                return stat.S_ISREG(os.fstat(fixture).st_mode) and (
                    os.read(fixture, len(FIXTURE) + 1) == FIXTURE
                )
            finally:
                os.close(fixture)
        finally:
            os.close(directory)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(2):
                payload = await reader.readline()
            try:
                permitted = self._read(payload)
            except OSError:
                permitted = False
            writer.write(b"ok\n" if permitted else b"denied\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()


@asynccontextmanager
async def fixture_authority(owner: FixtureOwner) -> AsyncGenerator[Path]:
    with TemporaryDirectory(prefix="mh-mcp-", dir="/tmp") as temporary:
        socket = Path(temporary) / "s"
        try:
            async with await asyncio.start_unix_server(owner.handle, path=socket, limit=128):
                yield socket
        finally:
            owner.withdraw()


@asynccontextmanager
async def agent(
    workspace: Path,
    socket: Path,
    generation: UUID,
    grant: Grant | None,
    *,
    resume: str | None = None,
) -> AsyncGenerator[tuple[AgyTransport, str]]:
    transport = AgyTransport(
        AntigravityConfig(
            cwd=workspace,
            executable=(sys.executable, "-I", str(PEER), "acp"),
            startup_request_seconds=10,
        ),
        environ={"HOME": str(workspace.parent)},
        owner_uid=os.getuid(),
        generation_id=generation.hex,
        clock=system_clock(),
    )
    servers = (
        (
            StdioMcpServer(
                name="isolated-owner-fixture",
                command=Path(sys.executable),
                args=("-I", str(PEER), "tool", str(socket), grant.as_argument()),
                env=(("HOME", str(workspace.parent)),),
            ),
        )
        if grant is not None
        else ()
    )
    await transport.start()
    try:
        session_id = await transport.open_session(resume=resume, mcp_servers=servers)
        yield transport, session_id
    except Exception as error:
        error.add_note("\n".join(transport.acp.stderr_tail))
        raise
    finally:
        await transport.close()
    assert transport.close_isolated


def workspace_for(tmp_path: Path) -> FixtureOwner:
    agent_id = uuid4()
    workspace = tmp_path / str(agent_id)
    workspace.mkdir()
    _ = (workspace / "fixture.txt").write_bytes(FIXTURE)
    return FixtureOwner(workspace, agent_id)


async def prompt(transport: AgyTransport, text: str = "read") -> object:
    response = await transport.acp.request(
        "session/prompt",
        {
            "sessionId": transport.conversation_id,
            "prompt": [{"type": "text", "text": text}],
        },
    )
    assert response["stopReason"] == "end_turn"
    return response["_meta"]


async def test_scoped_stdio_mcp_accepts_one_exact_read(tmp_path: Path) -> None:
    owner = workspace_for(tmp_path)
    async with fixture_authority(owner) as socket:
        grant = owner.arm()
        async with agent(owner.workspace, socket, grant.generation, None) as (transport, _):
            assert await prompt(transport) == {"read": False, "registered": False}
        wrong_agent = Grant(uuid4(), grant.generation)
        wrong_generation = Grant(grant.agent_id, uuid4())
        for wrong in (wrong_agent, wrong_generation):
            async with agent(owner.workspace, socket, grant.generation, wrong) as (transport, _):
                assert await prompt(transport) == {"read": False, "registered": True}
        async with agent(owner.workspace, socket, grant.generation, grant) as (transport, _):
            assert await prompt(transport, "reject unexpected arguments") == {
                "read": False,
                "registered": True,
            }
            assert not owner.used
            assert await prompt(transport) == {"read": True, "registered": True}
            assert await prompt(transport) == {"read": False, "registered": True}


async def test_cancel_and_restart_revoke_unused_stdio_mcp_grant(tmp_path: Path) -> None:
    initial = workspace_for(tmp_path)
    async with fixture_authority(initial) as socket:
        old = initial.arm()
        async with agent(initial.workspace, socket, old.generation, old) as (transport, session):
            initial.withdraw()
            transport.cancel()
            assert await prompt(transport, "report cancel probe") == {
                "read": False,
                "registered": True,
            }
        assert not initial.used

    restarted = FixtureOwner(initial.workspace, initial.agent_id)
    async with fixture_authority(restarted) as socket:
        renewed = restarted.arm()
        async with agent(restarted.workspace, socket, renewed.generation, old, resume=session) as (
            transport,
            resumed,
        ):
            assert resumed == session
            assert await prompt(transport) == {"read": False, "registered": True}
        assert not restarted.used
        async with agent(
            restarted.workspace, socket, renewed.generation, renewed, resume=session
        ) as (transport, resumed):
            assert resumed == session
            assert await prompt(transport) == {"read": True, "registered": True}
