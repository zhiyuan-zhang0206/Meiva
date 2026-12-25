"""The end of a lane: nothing it waits for holds it up, and every input is accounted for."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import Literal, override
from uuid import UUID

import pytest

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import (
    InputInContext,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
)
from base.clock.tests.fakes import system_clock
from base.lm.harness.cancel import CancelReport, unobserved_cancel
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from base.native_process.stop_timing import STOP_UNIT_GRACE_S
from meiva_meta_harness.agent_host.invocation.external.resident_policy import ResidentPolicy
from meiva_meta_harness.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_loop.delivery_session import (
    RecordDrain,
    Terminal,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_loop.lane_records import (
    LaneRecords,
    StoppedTurn,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_stop import (
    HARNESS_KILL_S,
    HOST_EXIT_S,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    StopCause,
    TurnStop,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT

from ..host_fixture import fixture_host, submit_chat
from ..managed.session_fixture import ScriptedDriver, ScriptedSession, inbound_request
from ..managed.stop_fixture import AT, close_turn, not_rerun, open_turn, stop_notes, waiting_inputs


async def _nothing() -> None:
    pass


class _Session(ScriptedSession):
    """A harness whose calls can hang. It ends its turn at an interrupt."""

    harness = "claude_code"

    def __init__(self) -> None:
        super().__init__()
        self.steered: list[str] = []
        self.hang = asyncio.Event()
        self.on_interrupt: Callable[[], Awaitable[None]] = _nothing
        self.on_close: Callable[[], Awaitable[None]] = _nothing
        self.closes = 0
        self.opens_turns = True
        self.on_start: Callable[[], Awaitable[None]] = _nothing

    @override
    async def start(self, *, resume: str | None = None) -> None:
        await self.on_start()

    @override
    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        if self.opens_turns:
            await super().deliver(inputs)
        else:
            self.writing.set()
            _ = await self.hang.wait()

    @override
    async def steer(self, command: SteerCommand) -> bool:
        self.steered.append(command.input.key)
        self.writing.set()
        _ = await self.hang.wait()
        return True

    @override
    async def compact(self) -> None:
        self.writing.set()
        _ = await self.hang.wait()

    @override
    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        assert turn_id is not None
        self.stream.put_nowait(TurnFaulted(turn_id, "Interrupted"))
        await self.on_interrupt()
        return unobserved_cancel(turn_id=turn_id)

    @override
    async def close(self, *, reason: str = "closed") -> None:
        self.closes += 1
        await self.on_close()
        await super().close(reason=reason)

    def begin_turn(self, name: str, key: str) -> None:
        self.stream.put_nowait(TurnStarted(name, TurnOrigin.INPUT, (key,), 1))
        self.stream.put_nowait(InputInContext(key, name, 1))


class _Driver(ScriptedDriver):
    """The last record holds what the test says: which inputs a turn took, and whether it ended."""

    def __init__(self, writes: HostLocalWrites, session: _Session) -> None:
        super().__init__(session)
        self._writes = writes
        self.completed: tuple[int, ...] = ()
        self.interrupted: tuple[int, ...] = ()
        self.uncertain: tuple[int, ...] = ()
        self.killed = 0
        self.on_kill: Callable[[], None] = lambda: None
        self.unread_errors: list[Exception] = []

    @override
    async def project(
        self,
        agent: UUID,
        session: HarnessSession,
        *,
        writer_alive: bool,
        terminal: Terminal | None,
        submitted: tuple[HarnessTurn, ...],
    ) -> RecordDrain:
        if writer_alive:
            return RecordDrain(frozenset())
        with self._writes.local_turn_transaction(agent, write=True) as (conn, _):
            for ids, completed in ((self.completed, True), (self.interrupted, False)):
                if ids:
                    close_turn(conn, "claude_code", ids, completed=completed)
        held = {fact.receipt.inbox_id for batch in submitted for fact in batch.members}
        return RecordDrain(
            frozenset(held & {*self.completed, *self.interrupted}),
            frozenset(held & {*self.uncertain}),
        )

    @override
    async def record_unread(
        self, agent: UUID, session: HarnessSession, keys: tuple[str, ...]
    ) -> None:
        if self.unread_errors:
            raise self.unread_errors.pop()

    @override
    async def kill_harness(self, agent: UUID) -> None:
        self.killed += 1
        self.on_kill()


@dataclass
class _Lane:
    writes: HostLocalWrites
    session: _Session
    driver: _Driver
    service: DeliveryService
    task: asyncio.Task[None]
    stop: asyncio.Event
    inputs: list[int] = field(default_factory=list[int])

    async def steer(self, text: str) -> int:
        """Hand a second input to the running turn; the harness does not answer the write."""
        inbox_id = self.writes.accept(inbound_request(text, InboxDelivery.STEER)).receipt.inbox_id
        self.service.wake_all()
        _ = await asyncio.wait_for(self.session.writing.wait(), 5)
        return inbox_id

    async def end(self, *, within: float = 5) -> None:
        self.stop.set()
        await asyncio.wait_for(asyncio.shield(self.task), within)

    def recorded_inputs(self) -> tuple[int, ...]:
        """The inputs of the open turn for a Host that finds this database after a crash."""
        row = open_turn(self.writes)
        return () if row is None else row.inbox_ids

    async def until(self, done: Callable[[], bool]) -> None:
        async with asyncio.timeout(5):
            while not done():
                await asyncio.sleep(0.01)


@asynccontextmanager
async def _running(
    directory: Path,
    *,
    first: str | None = "first",
    stop: asyncio.Event | None = None,
    interrupt_seconds: float = 0.2,
    kill_after_s: float = HARNESS_KILL_S,
    restarting: Callable[[], bool] = lambda: False,
    admit: Callable[[], Awaitable[None]] = _nothing,
) -> AsyncGenerator[_Lane]:
    """A lane, in the turn of the input `first`."""
    writes, session = fixture_host(directory), _Session()
    driver, selections = _Driver(writes, session), iter(range(1000))

    async def admitted(_agent: UUID) -> bool:
        await admit()
        return True

    service = DeliveryService(
        writes,
        system_clock(),
        driver,
        mint_selection=lambda: f"selection-{next(selections)}",
        policy=ResidentPolicy(interrupt_seconds=interrupt_seconds),
        kill_after_s=kill_after_s,
        pending_change=lambda _agent: restarting(),
        admit=admitted,
    )
    stop = stop or asyncio.Event()
    inputs = [] if first is None else [submit_chat(writes, first)]
    task = asyncio.create_task(service.run_inbox(AGENT, asyncio.Event(), stop))
    lane = _Lane(writes, session, driver, service, task, stop, inputs)
    try:
        if first is not None:
            await lane.until(lambda: open_turn(writes) is not None)
        yield lane
    finally:
        session.hang.set()
        await lane.end(within=30)


def test_a_stopping_host_is_done_before_launchd_kills_it() -> None:
    assert ResidentPolicy().interrupt_seconds < HARNESS_KILL_S < HOST_EXIT_S < STOP_UNIT_GRACE_S


@pytest.mark.parametrize("outcome", ["absent", "completed", "interrupted", "uncertain"])
async def test_an_input_cut_off_on_its_way_is_settled_by_the_record(
    tmp_path: Path, outcome: Literal["absent", "completed", "interrupted", "uncertain"]
) -> None:
    async with _running(tmp_path) as lane:
        [first] = lane.inputs
        second = await lane.steer("second")
        lane.driver.interrupted = (first, second) if outcome == "interrupted" else (first,)
        lane.driver.completed = (second,) if outcome == "completed" else ()
        lane.driver.uncertain = (second,) if outcome == "uncertain" else ()
        await lane.end(within=2)
        assert lane.session.closes == 1 and lane.driver.killed == 0
        [note] = stop_notes(lane.writes)
        assert f"#{first}" in note and (f"#{second}" in note) is (outcome == "interrupted")
        # Only an input that nobody read is offered again.
        assert (second in await waiting_inputs(lane.writes)) is (outcome == "absent")
        rows = not_rerun(lane.writes)
        assert len(rows) == (outcome == "uncertain") and all(f"#{second}" in row for row in rows)


async def test_a_stop_does_not_wait_for_a_compaction(tmp_path: Path) -> None:
    async with _running(tmp_path, first=None) as lane:
        await lane.service.queue_compact(AGENT, "compact")
        _ = await asyncio.wait_for(lane.session.writing.wait(), 5)
        await lane.end(within=2)
        assert lane.session.closes == 1


async def test_a_stop_does_not_wait_for_a_harness_to_start(tmp_path: Path) -> None:
    async with _running(tmp_path, first=None) as lane:
        starting, cut_off = asyncio.Event(), asyncio.Event()

        async def hang() -> None:
            starting.set()
            try:
                _ = await lane.session.hang.wait()
            except asyncio.CancelledError:
                cut_off.set()
                raise

        lane.session.on_start = hang
        inbox_id = submit_chat(lane.writes, "first")
        lane.service.wake_all()
        _ = await asyncio.wait_for(starting.wait(), 5)
        await lane.end(within=2)
        assert cut_off.is_set(), "a start that is cut off ends its own harness"
        assert await waiting_inputs(lane.writes) == [inbox_id] and not stop_notes(lane.writes)


async def test_a_stop_does_not_wait_for_a_turn_to_open(tmp_path: Path) -> None:
    async with _running(tmp_path, first=None) as lane:
        lane.session.opens_turns = False
        inbox_id = submit_chat(lane.writes, "first")
        lane.service.wake_all()
        _ = await asyncio.wait_for(lane.session.writing.wait(), 5)
        # It read the input and was stopped before it reported the turn.
        lane.driver.interrupted = (inbox_id,)
        await lane.end(within=2)
        [note] = stop_notes(lane.writes)
        assert f"#{inbox_id}" in note and await waiting_inputs(lane.writes) != [inbox_id]


@pytest.mark.parametrize("phase", ["interrupt", "close"])
@pytest.mark.parametrize("stopped", [None, "first", "second"])
async def test_a_turn_that_starts_while_the_session_ends_is_in_the_note(
    tmp_path: Path, phase: str, stopped: str | None
) -> None:
    """The user's stop takes only the inputs of its own turn out of the note."""
    # What happens during the interrupt is not to be cut off by its deadline.
    async with _running(tmp_path, interrupt_seconds=5) as lane:
        [first] = lane.inputs
        second = await lane.steer("second")
        lane.driver.interrupted = (first, second)

        async def go_on() -> None:
            lane.session.on_interrupt = _nothing
            if phase == "close":
                lane.session.stream.put_nowait(TurnFaulted("input", "Interrupted"))
            lane.session.begin_turn("next", lane.session.steered[0])
            # Also after a crash: the next Host has only the row. It is written after the lane knows
            # of the turn, so the lane does not tell when it is there.
            await lane.until(lambda: lane.recorded_inputs() == (first, second))
            if stopped is not None:
                selection = "selection-0" if stopped == "first" else "selection-1"
                assert await lane.service.request_cancel(AGENT, turn_id=selection)

        if phase == "interrupt":
            lane.session.on_interrupt = go_on
        else:
            lane.session.harness = "meiva"
            lane.session.on_close = go_on
        await lane.end()
        [note] = stop_notes(lane.writes)
        assert (f"#{first}" in note) is (stopped != "first")
        assert (f"#{second}" in note) is (stopped != "second")
        assert {first, second}.isdisjoint(await waiting_inputs(lane.writes))


async def test_a_session_is_closed_after_the_write_that_names_its_last_turn(tmp_path: Path) -> None:
    """However long that write takes: a Host killed during the close leaves a complete row."""
    async with _running(tmp_path, interrupt_seconds=5) as lane:
        [first] = lane.inputs
        second = await lane.steer("second")
        lane.driver.interrupted = (first, second)
        started, at_close = asyncio.Event(), list[tuple[int, ...]]()

        async def close() -> None:
            at_close.append(lane.recorded_inputs())

        with ExitStack() as held:

            async def go_on() -> None:
                lane.session.on_interrupt = _nothing
                await lane.until(lambda: lane.service.running_inputs(AGENT) == ())
                _ = held.enter_context(lane.writes.node.commit_gate)
                lane.session.begin_turn("next", lane.session.steered[0])
                await lane.until(lambda: lane.service.running_inputs(AGENT) == (second,))
                started.set()

            lane.session.on_interrupt, lane.session.on_close = go_on, close
            lane.stop.set()
            _ = await asyncio.wait_for(started.wait(), 5)
            await asyncio.sleep(0.05)
            assert lane.session.closes == 0
        await lane.end()
        assert at_close == [(first, second)]


async def test_the_next_session_may_use_the_name_of_a_stopped_turn(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    records, stop = LaneRecords(writes, system_clock().now), TurnStop(StopCause.SESSION, AT)
    first = submit_chat(writes, "first")
    await records.open_turn(AGENT, OpenTurn("claude_code", None, "turn-1", AT, AT, (first,)))
    await records.mark_stopped(AGENT, stop)
    turn = StoppedTurn("selection", (first,), "turn-1", closing=True)
    request = inbound_request("Do something else", InboxDelivery.QUEUE)
    assert await records.accept_interrupt(request, lambda: turn) == ("selection", first)
    await records.settle_stop(AGENT, stop, uncertain=frozenset())
    # The session had gone on with another turn, so nothing reported the end of the stopped one.
    second = submit_chat(writes, "second")
    await records.open_turn(AGENT, OpenTurn("claude_code", None, "turn-1", AT, AT, (second,)))
    row = open_turn(writes)
    assert row is not None and row.inbox_ids == (second,)


async def test_a_stop_lets_a_close_that_began_reach_its_end(tmp_path: Path) -> None:
    async with _running(tmp_path) as lane:
        lane.driver.interrupted = tuple(lane.inputs)
        closing, go_on = asyncio.Event(), asyncio.Event()

        async def slowly() -> None:
            closing.set()
            _ = await go_on.wait()

        lane.session.on_close = slowly
        lane.session.stream.put_nowait(None)
        _ = await asyncio.wait_for(closing.wait(), 5)
        lane.stop.set()
        await asyncio.sleep(0.05)
        assert not lane.task.done()
        go_on.set()
        await lane.end(within=2)
        assert lane.session.closes == 1
        [note] = stop_notes(lane.writes)
        assert "Your harness session ended" in note


async def test_a_close_that_fails_after_the_note_does_not_write_it_again(tmp_path: Path) -> None:
    async with _running(tmp_path) as lane:
        lane.driver.interrupted = tuple(lane.inputs)
        lane.driver.unread_errors = [OSError("the database is locked")]
        lane.session.stream.put_nowait(None)
        await lane.until(lambda: not lane.driver.unread_errors)
        assert len(stop_notes(lane.writes)) == 1
        await lane.end(within=2)
        assert len(stop_notes(lane.writes)) == 1 and lane.session.closes == 1
        assert lane.service.forget(AGENT), "the next try closed the session"


async def test_a_stop_lets_a_harness_switch_reach_its_end(tmp_path: Path) -> None:
    switching, go_on, switched = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def switch() -> None:
        switching.set()
        _ = await go_on.wait()
        switched.set()

    async with _running(tmp_path, first=None, restarting=lambda: True, admit=switch) as lane:
        _ = await asyncio.wait_for(switching.wait(), 5)
        lane.stop.set()
        await asyncio.sleep(0.05)
        go_on.set()
        await lane.end(within=2)
        assert switched.is_set()


async def test_lanes_that_are_stuck_at_the_same_time_are_killed_together(tmp_path: Path) -> None:
    """Every close holds a shared worker thread until its harness is gone."""
    loop, stop, kill_after_s = asyncio.get_running_loop(), asyncio.Event(), 0.4
    loop.set_default_executor(ThreadPoolExecutor(2))
    gone = [Event() for _ in range(6)]
    lanes: list[_Lane] = []

    async def stuck(number: int) -> None:
        directory = tmp_path / str(number)
        directory.mkdir()
        async with _running(directory, stop=stop, kill_after_s=kill_after_s) as lane:

            async def close() -> None:
                _ = await asyncio.to_thread(gone[number].wait, 10)

            lane.session.on_close = close
            lane.driver.interrupted = tuple(lane.inputs)
            lane.driver.on_kill = gone[number].set
            lanes.append(lane)
            _ = await stop.wait()

    running = [asyncio.create_task(stuck(number)) for number in range(len(gone))]
    try:
        async with asyncio.timeout(20):
            while len(lanes) < len(gone):
                await asyncio.sleep(0.01)
        began = loop.time()
        stop.set()
        _ = await asyncio.gather(*running)
        took = loop.time() - began
    finally:
        for event in gone:
            event.set()
    assert [lane.driver.killed for lane in lanes] == [1] * len(lanes)
    assert kill_after_s <= took < kill_after_s + 1.5
    assert all(len(stop_notes(lane.writes)) == 1 for lane in lanes)


async def test_the_cause_of_a_stop_is_recorded_before_the_harness_ends(tmp_path: Path) -> None:
    """The Host may leave while a harness still runs. The next one then tells the Agent why."""
    async with _running(tmp_path) as lane:
        closing, go_on = asyncio.Event(), asyncio.Event()

        async def close() -> None:
            closing.set()
            _ = await go_on.wait()

        lane.session.on_close = close
        lane.stop.set()
        _ = await asyncio.wait_for(closing.wait(), 5)
        row = open_turn(lane.writes)
        assert row is not None and row.stop is not None and row.inbox_ids == tuple(lane.inputs)
        assert row.stop.cause is StopCause.RESTART
        go_on.set()


async def test_a_harness_whose_close_fails_is_killed_before_the_host_ends(tmp_path: Path) -> None:
    async with _running(tmp_path) as lane:

        async def fail() -> None:
            raise OSError("the harness did not end")

        lane.session.on_close = fail
        await lane.end(within=2)
        assert lane.driver.killed == 1
