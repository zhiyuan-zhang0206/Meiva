"""A session close that fails halfway: the lane finishes it, or the next Host does."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import connect
from typing import override
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import SessionClosed, TurnFaulted
from base.clock.tests.fakes import system_clock
from base.host.boundary.untyped import object_sequence
from base.lm.harness.cancel import CancelReport
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session.failure import HarnessStillRunningError
from base.log import logger
from meiva_meta_harness.agent_host.invocation.external.resident_policy import ResidentPolicy
from meiva_meta_harness.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_loop.delivery_session import (
    RecordDrain,
    Terminal,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import OpenTurn, read_open_turn
from meiva_meta_harness.agent_host.invocation.settlement.stop_note import (
    MAX_STOP_NOTES_IN_A_ROW,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT

from ..host_fixture import fixture_host
from ..managed.session_fixture import ScriptedDriver, ScriptedSession, inbound_request

# Recording that the Host ends the turn, and settling that after the harness is gone.
_MARK = "UPDATE OF stop_cause ON host_open_turn"
_SETTLE = "DELETE ON host_open_turn"


class _Session(ScriptedSession):
    def __init__(self) -> None:
        super().__init__()
        self.closes = 0
        self.close_error: Exception | None = None

    @override
    async def steer(self, command: SteerCommand) -> bool:
        return False

    @override
    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        raise OSError("the interrupt did not reach the harness")

    @override
    async def close(self, *, reason: str = "closed") -> None:
        self.closes += 1
        if self.close_error is not None:
            raise self.close_error
        await super().close(reason=reason)


class _Driver(ScriptedDriver):
    """Opens one session after the other and forgets each with its last record, as the real one."""

    def __init__(self) -> None:
        super().__init__(ScriptedSession())
        self.opened: list[_Session] = []
        self.offered: list[tuple[str, ...]] = []
        self.known: set[HarnessSession] = set()
        self.before_open: Callable[[], None] = lambda: None
        self.settled: Callable[[], None] = lambda: None

    @override
    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        assert first is not None
        self.before_open()
        self.offered.append(tuple(fact.content for fact in first.members))
        session = _Session()
        self.opened.append(session)
        self.known.add(session)
        return session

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
        if not writer_alive:
            self.known.remove(session)
        # The harness left no record that says how far the turn came.
        if writer_alive:
            return RecordDrain(frozenset())
        members = frozenset(fact.receipt.inbox_id for batch in submitted for fact in batch.members)
        return RecordDrain(frozenset(), uncertain=members)

    @override
    async def record_unread(
        self, agent: UUID, session: HarnessSession, keys: tuple[str, ...]
    ) -> None:
        self.settled()


@dataclass
class _Lane:
    writes: HostLocalWrites
    driver: _Driver
    service: DeliveryService
    task: asyncio.Task[None]
    stop: asyncio.Event

    async def until(self, done: Callable[[], bool]) -> None:
        async with asyncio.timeout(10):
            while not done():
                assert not self.task.done()
                await asyncio.sleep(0.01)

    def end(self) -> None:
        self.stop.set()
        self.service.wake_all()

    def refuse(self, step: str) -> None:
        with self.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            _ = conn.execute(
                f"CREATE TRIGGER refused BEFORE {step} BEGIN SELECT RAISE(ABORT, 'refused'); END"
            )

    def allow(self) -> None:
        with self.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            _ = conn.execute("DROP TRIGGER refused")

    def open_turn(self) -> OpenTurn | None:
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            return read_open_turn(conn)

    def failures(self) -> list[str]:
        """What the timeline says of a session that does not close."""
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            rows = TypeAdapter(list[tuple[str]]).validate_python(
                object_sequence(
                    conn.execute(
                        "SELECT payload FROM timeline_items WHERE item_id LIKE 'session-not-closed:%' "
                        "AND status = 'failed'"
                    ).fetchall()
                )
            )
        return [payload for (payload,) in rows]

    async def try_to_close(self, session: _Session, times: int) -> None:
        """Wake the lane, as a new message does, until it has tried so many times more."""
        for tries in range(session.closes + 1, session.closes + times + 1):
            self.service.wake_all()
            await self.until(lambda tries=tries: session.closes >= tries)

    def notes(self) -> list[str]:
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            facts = read_inbound_facts(conn, AGENT, after_id=0, limit=64)
        return [fact.content for fact in facts if fact.receipt.principal.value == "system"]


@asynccontextmanager
async def _running(tmp_path: Path) -> AsyncGenerator[_Lane]:
    """A lane whose first session runs the turn of the message `first`."""
    writes, driver, stop = fixture_host(tmp_path), _Driver(), asyncio.Event()
    selections = iter(range(1000))
    service = DeliveryService(
        writes,
        system_clock(),
        driver,
        mint_selection=lambda: f"selection-{next(selections)}",
        policy=ResidentPolicy(interrupt_seconds=0.05),
    )
    _ = writes.accept(inbound_request("first", InboxDelivery.QUEUE))
    wake = asyncio.Event()
    lane = _Lane(
        writes, driver, service, asyncio.create_task(service.run_inbox(AGENT, wake, stop)), stop
    )
    try:
        await lane.until(lambda: lane.open_turn() is not None)
        yield lane
    finally:
        lane.end()
        await asyncio.wait_for(lane.task, 10)


@pytest.mark.parametrize("step", [_MARK, _SETTLE])
async def test_a_close_that_could_not_be_recorded_is_finished_later(
    tmp_path: Path, step: str
) -> None:
    async with _running(tmp_path) as lane:
        [first] = lane.driver.opened
        lane.refuse(step)
        first.stream.put_nowait(SessionClosed("the harness ended"))
        first.stream.put_nowait(None)
        if step == _SETTLE:
            await lane.until(lambda: first not in lane.driver.known)
        await asyncio.sleep(0.1)
        assert lane.driver.opened == [first] and lane.notes() == []
        lane.allow()
        await lane.until(lambda: len(lane.driver.opened) == 2)
        [note] = lane.notes()
        assert lane.driver.offered == [("first",), (note,)]


async def test_a_turn_whose_end_could_not_be_recorded_goes_with_its_session(tmp_path: Path) -> None:
    async with _running(tmp_path) as lane:
        [first] = lane.driver.opened
        left: list[OpenTurn | None] = []
        lane.driver.before_open = lambda: left.append(lane.open_turn())
        first.close_error = OSError("not before the database accepts writes again")
        lane.refuse(_SETTLE)
        first.stream.put_nowait(TurnFaulted("input", "the turn failed"))
        await lane.until(lambda: first.closes >= 1)
        assert lane.open_turn() is not None, "the one write that failed"
        _ = lane.writes.accept(inbound_request("second", InboxDelivery.QUEUE))
        lane.allow()
        first.close_error = None
        await lane.until(lambda: len(lane.driver.opened) == 2)
        assert left == [None]


async def test_a_turn_end_that_fails_after_the_stop_is_settled_does_not_hold_the_lane(
    tmp_path: Path,
) -> None:
    """The last write of a close fails once, because another writer has the database."""
    async with _running(tmp_path) as lane:
        [first] = lane.driver.opened
        database = lane.writes.node.agent_state_dir / str(AGENT) / "agent.db"
        with closing(connect(database, isolation_level=None)) as other:

            def hold() -> None:
                _ = other.execute("BEGIN IMMEDIATE")
                lane.driver.settled = lambda: None

            failures: list[str] = []

            def let_go(message: object) -> None:
                failures.append(str(message))
                if other.in_transaction:
                    _ = other.execute("ROLLBACK")

            lane.driver.settled = hold
            sink = logger.add(let_go, level="WARNING", filter=lambda r: "failed" in r["message"])
            try:
                first.stream.put_nowait(None)
                await lane.until(lambda: failures != [])
                # As the input of a new turn: no session has the turn that ran before.
                await lane.until(lambda: any(session.inputs for session in lane.driver.opened[1:]))
            finally:
                logger.remove(sink)
        assert len(failures) == 1 and "database is locked" in failures[0]
        [note] = lane.notes()
        assert lane.driver.offered == [("first",), (note,)]


async def test_a_stop_that_cannot_close_the_session_leaves_the_host_running(
    tmp_path: Path,
) -> None:
    async with _running(tmp_path) as lane:
        [first] = lane.driver.opened
        first.close_error = OSError("the harness did not end")
        assert await lane.service.request_cancel(AGENT, turn_id="selection-0")
        await lane.until(lambda: first.closes >= 2)
        _ = lane.writes.accept(inbound_request("second", InboxDelivery.QUEUE))
        await asyncio.sleep(0.1)
        assert lane.driver.opened == [first], "no other session while the harness may still run"
        first.close_error = None
        await lane.until(lambda: len(lane.driver.opened) == 2)
        assert lane.driver.offered[-1] == ("second",), "what the user stopped is not resumed"


async def test_a_session_that_never_closes_is_reported_once(tmp_path: Path) -> None:
    async with _running(tmp_path) as lane:
        [first] = lane.driver.opened
        first.close_error = HarnessStillRunningError((4242,))
        first.stream.put_nowait(None)
        await lane.until(lambda: first.closes == 1)
        await lane.try_to_close(first, MAX_STOP_NOTES_IN_A_ROW - 1)
        assert lane.failures() == []
        await lane.try_to_close(first, 1)
        await lane.until(lambda: lane.failures() != [])
        [failure] = lane.failures()
        assert "PID 4242" in failure and "keeps trying" in failure
        first.close_error = OSError("another reason")
        await lane.try_to_close(first, 3)
        assert lane.failures() == [failure]
        first.close_error = None
        await lane.try_to_close(first, 1)
        await lane.until(lambda: len(lane.driver.opened) == 2)
        assert lane.failures() == [failure]


async def test_a_report_that_the_database_refuses_is_written_later(tmp_path: Path) -> None:
    async with _running(tmp_path) as lane:
        [first] = lane.driver.opened
        lane.refuse("INSERT ON timeline_items")
        first.close_error = OSError("the harness did not end")
        first.stream.put_nowait(None)
        await lane.until(lambda: first.closes == 1)
        await lane.try_to_close(first, MAX_STOP_NOTES_IN_A_ROW + 1)
        assert lane.failures() == []
        lane.allow()
        await lane.try_to_close(first, 1)
        await lane.until(lambda: lane.failures() != [])
        first.close_error = None


@pytest.mark.parametrize("step", [_MARK, _SETTLE])
async def test_a_host_that_stops_leaves_an_unfinished_close_to_the_next_one(
    tmp_path: Path, step: str
) -> None:
    async with _running(tmp_path) as lane:
        lane.refuse(step)
        lane.end()
        # Raising would cut off the other lanes; waiting for the session would never end.
        await asyncio.wait_for(asyncio.shield(lane.task), 5)
        lane.allow()
        assert lane.open_turn() is not None, "the next Host finds the turn and settles it"
