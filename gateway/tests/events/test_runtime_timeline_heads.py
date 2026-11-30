import asyncio

from base.events.live.projection import TimelineHead
from gateway.events.timeline_heads import HeadReader, TimelineFeed


async def test_probe_coalesces_overlapping_watchers() -> None:
    calls: list[list[int]] = []

    async def read(ids: list[int]) -> dict[int, int]:
        calls.append(ids)
        return {agent_id: 2**53 + agent_id for agent_id in ids}

    reader = HeadReader(read, timeout=1)
    left, right = await asyncio.gather(reader.probe({1, 2}), reader.probe({2, 3}))
    assert calls == [[1, 2, 3]]
    assert left == {1: 2**53 + 1, 2: 2**53 + 2}
    assert right == {2: 2**53 + 2, 3: 2**53 + 3}


async def test_periodic_probe_repairs_lost_hint_and_never_rewinds() -> None:
    head = 8

    async def read(ids: list[int]) -> dict[int, int]:
        assert ids == [7]
        return {7: head}

    feed = TimelineFeed(
        {7}, HeadReader(read, timeout=1), interval=0.02, monotonic=asyncio.get_running_loop().time
    )
    async with feed:
        assert await asyncio.wait_for(feed.frames.get(), 1) == [
            TimelineHead(agent_id=7, head_seq="8", freshness="fresh")
        ]
        feed.hint(TimelineHead(agent_id=7, head_seq="7", freshness="fresh"))
        assert feed.frames.empty()
        head = 10
        assert await asyncio.wait_for(feed.frames.get(), 1) == [
            TimelineHead(agent_id=7, head_seq="10", freshness="fresh")
        ]
