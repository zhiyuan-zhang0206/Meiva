"""The delivery loop's graceful stop and its one inbox-keyed System Note."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.inbox.sqlite_store import read_inbound_facts
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from base.cluster.authority.tests.hosting_fixture import record_local
from base.db.sqlite.write import read_transaction
from base.lm.harness.session import BackgroundItem
from services.agent_runner.agent_host.invocation.host_local import (
    HarnessTurn,
    HarnessTurnOutcome,
    HostLocalNode,
    HostLocalWrites,
)
from services.agent_runner.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from services.agent_runner.agent_host.invocation.host_turn_types import (
    ProjectedTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.reply_stream import VisibleDraft
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import RecordProfile
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)

_NOW = datetime(2026, 12, 16, tzinfo=UTC)


class _Wake:
    def __init__(self) -> None:
        self.event = asyncio.Event()
        self.loop = asyncio.get_running_loop()

    def wake(self, agent: UUID) -> None:
        assert agent == AGENT
        _ = self.loop.call_soon_threadsafe(self.event.set)


def _host(path: Path, wake: _Wake) -> HostLocalWrites:
    (path / str(AGENT)).mkdir(exist_ok=True)
    node = HostLocalNode(
        path, path / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _, target: target == AGENT, wake)
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def _submit(writes: HostLocalWrites, text: str) -> int:
    request = InboundRequest(
        AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey(text), "chat", text
    )
    return writes.accept(request).receipt.inbox_id


class _HeldDriver:
    def __init__(self, lost: tuple[str, ...] = ()) -> None:
        self.started = asyncio.Event()
        self.lost = lost
        self.calls = 0

    async def run_turn(
        self,
        request: HarnessTurn,
        *,
        draft: VisibleDraft | None = None,
        on_work_step: Callable[[TimelineItem, int | None], None] | None = None,
    ) -> HarnessTurnOutcome:
        del request, draft, on_work_step
        self.calls += 1
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("the held turn unexpectedly completed")

    def interrupt(self, agent: UUID) -> bool:
        del agent
        return False

    def stopped_work(self, agent: UUID) -> tuple[str, ...]:
        del agent
        return self.lost

    def schedule_work(self, agent: UUID) -> tuple[BackgroundItem, ...]:
        del agent
        return ()


def _service(writes: HostLocalWrites, driver: _HeldDriver) -> DeliveryService:
    return DeliveryService(
        writes,
        system_clock(),
        driver,
        profiles=lambda _agent, harness: RecordProfile(
            harness,  # pyright: ignore[reportArgumentType]
            provider_home=writes.node.agent_state_dir / "claude",
            workspace=writes.node.agent_state_dir / "workspace",
        ),
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
    )


async def _wait_turn(writes: HostLocalWrites, inbox_id: int):
    for _ in range(500):
        with read_transaction(
            writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            turn = read_projected_turn_for_inbox(conn, inbox_id)
        if turn is not None:
            return turn
        await asyncio.sleep(0.01)
    pytest.fail(f"inbox #{inbox_id} was not projected")


async def test_shutdown_writes_one_stop_note_from_the_interrupted_inbox_fact(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    wake = _Wake()
    writes = _host(home, wake)
    started_id = _submit(writes, "long work")
    driver = _HeldDriver(("bash: tail logs",))
    service = _service(writes, driver)
    stop = asyncio.Event()
    wake.event.set()
    worker = asyncio.create_task(service.run_inbox(AGENT, wake.event, stop))
    try:
        async with asyncio.timeout(5):
            while not driver.started.is_set():
                await asyncio.sleep(0.01)
        service.cancel_for_shutdown()
        stop.set()
        async with asyncio.timeout(5):
            while service.running_count:
                await asyncio.sleep(0.01)
    finally:
        stop.set()
        wake.event.set()
        _ = await asyncio.gather(worker, return_exceptions=True)

    turn = await _wait_turn(writes, started_id)
    assert turn.status is ProjectedTurnStatus.INTERRUPTED
    with read_transaction(
        writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
    ) as conn:
        notes = [
            fact
            for fact in read_inbound_facts(conn, AGENT, after_id=started_id, limit=8)
            if fact.receipt.principal.value == "system"
        ]
    assert len(notes) == 1
    assert f"inbox #{started_id}" in notes[0].content
    assert "will not be replayed" in notes[0].content
    assert "bash: tail logs" in notes[0].content


async def test_restart_notes_follow_the_interrupted_chain_up_to_the_bound(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    wake = _Wake()
    writes = _host(home, wake)
    work = _submit(writes, "long work")
    interrupted: list[int] = []
    for _ in range(4):
        driver = _HeldDriver()
        service = _service(writes, driver)
        stop = asyncio.Event()
        wake.event.set()
        worker = asyncio.create_task(service.run_inbox(AGENT, wake.event, stop))
        try:
            async with asyncio.timeout(5):
                while not driver.started.is_set():
                    await asyncio.sleep(0.01)
            with read_transaction(
                writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
            ) as conn:
                current = [
                    fact
                    for fact in read_inbound_facts(conn, AGENT, after_id=0, limit=64)
                    if fact.kind == "chat"
                ][-1]
            interrupted.append(current.receipt.inbox_id)
            service.cancel_for_shutdown()
            stop.set()
            async with asyncio.timeout(5):
                while service.running_count:
                    await asyncio.sleep(0.01)
        finally:
            stop.set()
            wake.event.set()
            _ = await asyncio.gather(worker, return_exceptions=True)
        _ = await _wait_turn(writes, current.receipt.inbox_id)
    assert interrupted[0] == work
    with read_transaction(
        writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
    ) as conn:
        facts = read_inbound_facts(conn, AGENT, after_id=work, limit=16)
    notes = [fact for fact in facts if fact.receipt.principal.value == "system"]
    assert [note.receipt.inbox_id for note in notes] == interrupted[1:]
    assert "itself the note of an earlier restart" not in notes[0].content
    assert all("itself the note of an earlier restart" in note.content for note in notes[1:])
