from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import psutil
import pytest

from base.api_contracts.harness.arp.events import SessionClosed, TurnCompleted
from base.lm.harness.antigravity.tests.support import (
    Harness,
    make_session,
    seed_replay_history,
)
from base.lm.harness.antigravity.transcript.snapshot import (
    TranscriptSnapshot,
    transcript_path,
)
from base.lm.harness.antigravity.turns.subagent_files import IdleReplies, SubagentReader
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.session import SessionClosedError
from base.lm.harness.session.transcript.record_file import RecordPrefix
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from base.native_process.tests.fake_process_control import FakeProcessControl

SESSION_ID = "conv-acp"
# Bounds every wait for something that must happen; no test waits for it to run out.
TIMEOUT_S = 60


class PrefixGate:
    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.entered = asyncio.Event()
        self.finished = Event()
        self.cancellation_seen = asyncio.Event()
        self.release = Event()
        self.release.set()
        self.hold = True

    def read(self, session_id: str, home: Path | None, cancelled: Event) -> RecordPrefix | None:
        if not self.hold:
            return TranscriptSnapshot.count_prefix(session_id, home, cancelled)
        _ = self.loop.call_soon_threadsafe(self.entered.set)
        if not cancelled.wait(TIMEOUT_S):
            raise TimeoutError("prefix worker was not cancelled")
        _ = self.loop.call_soon_threadsafe(self.cancellation_seen.set)
        if not self.release.wait(TIMEOUT_S):
            raise TimeoutError("prefix worker was not released")
        self.finished.set()
        return TranscriptSnapshot.count_prefix(session_id, home, cancelled)


@pytest.mark.parametrize("phase", ["resume", "reopen", "post-open"])
async def test_close_joins_opening_without_more_acp_requests(tmp_path: Path, phase: str) -> None:
    seed_replay_history(tmp_path)
    gate = PrefixGate()
    session = make_session(tmp_path, count_prefix=gate.read)
    harness = Harness(session, tmp_path)
    wire = tmp_path / "frames.jsonl"
    if phase == "reopen":
        gate.hold = False
        await session.start(resume=SESSION_ID)
        peer = session._transport
        assert peer is not None
        session._retire_transport(peer)
        await session._await_retirement()
        gate.hold = True

    async with asyncio.TaskGroup() as tasks:

        async def open_or_deliver() -> None:
            with pytest.raises(SessionClosedError):
                if phase == "reopen":
                    await session.deliver([HarnessInput.of("wake", "hello")])
                else:
                    await session.start(resume=SESSION_ID if phase == "resume" else None)

        _ = tasks.create_task(open_or_deliver())
        try:
            await asyncio.wait_for(gate.entered.wait(), TIMEOUT_S)
            frames = harness.frames() if wire.exists() else []
            startup_methods = [frame["method"] for frame in frames]
            if phase == "resume":
                assert startup_methods == []
            else:
                assert startup_methods[:3] == [
                    "initialize",
                    "session/load" if phase == "reopen" else "session/new",
                    "session/set_model",
                ]
        finally:
            await harness.stop()

    assert gate.finished.is_set()
    assert session.cli_pid is None
    assert (harness.frames() if wire.exists() else []) == frames


def test_cancelling_start_releases_the_shared_executor_worker(tmp_path: Path) -> None:
    async def exercise(executor: ThreadPoolExecutor) -> None:
        asyncio.get_running_loop().set_default_executor(executor)
        gate = PrefixGate()
        session = make_session(tmp_path, count_prefix=gate.read)
        async with asyncio.TaskGroup() as tasks:
            opening = tasks.create_task(session.start(resume=SESSION_ID))
            try:
                await asyncio.wait_for(gate.entered.wait(), TIMEOUT_S)
                followup = tasks.create_task(asyncio.to_thread(lambda: 42))
                _ = opening.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(opening, TIMEOUT_S)
                assert await asyncio.wait_for(followup, TIMEOUT_S) == 42
                assert gate.finished.is_set()
                assert not (tmp_path / "frames.jsonl").exists()
            finally:
                await session.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        asyncio.run(exercise(pool))


@pytest.mark.parametrize(("change", "expected"), [("append", 1), ("rotate", 0), ("full", 0)])
@pytest.mark.parametrize("watch_record", [False, True])
def test_idle_replay_validates_startup_prefix_identity(
    tmp_path: Path, change: str, expected: int, watch_record: bool
) -> None:
    seed_replay_history(tmp_path)
    home = tmp_path / "home"
    full = transcript_path(SESSION_ID, home=home)
    assert full is not None
    source = full.rename(full.with_name("transcript.jsonl"))
    old = b'{"type":"PLANNER_RESPONSE","content":"old"}\n'
    new = b'{"type":"PLANNER_RESPONSE","content":"new"}\n'
    _ = source.write_bytes(old)
    prefix = TranscriptSnapshot.count_prefix(SESSION_ID, home, Event())
    assert prefix is not None and prefix.count == 1

    if change == "append":
        with source.open("ab") as stream:
            _ = stream.write(new)
    elif change == "rotate":
        _ = source.rename(source.with_suffix(".bak"))
        _ = source.write_bytes(new)
    else:
        _ = full.write_bytes(new)

    idle = IdleReplies(0, 8, pending=not watch_record, startup_prefix=prefix)
    replay = idle.replay(
        None, SESSION_ID, SubagentReader(home), home=home, watch_record=watch_record
    )
    if watch_record and change != "append":
        assert replay is None and idle.startup_prefix == prefix
        return
    assert replay is not None
    assert replay[0].offset == expected


def test_concurrent_close_and_start_cancellation_join_post_open(tmp_path: Path) -> None:
    async def exercise(pool: ThreadPoolExecutor) -> None:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(pool)
        gate = PrefixGate()
        gate.release.clear()
        session = make_session(tmp_path, count_prefix=gate.read)
        opening = asyncio.create_task(session.start())
        closing: list[asyncio.Task[None]] = []

        async def close_and_check() -> None:
            try:
                await session.close()
            finally:
                assert gate.finished.is_set()
                assert session._exit_code is not None
            assert await asyncio.wait_for(asyncio.to_thread(lambda: 42), TIMEOUT_S) == 42

        try:
            _ = await asyncio.wait_for(gate.entered.wait(), TIMEOUT_S)
            closing.append(asyncio.create_task(close_and_check()))
            _ = await asyncio.wait_for(gate.cancellation_seen.wait(), TIMEOUT_S)
            _ = opening.cancel()
            _ = closing[0].cancel()
            closing.append(asyncio.create_task(close_and_check()))
            done, _ = await asyncio.wait([opening, *closing], timeout=0.1)
            assert not done
        finally:
            gate.release.set()
            outcomes = await asyncio.gather(opening, *closing, return_exceptions=True)
            await session.close()
        assert isinstance(outcomes[0], SessionClosedError)
        assert isinstance(outcomes[1], asyncio.CancelledError)
        assert outcomes[2] is None

    with ThreadPoolExecutor(max_workers=1) as pool:
        asyncio.run(exercise(pool))


@pytest.mark.parametrize("retired", [False, True])
async def test_a_close_after_a_failed_one_stops_the_process(tmp_path: Path, retired: bool) -> None:
    control = FakeProcessControl(forward_to=SYSTEM_PROCESS_CONTROL)
    session = make_session(tmp_path, process_control=control)
    await session.start()
    peer = session._transport
    assert peer is not None and peer.pid is not None
    process = psutil.Process(peer.pid)
    control.session_error = RuntimeError("the process table could not be read")
    if retired:
        session._retire_transport(peer, RuntimeError("the stream broke"))
        assert session._retirement is not None
        await session._retirement
    for _attempt in range(2):
        with pytest.raises(RuntimeError, match="process table"):
            await session.close()
    control.session_error = None
    await session.close()
    await session.close()
    assert not process.is_running() and session.close_isolated
    ended = [event async for event in session.events() if isinstance(event, SessionClosed)]
    assert len(ended) == 1


async def test_a_message_waits_until_the_retired_process_is_gone(tmp_path: Path) -> None:
    control = FakeProcessControl(forward_to=SYSTEM_PROCESS_CONTROL)
    session = make_session(tmp_path, process_control=control)
    await session.start()
    peer = session._transport
    assert peer is not None
    control.session_error = RuntimeError("the process table could not be read")
    session._retire_transport(peer)
    with pytest.raises(RuntimeError, match="process table"):
        await session._await_retirement()
    control.session_error = None
    await session._await_retirement()
    assert session._unclosed is None
    await session.close()


@pytest.mark.parametrize("retain_prefix", [True, False])
async def test_full_transcript_switch_delivers_only_the_new_timer(
    tmp_path: Path, retain_prefix: bool
) -> None:
    seed_replay_history(tmp_path)
    home = tmp_path / "home"
    full = transcript_path(SESSION_ID, home=home)
    assert full is not None
    source = full.rename(full.with_name("transcript.jsonl"))
    previous = source.read_bytes()
    replacement = previous.replace(b"former timer", b"fresh timer").replace(
        b"Old native reply", b"Fresh native reply"
    )
    session = make_session(tmp_path)
    harness = Harness(session, tmp_path)
    try:
        await session.start(resume=SESSION_ID)
        _ = full.write_bytes((previous if retain_prefix else b"") + replacement)
        session._idle_replies.pending = True
        session._replay_idle()
        _ = await harness.wait_for_type(TurnCompleted)
    finally:
        await harness.stop()
    replies = [event.text for event in harness.events if isinstance(event, TurnCompleted)]
    assert replies == ["MEIVA_DISPLAY_TO_USER\nFresh native reply"]
