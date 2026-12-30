from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import TypeGuard
from uuid import uuid4

from base.api_contracts.harness.arp.events import ArpEvent, ToolResult
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.config import AntigravityConfig
from base.lm.harness.antigravity.mapping import OutputProjection
from base.lm.harness.antigravity.rpc import AntigravityServer
from base.lm.harness.antigravity.session import AgySession
from base.lm.harness.antigravity.transcript.input_store import (
    inputs_path,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.antigravity.transcript.snapshot import (
    PrefixReader,
    TranscriptSnapshot,
)
from base.lm.harness.antigravity.transport import AgyTransport
from base.lm.harness.antigravity.turns.foreground import PromptTurn
from base.lm.harness.base_session import ActiveTurn, SessionAuthority, SessionBinding
from base.lm.harness.registry import SessionRegistry
from base.lm.harness.session import BackgroundItem, SessionClock
from base.lm.harness.session.transcript.record_file import RecordFile
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL, ProcessControl

FAKE_CLI = Path(__file__).with_name("fake_agy.py")


def request_content(text: str) -> str:
    return f"<USER_REQUEST>\n{text}\n</USER_REQUEST>"


def input_row(key: str) -> dict[str, object]:
    return {"type": "USER_INPUT", "meiva_input_key": key}


def sent_request(record: Path, key: str, text: str) -> str:
    record_sent_input(
        inputs_path(record),
        key=key,
        min_offset=RecordFile(record).complete_end() if record.exists() else 0,
        text_sha256=text_sha256(text.strip()),
        image_count=0,
    )
    return request_content(text)


def write_trajectory(path: Path, kind: str | None = None, *, running: bool = False) -> None:
    steps = (
        [{"type": f"CORTEX_STEP_TYPE_{kind}", "status": "CORTEX_STEP_STATUS_RUNNING"}]
        if kind
        else []
    )
    _ = path.write_text(
        json.dumps(
            {
                "status": "CASCADE_RUN_STATUS_RUNNING" if running else "CASCADE_RUN_STATUS_IDLE",
                "trajectory": {"steps": steps},
                "numTotalSteps": len(steps),
            }
        )
    )


def trajectory_summary(
    parent: str, *, killed: bool = False, running: bool = False, modified: str = ""
) -> dict[str, object]:
    return {
        "status": "CASCADE_RUN_STATUS_RUNNING" if running else "CASCADE_RUN_STATUS_IDLE",
        "killed": killed,
        "lastModifiedTime": modified,
        "trajectoryMetadata": {"parentConversationId": parent},
    }


def write_summaries(tmp_path: Path, summaries: object) -> None:
    _ = (tmp_path / "trajectories.json").write_text(json.dumps({"trajectorySummaries": summaries}))


def write_live_child(tmp_path: Path) -> None:
    write_summaries(tmp_path, {"child": trajectory_summary("conv-acp")})
    write_trajectory(tmp_path / "trajectory.json")
    write_trajectory(tmp_path / "trajectory-child.json", running=True)


class Harness:
    def __init__(self, session: AgySession, cwd: Path) -> None:
        self.session = session
        self.cwd = cwd
        self.home = cwd / "home"
        self.events: list[ArpEvent] = []
        self._drain = asyncio.create_task(self._collect())

    async def _collect(self) -> None:
        async for event in self.session.events():
            self.events.append(event)

    async def wait_for(self, predicate: Callable[[ArpEvent], bool]) -> ArpEvent:
        async with asyncio.timeout(20):
            while True:
                for event in self.events:
                    if predicate(event):
                        return event
                if self._drain.done():
                    if (exc := self._drain.exception()) is not None:
                        raise exc
                    raise AssertionError(
                        f"session event stream ended before predicate matched: {self.events!r}"
                    )
                await asyncio.sleep(0.002)

    async def wait_for_type[T](
        self, event_type: type[T], predicate: Callable[[T], bool] | None = None
    ) -> T:
        event = await self.wait_for(
            lambda value: isinstance(value, event_type) and (predicate is None or predicate(value))
        )
        assert isinstance(event, event_type)
        return event

    def frames(self) -> list[dict[str, object]]:
        parsed: list[dict[str, object]] = []
        for line in (self.cwd / "frames.jsonl").read_text().splitlines():
            row = object_of(json.loads, line)
            assert is_object_dict(row)
            parsed.append(row)
        return parsed

    def prompts(self) -> list[dict[str, object]]:
        return [frame for frame in self.frames() if frame.get("method") == "session/prompt"]

    def release(self, name: str = "release") -> None:
        (self.cwd / name).touch()

    async def wait_for_method(self, method: str) -> None:
        async with asyncio.timeout(20):
            while not any(frame.get("method") == method for frame in self.frames()):
                await asyncio.sleep(0.005)

    async def wait_for_prompts(self, count: int) -> list[dict[str, object]]:
        # The peer appends a frame after the session has written it, so a session event can lead it.
        async with asyncio.timeout(20):
            while len(self.prompts()) < count:
                await asyncio.sleep(0.005)
        return self.prompts()

    async def wait_for_marker(self, name: str) -> None:
        async with asyncio.timeout(15):
            while not (self.cwd / name).exists():
                await asyncio.sleep(0.005)

    async def wait_for_work(
        self, predicate: Callable[[tuple[BackgroundItem, ...]], bool]
    ) -> tuple[BackgroundItem, ...]:
        async with asyncio.timeout(5):
            while True:
                work = self.session.background_work()
                if not work.unverified and predicate(work.items):
                    return work.items
                await asyncio.sleep(0.01)

    async def stop(self) -> None:
        await self.session.close(reason="test done")
        await asyncio.wait_for(self._drain, timeout=10)


async def release_timer(harness: Harness) -> ToolResult:
    harness.release("release-tool")
    return await harness.wait_for_type(ToolResult, lambda e: e.tool_use_id == "timer")


def make_session(
    tmp_path: Path,
    *,
    extra_args: tuple[str, ...] = (),
    cancel_seconds: float = 1.0,
    write_seconds: float = 1.0,
    clock: SessionClock | None = None,
    compact_boundary_seconds: float = 0.2,
    agent_id: int | None = None,
    registry: SessionRegistry | None = None,
    authority: SessionAuthority | None = None,
    count_prefix: PrefixReader = TranscriptSnapshot.count_prefix,
    rpc_address: str | None = None,
    process_control: ProcessControl = SYSTEM_PROCESS_CONTROL,
) -> AgySession:
    env = {"HOME": str(tmp_path / "home")}
    clock = clock if clock is not None else system_clock()
    config = AntigravityConfig(
        cwd=tmp_path,
        model="gemini-4-hydrogen-low",
        executable=(sys.executable, str(FAKE_CLI)),
        extra_args=extra_args,
        cancel_settle_seconds=cancel_seconds,
        compact_boundary_seconds=compact_boundary_seconds,
        prompt_write_seconds=write_seconds,
        background_rpc_refresh_seconds=0.05,
    )

    def transport_factory() -> AgyTransport:
        transport = AgyTransport(
            config,
            environ=env,
            owner_uid=os.getuid(),
            generation_id=uuid4().hex,
            clock=clock,
            process_control=process_control,
        )
        if rpc_address is not None:
            transport._rpc_server = AntigravityServer(rpc_address, "test-token")
        return transport

    return AgySession(
        config,
        environ=env,
        transport_factory=transport_factory,
        binding=SessionBinding(
            agent_id=agent_id if agent_id is not None else (1 if registry is not None else None),
            registry=registry,
            authority=authority,
        ),
        clock=clock,
        home=tmp_path / "home",
        count_prefix=count_prefix,
    )


def streaming_session(
    tmp_path: Path, *, session_id: str = "conv-stream", key: str = "k1"
) -> tuple[AgySession, PromptTurn, list[ArpEvent], Path]:
    session = make_session(tmp_path)
    emitted: list[ArpEvent] = []
    session._session_id = session_id
    ticket = ActiveTurn(turn_id="turn-1", key=key, blocks=())
    ticket.started_at = 0.0
    turn = PromptTurn(ticket, 0, requires_output_attribution=False)
    turn.register_request(1, key)
    session._active, session._prompt_turn = ticket, turn
    session._projection = OutputProjection(0, fences_replay=False, keys=[key])
    assert session._home is not None
    record = (
        session._home
        / ".gemini/antigravity-cli/brain"
        / session_id
        / ".system_generated/logs/transcript_full.jsonl"
    )
    record.parent.mkdir(parents=True, exist_ok=True)
    _ = record.write_text(
        json.dumps(
            {"type": "USER_INPUT", "status": "DONE", "content": sent_request(record, key, "hello")}
        )
        + "\n",
        encoding="utf-8",
    )
    return session, turn, emitted, record


async def start(
    tmp_path: Path,
    *,
    pre_rows: Sequence[dict[str, object]] = (),
    resume: str | None = None,
    extra_args: tuple[str, ...] = (),
    cancel_seconds: float = 1.0,
    write_seconds: float = 1.0,
    clock: SessionClock | None = None,
    compact_boundary_seconds: float = 0.2,
    agent_id: int | None = None,
    registry: SessionRegistry | None = None,
    authority: SessionAuthority | None = None,
    rpc_address: str | None = None,
) -> Harness:
    if pre_rows:
        transcript = (
            tmp_path
            / "home/.gemini/antigravity-cli/brain/conv-acp"
            / ".system_generated/logs/transcript_full.jsonl"
        )
        transcript.parent.mkdir(parents=True, exist_ok=True)
        _ = transcript.write_text(
            "".join(json.dumps(row) + "\n" for row in pre_rows), encoding="utf-8"
        )
    session = make_session(
        tmp_path,
        extra_args=extra_args,
        cancel_seconds=cancel_seconds,
        write_seconds=write_seconds,
        clock=clock,
        compact_boundary_seconds=compact_boundary_seconds,
        agent_id=agent_id,
        registry=registry,
        authority=authority,
        rpc_address=rpc_address,
    )
    await session.start(resume=resume)
    return Harness(session, tmp_path)


def seed_replay_history(tmp_path: Path) -> None:
    transcript = (
        tmp_path
        / "home/.gemini/antigravity-cli/brain/conv-acp"
        / ".system_generated/logs/transcript_full.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    rows = (
        {"type": "PLANNER_RESPONSE", "content": "REPLAYED_OLD_TEXT"},
        {
            "type": "SYSTEM_MESSAGE",
            "content": "[Message] timestamp=2026-11-16T19:38:44Z sender=conv-acp/task-1 priority=MESSAGE_PRIORITY_HIGH content=former timer",
        },
        {"type": "PLANNER_RESPONSE", "content": "MEIVA_DISPLAY_TO_USER\nOld native reply"},
    )
    _ = transcript.write_text(
        "".join(
            json.dumps({"status": "DONE", "created_at": "2026-11-16T19:38:44Z", **row}) + "\n"
            for row in rows
        )
    )


class TrajectoryHTTPStub:
    def __init__(self, *, truncated: bool) -> None:
        self.truncated = truncated
        self.started = asyncio.Event()
        self.disconnected = asyncio.Event()
        self.stop = asyncio.Event()
        self.requests = 0
        self.address = ""

    async def respond(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            headers = (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n")
            length = next(
                line.split(b":")[1]
                for line in headers
                if line.lower().startswith(b"content-length:")
            )
            _ = await reader.readexactly(int(length))
            self.requests += 1
            length = 1024 if self.truncated else 128
            writer.write(f"HTTP/1.1 200 OK\r\nContent-Length: {length}\r\n\r\n{{".encode())
            await writer.drain()
            self.started.set()
            if self.truncated:
                return
            for _ in range(length - 1):
                if self.stop.is_set():
                    return
                try:
                    _ = await asyncio.wait_for(reader.read(1), timeout=0.1)
                    self.disconnected.set()
                    break
                except TimeoutError:
                    writer.write(b" ")
                    await writer.drain()
        except (asyncio.IncompleteReadError, OSError):
            self.disconnected.set()
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()


def _is_object_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


@asynccontextmanager
async def trajectory_http_stub(*, truncated: bool = False) -> AsyncGenerator[TrajectoryHTTPStub]:
    stub = TrajectoryHTTPStub(truncated=truncated)
    async with asyncio.TaskGroup() as tasks:

        def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            _ = tasks.create_task(stub.respond(reader, writer))

        async with await asyncio.start_server(accept, "127.0.0.1", 0) as server:
            sockname = object_of(server.sockets[0].getsockname)
            assert _is_object_tuple(sockname)
            port = sockname[1]
            assert type(port) is int
            stub.address = f"127.0.0.1:{port}"
            try:
                yield stub
            finally:
                stub.stop.set()
