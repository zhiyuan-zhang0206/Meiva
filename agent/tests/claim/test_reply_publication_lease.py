from dataclasses import replace
from uuid import uuid4

import psycopg
from psycopg_pool import AsyncConnectionPool

from agent.llm.user_delivery import capture_keyed_items
from agent.ownership.hosted import admit_hosted_runtime, settle_hosted_runtime
from agent.ownership.tests.ownership_support import agent_row, insert
from agent.ownership.tests.ownership_support import (
    legacy_stream_admission as legacy_stream_admission,
)
from base.agents.context import MeivaContext
from base.agents.history.timeline_item import TimelineItem
from base.clock.tests.fakes import system_clock
from base.config.tests.configuration import defaults
from base.db import Database
from base.events.live.bus import EventBus
from base.host.env.agent_slices import AgentSlices


async def test_only_current_owner_publishes_each_reply_once(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    legacy_stream_admission: None,
) -> None:
    _ = legacy_stream_admission
    agent = agent_row(db_conn)
    _ = insert(db_conn, agent)
    boot = uuid4()
    first = await admit_hosted_runtime(aops_pool, agent, "claim-test", boot, db=database)
    assert first is not None and first.write_lease is not None
    ctx = MeivaContext(
        db=database,
        bus=event_bus,
        clock_factory=system_clock,
        agent=AgentSlices.resolve({"user_delivery_mode": "naive"}, default_reader=defaults()),
        original_incarnation=first,
    )
    reply = TimelineItem(item_id="h0.1", kind="agent_chat", payload="Committed", user_facing=True)
    await capture_keyed_items(ctx, agent, [("first", reply)])
    await capture_keyed_items(ctx, agent, [("first", reply)])

    assert await settle_hosted_runtime(aops_pool, first, bus=event_bus)
    second = await admit_hosted_runtime(aops_pool, agent, "claim-test", boot, db=database)
    assert second is not None and second.write_lease is not None
    assert second.generation == first.generation and second.write_lease != first.write_lease
    await capture_keyed_items(ctx, agent, [("stale", reply)])
    await capture_keyed_items(
        replace(ctx, original_incarnation=second), agent, [("current", reply)]
    )

    assert db_conn.execute(
        "SELECT source_key FROM agent_publications WHERE agent_id=%s ORDER BY id", (agent,)
    ).fetchall() == [("first",), ("current",)]
    assert db_conn.execute(
        "SELECT action FROM notification_events WHERE agent_id=%s ORDER BY id", (agent,)
    ).fetchall() == [("alert",), ("replace",)]
