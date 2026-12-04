from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from psycopg import OperationalError

from base.events.live.projection import AgentSpawned, AgentUpdated, TimelineDraft, TimelineHead
from gateway.events.timeline_heads import HeadReader, TimelineFeed
from gateway.events.visible_agents import VisibleAgentFilter


async def test_visible_filter_initial_load_unions_pinned_and_truncates_to_cap() -> None:
    async def load(limit: int) -> list[int]:
        assert limit == 2
        return [30, 20, 10]

    async def read(agent_id: int) -> bool | None:
        return agent_id in {30, 20, 10}

    vf = VisibleAgentFilter(
        pinned=frozenset({99}),
        max_visible=2,
        load_visible=load,
        read_visible=read,
    )
    watched = await vf.initialize()
    assert watched == {30, 20, 99}
    assert vf.visible == {30, 20}
    assert vf.allows(0)
    assert vf.allows(30)
    assert vf.allows(20)
    assert vf.allows(99)
    assert not vf.allows(10)


async def test_visible_filter_dynamic_unhide_and_spawn_below_cap() -> None:
    visibility: dict[int, bool] = {1: True, 2: False}
    load_calls = 0

    async def load(limit: int) -> list[int]:
        nonlocal load_calls
        load_calls += 1
        return [aid for aid, vis in visibility.items() if vis][:limit]

    async def read(agent_id: int) -> bool | None:
        return visibility.get(agent_id)

    vf = VisibleAgentFilter(
        pinned=frozenset(),
        max_visible=8,
        load_visible=load,
        read_visible=read,
    )
    assert await vf.initialize() == {1}
    assert load_calls == 1

    assert not await vf.on_lifecycle_event(AgentUpdated(agent_id=1))
    assert not await vf.on_lifecycle_event(AgentUpdated(agent_id=2))
    assert not await vf.on_lifecycle_event(AgentUpdated(agent_id=0))
    assert load_calls == 1

    visibility[2] = True
    assert await vf.on_lifecycle_event(AgentUpdated(agent_id=2))
    assert vf.watched == {1, 2}
    assert load_calls == 1

    visibility[3] = True
    assert await vf.on_lifecycle_event(AgentSpawned(agent_id=3))
    assert vf.watched == {1, 2, 3}
    assert load_calls == 1


async def test_visible_filter_hide_removes_non_pinned_and_preserves_pinned() -> None:
    visibility: dict[int, bool] = {1: True, 2: True}

    async def load(limit: int) -> list[int]:
        return [aid for aid, vis in visibility.items() if vis][:limit]

    async def read(agent_id: int) -> bool | None:
        return visibility.get(agent_id)

    vf = VisibleAgentFilter(
        pinned=frozenset({2}),
        max_visible=8,
        load_visible=load,
        read_visible=read,
    )
    assert await vf.initialize() == {1, 2}

    visibility[1] = False
    assert await vf.on_lifecycle_event(AgentUpdated(agent_id=1))
    assert vf.watched == {2}
    assert not vf.allows(1)

    visibility[2] = False
    assert not await vf.on_lifecycle_event(AgentUpdated(agent_id=2))
    assert vf.visible == set()
    assert vf.watched == {2}
    assert vf.allows(2)


async def test_visible_filter_cap_promotion_and_backfill_on_hide() -> None:
    ranked: list[int] = [30, 20, 10]
    visibility: dict[int, bool] = {30: True, 20: True, 10: True}

    async def load(limit: int) -> list[int]:
        return [aid for aid in ranked if visibility.get(aid)][:limit]

    async def read(agent_id: int) -> bool | None:
        return visibility.get(agent_id)

    vf = VisibleAgentFilter(
        pinned=frozenset(),
        max_visible=2,
        load_visible=load,
        read_visible=read,
    )
    assert await vf.initialize() == {30, 20}

    ranked = [10, 30, 20]
    assert await vf.on_lifecycle_event(AgentUpdated(agent_id=10))
    assert vf.watched == {10, 30}
    assert not vf.allows(20)

    visibility[30] = False
    assert await vf.on_lifecycle_event(AgentUpdated(agent_id=30))
    assert vf.watched == {10, 20}


async def test_visible_filter_survives_transient_db_errors() -> None:
    async def load(limit: int) -> list[int]:
        return [1][:limit]

    async def failing_read(agent_id: int) -> bool | None:
        raise OperationalError("temporary connection loss")

    vf = VisibleAgentFilter(
        pinned=frozenset(),
        max_visible=4,
        load_visible=load,
        read_visible=failing_read,
    )
    assert await vf.initialize() == {1}
    assert not await vf.on_lifecycle_event(AgentUpdated(agent_id=2))
    assert vf.watched == {1}


def test_visible_filter_rejects_non_positive_max_visible() -> None:
    async def load(limit: int) -> list[int]:
        return []

    async def read(agent_id: int) -> bool | None:
        return None

    with pytest.raises(ValueError, match="at least 1"):
        VisibleAgentFilter(
            pinned=frozenset(),
            max_visible=0,
            load_visible=load,
            read_visible=read,
        )


async def test_timeline_feed_dynamic_add_wakes_immediately_and_probes_added_only() -> None:
    calls: list[list[int]] = []
    heads_by_agent: dict[int, int] = {42: 7}

    async def read(ids: list[int]) -> dict[int, int]:
        calls.append(ids)
        return {aid: heads_by_agent[aid] for aid in ids if aid in heads_by_agent}

    reader = HeadReader(read, timeout=1.0)
    feed = TimelineFeed(
        set(),
        reader,
        interval=60.0,
        monotonic=asyncio.get_running_loop().time,
    )
    async with reader.running(), feed.running():
        await asyncio.sleep(0.02)
        assert calls == []
        feed.set_agents({42})
        frame = await asyncio.wait_for(feed.frames.get(), timeout=1.0)
        assert frame == [TimelineHead(agent_id=42, head_seq="7", freshness="fresh")]
        assert calls == [[42]]


async def test_timeline_feed_dynamic_remove_prunes_queued_frame_and_blocks_drafts() -> None:
    async def read(ids: list[int]) -> dict[int, int]:
        return dict.fromkeys(ids, 10)

    reader = HeadReader(read, timeout=1.0)
    feed = TimelineFeed(
        {1, 2},
        reader,
        interval=60.0,
        monotonic=asyncio.get_running_loop().time,
    )
    draft_2 = TimelineDraft(
        agent_id=2,
        epoch=0,
        context_id=str(uuid4()),
        turn_id=str(uuid4()),
        block_id=None,
        delta_seq="1",
        op="append",
        text="hello",
        started_at="2026-12-04T05:00:00.000Z",
    )
    async with reader.running(), feed.running():
        while feed.frames.empty():
            await asyncio.sleep(0.005)
        assert feed.allows_draft(draft_2)
        feed.set_agents({1})
        assert not feed.allows_draft(draft_2)
        frame = await asyncio.wait_for(feed.frames.get(), timeout=1.0)
        assert [ev.agent_id for ev in frame] == [1]
        feed.hint(TimelineHead(agent_id=2, head_seq="99", freshness="fresh"))
        assert feed.frames.empty()


async def test_timeline_feed_ignores_in_flight_probe_result_for_removed_agent() -> None:
    started = asyncio.Event()
    finish = asyncio.Event()

    async def read(ids: list[int]) -> dict[int, int]:
        started.set()
        await finish.wait()
        return {aid: aid * 10 for aid in ids}

    reader = HeadReader(read, timeout=2.0)
    feed = TimelineFeed(
        {1, 2},
        reader,
        interval=60.0,
        monotonic=asyncio.get_running_loop().time,
    )
    draft_2 = TimelineDraft(
        agent_id=2,
        epoch=0,
        context_id=str(uuid4()),
        turn_id=str(uuid4()),
        block_id=None,
        delta_seq="1",
        op="append",
        text="should drop",
        started_at="2026-12-04T05:00:00.000Z",
    )
    async with reader.running(), feed.running():
        await asyncio.wait_for(started.wait(), timeout=1.0)
        feed.set_agents({1})
        finish.set()
        frame = await asyncio.wait_for(feed.frames.get(), timeout=1.0)
        assert frame == [TimelineHead(agent_id=1, head_seq="10", freshness="fresh")]
        assert not feed.allows_draft(draft_2)
