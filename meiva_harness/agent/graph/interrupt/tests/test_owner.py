import asyncio
from typing import cast

import pytest

from base.log.tests.log_records import LogRecords
from meiva.support.context.tests.agents import agent_uuid
from meiva.support.turn_resources import HostedServiceResources, HostedTurnResources
from meiva_harness.agent.graph.interrupt import subscribe_interrupt
from meiva_harness.agent.graph.interrupt.tests.meiva_harness_stops import (
    ParkedStops,
    ScriptedStops,
)

_POLL_S = 0.02
_ARRIVAL_TIMEOUT_S = 5.0


def _released() -> asyncio.Event:
    released = asyncio.Event()
    released.set()
    return released


class _StopStoreGoneError(Exception):
    pass


async def test_a_poll_that_fails_in_flight_reaches_the_caller_unwrapped() -> None:
    service = HostedServiceResources()
    stops = ScriptedStops(1)

    async def gone(restart: object) -> None:
        raise _StopStoreGoneError

    stops.meiva_harness_turn.poll_stop = gone
    scope = stops.bind(await service.turn())

    with pytest.raises(_StopStoreGoneError):
        async with subscribe_interrupt(agent_uuid(1), resources=scope, poll_s=_POLL_S) as event:
            await asyncio.wait_for(event.wait(), _ARRIVAL_TIMEOUT_S)
    assert not service.failures
    await service.aclose()


async def test_primary_and_watcher_cleanup_unknown_both_survive() -> None:
    service = HostedServiceResources()
    primary, secondary = RuntimeError("body failed"), ValueError("watcher cleanup failed")
    stops = ParkedStops(release=_released(), after_cancel=secondary)
    scope = stops.bind(await service.turn())

    with pytest.raises(RuntimeError) as observed:
        async with subscribe_interrupt(agent_uuid(1), resources=scope, poll_s=_POLL_S):
            await stops.parked.wait()
            raise primary
    assert observed.value is primary
    cause = cast(ExceptionGroup[Exception], primary.__cause__)
    assert isinstance(cause, ExceptionGroup)
    assert cause.exceptions == (secondary,)
    assert not service.failures
    await service.aclose()


async def test_late_unknown_is_visible_before_service_join_without_sibling_cancel(
    loguru_records: LogRecords,
) -> None:
    service = HostedServiceResources()
    release, sibling_alive = asyncio.Event(), asyncio.Event()
    failure = RuntimeError("late poll failed")
    stops = ParkedStops(release=release, after_cancel=failure)
    scope = stops.bind(await service.turn())

    async def other_turn() -> None:
        await release.wait()
        await asyncio.sleep(0)
        sibling_alive.set()

    async with subscribe_interrupt(
        agent_uuid(1), resources=scope, poll_s=_POLL_S, exit_timeout_s=0.02
    ) as event:
        await stops.parked.wait()
    assert not event.is_set()
    assert not service.failures
    service.watch(other_turn(), name="other-agent")
    release.set()
    await sibling_alive.wait()
    assert service.failures == [(scope, failure)]
    assert not event.is_set()
    assert any("retained until service stop/join" in record["message"] for record in loguru_records)
    with pytest.raises(RuntimeError) as observed:
        await service.aclose()
    assert observed.value is failure


async def test_repeated_cancel_during_bounded_exit_still_hands_off_actual_task() -> None:
    service = HostedServiceResources()
    release = asyncio.Event()
    failure = ValueError("after repeated caller cancel")
    stops = ParkedStops(release=release, after_cancel=failure)
    scope = stops.bind(await service.turn())

    async def invoke() -> None:
        async with subscribe_interrupt(
            agent_uuid(1), resources=scope, poll_s=_POLL_S, exit_timeout_s=0.03
        ):
            await stops.parked.wait()

    caller = asyncio.create_task(invoke())
    await stops.cancelled.wait()
    caller.cancel()
    await asyncio.sleep(0)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(caller, 0.5)
    release.set()
    with pytest.raises(ValueError) as observed:
        await service.aclose()
    assert observed.value is failure


async def test_exit_abandons_a_wedged_watcher_within_the_bound_and_names_where_it_is_stuck(
    hosted_resources: HostedTurnResources, loguru_records: LogRecords
) -> None:
    release = asyncio.Event()
    stops = ParkedStops(release=release)

    started = asyncio.get_running_loop().time()
    try:
        async with subscribe_interrupt(
            agent_uuid(1),
            resources=stops.bind(hosted_resources),
            poll_s=_POLL_S,
            exit_timeout_s=0.2,
        ):
            await stops.parked.wait()
        elapsed = asyncio.get_running_loop().time() - started
        assert elapsed < 2.0, f"exit took {elapsed:.2f}s — the bounded handoff did not bound"
        (abandoned,) = [
            m for m in loguru_records.messages("INFO") if "retained by its service" in m
        ]
        assert "wedged await chain" in abandoned
        assert "in poll\n" in abandoned
    finally:
        release.set()

    await asyncio.sleep(0.01)
    (fate,) = [m for m in loguru_records.messages() if "retained interrupt watcher" in m]
    assert "cancelled" in fate


async def test_exit_still_reaps_a_prompt_watcher_without_a_service_handoff(
    hosted_resources: HostedTurnResources,
    loguru_records: LogRecords,
) -> None:
    scope = ScriptedStops(1).bind(hosted_resources)
    async with subscribe_interrupt(agent_uuid(1), resources=scope, poll_s=_POLL_S):
        await asyncio.sleep(5 * _POLL_S)
    assert not any("retained by its service" in r["message"] for r in loguru_records)


async def test_a_watcher_that_swallowed_its_cancel_ends_at_its_poll_without_firing(
    hosted_resources: HostedTurnResources,
    loguru_records: LogRecords,
) -> None:
    stops = ParkedStops(release=_released(), handed_over="interrupt")

    async with subscribe_interrupt(
        agent_uuid(1), resources=stops.bind(hosted_resources), poll_s=_POLL_S, exit_timeout_s=1.0
    ) as event:
        await stops.parked.wait()

    assert stops.cancelled.is_set()
    assert not event.is_set()
    assert not any("retained by its service" in r["message"] for r in loguru_records)
