"""What each Host stop leaves for the Agent whose turn it cut short."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Literal, override
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind, TimelineItemStatus
from base.api_contracts.harness.arp.events import TurnFaulted, TurnOrigin, TurnStarted
from base.clock.tests.fakes import system_clock
from base.lm.harness.cancel import CancelReport, unobserved_cancel
from base.lm.harness.protocol import HarnessSession
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_session import (
    RecordDrain,
    Terminal,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.lane_records import (
    LaneRecords,
    StoppedTurn,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedHarness,
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    RecordScan,
    TurnObservation,
    result_turn_key,
    unfinished_input_gap,
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    StopCause,
    TurnStop,
    read_open_turn,
    record_open_turn,
    stop_open_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
    write_projected_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.stop_note import (
    MAX_STOP_NOTES_IN_A_ROW,
    settle_stop,
)
from meiva_meta_harness.domain.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4

from ..host_fixture import external_driver, fixture_host, submit_chat
from .session_fixture import ScriptedDriver, ScriptedSession, inbound_request

_AT = datetime(2026, 12, 20, 8, 30, tzinfo=UTC).isoformat()
_HARNESSES: tuple[ProjectedHarness, ...] = ("meiva", "claude_code", "codex", "antigravity")

type _End = Literal["on interrupt", "on close", "never"]


def _close_turn(
    conn: Connection, harness: ProjectedHarness, inbox_ids: tuple[int, ...], *, completed: bool
) -> None:
    result = ProjectedTurnResult(
        harness=harness,
        session_id="session",
        provider_turn_id=f"record-{inbox_ids[0]}",
        checkpoint_id="1" if harness == "meiva" else None,
    )
    _ = write_projected_turn(
        conn,
        ProjectedTurn(
            result_turn_key(result),
            ProjectedTurnStatus.COMPLETED if completed else ProjectedTurnStatus.INTERRUPTED,
            result,
            failure_reason=None if completed else ProjectedTurnFailure.INTERRUPTED,
        ),
        inbox_ids=inbox_ids,
    )


class _Session(ScriptedSession):
    def __init__(self, harness: ProjectedHarness, end: _End) -> None:
        super().__init__()
        self.harness = harness
        self.recorded_by: ProjectedHarness = harness
        self.end, self.over = end, False
        self.on_close: Callable[[], Awaitable[None]] | None = None
        self.on_interrupt: Callable[[], Awaitable[None]] | None = None

    def _finish(self) -> None:
        self.over = True
        self.stream.put_nowait(TurnFaulted("input", "Interrupted"))

    @override
    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        self.interrupted.put_nowait(turn_id)
        assert turn_id is not None
        if self.end == "on interrupt":
            self._finish()
        elif self.end == "never":
            raise OSError("the interrupt did not reach the harness")
        if self.on_interrupt is not None:
            await self.on_interrupt()
        return unobserved_cancel(turn_id=turn_id)

    @override
    async def close(self, *, reason: str = "closed") -> None:
        if self.on_close is not None:
            await self.on_close()
        if self.end == "on close":
            self._finish()
        self.over = True
        await super().close(reason=reason)


class _Driver(ScriptedDriver):
    """Projects the record of a finished turn, as the real driver does."""

    def __init__(
        self, writes: HostLocalWrites, session: _Session, *, completed: bool = False
    ) -> None:
        super().__init__(session)
        self._writes, self._ended, self._completed = writes, session, completed
        self.batches: list[tuple[int, ...]] = []
        self.on_settled: Callable[[], Awaitable[None]] | None = None
        self.recorded = True

    @override
    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        assert first is not None
        self.batches.append(tuple(fact.receipt.inbox_id for fact in first.members))
        return await super().open_session(agent, first)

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
        ids = tuple(fact.receipt.inbox_id for batch in submitted for fact in batch.members)
        if not self._ended.over or not ids or not self.recorded:
            return RecordDrain(frozenset())
        with self._writes.local_turn_transaction(agent, write=True) as (conn, _):
            _close_turn(conn, self._ended.recorded_by, ids, completed=self._completed)
        return RecordDrain(frozenset(ids))

    @override
    async def record_unread(
        self, agent: UUID, session: HarnessSession, keys: tuple[str, ...]
    ) -> None:
        if self.on_settled is not None:
            await self.on_settled()


async def _stop_during_a_turn(
    writes: HostLocalWrites,
    driver: _Driver,
    *,
    deploying: bool = False,
    before_stop: Callable[[DeliveryService], Awaitable[None]] | None = None,
) -> None:
    turns = iter(range(1000))
    service = DeliveryService(
        writes,
        system_clock(),
        driver,
        mint_selection=lambda: f"selection-{next(turns)}",
        deploying=lambda: deploying,
    )
    wake, stop = asyncio.Event(), asyncio.Event()
    worker = asyncio.create_task(service.run_inbox(AGENT, wake, stop))
    async with asyncio.timeout(5):
        while not service.running_inputs(AGENT):
            await asyncio.sleep(0.01)
        if before_stop is not None:
            await before_stop(service)
        stop.set()
        service.wake_all()
        await worker


async def _ask_to_stop(service: DeliveryService, selected: str, message: str | None) -> bool:
    """The user's stop, alone or with a message."""
    if message is None:
        return await service.request_cancel(AGENT, turn_id=selected)
    request = InboundRequest(
        AGENT, OriginPrincipal("agent:peer"), OperationKey("stop"), InboxKind.PEER, message
    )
    stopped, member = await service.interrupt_with_reason(
        request, selected=selected, authorize=lambda _state: None
    )
    assert (member is not None) is stopped
    return stopped


def _notes(writes: HostLocalWrites) -> list[str]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        facts = read_inbound_facts(conn, AGENT, after_id=0, limit=64)
    return [fact.content for fact in facts if fact.receipt.principal.value == "system"]


def _open_turn(writes: HostLocalWrites) -> OpenTurn | None:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return read_open_turn(conn)


@pytest.mark.parametrize(
    ("harness", "end"),
    [
        ("meiva", "on close"),
        ("claude_code", "on interrupt"),
        ("codex", "on interrupt"),
        ("antigravity", "on interrupt"),
        ("codex", "never"),
    ],
)
@pytest.mark.parametrize("deploying", [False, True])
async def test_a_restart_during_a_turn_leaves_one_note(
    tmp_path: Path, harness: ProjectedHarness, end: _End, deploying: bool
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "long work")
    driver = _Driver(writes, _Session(harness, end))
    await _stop_during_a_turn(writes, driver, deploying=deploying)
    [note] = _notes(writes)
    assert f"inbox #{inbox_id}" in note
    assert ("for a deploy" in note) is deploying
    assert _open_turn(writes) is None


async def test_a_turn_that_completes_while_the_host_stops_leaves_no_note(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    _ = submit_chat(writes, "short work")
    driver = _Driver(writes, _Session("codex", "on interrupt"), completed=True)
    await _stop_during_a_turn(writes, driver)
    assert _notes(writes) == []
    assert _open_turn(writes) is None


async def test_a_turn_the_user_stopped_is_not_resumed(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    _ = submit_chat(writes, "unwanted work")
    recorded: list[OpenTurn | None] = []

    async def user_stops(service: DeliveryService) -> None:
        selected = service.running_turn_id(AGENT)
        assert selected is not None
        assert await service.request_cancel(AGENT, turn_id=selected)
        recorded.append(_open_turn(writes))

    await _stop_during_a_turn(
        writes, _Driver(writes, _Session("codex", "on interrupt")), before_stop=user_stops
    )
    assert _notes(writes) == []
    # A Host killed right after the user's stop finds no input to resume either.
    [kept] = recorded
    assert kept is not None and kept.inbox_ids == ()


@pytest.mark.parametrize("message", ["Do something else", None])
@pytest.mark.parametrize("settled", [False, True])
async def test_a_stop_while_the_session_closes_is_true_or_refused(
    tmp_path: Path, message: str | None, settled: bool
) -> None:
    """The user's stop wins until the Agent is told to resume the turn, and never says otherwise."""
    writes = fixture_host(tmp_path)
    _ = submit_chat(writes, "unwanted work")
    session = _Session("meiva", "on close")
    driver = _Driver(writes, session)
    answers: list[bool] = []

    async def closing_soon(service: DeliveryService) -> None:
        selected = service.running_turn_id(AGENT)
        assert selected is not None

        async def user_stops() -> None:
            answers.append(await _ask_to_stop(service, selected, message))

        if settled:
            driver.on_settled = user_stops
        else:
            session.on_close = user_stops

    await _stop_during_a_turn(writes, driver, before_stop=closing_soon)
    assert answers == [not settled]
    assert len(_notes(writes)) == (1 if settled else 0)


async def _harness_moves_on(service: DeliveryService, session: _Session, selected: str) -> None:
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
    session = _Session(
        "codex" if phase == "interrupt" else "meiva",
        "on interrupt" if phase == "interrupt" else "on close",
    )
    answers: list[bool] = []

    async def closing_soon(service: DeliveryService) -> None:
        selected = service.running_turn_id(AGENT)
        assert selected is not None

        async def user_stops() -> None:
            await _harness_moves_on(service, session, selected)
            row = _open_turn(writes)
            assert row is not None and row.inbox_ids == (inbox_id,)
            answers.append(await _ask_to_stop(service, selected, message))

        if phase == "interrupt":
            session.on_interrupt = user_stops
        else:
            session.on_close = user_stops

    await _stop_during_a_turn(writes, _Driver(writes, session), before_stop=closing_soon)
    assert answers == [True]
    assert _notes(writes) == []


@pytest.mark.parametrize("message", ["Do something else", None])
async def test_a_stop_still_wins_after_the_session_failed_to_close(
    tmp_path: Path, message: str | None
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "unwanted work")
    session = _Session("meiva", "on close")

    async def fail_then_stop(service: DeliveryService) -> None:
        selected = service.running_turn_id(AGENT)
        assert selected is not None

        async def fail() -> None:
            await _harness_moves_on(service, session, selected)
            raise OSError("the session did not close")

        session.on_close = fail
        with pytest.raises(OSError, match="did not close"):
            await service.quiesce(AGENT)
        assert await _ask_to_stop(service, selected, message)
        row = _open_turn(writes)
        assert row is not None and row.inbox_ids == ()
        session.on_close = None
        await service.quiesce(AGENT)
        assert not await service.request_cancel(AGENT, turn_id=selected), "that turn is over"

    await _stop_during_a_turn(writes, _Driver(writes, session), before_stop=fail_then_stop)
    assert not [note for note in _notes(writes) if f"inbox #{inbox_id}." in note]


@pytest.mark.parametrize("message", ["Do something else", None])
@pytest.mark.parametrize("closing", [False, True])
async def test_the_inputs_of_a_stopped_turn_are_not_offered_again_without_a_record(
    tmp_path: Path, message: str | None, closing: bool
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "unwanted work")
    session = _Session("meiva", "on close")
    driver = _Driver(writes, session)
    driver.recorded = False

    async def user_stops_soon(service: DeliveryService) -> None:
        selected = service.running_turn_id(AGENT)
        assert selected is not None

        async def user_stops() -> None:
            assert await _ask_to_stop(service, selected, message)

        if closing:
            session.on_close = user_stops
        else:
            await user_stops()

    await _stop_during_a_turn(writes, driver, before_stop=user_stops_soon)
    parked = await _start(writes, tmp_path, "meiva", RecordScan())
    offered = await LaneRecords(writes, system_clock().now).new_inputs(AGENT, 0)
    assert parked == () and _notes(writes) == []
    # Only the message that stopped the turn waits.
    assert [fact.content for fact in offered.open] == ([] if message is None else [message])
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        item = TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
    assert item is not None and item.status is TimelineItemStatus.COMPLETED


async def test_the_record_of_a_stopped_turn_still_closes_it(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = _killed_during_a_turn(writes, "codex")
    stopped = StoppedTurn("selection", (inbox_id,), "live")
    assert await LaneRecords(writes, system_clock().now).cancel_turn(AGENT, stopped)
    _ = await _start(writes, tmp_path, "codex", _record("codex", inbox_id))
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        turn = read_projected_turn_for_inbox(conn, inbox_id)
    assert turn is not None and turn.status is ProjectedTurnStatus.INTERRUPTED
    assert _notes(writes) == [] and _gaps(writes) == []


@pytest.mark.parametrize("stop_first", [False, True])
async def test_a_repeated_stop_gets_the_first_answer(tmp_path: Path, stop_first: bool) -> None:
    """The answer and the note never contradict each other, whichever comes first."""
    writes = fixture_host(tmp_path)
    records = LaneRecords(writes, system_clock().now)
    stop = TurnStop(StopCause.DEPLOY, _AT)
    inbox_id = _killed_during_a_turn(writes, "codex", stop=stop)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _close_turn(conn, "codex", (inbox_id,), completed=False)
    turn = StoppedTurn("selection", (inbox_id,), "live", closing=True)
    request = inbound_request("Do something else", InboxDelivery.QUEUE)

    async def ask() -> tuple[str | None, int | None]:
        return await records.accept_interrupt(request, lambda: turn, authorize=lambda _state: None)

    if stop_first:
        answer = await ask()
        await records.settle_stop(AGENT, stop, parked=frozenset(), lost=())
    else:
        await records.settle_stop(AGENT, stop, parked=frozenset(), lost=())
        answer = await ask()
    assert answer == (("selection", inbox_id) if stop_first else (None, None))
    assert await ask() == answer
    assert len(_notes(writes)) == (0 if stop_first else 1)


async def test_a_late_stop_of_another_turn_leaves_this_one_alone(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    records = LaneRecords(writes, system_clock().now)
    inbox_id = _killed_during_a_turn(writes, "codex", stop=TurnStop(StopCause.DEPLOY, _AT))
    other = StoppedTurn("other", (inbox_id,), "other", closing=True)
    assert not await records.cancel_turn(AGENT, other)
    request = inbound_request("Do something else", InboxDelivery.QUEUE)
    assert await records.accept_interrupt(
        request, lambda: other, authorize=lambda _state: None
    ) == (None, None)
    row = _open_turn(writes)
    assert row is not None and row.inbox_ids == (inbox_id,)
    offered = await records.new_inputs(AGENT, 0)
    assert inbox_id in [fact.receipt.inbox_id for fact in offered.open]


async def test_the_note_comes_first_in_one_batch_with_waiting_messages(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    first = submit_chat(writes, "long work")
    waiting: list[int] = []

    async def queue_news(_service: DeliveryService) -> None:
        waiting.append(writes.accept(inbound_request("news", InboxDelivery.QUEUE)).receipt.inbox_id)

    await _stop_during_a_turn(
        writes,
        _Driver(writes, _Session("codex", "on interrupt")),
        before_stop=queue_news,
    )
    successor = _Driver(writes, _Session("codex", "on interrupt"))
    await _stop_during_a_turn(writes, successor)
    [queued] = waiting
    assert first < queued
    assert successor.batches == [(queued + 1, queued)]


def _killed_during_a_turn(
    writes: HostLocalWrites, harness: ProjectedHarness, *, stop: TurnStop | None = None
) -> int:
    """The agent.db a Host leaves when it is killed while a turn runs."""
    inbox_id = submit_chat(writes, "long work")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_delivery_batch(
            conn,
            combined_input_key(AGENT, [inbox_id]),
            [inbox_id],
            agent=AGENT,
            created_at=_AT,
        )
        record_open_turn(conn, OpenTurn(harness, None, "live", _AT, _AT, (inbox_id,)))
        if stop is not None:
            stop_open_turn(conn, stop)
        _ = TimelineStoreV4().upsert_item(
            conn,
            TimelineItemWrite(
                item_id="tool_call:last",
                kind=TimelineItemKind.TOOL_CALL,
                status=TimelineItemStatus.STREAMING,
                source="Bash",
                show_timestamp=True,
                payload="git push origin main",
                created_at=_AT,
                started_at=_AT,
            ),
        )
    return inbox_id


def _record(harness: ProjectedHarness, inbox_id: int) -> RecordScan:
    """What the record of a killed turn says. A Meiva Harness turn has no final checkpoint."""
    key = combined_input_key(AGENT, [inbox_id])
    if harness == "meiva":
        now = datetime.now(UTC)
        return RecordScan(gaps=(unfinished_input_gap("meiva", "session", key, now),))
    turn = TurnObservation(
        ProjectedTurnResult(harness=harness, session_id="session", provider_turn_id="record"),
        ProjectedTurnStatus.INTERRUPTED,
        (key,),
        started_at=_AT,
        ended_at=_AT,
        failure_reason=ProjectedTurnFailure.INTERRUPTED,
    )
    return RecordScan((turn,))


async def _start(
    writes: HostLocalWrites, tmp_path: Path, harness: ProjectedHarness, scan: RecordScan
) -> tuple[int, ...]:
    external = Harness.CODEX if harness == "meiva" else Harness(harness)
    config = HostHarnessConfig(
        external,
        tmp_path,
        {"HOME": str(tmp_path)},
        tmp_path / "never-launched",
        tmp_path,
        meiva_home=tmp_path,
        settings=prompt_settings(),
    )
    adapter = HostHarnessAdapter(
        {AGENT: config},
        writes,
        clock=system_clock(),
        input_context=input_context(writes, system_clock()),
    )
    return await external_driver(writes, system_clock(), adapter, config).recover(AGENT, scan)


@pytest.mark.parametrize("harness", _HARNESSES)
async def test_the_next_host_tells_an_agent_its_turn_was_killed(
    tmp_path: Path, harness: ProjectedHarness
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = _killed_during_a_turn(writes, harness)
    _ = await _start(writes, tmp_path, harness, _record(harness, inbox_id))
    [note] = _notes(writes)
    assert f"inbox #{inbox_id}" in note
    assert "without a clean stop" in note and "2026-12-20 08:30:00 UTC" in note
    tool = "execute_code" if harness == "meiva" else "Bash"
    assert f"tool call was {tool}, " in note and "git push origin main" in note
    assert "No result was recorded" in note
    assert _open_turn(writes) is None

    _ = await _start(writes, tmp_path, harness, _record(harness, inbox_id))
    assert len(_notes(writes)) == 1, "another start owes nothing more"


async def test_the_note_quotes_the_result_a_tool_call_left(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = _killed_during_a_turn(writes, "codex")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = TimelineStoreV4().upsert_item(
            conn,
            TimelineItemWrite(
                item_id="tool_call_output:last",
                kind=TimelineItemKind.TOOL_CALL_OUTPUT,
                status=TimelineItemStatus.COMPLETED,
                payload="ran for 10s [cancelled by system]",
                created_at=_AT,
            ),
        )
    _ = await _start(writes, tmp_path, "codex", _record("codex", inbox_id))
    [note] = _notes(writes)
    assert "ran for 10s [cancelled by system]" in note
    assert "No result was recorded" not in note


def _gaps(writes: HostLocalWrites) -> list[str]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = conn.execute(
            "SELECT payload FROM timeline_items WHERE source = 'projection_gap'"
        ).fetchall()
    return [str(payload) for (payload,) in rows]


async def test_the_timeline_does_not_repeat_what_a_stop_note_says(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = _killed_during_a_turn(writes, "meiva")
    scan = _record("meiva", inbox_id)
    # The record of the killed turn never ends, so every later start reads the same scan.
    for _start_number in range(2):
        _ = await _start(writes, tmp_path, "meiva", scan)
        assert len(_notes(writes)) == 1 and _gaps(writes) == []


async def test_a_killed_turn_without_a_note_is_told_in_plain_words(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = _killed_during_a_turn(writes, "meiva")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        # The user had stopped the turn while a release ran that did not record its inputs.
        record_open_turn(conn, OpenTurn("meiva", None, "live", _AT, _AT))
    _ = await _start(writes, tmp_path, "meiva", _record("meiva", inbox_id))
    assert _notes(writes) == []
    [gap] = _gaps(writes)
    assert "The message was not run again" in gap


@pytest.mark.parametrize("others", [0, 1])
async def test_only_an_input_that_is_not_settled_is_reported_as_unfinished(
    tmp_path: Path, others: int
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = _killed_during_a_turn(writes, "meiva")
    batch = [inbox_id, *(submit_chat(writes, "more work") for _ in range(others))]
    key = combined_input_key(AGENT, batch)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_delivery_batch(conn, key, batch, agent=AGENT, created_at=_AT)
    stopped = StoppedTurn("selection", (inbox_id,), "live")
    assert await LaneRecords(writes, system_clock().now).cancel_turn(AGENT, stopped)
    gap = unfinished_input_gap("meiva", "session", key, datetime.now(UTC))
    _ = await _start(writes, tmp_path, "meiva", RecordScan(gaps=(gap,)))
    assert _notes(writes) == [] and len(_gaps(writes)) == others


@pytest.mark.parametrize("rest", ["unexplained", "stopped", "explained by a note", "unknown batch"])
async def test_a_partly_completed_batch_is_reported_only_for_its_unexplained_rest(
    tmp_path: Path, rest: str
) -> None:
    writes = fixture_host(tmp_path)
    done, left = _killed_during_a_turn(writes, "meiva"), submit_chat(writes, "more work")
    key = combined_input_key(AGENT, (done, left))
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _close_turn(conn, "meiva", (done,), completed=True)
        if rest != "unknown batch":
            record_delivery_batch(conn, key, (done, left), agent=AGENT, created_at=_AT)
        running = (left,) if rest in ("stopped", "explained by a note") else ()
        record_open_turn(conn, OpenTurn("meiva", None, "later", _AT, _AT, running))
    if rest == "stopped":
        stopped = StoppedTurn("selection", (left,), "later")
        assert await LaneRecords(writes, system_clock().now).cancel_turn(AGENT, stopped)
    gap = unfinished_input_gap("meiva", "session", key, datetime.now(UTC))
    _ = await _start(writes, tmp_path, "meiva", RecordScan(gaps=(gap,)))
    assert len(_notes(writes)) == (rest == "explained by a note")
    assert len(_gaps(writes)) == (rest in ("unexplained", "unknown batch"))


async def test_a_host_killed_while_it_stops_keeps_the_first_cause(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = _killed_during_a_turn(writes, "codex", stop=TurnStop(StopCause.DEPLOY, _AT))
    _ = await _start(writes, tmp_path, "codex", _record("codex", inbox_id))
    [note] = _notes(writes)
    assert "for a deploy" in note


async def test_an_input_the_harness_never_read_is_offered_again_without_a_note(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    _ = _killed_during_a_turn(writes, "codex")
    assert await _start(writes, tmp_path, "codex", RecordScan()) == ()
    assert _notes(writes) == []
    assert _open_turn(writes) is None


def test_notes_stop_after_three_in_a_row_and_the_timeline_says_so(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "crashes the host")

    def stopped(latest: int, *, others: tuple[int, ...] = ()) -> int:
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            ids = (latest, *others)
            record_open_turn(conn, OpenTurn("codex", None, f"live-{latest}", _AT, _AT, ids))
            stop_open_turn(conn, TurnStop(StopCause.CRASH, _AT))
            _close_turn(conn, "codex", ids, completed=False)
            settle_stop(conn, AGENT, TurnStop(StopCause.CRASH, _AT), parked=())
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
    assert len(_notes(writes)) == MAX_STOP_NOTES_IN_A_ROW and idle_items() == []
    assert "note 3 of at most 3" in _notes(writes)[-1]

    assert stopped(latest) == latest
    assert len(_notes(writes)) == MAX_STOP_NOTES_IN_A_ROW
    [(status, payload)] = idle_items()
    assert status == "failed" and "Send a message to continue" in payload

    done = submit_chat(writes, "simple question")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _close_turn(conn, "codex", (done,), completed=True)
    _ = stopped(submit_chat(writes, "more work"))
    assert len(_notes(writes)) == MAX_STOP_NOTES_IN_A_ROW + 1
