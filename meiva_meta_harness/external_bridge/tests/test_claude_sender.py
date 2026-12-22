"""Tests for Claude Code session discovery, Option B ownership guard, delivery, and runner."""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BRIDGE_EVENTS,
    BRIDGE_PULL,
    BridgeAck,
    BridgeBinding,
    BridgeEvents,
    BridgeInboxItem,
    BridgeStatus,
)
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.frames import TransportClosedError
from base.lm.harness.delivery import HarnessInput, TextBlock
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient, BridgeHost
from meiva_meta_harness.external_bridge.core.claude.runner import (
    ClaudeResumeOptions,
    build_resume_argv,
    run_resume_turn,
)
from meiva_meta_harness.external_bridge.core.claude.sender import ClaudeSender
from meiva_meta_harness.external_bridge.core.claude.sessions import (
    cwd_from_transcript,
    live_session_owners,
)
from meiva_meta_harness.external_bridge.core.state import open_state

_SESSION_ID = "00000000-0000-4000-b000-00000000f020"
_BINDING = BridgeBinding(
    agent_uuid=UUID("0190a000-0000-7000-8000-000000000003"),
    binding_id="c" * 32,
    generation=1,
    provider="claude_code",
    native_session_id=_SESSION_ID,
)


class _MockHost:
    def __init__(self, items: list[BridgeInboxItem]) -> None:
        self.items = list(items)
        self.acks: list[BridgeAck] = []
        self.events: list[BridgeEvents] = []
        self.watermark = 0
        self.conflict_once = False

    def handle(self, request: httpx.Request) -> httpx.Response:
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
            batch = BridgeEvents.model_validate_json(request.content)
            if self.conflict_once:
                self.conflict_once = False
                return httpx.Response(
                    409,
                    json={
                        "code": "event_conflict",
                        "message": "conflict",
                        "watermark": self.watermark,
                    },
                )
            self.events.append(batch)
            self.watermark = batch.events[-1].seq
            return httpx.Response(200, json={"watermark": self.watermark})
        return httpx.Response(404)


def _write_session_file(claude_home: Path, pid: int, status: str) -> None:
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


def _status_events(host: _MockHost) -> list[BridgeStatus]:
    return [
        ev.payload
        for batch in host.events
        for ev in batch.events
        if isinstance(ev.payload, BridgeStatus)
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


async def test_claude_sender_holds_inbox_when_owned_and_delivers_when_unowned(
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
                    "stop_reason": "end_turn",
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
    state = open_state(tmp_path / "state.db", _BINDING, darwin=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        bridge = BridgeClient(
            BridgeHost("https://bridge.example.test/bridge/v1", lambda: "tok", http), _BINDING
        )
        sender = ClaudeSender(
            bridge,
            state,
            claude_home,
            _SESSION_ID,
            lambda: ClaudeResumeOptions(
                cli_path=tmp_path / "claude", session_id=_SESSION_ID, environ={}
            ),
            pid_alive=lambda _pid: owner_alive,
            run_turn=_make_resume_stub(transcript, started_turns),
        )
        wake = asyncio.Event()

        # Owned session: projects status & model, never spawns --resume.
        async with asyncio.TaskGroup() as tasks:
            await sender.cycle(wake, tasks=tasks)
        assert started_turns == []
        assert host.acks == []
        last_status = _status_events(host)[-1]
        assert (last_status.status, last_status.working) == ("running", True)
        assert (last_status.model, last_status.reasoning_effort) == ("claude-opus-5-5", "high")

        # Release owner: spawns resume turn, ACKs via echo, emits InputInContext.
        owner_alive = False
        async with asyncio.TaskGroup() as tasks:
            await sender.cycle(wake, tasks=tasks)
        assert len(started_turns) == 1
        assert [ack.operation_id for ack in host.acks] == ["op-1"]
        assert host.acks[0].receipt.provider == "claude_code"

        async with asyncio.TaskGroup() as tasks:
            await sender.cycle(wake, tasks=tasks)
        assert any(ev.payload.kind == "arp" for batch in host.events for ev in batch.events)
        last_status = _status_events(host)[-1]
        assert (last_status.status, last_status.working) == ("idle", False)


async def test_claude_sender_reconciles_uncertain_attempt_and_handles_conflict(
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
    state = open_state(tmp_path / "state.db", _BINDING, darwin=False)
    prior_key = "d" * 32
    state.start_attempt("op-rec", prior_key)
    _ = _write_transcript(
        claude_home,
        [
            {
                "type": "user",
                "uuid": key_uuid(prior_key),
                "timestamp": "2026-12-21T19:02:00Z",
                "cwd": "/work/proj",
                "message": {"role": "user", "content": "Recovered"},
            }
        ],
    )
    turn_called = False

    async def fail_if_called(
        _options: ClaudeResumeOptions,
        _cwd: Path,
        _inp: HarnessInput,
        _admitted: Callable[[], Awaitable[None]],
        _activity: Callable[[], None],
    ) -> None:
        nonlocal turn_called
        turn_called = True

    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        bridge = BridgeClient(
            BridgeHost("https://bridge.example.test/bridge/v1", lambda: "tok", http), _BINDING
        )
        sender = ClaudeSender(
            bridge,
            state,
            claude_home,
            _SESSION_ID,
            lambda: ClaudeResumeOptions(
                cli_path=tmp_path / "claude", session_id=_SESSION_ID, environ={}
            ),
            pid_alive=lambda _pid: False,
            run_turn=fail_if_called,
        )
        host.watermark = 1
        host.conflict_once = True
        wake = asyncio.Event()
        async with asyncio.TaskGroup() as tasks:
            await sender.cycle(wake, tasks=tasks)
        assert not turn_called
        assert host.acks == []
        async with asyncio.TaskGroup() as tasks:
            await sender.cycle(wake, tasks=tasks)
        assert not turn_called
        assert [ack.receipt.native_key for ack in host.acks] == [prior_key]
        assert any(
            ev.payload.kind == "projection_reset" for batch in host.events for ev in batch.events
        )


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
