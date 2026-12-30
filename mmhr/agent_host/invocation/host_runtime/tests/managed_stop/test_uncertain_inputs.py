"""Inputs whose outcome the harness record does not tell: only those are not run again, and the
timeline names each of them."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import override
from uuid import UUID

import pytest

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.timeline.timeline_v4 import TimelineItemStatus
from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import SessionClosed, TurnFaulted
from base.clock.tests.fakes import system_clock
from base.lm.harness.protocol import HarnessSession
from mmhr.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites
from mmhr.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.delivery_session import (
    RecordDrain,
    Terminal,
)
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.lane_records import (
    LaneRecords,
    StoppedTurn,
)
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedHarness,
    ProjectionGap,
    RecordScan,
    projection_gap,
)
from mmhr.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    record_open_turn,
)
from mmhr.domain.peer_contract.tests.ids import AGENT
from mmhr.domain.timeline.v4_store import TimelineStoreV4

from ..host_fixture import fixture_host, submit_chat
from ..managed.session_fixture import ScriptedDriver, ScriptedSession, inbound_request
from ..managed.stop_fixture import (
    AT,
    close_turn,
    killed_during_a_turn,
    killed_record,
    not_rerun,
    offer_input,
    start_next_host,
    stop_notes,
    undecided,
    waiting_inputs,
)


def _gap(source_ref: str, input_keys: tuple[str, ...] | None) -> ProjectionGap:
    return projection_gap(
        "codex", "session", source_ref, "broken row", datetime.now(UTC), input_keys=input_keys
    )


@pytest.mark.parametrize("harness", ["meiva", "codex"])
async def test_an_unread_input_beside_a_killed_turn_is_offered_again(
    tmp_path: Path, harness: ProjectedHarness
) -> None:
    writes = fixture_host(tmp_path)
    read = killed_during_a_turn(writes, harness)
    unread = submit_chat(writes, "steered, never read")
    key = offer_input(writes, unread)
    record = replace(killed_record(harness, read), verified_absent=frozenset({key}))
    await start_next_host(writes, tmp_path, harness, record)
    [note] = stop_notes(writes)
    assert f"inbox #{read}." in note and not_rerun(writes) == []
    waiting = await waiting_inputs(writes)
    assert unread in waiting and read not in waiting


async def test_a_killed_turn_does_not_hold_later_inputs(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    read = killed_during_a_turn(writes, "meiva")
    # The record of the killed turn never ends, so every later start reads it again.
    record = killed_record("meiva", read)
    await start_next_host(writes, tmp_path, "meiva", record)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        close_turn(conn, "meiva", (read + 1,), completed=True)
    later = submit_chat(writes, "days later, offered but never read")
    key = offer_input(writes, later)
    await start_next_host(
        writes, tmp_path, "meiva", replace(record, verified_absent=frozenset({key}))
    )
    assert await waiting_inputs(writes) == [later]
    assert len(stop_notes(writes)) == 1 and not_rerun(writes) == []


async def test_a_note_names_every_input_of_the_interrupted_turn(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    first, second = killed_during_a_turn(writes, "meiva"), submit_chat(writes, "more work")
    keys = (killed_record("meiva", first).unfinished[0], offer_input(writes, second))
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_open_turn(conn, OpenTurn("meiva", None, "live", AT, AT, (first, second)))
    await start_next_host(writes, tmp_path, "meiva", RecordScan(unfinished=keys))
    [note] = stop_notes(writes)
    assert f"inbox #{first}, #{second}." in note and not_rerun(writes) == []


@pytest.mark.parametrize("whole", [False, True])
async def test_the_timeline_names_the_inputs_that_an_unreadable_record_leaves_open(
    tmp_path: Path, whole: bool
) -> None:
    writes = fixture_host(tmp_path)
    named = submit_chat(writes, "fix the  login\npage " + "x" * 100)
    other = submit_chat(writes, "second message")
    key, other_key = offer_input(writes, named), offer_input(writes, other)
    scan = RecordScan(
        gaps=(_gap("codex:record", None if whole else (key,)),),
        verified_absent=frozenset() if whole else frozenset({other_key}),
    )
    for _start in range(2):
        await start_next_host(writes, tmp_path, "codex", scan)
        [row] = undecided(writes) if whole else not_rerun(writes)
        assert not (not_rerun(writes) if whole else undecided(writes))
        assert f"inbox #{named}: fix the login page xxx" in row and "x…" in row
        assert (f"inbox #{other}: second message" in row) is whole
        # A record that cannot be read settles nothing.
        assert await waiting_inputs(writes) == ([named, other] if whole else [other])
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        item = TimelineStoreV4().get_item_by_inbox_id(conn, named)
    assert item is not None
    assert (item.status is TimelineItemStatus.COMPLETED) is not whole


@pytest.mark.parametrize("found", ["absent", "unfinished", "closed"])
async def test_an_open_turn_does_not_prove_that_its_input_was_read(
    tmp_path: Path, found: str
) -> None:
    """A harness reports the start of a turn before it reads the input, and the Host dies between."""
    writes = fixture_host(tmp_path)
    taken = killed_during_a_turn(writes, "meiva")
    steered = submit_chat(writes, "steered")
    steered_key = offer_input(writes, steered)
    unreadable = RecordScan(gaps=(_gap("records", None),))
    await start_next_host(writes, tmp_path, "meiva", unreadable)
    [note] = stop_notes(writes)
    assert f"for inbox #{taken}." in note and "will not be replayed" not in note
    [row] = undecided(writes)
    assert f"#{taken}:" in row and f"#{steered}:" in row and not_rerun(writes) == []
    assert {taken, steered} <= {*await waiting_inputs(writes)}

    if found == "closed":
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            close_turn(conn, "meiva", (taken,), completed=True)
    absent = {steered_key}
    if found == "absent":
        absent.add(killed_record("meiva", taken).unfinished[0])
    record = (
        killed_record("meiva", taken)
        if found == "unfinished"
        else RecordScan(verified_absent=frozenset(absent))
    )
    await start_next_host(writes, tmp_path, "meiva", record)
    assert (taken in await waiting_inputs(writes)) is (found == "absent")
    assert len(not_rerun(writes)) == (found == "unfinished") and stop_notes(writes) == [note]


async def test_an_input_that_waited_can_be_interrupted_again(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    taken = killed_during_a_turn(writes, "meiva")
    await start_next_host(writes, tmp_path, "meiva", RecordScan(gaps=(_gap("records", None),)))
    key = killed_record("meiva", taken).unfinished[0]
    await start_next_host(writes, tmp_path, "meiva", RecordScan(verified_absent=frozenset({key})))
    # It was not read, so the next session got it, and that Host is killed too.
    again = (datetime.fromisoformat(AT) + timedelta(minutes=5)).isoformat()
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_open_turn(conn, OpenTurn("meiva", None, "again", again, again, (taken,)))
    await start_next_host(writes, tmp_path, "meiva", killed_record("meiva", taken))
    first, second = stop_notes(writes)
    assert "cannot be read now" in first and f"working on inbox #{taken}." in second
    assert taken not in await waiting_inputs(writes)


@pytest.mark.parametrize("rest", ["open", "stopped", "in the noted turn"])
async def test_a_partly_completed_batch_is_reported_only_for_its_open_rest(
    tmp_path: Path, rest: str
) -> None:
    writes = fixture_host(tmp_path)
    done, left = killed_during_a_turn(writes, "meiva"), submit_chat(writes, "more work")
    key = offer_input(writes, done, left)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        close_turn(conn, "meiva", (done,), completed=True)
        running = () if rest == "open" else (left,)
        record_open_turn(conn, OpenTurn("meiva", None, "later", AT, AT, running))
    if rest == "stopped":
        stopped = StoppedTurn("selection", (left,), "later")
        assert await LaneRecords(writes, system_clock().now).cancel_turn(AGENT, stopped)
    await start_next_host(writes, tmp_path, "meiva", RecordScan(unfinished=(key,)))
    assert len(stop_notes(writes)) == (rest == "in the noted turn")
    rows = not_rerun(writes)
    assert len(rows) == (rest == "open")
    assert all(f"#{left}" in row and f"#{done}" not in row for row in rows)
    assert left not in await waiting_inputs(writes)


class _SteeredSession(ScriptedSession):
    """Accepts a second input during the turn of the first."""

    harness = "meiva"

    @override
    async def steer(self, command: SteerCommand) -> bool:
        self.writing.set()
        return True


class _SteeredDriver(ScriptedDriver):
    """The record of the first session does not tell what became of its first input."""

    def __init__(self, first: int) -> None:
        super().__init__(_SteeredSession())
        self.first = first
        self.offered: list[tuple[int, ...]] = []

    @override
    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        assert first is not None
        self.offered.append(tuple(fact.receipt.inbox_id for fact in first.members))
        self.session = _SteeredSession()
        return self.session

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
        members = {fact.receipt.inbox_id for batch in submitted for fact in batch.members}
        over = not writer_alive or terminal is not None
        return RecordDrain(frozenset(), frozenset({self.first} & members if over else ()))


@pytest.mark.parametrize("dies", [False, True])
async def test_the_running_host_offers_only_the_unread_input_again(
    tmp_path: Path, dies: bool
) -> None:
    """The harness dies, or its turn fails, after a second input was handed over and not read."""
    writes: HostLocalWrites = fixture_host(tmp_path)
    first = submit_chat(writes, "first")
    driver = _SteeredDriver(first)
    service = DeliveryService(writes, system_clock(), driver, mint_selection=lambda: "selection")
    wake, stop = asyncio.Event(), asyncio.Event()
    worker = asyncio.create_task(service.run_inbox(AGENT, wake, stop))
    async with asyncio.timeout(10):
        while not service.running_inputs(AGENT):
            await asyncio.sleep(0.01)
        session = driver.session
        second = writes.accept(inbound_request("second", InboxDelivery.STEER)).receipt.inbox_id
        service.wake_all()
        await session.writing.wait()
        if dies:
            session.stream.put_nowait(SessionClosed("crashed"))
            session.stream.put_nowait(None)
            while len(driver.offered) < 2:
                await asyncio.sleep(0.01)
            assert second in driver.offered[1] and first not in driver.offered[1]
            [note] = stop_notes(writes)
            assert f"inbox #{first}." in note and not_rerun(writes) == []
        else:
            session.stream.put_nowait(TurnFaulted("input", "failed"))
            while not not_rerun(writes):
                await asyncio.sleep(0.01)
            [row] = not_rerun(writes)
            assert f"inbox #{first}: first" in row and f"#{second}" not in row
        stop.set()
        service.wake_all()
        await worker
