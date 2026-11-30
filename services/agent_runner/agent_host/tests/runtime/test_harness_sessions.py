from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.lm.harness import EventSubscription, HarnessInput, Reconciliation, RegistrationStore
from base.lm.harness.antigravity import AgyTransport, AntigravityConfig
from base.lm.harness.process import CloseResidueError
from base.log.tests.log_records import LogRecords
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.runtime import (
    AgentRuntime,
    HarnessCloseFenceError,
    HarnessSessions,
)


class ClosingEngine:
    def __init__(self, error: BaseException | None = None, *, exit_code: int | None = None) -> None:
        self.harness = Harness.CODEX
        self.model = None
        self.error = error
        # meiva:note
        # The three states a real engine answers after close (task #5616).
        self.exit_code: int | None = exit_code
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False
        self.closed = False

    async def subscribe(self) -> EventSubscription:
        raise AssertionError("these tests never watch events")

    async def deliver(self, inputs: Sequence[HarnessInput], *, compaction_note: str = "") -> None:
        raise AssertionError("these tests never deliver")

    @property
    def context_compacted(self) -> bool:
        return False

    @property
    def generation(self) -> int:
        return 0

    @property
    def has_unpresented_turn(self) -> bool:
        return False

    async def reconcile(self, keys: Sequence[str]) -> Mapping[str, Reconciliation]:
        raise AssertionError("these tests never reconcile")

    def adopt(self, keys: Sequence[str]) -> None:
        raise AssertionError("these tests never adopt")

    async def retire(self, reason: str) -> None:
        raise AssertionError("these tests never retire")

    def notify_inbound(self) -> None:
        raise AssertionError("these tests never wake")

    async def wait_inbound(self, timeout: float) -> None:
        raise AssertionError("these tests never wait")

    def silence_floor_monotonic(self, turn_ids: object) -> float | None:
        return None

    async def interrupt(self) -> object:
        raise AssertionError("retirement must close the session")

    async def close(self, *, reason: str = "closed") -> None:
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.error is not None:
            raise self.error
        self.closed = True


# meiva:note
# Collects what the host would write to agents_meta (task #5616).
class ExitRecorder:
    def __init__(self) -> None:
        self.writes: list[tuple[int, int | None]] = []

    async def __call__(
        self, agent_id: int, exit_code: int | None, _incarnation: RuntimeIncarnation | None
    ) -> None:
        self.writes.append((agent_id, exit_code))


def runtime(engine: ClosingEngine | TransportBackedEngine) -> AgentRuntime:
    return AgentRuntime(
        fingerprint="old",
        llm=Mock(),
        harness=engine.harness,
        harness_bridge=engine,
    )


async def wait_for_retirement(
    owner: HarnessSessions, agent_id: int, entered: asyncio.Event
) -> Exception | None:
    entered.set()
    try:
        await owner.join(agent_id)
    except Exception as error:
        return error
    return None


@pytest.mark.parametrize("fails", [False, True])
async def test_cancelled_join_preserves_the_close_and_the_next_admission_fence(
    tmp_path: Path, fails: bool
) -> None:
    error = RuntimeError("close failed after the waiter left") if fails else None
    engine = ClosingEngine(error)
    owner = HarnessSessions(
        RegistrationStore(tmp_path), record_exit=ExitRecorder(), clock=system_clock()
    )
    await owner.start()
    owner.retire(1, runtime(engine))
    try:
        await engine.started.wait()
        async with asyncio.TaskGroup() as tasks:
            entered = asyncio.Event()
            waiter = tasks.create_task(wait_for_retirement(owner, 1, entered))
            await entered.wait()
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert not engine.cancelled
            entered = asyncio.Event()
            replacement = tasks.create_task(wait_for_retirement(owner, 1, entered))
            await entered.wait()
            assert not replacement.done(), "a cancelled waiter must leave the fence in place"
            engine.release.set()
            if error is None:
                assert await replacement is None
                await owner.join(1)
                assert engine.closed
                later = ClosingEngine()
                later.release.set()
                owner.retire(1, runtime(later))
                await owner.join(1)
                assert later.closed
            else:
                refused = await replacement
                assert isinstance(refused, HarnessCloseFenceError)
                assert refused.__cause__ is error
    finally:
        engine.release.set()
        await owner.aclose()


@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
async def test_failed_close_keeps_rejecting_joins_without_cancelling_another_agent(
    tmp_path: Path, loguru_records: LogRecords, error_type: type[BaseException]
) -> None:
    error = error_type("CLI transport did not close")
    failed, other = ClosingEngine(error), ClosingEngine()
    owner = HarnessSessions(
        RegistrationStore(tmp_path), record_exit=ExitRecorder(), clock=system_clock()
    )
    await owner.start()
    owner.retire(1, runtime(failed))
    owner.retire(2, runtime(other))
    try:
        await failed.started.wait()
        await other.started.wait()
        with pytest.raises(RuntimeError, match="already has a retiring harness session"):
            owner.retire(1, runtime(failed))
        failed.release.set()
        refusals: list[HarnessCloseFenceError] = []
        for _ in range(2):
            with pytest.raises(HarnessCloseFenceError) as raised:
                await owner.join(1)
            assert raised.value.__cause__ is error
            assert raised.value.running is None
            refusals.append(raised.value)
        assert refusals[0] is not refusals[1], "each refusal is new, so no traceback grows"
        assert not other.cancelled
        other.release.set()
        await owner.join(2)
        assert other.closed
        assert owner.failures == [error]
        assert len(loguru_records.events("harness_close_failed")) == 1
    finally:
        failed.release.set()
        other.release.set()
        await owner.aclose()
    [summary] = loguru_records.events("harness_close_failures")
    assert "1 session close(s) raised" in summary["message"]
    assert "CLI transport did not close" in summary["message"]
    assert owner.failures == [error]
    with pytest.raises(HarnessCloseFenceError) as raised:
        await owner.join(1)
    assert raised.value.__cause__ is error


class ResidueProbe:
    def __init__(self, *alive: int) -> None:
        self.started = dict.fromkeys(alive, 1.0)

    def descendants(self, pid: int) -> dict[int, str]:
        del pid
        return {}

    def tool_processes(self, pid: int) -> dict[int, str]:
        del pid
        return {}

    def is_alive(self, pid: int) -> bool:
        return pid in self.started

    def started_at(self, pid: int) -> float | None:
        return self.started.get(pid)

    def kill(self, pid: int, sig: int) -> None:
        del sig
        _ = self.started.pop(pid, None)


# meiva:note
# The defect of task #7074: a close that left a process running fenced the agent for the life of
# the host, so every later wake crashed on the same stored error until the agent was reaped. The
# fence guards one thing, a previous CLI that may still hold the transcript; it refuses while a
# residue process is alive and admits the next session once none is; a residue pid that now belongs
# to a process started later (103 below) counts as exited.
async def test_a_residue_fence_lifts_once_the_residue_has_exited(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    probe = ResidueProbe(101, 102, 103)
    residue = CloseResidueError("codex", 7, {101: 1.0, 102: 1.0, 103: 1.0}, probe)
    engine = ClosingEngine(residue)
    engine.release.set()
    owner = HarnessSessions(
        RegistrationStore(tmp_path), record_exit=ExitRecorder(), clock=system_clock()
    )
    await owner.start()
    try:
        owner.retire(7, runtime(engine))
        with pytest.raises(HarnessCloseFenceError) as raised:
            await owner.join(7)
        assert raised.value.running == (101, 102, 103)
        assert raised.value.__cause__ is residue
        del probe.started[101]
        probe.started[103] = 2.0
        with pytest.raises(HarnessCloseFenceError) as raised:
            await owner.join(7)
        assert raised.value.running == (102,)
        del probe.started[102]
        await owner.join(7)
        assert len(loguru_records.events("harness_close_residue_gone")) == 1
        await owner.join(7)
        later = ClosingEngine()
        later.release.set()
        owner.retire(7, runtime(later))
        await owner.join(7)
        assert later.closed
        assert owner.failures == [residue]
    finally:
        await owner.aclose()


# meiva:note
# The four states of the recorded exit status (task #5616). Only a close that
# actually finished may write: a session still running, a close that raised, and an
# agent with no harness bridge at all (the built-in meiva loop has no CLI child) must
# all leave the row untouched — the third case is the "never fake a 0" ruling.
@pytest.mark.parametrize("exit_code", [7, 0])
async def test_a_closed_session_records_its_exit_code(tmp_path: Path, exit_code: int) -> None:
    recorder = ExitRecorder()
    engine = ClosingEngine(exit_code=exit_code)
    owner = HarnessSessions(RegistrationStore(tmp_path), record_exit=recorder, clock=system_clock())
    await owner.start()
    try:
        owner.retire(41, runtime(engine))
        await engine.started.wait()
        assert recorder.writes == [], "a running session has no exit status to record"
        engine.release.set()
        await owner.join(41)
        assert engine.closed
        assert recorder.writes == [(41, exit_code)]
    finally:
        engine.release.set()
        await owner.aclose()


@pytest.mark.parametrize("exit_code", [None, 9])
async def test_a_failed_close_records_its_observed_exit(
    tmp_path: Path, exit_code: int | None
) -> None:
    recorder = ExitRecorder()
    engine = ClosingEngine(RuntimeError("CLI transport did not close"), exit_code=exit_code)
    owner = HarnessSessions(RegistrationStore(tmp_path), record_exit=recorder, clock=system_clock())
    await owner.start()
    try:
        owner.retire(42, runtime(engine))
        await engine.started.wait()
        engine.release.set()
        with pytest.raises(RuntimeError, match="did not close"):
            await owner.join(42)
        assert recorder.writes == ([] if exit_code is None else [(42, exit_code)])
    finally:
        engine.release.set()
        await owner.aclose()


async def test_the_builtin_meiva_loop_never_records_a_zero(tmp_path: Path) -> None:
    recorder = ExitRecorder()
    owner = HarnessSessions(RegistrationStore(tmp_path), record_exit=recorder, clock=system_clock())
    await owner.start()
    try:
        owner.retire(43, AgentRuntime(fingerprint="builtin", llm=Mock(), harness=Harness.MEIVA))
        await owner.aclose()
        assert recorder.writes == [], "no CLI child exists, so nothing may be recorded as 0"
    finally:
        await owner.aclose()


# meiva:note
# The adapter layer is where "we record the exit status" can still be wrong while the
# recording layer is right, so this drives a real child process — a stub script that
# exits 3 — through the production transport, then through the real `_close`, and
# asserts the recorded value is that status rather than NULL (task #5616).
class TransportBackedEngine:
    def __init__(self, transport: AgyTransport) -> None:
        self.harness = Harness.ANTIGRAVITY
        self.model = None
        self._transport = transport

    async def subscribe(self) -> EventSubscription:
        raise AssertionError("these tests never watch events")

    async def deliver(self, inputs: Sequence[HarnessInput], *, compaction_note: str = "") -> None:
        raise AssertionError("these tests never deliver")

    @property
    def context_compacted(self) -> bool:
        return False

    @property
    def generation(self) -> int:
        return 0

    @property
    def has_unpresented_turn(self) -> bool:
        return False

    async def reconcile(self, keys: Sequence[str]) -> Mapping[str, Reconciliation]:
        raise AssertionError("these tests never reconcile")

    def adopt(self, keys: Sequence[str]) -> None:
        raise AssertionError("these tests never adopt")

    async def retire(self, reason: str) -> None:
        raise AssertionError("these tests never retire")

    def notify_inbound(self) -> None:
        raise AssertionError("these tests never wake")

    async def wait_inbound(self, timeout: float) -> None:
        raise AssertionError("these tests never wait")

    def silence_floor_monotonic(self, turn_ids: object) -> float | None:
        return None

    async def interrupt(self) -> object:
        raise AssertionError("this engine is never interrupted")

    async def close(self, *, reason: str = "closed") -> None:
        await self._transport.close()

    @property
    def exit_code(self) -> int | None:
        return self._transport.returncode


@pytest.mark.parametrize("stdout_eof_before_exit", [False, True])
async def test_a_real_child_exit_status_reaches_the_recorder(
    tmp_path: Path, stdout_eof_before_exit: bool
) -> None:
    stub = tmp_path / "stub-cli"
    _ = stub.write_text(
        "#!/bin/sh\ntrap 'exit 3' INT\nexec 1>&-\nread -r line\n"
        if stdout_eof_before_exit
        else "#!/bin/sh\nexit 3\n"
    )
    stub.chmod(0o755)
    config = AntigravityConfig(cwd=tmp_path, executable=(str(stub),))
    transport = AgyTransport(
        config, environ={}, owner_uid=os.getuid(), generation_id=uuid4().hex, clock=system_clock()
    )
    recorder = ExitRecorder()
    owner = HarnessSessions(RegistrationStore(tmp_path), record_exit=recorder, clock=system_clock())
    await owner.start()
    try:
        await transport.start()
        async with asyncio.timeout(3):
            if stdout_eof_before_exit:
                assert [event async for event in transport.events()] == []
                assert transport.alive
            else:
                while transport.alive:
                    await asyncio.sleep(0.005)
        owner.retire(44, runtime(TransportBackedEngine(transport)))
        await owner.join(44)
        assert recorder.writes == [(44, 3)]
    finally:
        await owner.aclose()
        await transport.close()


async def test_a_running_session_records_nothing(tmp_path: Path) -> None:
    recorder = ExitRecorder()
    engine = ClosingEngine(exit_code=7)
    owner = HarnessSessions(RegistrationStore(tmp_path), record_exit=recorder, clock=system_clock())
    await owner.start()
    try:
        owner.retire(45, runtime(engine))
        await engine.started.wait()
        assert recorder.writes == []
    finally:
        engine.release.set()
        await owner.aclose()
