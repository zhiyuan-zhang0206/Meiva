"""Interrupt the actual live turn while the delivery lane is waiting on a write."""

import asyncio
from pathlib import Path

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.clock.tests.fakes import system_clock
from meiva_meta_harness.agent_host.invocation.directory_activity import read_last_activity
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import read_open_turn
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT

from ..host_fixture import fixture_host
from .session_fixture import ScriptedDriver, ScriptedSession, inbound_request


async def test_interrupt_while_steer_write_is_outstanding(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    session = ScriptedSession()
    sequence = iter(("first", "next"))
    timeline = asyncio.Event()
    delivery = DeliveryService(
        writes,
        system_clock(),
        ScriptedDriver(session),
        mint_selection=lambda: next(sequence),
        timeline_changed=lambda _: timeline.set(),
    )
    wake, stop = asyncio.Event(), asyncio.Event()
    first = writes.accept(inbound_request("Root", InboxDelivery.QUEUE)).receipt.inbox_id
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        async with asyncio.timeout(5):
            while delivery.running_inputs(AGENT) != (first,):
                await timeline.wait()
                timeline.clear()
            old = delivery.running_turn_id(AGENT)
            assert old == "first"
            # The turn in progress is part of the turn record.
            with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
                running = read_open_turn(conn)
                assert running is not None and running.provider_turn_id == "input"
                assert read_last_activity(conn) is not None
            _ = writes.accept(inbound_request("Steer", InboxDelivery.STEER))
            wake.set()
            await session.writing.wait()
            timeline.clear()
            assert await delivery.request_cancel(AGENT, turn_id=old)
            assert await session.interrupted.get() == "input"
            while delivery.running_turn_id(AGENT) != "next":
                await timeline.wait()
                timeline.clear()
            assert delivery.running_inputs(AGENT) == ()
            assert not await delivery.request_cancel(AGENT, turn_id=old)
            assert session.interrupted.empty()
            assert len(session.inputs) == 1
            # The reported end removed the first turn; the next one is in progress.
            with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
                running = read_open_turn(conn)
                assert running is not None and running.provider_turn_id == "autonomous"
    finally:
        stop.set()
        session.release_write.set()
        wake.set()
        await asyncio.wait_for(worker, 5)
