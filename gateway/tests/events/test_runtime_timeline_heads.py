import asyncio

from base.events.live.projection import TimelineHead
from gateway.events.timeline_heads import HeadReader, TimelineFeed


async def test_probe_coalesces_overlapping_watchers() -> None:
    calls: list[list[int]] = []

    async def read(ids: list[int]) -> dict[int, int]:
        calls.append(ids)
        return {agent_id: 2**53 + agent_id for agent_id in ids}

    reader = HeadReader(read, timeout=1)
    async with reader.running():
        left, right = await asyncio.gather(reader.probe({1, 2}), reader.probe({2, 3}))
    assert calls == [[1, 2, 3]]
    assert left == {1: 2**53 + 1, 2: 2**53 + 2}
    assert right == {2: 2**53 + 2, 3: 2**53 + 3}


async def test_periodic_probe_repairs_lost_hint_and_never_rewinds() -> None:
    head = 8

    async def read(ids: list[int]) -> dict[int, int]:
        assert ids == [7]
        return {7: head}

    reader = HeadReader(read, timeout=1)
    feed = TimelineFeed({7}, reader, interval=0.02, monotonic=asyncio.get_running_loop().time)
    async with reader.running(), feed.running():
        assert await asyncio.wait_for(feed.frames.get(), 1) == [
            TimelineHead(agent_id=7, head_seq="8", freshness="fresh")
        ]
        feed.hint(TimelineHead(agent_id=7, head_seq="7", freshness="fresh"))
        assert feed.frames.empty()
        head = 10
        assert await asyncio.wait_for(feed.frames.get(), 1) == [
            TimelineHead(agent_id=7, head_seq="10", freshness="fresh")
        ]


async def test_redis_business_frames_cannot_postpone_committed_head() -> None:
    from contextlib import aclosing, suppress
    from typing import cast

    from fastapi import Request

    from base.clock import SYSTEM_TIMERS
    from base.clock.tests.seeded_rng import seeded_rng
    from base.events.live.bus import EventBus
    from base.events.live.projection import AgentUpdated
    from gateway.events.merged import merged_event_stream
    from gateway.events.sse_frames import SseCadence
    from gateway.tests.events.sse_support import FakeRequest

    bus = EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS)
    head = 5
    sends = 0

    async def read(ids: list[int]) -> dict[int, int]:
        assert ids == [7]
        return {7: head}

    async def business() -> None:
        nonlocal head, sends
        event = AgentUpdated(agent_id=7).model_dump_json()
        while True:
            _ = await bus.publish_best_effort(event)
            sends += 1
            if sends == 10:
                head = 6
            await asyncio.sleep(0.005)

    reader = HeadReader(read, timeout=1)
    timeline = TimelineFeed(
        {7},
        reader,
        interval=0.03,
        monotonic=asyncio.get_running_loop().time,
    )
    async with (
        reader.running(),
        aclosing(
            merged_event_stream(
                bus,
                cast(Request, FakeRequest()),
                channels=("all",),
                agent_filter={7},
                throttle_rate=60,
                pending_limit=16,
                cadence=SseCadence(heartbeat_s=60, keepalive_s=60),
                timeline=timeline,
            )
        ) as stream,
    ):
        assert await anext(stream) == b": stream open\n\n"
        traffic = asyncio.create_task(business())
        try:
            async with asyncio.timeout(3):
                saw_business = False
                async for frame in stream:
                    saw_business |= b'"agent_updated"' in frame
                    assert b'"heartbeat"' not in frame
                    if b'"head_seq":"6"' in frame:
                        assert saw_business and sends >= 10
                        break
        finally:
            traffic.cancel()
            with suppress(asyncio.CancelledError):
                await traffic
