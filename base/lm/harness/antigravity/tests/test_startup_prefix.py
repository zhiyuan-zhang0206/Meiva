from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from base.lm.harness.antigravity.mapping import IdleReplies
from base.lm.harness.antigravity.subagent_files import SubagentReader
from base.lm.harness.antigravity.tests.support import Harness, make_session, seed_replay_history
from base.lm.harness.antigravity.transcript.snapshot import TranscriptSnapshot, transcript_path
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.session import SessionClosedError
from base.lm.harness.session.transcript.record_file import RecordPrefix

SESSION_ID = "conv-acp"
TIMEOUT_S = 5


class PrefixGate:
    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.entered = asyncio.Event()
        self.finished = Event()
        self.hold = True

    def read(self, session_id: str, home: Path | None, cancelled: Event) -> RecordPrefix | None:
        if not self.hold:
            return TranscriptSnapshot.count_prefix(session_id, home, cancelled)
        _ = self.loop.call_soon_threadsafe(self.entered.set)
        if not cancelled.wait(TIMEOUT_S):
            raise TimeoutError("prefix worker was not cancelled")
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
                    await asyncio.wait_for(opening, 1)
                assert await asyncio.wait_for(followup, 1) == 42
                assert gate.finished.is_set()
                assert not (tmp_path / "frames.jsonl").exists()
            finally:
                await session.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        asyncio.run(exercise(pool))


@pytest.mark.parametrize(("change", "expected"), [("append", 1), ("rotate", 0), ("full", 0)])
def test_idle_replay_validates_startup_prefix_identity(
    tmp_path: Path, change: str, expected: int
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

    idle = IdleReplies(0, 8, pending=True, startup_prefix=prefix)
    replay = idle.replay(None, SESSION_ID, SubagentReader(home), home=home)
    assert replay is not None
    assert replay[0].offset == expected
