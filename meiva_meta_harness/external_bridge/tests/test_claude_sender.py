"""Tests for Claude Code session discovery, delivery to open and closed sessions, and the runner."""

import asyncio
import json
import os
import socket
import tracemalloc
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

import httpx
import pytest

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BRIDGE_ATTACHMENT_READ,
    BRIDGE_EVENTS,
    BRIDGE_HINTS,
    BRIDGE_PULL,
    BridgeAck,
    BridgeBinding,
    BridgeEvents,
    BridgeHint,
    BridgeInboxItem,
    BridgePayload,
    BridgeProjection,
    BridgeStatus,
)
from base.api_contracts.harness.values import AttachmentInfo
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.frames import TransportClosedError
from base.lm.harness.claude.peer import PeerMessage
from base.lm.harness.delivery import HarnessInput, TextBlock
from base.lm.harness.session.transcript.record_file import BLOCK_BYTES, MAX_BLOCK_BYTES
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient, BridgeHost
from meiva_meta_harness.external_bridge.core.claude.runner import (
    ClaudeResumeOptions,
    build_resume_argv,
    run_resume_turn,
)
from meiva_meta_harness.external_bridge.core.claude.sender import ClaudeSender
from meiva_meta_harness.external_bridge.core.claude.session_socket import post_message
from meiva_meta_harness.external_bridge.core.claude.sessions import (
    cwd_from_transcript,
    live_session_owners,
)

_SESSION_ID = "00000000-0000-4000-b000-00000000f020"
_BINDING = BridgeBinding(
    agent_uuid=UUID("0190a000-0000-7000-8000-000000000003"),
    binding_id="c" * 32,
    provider="claude_code",
    native_session_id=_SESSION_ID,
)


class _MockHost:
    def __init__(self, items: list[BridgeInboxItem]) -> None:
        self.items = list(items)
        self.acks: list[BridgeAck] = []
        self.events: list[BridgePayload] = []
        self.down = False
        # What the Host answers on a path instead of serving it.
        self.answers: dict[str, httpx.Response | httpx.TransportError] = {}
        self.asked: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request.url.path)
        match self.answers.get(request.url.path):
            case None:
                pass
            case httpx.Response() as refusal:
                return refusal
            case error:
                raise error
        if request.url.path == BRIDGE_HINTS:
            hint = BridgeHint(binding_id=_BINDING.binding_id, inbox_watermark=1)
            return httpx.Response(200, text=f"data: {hint.model_dump_json()}\n\n")
        if request.url.path == BRIDGE_PULL:
            return httpx.Response(
                200,
                json={
                    "items": [item.model_dump(mode="json") for item in self.items],
                    "next_cursor": None,
                },
            )
        if request.url.path == BRIDGE_ACK:
            ack = BridgeAck.model_validate_json(request.content)
            self.acks.append(ack)
            self.items = [item for item in self.items if item.operation_id != ack.operation_id]
            return httpx.Response(200, json={"already_acked": False})
        if request.url.path == BRIDGE_EVENTS:
            if self.down:
                raise httpx.ConnectError("Host restarting")
            self.events.extend(BridgeEvents.model_validate_json(request.content).events)
            return httpx.Response(204)
        return httpx.Response(404)


def _write_session_file(
    claude_home: Path, pid: int, status: str, *, socket: Path | None = None
) -> None:
    sessions = claude_home / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    _ = (sessions / f"{pid}.json").write_text(
        json.dumps(
            {
                "pid": pid,
                "sessionId": _SESSION_ID,
                "cwd": "/work/claude-proj",
                "status": status,
                "kind": "interactive",
                "entrypoint": "claude-desktop",
                "messagingSocketPath": None if socket is None else str(socket),
            }
        ),
        encoding="utf-8",
    )
    _ = (sessions / f"{pid}.deadbeef.key").write_text("MUST-NOT-BE-READ", encoding="utf-8")


def _write_transcript(claude_home: Path, rows: list[dict[str, object]]) -> Path:
    path = claude_home / "projects" / "demo" / f"{_SESSION_ID}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def test_live_session_owners_filters_dead_pids_and_reads_cwd(tmp_path: Path) -> None:
    claude_home = tmp_path / ".claude"
    _write_session_file(claude_home, 1001, "busy")
    _write_session_file(claude_home, 2002, "idle")
    owners = live_session_owners(
        _SESSION_ID, claude_home=claude_home, pid_alive=lambda pid: pid == 1001
    )
    assert [owner.pid for owner in owners] == [1001]
    assert owners[0].status == "busy"

    transcript = _write_transcript(
        claude_home,
        [
            {"type": "relocated", "relocatedCwd": "/work/relocated"},
            {
                "type": "user",
                "uuid": "u1",
                "timestamp": "2026-12-21T19:00:00Z",
                "cwd": "/work/final",
                "message": {"role": "user", "content": "hi"},
            },
        ],
    )
    assert cwd_from_transcript(transcript) == Path("/work/final")


def test_cwd_from_transcript_streams_oversized_and_multi_megabyte_files(tmp_path: Path) -> None:
    claude_home = tmp_path / ".claude"
    head_row = json.dumps({"type": "user", "cwd": "/work/head"}) + "\n"
    big_row = json.dumps({"type": "user", "content": "x" * (5 * 1024 * 1024)}) + "\n"
    tail_row = json.dumps({"type": "relocated", "relocatedCwd": "/work/tail"}) + "\n"

    oversized_path = claude_home / "projects" / "demo" / "oversized.jsonl"
    oversized_path.parent.mkdir(parents=True, exist_ok=True)
    _ = oversized_path.write_text(
        head_row + big_row + big_row + "{bad\n" + tail_row, encoding="utf-8"
    )
    tracemalloc.start()
    try:
        found = cwd_from_transcript(oversized_path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert found == Path("/work/tail")
    assert peak < 24 * 1024 * 1024

    # >16 MiB file with cwd recorded only near the start streams without buffering the 16 MiB tail.
    large_path = claude_home / "projects" / "demo" / "large.jsonl"
    filler = json.dumps({"type": "assistant", "text": "z" * 4096}) + "\n"
    with large_path.open("w", encoding="utf-8") as fh:
        _ = fh.write(head_row)
        for _ in range((MAX_BLOCK_BYTES // len(filler)) + 200):
            _ = fh.write(filler)
    tracemalloc.start()
    try:
        found_large = cwd_from_transcript(large_path)
        _, peak_large = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert found_large == Path("/work/head")
    assert peak_large < 5 * 1024 * 1024

    # Oversized head (> MAX_BLOCK_BYTES) still falls through to a cwd near the end.
    huge_head_path = claude_home / "projects" / "demo" / "huge-head.jsonl"
    with huge_head_path.open("w", encoding="utf-8") as fh:
        _ = fh.write(json.dumps({"type": "user", "content": "h" * MAX_BLOCK_BYTES}) + "\n")
        _ = fh.write(tail_row)
    assert cwd_from_transcript(huge_head_path) == Path("/work/tail")

    # Head row wider than BLOCK_BYTES still captures cwd even when file exceeds MAX_BLOCK_BYTES.
    big_head_path = claude_home / "projects" / "demo" / "big-head.jsonl"
    with big_head_path.open("w", encoding="utf-8") as fh:
        _ = fh.write(
            json.dumps({"type": "user", "cwd": "/work/big-head", "content": "b" * (512 * 1024)})
            + "\n"
        )
        for _ in range((MAX_BLOCK_BYTES // len(filler)) + 200):
            _ = fh.write(filler)
    assert cwd_from_transcript(big_head_path) == Path("/work/big-head")


def _status_events(host: _MockHost) -> list[BridgeStatus]:
    return [event for event in host.events if isinstance(event, BridgeStatus)]


def _user_messages(host: _MockHost) -> list[tuple[str, str | None]]:
    return [
        (event.item.payload, event.input_key)
        for event in host.events
        if isinstance(event, BridgeProjection) and event.item.kind == "user_message"
    ]


def _make_resume_stub(
    transcript: Path, started_turns: list[HarnessInput]
) -> Callable[
    [ClaudeResumeOptions, Path, HarnessInput, Callable[[], Awaitable[None]], Callable[[], None]],
    Awaitable[None],
]:
    async def fake_run_turn(
        _options: ClaudeResumeOptions,
        cwd: Path,
        harness_input: HarnessInput,
        on_admitted: Callable[[], Awaitable[None]],
        _on_activity: Callable[[], None],
    ) -> None:
        assert cwd == Path("/work/claude-proj")
        started_turns.append(harness_input)
        with transcript.open("a", encoding="utf-8") as fh:
            _ = fh.write(
                json.dumps(
                    {
                        "type": "user",
                        "uuid": key_uuid(harness_input.key),
                        "timestamp": "2026-12-21T19:01:00Z",
                        "promptId": "turn-2",
                        "cwd": "/work/proj",
                        "message": {"role": "user", "content": "Follow up"},
                    }
                )
                + "\n"
            )
        await on_admitted()
        with transcript.open("a", encoding="utf-8") as fh:
            _ = fh.write(
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "a1",
                        "timestamp": "2026-12-21T19:01:02Z",
                        "message": {
                            "id": "m1",
                            "role": "assistant",
                            "model": "claude-opus-5-5",
                            "stop_reason": "end_turn",
                            "content": [{"type": "text", "text": "Replied"}],
                            "usage": {"input_tokens": 20, "output_tokens": 8},
                        },
                    }
                )
                + "\n"
            )

    return fake_run_turn


async def test_claude_sender_holds_inbox_without_a_socket_and_resumes_a_closed_session(
    tmp_path: Path,
) -> None:
    claude_home = tmp_path / ".claude"
    transcript = _write_transcript(
        claude_home,
        [
            {
                "type": "assistant",
                "uuid": "a0",
                "timestamp": "2026-12-21T19:00:00Z",
                "cwd": "/work/claude-proj",
                "effort": "high",
                "message": {
                    "id": "m0",
                    "role": "assistant",
                    "model": "claude-opus-5-5",
                    "stop_reason": "tool_use",
                    "content": [{"type": "text", "text": "Initial"}],
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            }
        ],
    )
    _write_session_file(claude_home, 4242, "busy")
    item = BridgeInboxItem(
        inbox_id=1,
        operation_id="op-1",
        content="Follow up",
        delivery_mode=InboxDelivery.QUEUE,
    )
    host = _MockHost([item])
    started_turns: list[HarnessInput] = []
    owner_alive = True
    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        bridge = BridgeClient(
            BridgeHost("https://bridge.example.test/bridge/v1", lambda: "tok", http),
            _BINDING,
            Path("/fixture-home"),
        )
        sender = ClaudeSender(
            bridge,
            tmp_path / "uploads",
            claude_home,
            _SESSION_ID,
            lambda: ClaudeResumeOptions(
                cli_path=tmp_path / "claude", session_id=_SESSION_ID, environ={}
            ),
            os.getpid(),
            pid_alive=lambda _pid: owner_alive,
            run_turn=_make_resume_stub(transcript, started_turns),
        )
        wake = asyncio.Event()

        # Open without an inbox socket: projects status & model, never spawns --resume.
        async with asyncio.TaskGroup() as tasks:
            await sender.cycle(wake, tasks=tasks)
        assert started_turns == []
        assert host.acks == []
        last_status = _status_events(host)[-1]
        assert (last_status.status, last_status.working) == ("running", True)
        assert (last_status.model, last_status.reasoning_effort) == ("claude-opus-5-5", "high")

        # Release owner: spawns resume turn and ACKs via echo.
        owner_alive = False
        async with asyncio.TaskGroup() as tasks:
            await sender.cycle(wake, tasks=tasks)
        assert len(started_turns) == 1
        assert [ack.operation_id for ack in host.acks] == ["op-1"]
        assert host.acks[0].receipt.provider == "claude_code"

        async with asyncio.TaskGroup() as tasks:
            await sender.cycle(wake, tasks=tasks)
        assert _user_messages(host) == [("Follow up", key_uuid("op-1"))]
        last_status = _status_events(host)[-1]
        assert (last_status.status, last_status.working) == ("idle", False)


def _peer_row(message: PeerMessage, *, mid_turn: bool) -> dict[str, object]:
    origin = {"kind": "peer", "msg_id": message.message_id, "name": "Meiva", "body": message.body}
    row: dict[str, object] = {"uuid": "p1", "timestamp": "2026-12-22T09:58:03Z"}
    if mid_turn:
        queued = {"type": "queued_command", "source_uuid": "s1", "prompt": "…", "origin": origin}
        return row | {"type": "attachment", "attachment": queued}
    return row | {
        "type": "user",
        "isMeta": True,
        "promptId": "turn-2",
        "message": {"role": "user", "content": "…"},
        "origin": origin,
    }


_ANSWER: dict[str, object] = {
    "type": "assistant",
    "uuid": "a1",
    "timestamp": "2026-12-22T09:58:09Z",
    "message": {
        "id": "m1",
        "role": "assistant",
        "model": "claude-opus-5-6",
        "content": [{"type": "text", "text": "Replied"}],
    },
}


@dataclass
class _OpenSession:
    """A claimed session with an item waiting for it, and what its Bridge sent where."""

    home: Path
    host: _MockHost
    sender: ClaudeSender
    alive: set[int]
    posts: list[tuple[Path, PeerMessage]]
    resumed: list[HarnessInput]
    refuse: bool = False
    cli_missing: bool = False

    async def cycle(self) -> None:
        async with asyncio.TaskGroup() as tasks:
            await self.sender.cycle(asyncio.Event(), tasks=tasks)


@asynccontextmanager
async def _open_session(tmp_path: Path) -> AsyncGenerator[_OpenSession]:
    home = tmp_path / ".claude"
    transcript = _write_transcript(home, [_ANSWER | {"uuid": "a0", "cwd": "/work/claude-proj"}])
    item = BridgeInboxItem(
        inbox_id=1, operation_id="op-1", content="Follow up", delivery_mode=InboxDelivery.STEER
    )
    host = _MockHost([item])
    resumed: list[HarnessInput] = []

    async def post(socket: Path, message: PeerMessage) -> None:
        if session.refuse:
            raise ConnectionRefusedError
        session.posts.append((socket, message))

    def resume_options() -> ClaudeResumeOptions:
        if session.cli_missing:
            raise FileNotFoundError("Claude CLI binary ('claude') not found")
        return ClaudeResumeOptions(cli_path=tmp_path / "claude", session_id=_SESSION_ID, environ={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        sender = ClaudeSender(
            BridgeClient(
                BridgeHost("https://bridge.example.test/bridge/v1", lambda: "tok", http),
                _BINDING,
                Path("/fixture-home"),
            ),
            tmp_path / "uploads",
            home,
            _SESSION_ID,
            resume_options,
            os.getpid(),
            pid_alive=lambda pid: pid in session.alive,
            run_turn=_make_resume_stub(transcript, resumed),
            post=post,
        )
        session = _OpenSession(home, host, sender, {4242}, [], resumed)
        yield session


@pytest.mark.parametrize("mid_turn", [False, True])
async def test_an_open_session_gets_a_message_once_and_its_transcript_is_the_receipt(
    tmp_path: Path, mid_turn: bool
) -> None:
    async with _open_session(tmp_path) as session:
        path = tmp_path / "4242.sock"
        _write_session_file(session.home, 4242, "busy", socket=path)
        await session.cycle()
        await session.cycle()
        ((where, message),) = session.posts
        assert (where, message.sender, message.body) == (path, "Meiva", "Follow up")
        assert session.host.acks == []

        transcript = session.home / "projects" / "demo" / f"{_SESSION_ID}.jsonl"
        with transcript.open("a", encoding="utf-8") as out:
            for row in (_peer_row(message, mid_turn=mid_turn), _ANSWER):
                _ = out.write(json.dumps(row) + "\n")
        await session.cycle()
        await session.cycle()
        assert [ack.operation_id for ack in session.host.acks] == ["op-1"]
        assert len(session.posts) == 1 and session.resumed == []
        assert _user_messages(session.host) == [("Follow up", message.message_id)]


async def test_a_message_the_closed_process_never_took_goes_to_the_next_one(
    tmp_path: Path,
) -> None:
    async with _open_session(tmp_path) as session:
        _write_session_file(session.home, 4242, "busy", socket=tmp_path / "4242.sock")
        await session.cycle()
        session.alive = {5151}
        _write_session_file(session.home, 5151, "idle", socket=tmp_path / "5151.sock")
        await session.cycle()
        assert [socket.name for socket, _ in session.posts] == ["4242.sock", "5151.sock"]
        assert session.posts[0][1] == session.posts[1][1]

        session.alive = set()
        await session.cycle()
        (resumed,) = session.resumed
        assert key_uuid(resumed.key) == session.posts[0][1].message_id


async def test_a_session_that_refuses_the_connection_is_tried_again(tmp_path: Path) -> None:
    async with _open_session(tmp_path) as session:
        _write_session_file(session.home, 4242, "idle", socket=tmp_path / "4242.sock")
        session.refuse = True
        await session.cycle()
        assert session.posts == []
        session.refuse = False
        await session.cycle()
        await session.cycle()
        assert len(session.posts) == 1


async def test_post_message_writes_one_line_and_leaves() -> None:
    received: asyncio.Queue[bytes] = asyncio.Queue()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await received.put(await reader.read())
        writer.close()

    with TemporaryDirectory(prefix="ccs-") as short_dir:
        path = Path(short_dir) / "s.sock"
        with pytest.raises(OSError, match="No such file"):
            await post_message(path, PeerMessage("m-1", "Meiva", "Hello"))
        async with await asyncio.start_unix_server(serve, path=str(path)):
            await post_message(path, PeerMessage("m-1", "Meiva", "Hello"))
            line = await received.get()
    assert json.loads(line)["msg_id"] == "m-1" and line.count(b"\n") == 1


async def test_post_message_gives_up_on_a_process_that_reads_nothing() -> None:
    # A suspended process keeps its socket: the kernel accepts for it, up to its buffer.
    with TemporaryDirectory(prefix="ccs-") as short_dir, socket.socket(socket.AF_UNIX) as listener:
        path = Path(short_dir) / "s.sock"
        listener.bind(str(path))
        listener.listen()
        async with asyncio.timeout(5):
            with pytest.raises(TimeoutError):
                await post_message(
                    path, PeerMessage("m-1", "Meiva", "x" * 1024 * 1024), write_s=0.1
                )


@pytest.mark.parametrize(
    "answer", [httpx.ConnectError("Host restarting"), httpx.Response(503), httpx.Response(409)]
)
async def test_a_resumed_turn_goes_on_when_the_host_does_not_take_its_ack(
    tmp_path: Path, answer: httpx.Response | httpx.TransportError
) -> None:
    async with _open_session(tmp_path) as session:
        session.alive = set()
        session.host.answers[BRIDGE_ACK] = answer
        await session.cycle()
        assert len(session.resumed) == 1 and session.host.acks == []

        session.host.answers.clear()
        await session.cycle()
        assert [ack.operation_id for ack in session.host.acks] == ["op-1"]
        replies = [
            event.provider_item_id
            for event in session.host.events
            if isinstance(event, BridgeProjection) and event.item.payload == "Replied"
        ]
        assert len(replies) == 2 and len(session.resumed) == 1


async def test_a_closed_session_waits_for_a_missing_cli(tmp_path: Path) -> None:
    async with _open_session(tmp_path) as session:
        session.alive = set()
        session.cli_missing = True
        await session.cycle()
        assert _status_events(session.host)[-1].status == "idle"
        session.cli_missing = False
        await session.cycle()
        await session.cycle()
        assert len(session.resumed) == 1
        assert [ack.operation_id for ack in session.host.acks] == ["op-1"]


@pytest.mark.parametrize("path", [BRIDGE_HINTS, BRIDGE_PULL, BRIDGE_EVENTS])
async def test_a_host_that_fails_a_request_does_not_end_the_session(
    tmp_path: Path, path: str
) -> None:
    async with _open_session(tmp_path) as session:
        _write_session_file(session.home, 4242, "idle", socket=tmp_path / "4242.sock")
        session.host.answers[path] = httpx.Response(500)
        run = asyncio.create_task(session.sender.run())
        async with asyncio.timeout(10):
            while session.host.asked.count(path) < 2 and not run.done():
                await asyncio.sleep(0.01)
            session.host.answers.clear()
            while not session.posts and not run.done():
                await asyncio.sleep(0.01)
        assert not run.done()
        _ = run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run


async def test_an_attachment_the_host_refuses_holds_back_only_its_message(tmp_path: Path) -> None:
    async with _open_session(tmp_path) as session:
        _write_session_file(session.home, 4242, "idle", socket=tmp_path / "4242.sock")
        info = AttachmentInfo(id=uuid4(), name="a.pdf", size=3, content_type="application/pdf")
        (item,) = session.host.items
        session.host.items = [item.model_copy(update={"attachments": (info,)})]
        session.host.answers[BRIDGE_ATTACHMENT_READ] = httpx.Response(404)
        await session.cycle()
        assert session.posts == [] and session.host.acks == []
        assert _status_events(session.host)[-1].status == "idle"


async def test_a_restarted_bridge_reads_the_whole_transcript_before_it_sends_anything(
    tmp_path: Path,
) -> None:
    claude_home = tmp_path / ".claude"
    item = BridgeInboxItem(
        inbox_id=1,
        operation_id="op-rec",
        content="Recovered",
        delivery_mode=InboxDelivery.QUEUE,
    )
    host = _MockHost([item])
    delivered: dict[str, object] = {
        "type": "user",
        "uuid": key_uuid("op-rec"),
        "timestamp": "2026-12-21T19:02:00Z",
        "cwd": "/work/proj",
        "message": {"role": "user", "content": "Recovered"},
    }
    # More than one read block of older rows sits before the delivered message.
    older = [
        _ANSWER | {"uuid": f"old-{index}", "padding": "x" * 64 * 1024}
        for index in range(BLOCK_BYTES // (64 * 1024) * 3)
    ]
    _ = _write_transcript(claude_home, [*older, delivered, _ANSWER | {"uuid": "after"}])

    async def fail_if_called(
        _options: ClaudeResumeOptions,
        _cwd: Path,
        _inp: HarnessInput,
        _admitted: Callable[[], Awaitable[None]],
        _activity: Callable[[], None],
    ) -> None:
        raise AssertionError("The transcript already holds the message")

    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        sender = ClaudeSender(
            BridgeClient(
                BridgeHost("https://bridge.example.test/bridge/v1", lambda: "tok", http),
                _BINDING,
                Path("/fixture-home"),
            ),
            tmp_path / "uploads",
            claude_home,
            _SESSION_ID,
            lambda: ClaudeResumeOptions(
                cli_path=tmp_path / "claude", session_id=_SESSION_ID, environ={}
            ),
            os.getpid(),
            pid_alive=lambda _pid: False,
            run_turn=fail_if_called,
        )
        async with asyncio.TaskGroup() as tasks:
            await sender.cycle(asyncio.Event(), tasks=tasks)
    assert [ack.receipt.native_key for ack in host.acks] == ["op-rec"]


async def test_events_the_host_could_not_take_are_sent_again(tmp_path: Path) -> None:
    async with _open_session(tmp_path) as session:
        _write_session_file(session.home, 4242, "idle", socket=tmp_path / "4242.sock")
        session.host.down = True
        with pytest.raises(ExceptionGroup, match="TaskGroup"):
            await session.cycle()
        assert session.host.events == []
        session.host.down = False
        await session.cycle()
        replies = [
            event.item.payload
            for event in session.host.events
            if isinstance(event, BridgeProjection)
        ]
        assert replies == ["Replied"]


class _FakeTransport:
    def __init__(self, frames: list[dict[str, object]]) -> None:
        self._frames = frames
        self.written: list[Mapping[str, object]] = []
        self.closed = False

    async def start(self) -> None:
        return None

    async def write(self, message: Mapping[str, object]) -> None:
        self.written.append(message)

    async def messages(self) -> AsyncIterator[dict[str, object]]:
        for frame in self._frames:
            yield frame

    async def close(self) -> None:
        self.closed = True


async def test_run_resume_turn_echo_result_and_fail_closed(tmp_path: Path) -> None:
    argv = build_resume_argv("/usr/bin/claude", _SESSION_ID)
    assert argv == (
        "/usr/bin/claude",
        "--print",
        "--output-format",
        "stream-json",
        "--input-format",
        "stream-json",
        "--verbose",
        "--replay-user-messages",
        f"--resume={_SESSION_ID}",
    )
    opts = ClaudeResumeOptions(cli_path=tmp_path / "claude", session_id=_SESSION_ID, environ={})
    inp = HarnessInput(key="k-1", blocks=(TextBlock("Ping"),))
    admitted = 0
    seen_argv: list[tuple[str, ...]] = []
    good = _FakeTransport(
        [
            {"type": "user", "uuid": key_uuid("k-1")},
            {"type": "result", "subtype": "success"},
        ]
    )

    def make_good(
        argv: tuple[str, ...],
        *,
        cwd: Path,
        environ: Mapping[str, str],
        max_buffer_size: int,
    ) -> _FakeTransport:
        _ = (cwd, environ, max_buffer_size)
        seen_argv.append(argv)
        return good

    async def on_admitted() -> None:
        nonlocal admitted
        admitted += 1

    await run_resume_turn(
        opts,
        cwd=tmp_path,
        harness_input=inp,
        on_admitted=on_admitted,
        transport_factory=make_good,
    )
    assert admitted == 1 and good.closed
    assert seen_argv[0][-1] == f"--resume={_SESSION_ID}"

    missing_echo = _FakeTransport([{"type": "result", "subtype": "success"}])

    def make_missing_echo(
        argv: tuple[str, ...],
        *,
        cwd: Path,
        environ: Mapping[str, str],
        max_buffer_size: int,
    ) -> _FakeTransport:
        _ = (argv, cwd, environ, max_buffer_size)
        return missing_echo

    with pytest.raises(TransportClosedError, match="echoing"):
        await run_resume_turn(
            opts,
            cwd=tmp_path,
            harness_input=inp,
            on_admitted=on_admitted,
            transport_factory=make_missing_echo,
        )
    assert missing_echo.closed

    missing_result = _FakeTransport([{"type": "user", "uuid": key_uuid("k-1")}])

    def make_missing_result(
        argv: tuple[str, ...],
        *,
        cwd: Path,
        environ: Mapping[str, str],
        max_buffer_size: int,
    ) -> _FakeTransport:
        _ = (argv, cwd, environ, max_buffer_size)
        return missing_result

    with pytest.raises(TransportClosedError, match="result"):
        await run_resume_turn(
            opts,
            cwd=tmp_path,
            harness_input=inp,
            on_admitted=on_admitted,
            transport_factory=make_missing_result,
        )
    assert missing_result.closed
