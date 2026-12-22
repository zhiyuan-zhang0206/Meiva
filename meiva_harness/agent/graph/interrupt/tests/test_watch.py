import asyncio

import pytest

from base.agents.messages.inbound import InterruptReason
from meiva.support.context.tests.agents import agent_uuid
from meiva.support.turn_resources import HostedTurnResources
from meiva_harness.agent.graph.interrupt import InterruptEvent, subscribe_interrupt
from meiva_harness.agent.graph.interrupt.tests.meiva_harness_stops import (
    ParkedStops,
    ScriptedStops,
)
from meiva_harness.agent.runtime.control import watch_for_interrupt

_ARRIVAL_TIMEOUT_S = 5.0
_POLL_S = 0.02


async def test_a_queued_stop_fires_the_event_with_the_reason_of_its_source_and_claims_it() -> None:
    stops = ScriptedStops(1)
    request = stops.queue("interrupt", source="agent:9")
    event = InterruptEvent()

    await asyncio.wait_for(
        watch_for_interrupt(
            event, asyncio.Event(), poll_s=_POLL_S, meiva_harness_turn=stops.meiva_harness_turn
        ),
        _ARRIVAL_TIMEOUT_S,
    )

    assert event.is_set()
    assert event.reason is InterruptReason.SYSTEM
    assert event.request == request
    assert stops.meiva_harness_turn.active_stop == request


async def test_the_watcher_keeps_polling_until_a_stop_is_queued() -> None:
    stops = ScriptedStops(1)
    event = InterruptEvent()
    watcher = asyncio.create_task(
        watch_for_interrupt(
            event, asyncio.Event(), poll_s=_POLL_S, meiva_harness_turn=stops.meiva_harness_turn
        )
    )

    await asyncio.sleep(10 * _POLL_S)
    assert not event.is_set()
    stops.queue("interrupt")
    await asyncio.wait_for(watcher, _ARRIVAL_TIMEOUT_S)

    assert event.is_set()
    assert event.reason is InterruptReason.USER


async def test_a_stop_aimed_at_another_turn_is_not_delivered() -> None:
    stops = ScriptedStops(1, turn=2)
    stops.queue("interrupt", turn=1)
    event, stop = InterruptEvent(), asyncio.Event()
    watcher = asyncio.create_task(
        watch_for_interrupt(
            event, stop, poll_s=_POLL_S, meiva_harness_turn=stops.meiva_harness_turn
        )
    )

    await asyncio.sleep(10 * _POLL_S)
    stop.set()
    await asyncio.wait_for(watcher, _ARRIVAL_TIMEOUT_S)

    assert not event.is_set()
    assert stops.meiva_harness_turn.active_stop is None


async def test_a_poll_that_returns_after_stop_ends_the_watcher_without_firing() -> None:
    release = asyncio.Event()
    stops = ParkedStops(release=release, handed_over="interrupt")
    event, stop = InterruptEvent(), asyncio.Event()
    watcher = asyncio.create_task(
        watch_for_interrupt(
            event, stop, poll_s=_POLL_S, meiva_harness_turn=stops.meiva_harness_turn
        )
    )
    try:
        await asyncio.wait_for(stops.parked.wait(), _ARRIVAL_TIMEOUT_S)
        stop.set()
        watcher.cancel()
        await asyncio.wait_for(stops.cancelled.wait(), _ARRIVAL_TIMEOUT_S)
        assert not watcher.done()
        release.set()
        await asyncio.wait_for(watcher, _ARRIVAL_TIMEOUT_S)
        assert not event.is_set()
        assert stops.meiva_harness_turn.active_stop is None
    finally:
        release.set()
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


async def test_a_meiva_harness_subscription_refuses_an_unowned_watcher() -> None:
    scope = ScriptedStops(1).bind(HostedTurnResources())
    with pytest.raises(RuntimeError, match="service"):
        async with subscribe_interrupt(agent_uuid(1), resources=scope):
            pytest.fail("an unowned watcher must not start")


@pytest.mark.parametrize("has_resources", [True, False])
async def test_a_subscription_without_a_meiva_harness_turn_never_fires(has_resources: bool) -> None:
    scope = HostedTurnResources() if has_resources else None
    async with subscribe_interrupt(agent_uuid(1), resources=scope) as event:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(event.wait(), timeout=0.2)
        assert not event.is_set()


async def test_a_subscription_fires_for_a_stop_that_was_already_pending(
    hosted_resources: HostedTurnResources,
) -> None:
    stops = ScriptedStops(1)
    stops.queue("interrupt")
    async with subscribe_interrupt(
        agent_uuid(1), resources=stops.bind(hosted_resources), poll_s=_POLL_S
    ) as event:
        await asyncio.wait_for(event.wait(), timeout=_ARRIVAL_TIMEOUT_S)
    assert event.is_set()


async def test_a_subscription_fires_on_a_stop_queued_after_it_began_and_settles_it_on_exit(
    hosted_resources: HostedTurnResources,
) -> None:
    stops = ScriptedStops(1)
    async with subscribe_interrupt(
        agent_uuid(1), resources=stops.bind(hosted_resources), poll_s=_POLL_S
    ) as event:
        assert not event.is_set()
        request = stops.queue("interrupt")
        await asyncio.wait_for(event.wait(), timeout=_ARRIVAL_TIMEOUT_S)
        assert event.reason is InterruptReason.USER
    assert stops.meiva_harness_turn.active_stop is None
    (receipt,) = stops.meiva_harness_turn.stop_receipts(final=True)
    assert receipt.request == request
    assert receipt.state == "target_gone"
