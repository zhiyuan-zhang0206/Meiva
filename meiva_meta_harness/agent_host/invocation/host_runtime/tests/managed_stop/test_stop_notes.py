"""What each Host stop leaves for the Agent whose turn it cut short."""

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Literal

import pytest

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind, TimelineItemStatus
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    ContextCompacted,
    ContextUsage,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
)
from base.clock.tests.fakes import system_clock
from meiva_meta_harness.agent_host.invocation.external.resident_policy import ResidentPolicy
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_loop.lane_records import (
    LaneRecords,
    StoppedTurn,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedHarness,
    ProjectedTurnStatus,
    RecordScan,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    NO_EVIDENCE,
    write_projection,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import combined_input_key
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    StopCause,
    TurnStop,
    record_open_turn,
    stop_open_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)
from meiva_meta_harness.agent_host.invocation.settlement.settled_input import settle_without_record
from meiva_meta_harness.agent_host.invocation.settlement.stop_note import (
    MAX_STOP_NOTES_IN_A_ROW,
    settle_stop,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4

from ..host_fixture import fixture_host, submit_chat
from ..managed.session_fixture import inbound_request
from ..managed.stop_fixture import (
    AT,
    RecordedDriver,
    RecordedSession,
    SessionEnd,
    ask_to_stop,
    close_turn,
    ended_as,
    failed_turn,
    killed_during_a_turn,
    killed_record,
    not_rerun,
    offer_input,
    open_turn,
    start_next_host,
    stop_during_a_turn,
    stop_notes,
    waiting_inputs,
)

_HARNESSES: tuple[ProjectedHarness, ...] = ("meiva", "claude_code", "codex", "antigravity")


@pytest.mark.parametrize(
    ("harness", "end"),
    [
        ("meiva", "on close"),
        ("codex", "on interrupt"),
        ("codex", "never"),
    ],
)
@pytest.mark.parametrize("deploying", [False, True])
async def test_a_restart_during_a_turn_leaves_one_note(
    tmp_path: Path, harness: ProjectedHarness, end: SessionEnd, deploying: bool
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "long work")
    driver = RecordedDriver(writes, RecordedSession(harness, end))
    await stop_during_a_turn(writes, driver, deploying=deploying)
    [note] = stop_notes(writes)
    assert f"inbox #{inbox_id}" in note
    assert ("for a deploy" in note) is deploying
    assert open_turn(writes) is None


async def test_a_turn_that_completes_while_the_host_stops_leaves_no_note(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    _ = submit_chat(writes, "short work")
    driver = RecordedDriver(writes, RecordedSession("codex", "on interrupt"), completed=True)
    await stop_during_a_turn(writes, driver)
    assert stop_notes(writes) == []
    assert open_turn(writes) is None


@pytest.mark.parametrize("end", ["on interrupt", "never"])
async def test_a_turn_that_ran_at_the_stop_was_interrupted_whatever_error_it_recorded(
    tmp_path: Path, end: SessionEnd
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "long work")
    driver = RecordedDriver(writes, RecordedSession("antigravity", end))
    driver.fails = True
    await stop_during_a_turn(writes, driver)
    [note] = stop_notes(writes)
    assert f"inbox #{inbox_id}" in note
    assert ended_as(writes, inbox_id) == (ProjectedTurnStatus.INTERRUPTED, "Turn interrupted.")


@pytest.mark.parametrize("reads", ["none", "since before the close", "asked during the close"])
async def test_a_turn_whose_start_the_host_reads_after_the_stop_was_interrupted(
    tmp_path: Path, reads: Literal["none", "since before the close", "asked during the close"]
) -> None:
    """The Host is still busy with an earlier event when it hands over the input and then stops. It
    may be reading the record meanwhile, which holds the error before the Host knows of the turn."""
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "long work")
    session = RecordedSession("antigravity", "never")
    driver = RecordedDriver(writes, session)
    driver.fails = True
    closing, reading = asyncio.Event(), asyncio.Event()

    async def close() -> None:
        session.over = True
        closing.set()

    async def handle(event: ArpEvent) -> None:
        if isinstance(event, ContextUsage):
            _ = await closing.wait()
            await asyncio.sleep(0.05)

    async def read() -> None:
        reading.set()
        await asyncio.sleep(0.05)

    session.on_close, driver.on_event = close, handle
    usage = ContextUsage(used_tokens=1, window_tokens=2)
    if reads == "since before the close":
        driver.on_live_read = read
        session.stream.put_nowait(ContextCompacted())
    session.stream.put_nowait(usage)
    if reads == "asked during the close":
        session.stream.put_nowait(ContextCompacted())
        session.stream.put_nowait(usage)
    service = DeliveryService(writes, system_clock(), driver, mint_selection=lambda: "selection")
    wake, stop = asyncio.Event(), asyncio.Event()
    worker = asyncio.create_task(service.run_inbox(AGENT, wake, stop))
    async with asyncio.timeout(5):
        while not session.inputs or (driver.on_live_read is not None and not reading.is_set()):
            await asyncio.sleep(0.001)
        assert service.running_turn_id(AGENT) is None
        stop.set()
        await worker
    [note] = stop_notes(writes)
    assert f"inbox #{inbox_id}" in note
    assert ended_as(writes, inbox_id) == (ProjectedTurnStatus.INTERRUPTED, "Turn interrupted.")
    assert open_turn(writes) is None


async def test_a_close_waits_only_for_the_read_of_the_record_in_progress(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "long work")
    session = RecordedSession("meiva", "on close")
    driver = RecordedDriver(writes, session)
    reading, reads, at_close = asyncio.Event(), 0, list[int]()

    async def read() -> None:
        nonlocal reads
        reads += 1
        reading.set()
        while (row := open_turn(writes)) is None or row.stop is None:
            await asyncio.sleep(0.01)
        # The close has begun, and the record changes once more.
        await asyncio.sleep(0.05)
        session.stream.put_nowait(ContextCompacted())
        await asyncio.sleep(0.05)

    async def close() -> None:
        at_close.append(reads)

    async def start_a_read(_service: DeliveryService) -> None:
        session.stream.put_nowait(ContextCompacted())
        _ = await reading.wait()

    driver.on_live_read, session.on_close = read, close
    await stop_during_a_turn(writes, driver, before_stop=start_a_read)
    assert at_close == [1]
    [note] = stop_notes(writes)
    assert f"inbox #{inbox_id}" in note


async def test_a_turn_that_failed_before_the_stop_is_not_resumed(tmp_path: Path) -> None:
    """The Host has seen it fail, and reads its record only when it stops."""
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "work that fails")
    session = RecordedSession("antigravity", "never")
    driver = RecordedDriver(writes, session)
    driver.fails = True

    async def fail(service: DeliveryService) -> None:
        session.stream.put_nowait(TurnFaulted("input", "Quota reached"))
        async with asyncio.timeout(5):
            while service.running_turn_id(AGENT) is not None:
                await asyncio.sleep(0.01)

    await stop_during_a_turn(writes, driver, before_stop=fail)
    assert stop_notes(writes) == []
    assert ended_as(writes, inbox_id) == (ProjectedTurnStatus.FAILED, "context canceled")


async def test_a_turn_the_user_stopped_is_not_resumed(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    _ = submit_chat(writes, "unwanted work")
    recorded: list[OpenTurn | None] = []

    async def user_stops(service: DeliveryService) -> None:
        selected = service.running_turn_id(AGENT)
        assert selected is not None
        assert await service.request_cancel(AGENT, turn_id=selected)
        recorded.append(open_turn(writes))

    await stop_during_a_turn(
        writes,
        RecordedDriver(writes, RecordedSession("codex", "on interrupt")),
        before_stop=user_stops,
    )
    assert stop_notes(writes) == []
    # A Host killed right after the user's stop finds no input to resume either.
    [kept] = recorded
    assert kept is not None and kept.inbox_ids == ()


async def test_a_turn_the_user_stopped_was_interrupted_whatever_error_it_recorded(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "unwanted work")
    driver = RecordedDriver(writes, RecordedSession("antigravity", "on interrupt"))
    driver.fails = True

    async def user_stops(service: DeliveryService) -> None:
        selected = service.running_turn_id(AGENT)
        assert selected is not None
        assert await service.request_cancel(AGENT, turn_id=selected)

    await stop_during_a_turn(writes, driver, before_stop=user_stops)
    assert stop_notes(writes) == []
    assert ended_as(writes, inbox_id) == (ProjectedTurnStatus.INTERRUPTED, "Turn interrupted.")


async def test_a_turn_that_fails_after_a_stopped_one_failed(tmp_path: Path) -> None:
    """Its record names the stopped input too."""
    writes = fixture_host(tmp_path)
    stopped, inbox_id = submit_chat(writes, "unwanted work"), submit_chat(writes, "next work")
    failed = failed_turn("antigravity", offer_input(writes, stopped, inbox_id))
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        settle_without_record(conn, (stopped,), AT)
        _ = write_projection(conn, failed, NO_EVIDENCE, now=datetime.fromisoformat(AT))
    assert ended_as(writes, inbox_id) == (ProjectedTurnStatus.FAILED, "context canceled")


@pytest.mark.parametrize("message", ["Do something else", None])
@pytest.mark.parametrize("settled", [False, True])
async def test_a_stop_while_the_session_closes_is_true_or_refused(
    tmp_path: Path, message: str | None, settled: bool
) -> None:
    """The user's stop wins until the Agent is told to resume the turn, and never says otherwise."""
    writes = fixture_host(tmp_path)
    _ = submit_chat(writes, "unwanted work")
    session = RecordedSession("meiva", "on close")
    driver = RecordedDriver(writes, session)
    answers: list[bool] = []

    async def closing_soon(service: DeliveryService) -> None:
        selected = service.running_turn_id(AGENT)
        assert selected is not None

        async def user_stops() -> None:
            answers.append(await ask_to_stop(service, selected, message))

        if settled:
            driver.on_settled = user_stops
        else:
            session.on_close = user_stops

    await stop_during_a_turn(writes, driver, before_stop=closing_soon)
    assert answers == [not settled]
    assert len(stop_notes(writes)) == (1 if settled else 0)


async def _harness_moves_on(
    service: DeliveryService, session: RecordedSession, selected: str
) -> None:
    """The harness reports the end of the selected turn and starts another one by itself."""
    session.stream.put_nowait(TurnFaulted("input", "Interrupted"))
    session.stream.put_nowait(TurnStarted("next", TurnOrigin.HARNESS, (), session.generation))
    async with asyncio.timeout(5):
        while service.running_turn_id(AGENT) in (None, selected):
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("message", ["Do something else", None])
@pytest.mark.parametrize("phase", ["interrupt", "close"])
async def test_a_stop_still_wins_after_the_harness_started_another_turn(
    tmp_path: Path, message: str | None, phase: Literal["interrupt", "close"]
) -> None:
    """The Host is ending the first turn, the harness reports that and goes on by itself. The user,
    who still sees the first turn, stops it."""
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "unwanted work")
    session = RecordedSession(
        "codex" if phase == "interrupt" else "meiva",
        "on interrupt" if phase == "interrupt" else "on close",
    )
    answers: list[bool] = []

    async def closing_soon(service: DeliveryService) -> None:
        selected = service.running_turn_id(AGENT)
        assert selected is not None

        async def user_stops() -> None:
            await _harness_moves_on(service, session, selected)
            row = open_turn(writes)
            assert row is not None and row.inbox_ids == (inbox_id,)
            answers.append(await ask_to_stop(service, selected, message))

        if phase == "interrupt":
            session.on_interrupt = user_stops
        else:
            session.on_close = user_stops

    await stop_during_a_turn(writes, RecordedDriver(writes, session), before_stop=closing_soon)
    assert answers == [True]
    assert stop_notes(writes) == []


@pytest.mark.parametrize("message", ["Do something else", None])
async def test_a_stop_still_wins_after_the_session_failed_to_close(
    tmp_path: Path, message: str | None
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "unwanted work")
    session = RecordedSession("meiva", "on close")

    async def fail_then_stop(service: DeliveryService) -> None:
        selected = service.running_turn_id(AGENT)
        assert selected is not None

        async def fail() -> None:
            await _harness_moves_on(service, session, selected)
            raise OSError("the session did not close")

        session.on_close = fail
        with pytest.raises(OSError, match="did not close"):
            await service.quiesce(AGENT)
        assert await ask_to_stop(service, selected, message)
        row = open_turn(writes)
        assert row is not None and row.inbox_ids == ()
        session.on_close = None
        await service.quiesce(AGENT)
        assert not await service.request_cancel(AGENT, turn_id=selected), "that turn is over"

    await stop_during_a_turn(writes, RecordedDriver(writes, session), before_stop=fail_then_stop)
    assert not [note for note in stop_notes(writes) if f"inbox #{inbox_id}." in note]


@pytest.mark.parametrize("message", ["Do something else", None])
@pytest.mark.parametrize("closing", [False, True])
async def test_the_inputs_of_a_stopped_turn_are_not_offered_again_without_a_record(
    tmp_path: Path, message: str | None, closing: bool
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "unwanted work")
    session = RecordedSession("meiva", "on close")
    driver = RecordedDriver(writes, session)
    driver.recorded = False

    async def user_stops_soon(service: DeliveryService) -> None:
        selected = service.running_turn_id(AGENT)
        assert selected is not None

        async def user_stops() -> None:
            assert await ask_to_stop(service, selected, message)

        if closing:
            session.on_close = user_stops
        else:
            await user_stops()

    # Unless it closes, the harness does not react to the user's stop.
    policy = ResidentPolicy(interrupt_seconds=0.05)
    await stop_during_a_turn(writes, driver, before_stop=user_stops_soon, policy=policy)
    await start_next_host(writes, tmp_path, "meiva", RecordScan())
    offered = await LaneRecords(writes, system_clock().now).new_inputs(AGENT, 0)
    assert stop_notes(writes) == [] and not_rerun(writes) == []
    # Only the message that stopped the turn waits.
    assert [fact.content for fact in offered.open] == ([] if message is None else [message])
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        item = TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
    assert item is not None and item.status is TimelineItemStatus.COMPLETED


async def test_the_record_of_a_stopped_turn_still_closes_it(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = killed_during_a_turn(writes, "codex")
    stopped = StoppedTurn("selection", (inbox_id,), "live")
    assert await LaneRecords(writes, system_clock().now).cancel_turn(AGENT, stopped)
    await start_next_host(writes, tmp_path, "codex", killed_record("codex", inbox_id))
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        turn = read_projected_turn_for_inbox(conn, inbox_id)
    assert turn is not None and turn.status is ProjectedTurnStatus.INTERRUPTED
    assert stop_notes(writes) == [] and not_rerun(writes) == []


@pytest.mark.parametrize("stop_first", [False, True])
async def test_a_repeated_stop_gets_the_first_answer(tmp_path: Path, stop_first: bool) -> None:
    """The answer and the note never contradict each other, whichever comes first."""
    writes = fixture_host(tmp_path)
    records = LaneRecords(writes, system_clock().now)
    stop = TurnStop(StopCause.DEPLOY, AT)
    inbox_id = killed_during_a_turn(writes, "codex", stop=stop)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        close_turn(conn, "codex", (inbox_id,), completed=False)
    turn = StoppedTurn("selection", (inbox_id,), "live", closing=True)
    request = inbound_request("Do something else", InboxDelivery.QUEUE)

    async def ask() -> tuple[str | None, int | None]:
        return await records.accept_interrupt(request, lambda: turn)

    if stop_first:
        answer = await ask()
        await records.settle_stop(AGENT, stop, uncertain=frozenset(), lost=())
    else:
        await records.settle_stop(AGENT, stop, uncertain=frozenset(), lost=())
        answer = await ask()
    assert answer == (("selection", inbox_id) if stop_first else (None, None))
    assert await ask() == answer
    assert len(stop_notes(writes)) == (0 if stop_first else 1)


async def test_a_late_stop_of_another_turn_leaves_this_one_alone(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    records = LaneRecords(writes, system_clock().now)
    earlier = submit_chat(writes, "earlier work")
    inbox_id = killed_during_a_turn(writes, "codex", stop=TurnStop(StopCause.DEPLOY, AT))
    other = StoppedTurn("other", (earlier,), "other", closing=True)
    assert not await records.cancel_turn(AGENT, other)
    request = inbound_request("Do something else", InboxDelivery.QUEUE)
    assert await records.accept_interrupt(request, lambda: other) == (None, None)
    row = open_turn(writes)
    assert row is not None and row.inbox_ids == (inbox_id,)
    offered = await records.new_inputs(AGENT, 0)
    assert {earlier, inbox_id} <= {fact.receipt.inbox_id for fact in offered.open}


async def test_the_note_comes_first_in_one_batch_with_waiting_messages(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    first = submit_chat(writes, "long work")
    waiting: list[int] = []

    async def queue_news(_service: DeliveryService) -> None:
        waiting.append(writes.accept(inbound_request("news", InboxDelivery.QUEUE)).receipt.inbox_id)

    await stop_during_a_turn(
        writes,
        RecordedDriver(writes, RecordedSession("codex", "on interrupt")),
        before_stop=queue_news,
    )
    successor = RecordedDriver(writes, RecordedSession("codex", "on interrupt"))
    await stop_during_a_turn(writes, successor)
    [queued] = waiting
    assert first < queued
    assert successor.batches == [(queued + 1, queued)]


@pytest.mark.parametrize("harness", _HARNESSES)
async def test_the_next_host_tells_an_agent_its_turn_was_killed(
    tmp_path: Path, harness: ProjectedHarness
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = killed_during_a_turn(writes, harness)
    await start_next_host(writes, tmp_path, harness, killed_record(harness, inbox_id))
    [note] = stop_notes(writes)
    assert f"inbox #{inbox_id}" in note
    assert "without a clean stop" in note and "2026-12-20 08:30:00 UTC" in note
    tool = "execute_code" if harness == "meiva" else "Bash"
    assert f"tool call was {tool}, " in note and "git push origin main" in note
    assert "No result was recorded" in note
    assert open_turn(writes) is None

    await start_next_host(writes, tmp_path, harness, killed_record(harness, inbox_id))
    assert len(stop_notes(writes)) == 1, "another start owes nothing more"


@pytest.mark.parametrize("stop", [None, TurnStop(StopCause.DEPLOY, AT)])
async def test_a_stopped_turn_stays_interrupted_when_its_record_is_read_again(
    tmp_path: Path, stop: TurnStop | None
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = killed_during_a_turn(writes, "antigravity", stop=stop)
    key = combined_input_key(AGENT, [inbox_id])
    record = RecordScan((failed_turn("antigravity", key),))
    for _ in range(2):
        await start_next_host(writes, tmp_path, "antigravity", record)
        [note] = stop_notes(writes)
        assert f"inbox #{inbox_id}" in note
        assert ended_as(writes, inbox_id) == (ProjectedTurnStatus.INTERRUPTED, "Turn interrupted.")


async def test_only_the_turn_that_ran_when_the_host_died_was_interrupted(tmp_path: Path) -> None:
    """The record holds an earlier turn too, which failed and was not read yet."""
    writes = fixture_host(tmp_path)
    earlier = submit_chat(writes, "work that fails")
    first = failed_turn("antigravity", offer_input(writes, earlier), name="earlier")
    inbox_id = killed_during_a_turn(writes, "antigravity")
    last = failed_turn("antigravity", combined_input_key(AGENT, [inbox_id]))
    await start_next_host(writes, tmp_path, "antigravity", RecordScan((first, last)))
    [note] = stop_notes(writes)
    assert f"inbox #{inbox_id}." in note
    assert ended_as(writes, earlier)[0] is ProjectedTurnStatus.FAILED
    assert ended_as(writes, inbox_id)[0] is ProjectedTurnStatus.INTERRUPTED


async def test_a_turn_recorded_as_failed_before_the_host_died_is_not_resumed(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = killed_during_a_turn(writes, "antigravity")
    failed = failed_turn("antigravity", combined_input_key(AGENT, [inbox_id]))
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = write_projection(conn, failed, NO_EVIDENCE, now=datetime.fromisoformat(AT))
    await start_next_host(writes, tmp_path, "antigravity", RecordScan((failed,)))
    assert stop_notes(writes) == []
    assert ended_as(writes, inbox_id) == (ProjectedTurnStatus.FAILED, "context canceled")


async def test_the_note_quotes_the_result_a_tool_call_left(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = killed_during_a_turn(writes, "codex")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = TimelineStoreV4().upsert_item(
            conn,
            TimelineItemWrite(
                item_id="tool_call_output:last",
                kind=TimelineItemKind.TOOL_CALL_OUTPUT,
                status=TimelineItemStatus.COMPLETED,
                payload="ran for 10s [cancelled by system]",
                created_at=AT,
            ),
        )
    await start_next_host(writes, tmp_path, "codex", killed_record("codex", inbox_id))
    [note] = stop_notes(writes)
    assert "ran for 10s [cancelled by system]" in note
    assert "No result was recorded" not in note


async def test_a_host_killed_while_it_stops_keeps_the_first_cause(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = killed_during_a_turn(writes, "codex", stop=TurnStop(StopCause.DEPLOY, AT))
    await start_next_host(writes, tmp_path, "codex", killed_record("codex", inbox_id))
    [note] = stop_notes(writes)
    assert "for a deploy" in note


async def test_an_input_the_harness_never_read_is_offered_again_without_a_note(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = killed_during_a_turn(writes, "codex")
    await start_next_host(writes, tmp_path, "codex", RecordScan())
    assert stop_notes(writes) == [] and not_rerun(writes) == []
    assert open_turn(writes) is None
    assert await waiting_inputs(writes) == [inbox_id]


def test_notes_stop_after_three_in_a_row_and_the_timeline_says_so(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "crashes the host")

    def stopped(latest: int, *, others: tuple[int, ...] = ()) -> int:
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            ids = (latest, *others)
            record_open_turn(conn, OpenTurn("codex", None, f"live-{latest}", AT, AT, ids))
            stop_open_turn(conn, TurnStop(StopCause.CRASH, AT))
            close_turn(conn, "codex", ids, completed=False)
            _ = settle_stop(conn, AGENT, TurnStop(StopCause.CRASH, AT), uncertain=())
            return read_inbound_facts(conn, AGENT, after_id=0, limit=64)[-1].receipt.inbox_id

    def idle_items() -> list[tuple[str, str]]:
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            return conn.execute(
                "SELECT status, payload FROM timeline_items WHERE item_id LIKE 'stop-notes-ended:%'"
            ).fetchall()

    latest = stopped(inbox_id)
    # A new message in the same turn does not start the count again.
    message = submit_chat(writes, "are you there?")
    latest = stopped(latest, others=(message,))
    latest = stopped(latest)
    assert len(stop_notes(writes)) == MAX_STOP_NOTES_IN_A_ROW and idle_items() == []
    assert "note 3 of at most 3" in stop_notes(writes)[-1]

    assert stopped(latest) == latest
    assert len(stop_notes(writes)) == MAX_STOP_NOTES_IN_A_ROW
    [(status, payload)] = idle_items()
    assert status == "failed" and "Send a message to continue" in payload
    assert f"inbox #{latest}," in payload

    done = submit_chat(writes, "simple question")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        close_turn(conn, "codex", (done,), completed=True)
    _ = stopped(submit_chat(writes, "more work"))
    assert len(stop_notes(writes)) == MAX_STOP_NOTES_IN_A_ROW + 1
