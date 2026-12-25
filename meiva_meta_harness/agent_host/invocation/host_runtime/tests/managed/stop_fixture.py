"""An Agent whose Host stops or dies during a turn, and what the next Host finds."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Literal, override
from uuid import UUID

from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind, TimelineItemStatus
from base.api_contracts.harness.arp.events import ArpEvent, TurnFaulted
from base.clock.tests.fakes import system_clock
from base.host.boundary.untyped import object_sequence
from base.lm.harness.cancel import CancelReport, unobserved_cancel
from base.lm.harness.protocol import HarnessSession
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.external.resident_policy import ResidentPolicy
from meiva_meta_harness.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_loop.delivery_session import (
    RecordDrain,
    Terminal,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_loop.lane_records import (
    LaneRecords,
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
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    NO_EVIDENCE,
    write_projection,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    TurnStop,
    read_open_turn,
    record_open_turn,
    stop_open_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
    write_projected_turn,
)
from meiva_meta_harness.domain.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4

from ..host_fixture import external_driver, submit_chat
from .session_fixture import ScriptedDriver, ScriptedSession

AT = datetime(2026, 12, 20, 8, 30, tzinfo=UTC).isoformat()

type SessionEnd = Literal["on interrupt", "on close", "never"]


def close_turn(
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


class RecordedSession(ScriptedSession):
    def __init__(self, harness: ProjectedHarness, end: SessionEnd) -> None:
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


def failed_turn(harness: ProjectedHarness, key: str, *, name: str = "record") -> TurnObservation:
    """A record that holds an error where the turn ended, whatever ended it."""
    return TurnObservation(
        ProjectedTurnResult(harness=harness, session_id="session", provider_turn_id=name),
        ProjectedTurnStatus.FAILED,
        (key,),
        started_at=AT,
        ended_at=AT,
        failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
        failure_detail="context canceled",
    )


class RecordedDriver(ScriptedDriver):
    """Projects the record of a finished turn, as the real driver does."""

    def __init__(
        self, writes: HostLocalWrites, session: RecordedSession, *, completed: bool = False
    ) -> None:
        super().__init__(session)
        self._writes, self._ended, self._completed = writes, session, completed
        self.batches: list[tuple[int, ...]] = []
        self.on_settled: Callable[[], Awaitable[None]] | None = None
        self.recorded = True
        # The record says that the turn failed.
        self.fails = False
        # What the Host does with an event or a read of the live record takes as long as these.
        self.on_event: Callable[[ArpEvent], Awaitable[None]] | None = None
        self.on_live_read: Callable[[], Awaitable[None]] | None = None

    @override
    async def observe_event(self, agent: UUID, session: HarnessSession, event: ArpEvent) -> bool:
        if self.on_event is not None:
            await self.on_event(event)
        return await super().observe_event(agent, session, event)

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
        if writer_alive and self.on_live_read is not None:
            await self.on_live_read()
        ids = tuple(fact.receipt.inbox_id for batch in submitted for fact in batch.members)
        if not self._ended.over or not ids or not self.recorded:
            return RecordDrain(frozenset())
        with self._writes.local_turn_transaction(agent, write=True) as (conn, _):
            if self.fails:
                [batch] = submitted
                record_delivery_batch(conn, batch.key, ids, agent=agent, created_at=AT)
                failed = failed_turn(self._ended.recorded_by, batch.key)
                _ = write_projection(conn, failed, NO_EVIDENCE, now=datetime.fromisoformat(AT))
            else:
                close_turn(conn, self._ended.recorded_by, ids, completed=self._completed)
        return RecordDrain(frozenset(ids))

    @override
    async def record_unread(
        self, agent: UUID, session: HarnessSession, keys: tuple[str, ...]
    ) -> None:
        if self.on_settled is not None:
            await self.on_settled()


async def stop_during_a_turn(
    writes: HostLocalWrites,
    driver: RecordedDriver,
    *,
    deploying: bool = False,
    before_stop: Callable[[DeliveryService], Awaitable[None]] | None = None,
    policy: ResidentPolicy | None = None,
) -> None:
    turns = iter(range(1000))
    service = DeliveryService(
        writes,
        system_clock(),
        driver,
        mint_selection=lambda: f"selection-{next(turns)}",
        deploying=lambda: deploying,
        policy=policy or ResidentPolicy(),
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


async def ask_to_stop(service: DeliveryService, selected: str, message: str | None) -> bool:
    """The user's stop, alone or with a message."""
    if message is None:
        return await service.request_cancel(AGENT, turn_id=selected)
    request = InboundRequest(
        AGENT, OriginPrincipal("agent:peer"), OperationKey("stop"), InboxKind.PEER, message
    )
    stopped, member = await service.interrupt_with_reason(request, selected=selected)
    assert (member is not None) is stopped
    return stopped


def stop_notes(writes: HostLocalWrites) -> list[str]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        facts = read_inbound_facts(conn, AGENT, after_id=0, limit=64)
    return [fact.content for fact in facts if fact.receipt.principal.value == "system"]


def _timeline_notes(writes: HostLocalWrites, name: str) -> list[str]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = TypeAdapter(list[tuple[str]]).validate_python(
            object_sequence(
                conn.execute(
                    "SELECT payload FROM timeline_items WHERE item_id LIKE ? || ':%'", (name,)
                ).fetchall()
            )
        )
    return [payload for (payload,) in rows]


def not_rerun(writes: HostLocalWrites) -> list[str]:
    """What the timeline says of inputs whose outcome the record does not tell."""
    return _timeline_notes(writes, "input-not-rerun")


def undecided(writes: HostLocalWrites) -> list[str]:
    """What the timeline says of inputs that wait for a readable record."""
    return _timeline_notes(writes, "input-undecided")


async def waiting_inputs(writes: HostLocalWrites) -> list[int]:
    """The inputs that the next turn takes."""
    new = await LaneRecords(writes, system_clock().now).new_inputs(AGENT, 0)
    return [fact.receipt.inbox_id for fact in new.open]


def ended_as(writes: HostLocalWrites, inbox_id: int) -> tuple[ProjectedTurnStatus, str]:
    """How the turn of this input ended, and what the timeline says of it."""
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        turn = read_projected_turn_for_inbox(conn, inbox_id)
        assert turn is not None
        row = TimelineStoreV4().get_item(conn, f"turn:{turn.turn_key}:status")
    assert row is not None and row.payload is not None
    assert row.status.value == turn.status.value
    return turn.status, row.payload


def offer_input(writes: HostLocalWrites, *inbox_ids: int) -> str:
    """Record that a session was about to get these inputs in one batch; the key of the batch."""
    key = combined_input_key(AGENT, inbox_ids)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_delivery_batch(conn, key, inbox_ids, agent=AGENT, created_at=AT)
    return key


def open_turn(writes: HostLocalWrites) -> OpenTurn | None:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return read_open_turn(conn)


def killed_during_a_turn(
    writes: HostLocalWrites, harness: ProjectedHarness, *, stop: TurnStop | None = None
) -> int:
    """The agent.db a Host leaves when it is killed while a turn runs."""
    inbox_id = submit_chat(writes, "long work")
    _ = offer_input(writes, inbox_id)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_open_turn(conn, OpenTurn(harness, None, "live", AT, AT, (inbox_id,)))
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
                created_at=AT,
                started_at=AT,
            ),
        )
    return inbox_id


def killed_record(harness: ProjectedHarness, inbox_id: int) -> RecordScan:
    """What the record of a killed turn says. A Meiva Harness turn has no final checkpoint."""
    key = combined_input_key(AGENT, [inbox_id])
    if harness == "meiva":
        return RecordScan(unfinished=(key,))
    turn = TurnObservation(
        ProjectedTurnResult(harness=harness, session_id="session", provider_turn_id="record"),
        ProjectedTurnStatus.INTERRUPTED,
        (key,),
        started_at=AT,
        ended_at=AT,
        failure_reason=ProjectedTurnFailure.INTERRUPTED,
    )
    return RecordScan((turn,))


async def start_next_host(
    writes: HostLocalWrites, tmp_path: Path, harness: ProjectedHarness, scan: RecordScan
) -> None:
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
    await external_driver(writes, system_clock(), adapter, config).recover(AGENT, scan)
