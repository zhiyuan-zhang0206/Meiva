"""Nothing looks for new inputs on its own, so each way an input arrives must wake its Agent."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from itertools import count
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.conversation.ask import AnswerQuestions, parse_ask_items
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.harness.arp.events import TurnFaulted
from base.clock.tests.fakes import system_clock
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    record_handoff,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.quiesce import QuiesceGate
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_session import (
    SessionDriver,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.lane_records import LaneRecords
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import (
    fixed_now,
    fixture_host,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.session_fixture import (
    FixtureSession,
    FixtureSessionDriver,
    ScriptedDriver,
    ScriptedSession,
    inbound_request,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    StopCause,
    TurnStop,
    record_open_turn,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import newest_inbox_id
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT


@dataclass
class _Wakes:
    """The newest input a woken lane could read, for each wake."""

    readable: list[int] = field(default_factory=list[int])
    read: Callable[[], int] = lambda: 0

    def wake(self, agent: UUID) -> None:
        assert agent == AGENT
        self.readable.append(self.read())


def _woken(directory: Path) -> tuple[HostLocalWrites, _Wakes]:
    wakes = _Wakes()
    writes = replace(fixture_host(directory), waker=wakes)

    def newest() -> int:
        # Its own connection: it sees only what has been committed.
        with writes.read_agent(AGENT) as conn:
            return newest_inbox_id(conn)

    wakes.read = newest
    return writes, wakes


def _request(principal: str, kind: InboxKind, content: str = "news") -> InboundRequest:
    return InboundRequest(AGENT, OriginPrincipal(principal), OperationKey(content), kind, content)


def _send(writes: HostLocalWrites) -> None:
    assert writes.accept(_request("user:fixture", InboxKind.USER)).inserted


def _receive_from_another_host(writes: HostLocalWrites) -> None:
    result = writes.peer_inbound_receipt(
        _request("user:fixture", InboxKind.USER), commit=True, authorize=lambda _state: None
    )
    assert result is not None and result.inserted


def _answer_a_question(writes: HostLocalWrites) -> None:
    questions = HostQuestions(writes, fixed_now)
    [asked] = questions.ask(
        AGENT, parse_ask_items([{"title": "Which?"}]), OperationKey("ask"), lambda _conn: None
    ).ids
    answer = AnswerQuestions.model_validate(
        {"expected_ids": [asked], "results": [{"id": asked, "reply": "This one"}]}
    )
    _ = questions.answer(
        AGENT, answer, OperationKey("answer"), OriginPrincipal("user:fixture"), lambda _state: None
    )


def _hand_over_to_another_harness(writes: HostLocalWrites) -> None:
    _ = record_handoff(writes, _request("system", InboxKind.HARNESS_HANDOFF))


_STOP = TurnStop(StopCause.SESSION, fixed_now().isoformat())


async def _stop_a_session(writes: HostLocalWrites) -> None:
    await LaneRecords(writes, fixed_now).settle_stop(
        AGENT, _STOP, parked=frozenset(), lost=("a background command",)
    )


async def _interrupt_with_a_message(writes: HostLocalWrites) -> None:
    _ = await LaneRecords(writes, fixed_now).accept_interrupt(
        _request("agent:peer", InboxKind.PEER), lambda: None, authorize=lambda _state: None
    )


@pytest.mark.parametrize(
    "arrive",
    [
        _send,
        _receive_from_another_host,
        _answer_a_question,
        _hand_over_to_another_harness,
        _stop_a_session,
        _interrupt_with_a_message,
    ],
)
async def test_each_arrival_wakes_the_agent_once_its_input_can_be_read(
    tmp_path: Path,
    arrive: Callable[[HostLocalWrites], None] | Callable[[HostLocalWrites], Awaitable[None]],
) -> None:
    writes, wakes = _woken(tmp_path)
    arriving = arrive(writes)
    if arriving is not None:
        await arriving
    assert wakes.readable == [1]


def test_only_a_committed_input_wakes(tmp_path: Path) -> None:
    writes, wakes = _woken(tmp_path)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_open_turn(conn, OpenTurn("codex", "session", "turn", None, None))
    assert wakes.readable == []

    request = _request("user:fixture", InboxKind.USER)
    with (
        pytest.raises(RuntimeError, match="undone"),
        writes.local_turn_transaction(AGENT, write=True) as (conn, _),
    ):
        _ = writes.stage_inbound(conn, request, target=AGENT)
        raise RuntimeError("undone")
    assert wakes.readable == []

    assert writes.accept(request).inserted
    assert not writes.accept(request).inserted
    assert wakes.readable == [1]


async def _until(reached: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not reached():
            await asyncio.sleep(0.01)


async def test_an_input_refused_at_first_is_tried_again_without_a_wake(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    session, answers = ScriptedSession(), iter([False, True, True])
    tries: list[UUID] = []

    async def admit(agent: UUID) -> bool:
        tries.append(agent)
        return next(answers)

    service = _service(writes, ScriptedDriver(session), admit=admit)
    _ = writes.accept(inbound_request("waiting", InboxDelivery.QUEUE))
    async with _lane(service):
        await _until(lambda: bool(session.inputs))
    assert len(tries) == 2


async def test_a_draining_host_closes_an_idle_session_at_once(tmp_path: Path) -> None:
    session = FixtureSession()
    gate = QuiesceGate(fixed_now)
    service = _service(
        fixture_host(tmp_path), FixtureSessionDriver(session), draining=gate.is_quiescing
    )
    gate.wake_lanes = service.wake_all
    async with _lane(service):
        await service.queue_compact(AGENT, "open-the-session")
        turn = await asyncio.wait_for(session.started.get(), 5)
        session.output.put_nowait(TurnFaulted(turn, "done"))
        await _until(lambda: service.running_count == 0)
        assert not session.closed
        _ = gate.begin()
        await _until(lambda: session.closed)


def _service(
    writes: HostLocalWrites,
    driver: SessionDriver,
    *,
    admit: Callable[[UUID], Awaitable[bool]] | None = None,
    draining: Callable[[], bool] | None = None,
) -> DeliveryService:
    selections = count()
    return DeliveryService(
        writes,
        system_clock(),
        driver,
        mint_selection=lambda: f"selection-{next(selections)}",
        admit=admit,
        block_new_claims=draining,
    )


@asynccontextmanager
async def _lane(service: DeliveryService) -> AsyncGenerator[None]:
    stop = asyncio.Event()
    lane = asyncio.create_task(service.run_inbox(AGENT, asyncio.Event(), stop))
    try:
        yield
    finally:
        stop.set()
        service.wake_all()
        await asyncio.wait_for(lane, 5)
