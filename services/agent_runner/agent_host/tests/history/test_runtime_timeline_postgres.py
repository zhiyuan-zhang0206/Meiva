from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from base.agents.history.runtime_locators import source_key
from base.agents.runtime_events.model import (
    EffectIntent,
    EffectKind,
    IndexedEvent,
    SealBatch,
    TimelineConflictError,
)
from base.agents.runtime_events.reader import active_stream, page
from base.agents.runtime_events.store import acknowledge
from base.api_contracts.runtime_event import RuntimeEventKind, RuntimeProvenance
from base.db import Database, create_agent
from base.db.transaction import async_write_transaction
from base.native_process.runtime_incarnation import StaleIncarnationError
from services.agent_runner.agent_host.runtime_timeline import NativeTimelineSeal


async def test_atomic_seal_retry_rejects_stale_lease_and_acks_stop_at_hole(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    agent = create_agent(db_conn)
    context = uuid4()
    machine = "runtime-timeline-tests"
    db_conn.execute(
        "INSERT INTO agents_meta(id,status,machine) VALUES (%s,'idling',%s)", (agent, machine)
    )
    db_conn.execute(
        "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) VALUES (%s,0,'meiva','birth')",
        (agent,),
    )
    db_conn.execute(
        "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) VALUES (%s,0,%s,true)",
        (agent, context),
    )
    _ = insert(db_conn, agent)
    owner = await admit_hosted_runtime(aops_pool, agent, machine, uuid4(), db=database)
    assert owner is not None
    older = owner
    seal = NativeTimelineSeal(aops_pool)
    first = IndexedEvent(
        epoch=0,
        context_id=context,
        kind=RuntimeEventKind.PHASE_CHANGED,
        source_key=source_key(agent, "source", "first", "phase"),
        semantic_digest="00" * 32,
        provenance=RuntimeProvenance.HOST,
        visible=True,
        fact_code=2,
    )
    batch = SealBatch(
        epoch=0,
        context_id=context,
        events=(first,),
        effects=tuple(
            EffectIntent(
                kind=EffectKind.USAGE,
                business_key=f"call-{n}",
                receipt_ref=uuid4(),
                receipt_digest="00" * 32,
            )
            for n in range(2)
        ),
    )
    assert await seal(owner, batch) == 1
    assert await seal(owner, batch) == 1
    new = first.model_copy(update={"source_key": source_key(agent, "source", "new", "phase")})
    collision = first.model_copy(update={"semantic_digest": "11" * 32})
    with pytest.raises(TimelineConflictError):
        await seal(owner, SealBatch(epoch=0, context_id=context, events=(new, collision)))
    assert db_conn.execute(
        "SELECT count(*) FROM agent_runtime_events WHERE agent_id=%s", (agent,)
    ).fetchone() == (1,)
    with db_conn.transaction():
        db_conn.execute("UPDATE agents_meta SET write_lease_id=%s WHERE id=%s", (uuid4(), agent))
    db_conn.commit()
    with pytest.raises(StaleIncarnationError):
        await seal(older, batch)
    async with async_write_transaction(aops_pool) as conn:
        assert await acknowledge(conn, agent, EffectKind.USAGE, 2, bytes(32)) == 0
        assert await acknowledge(conn, agent, EffectKind.USAGE, 1, bytes(32)) == 2
    assert db_conn.execute(
        "SELECT last_seq FROM agent_runtime_streams WHERE agent_id=%s", (agent,)
    ).fetchone() == (1,)


async def test_native_saver_reopens_the_same_public_stream(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.base import ChannelVersions, empty_checkpoint

    from agent.runtime.native.seal import NATIVE_TIMELINE_TURN
    from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
    from base.api_contracts.user_delivery import UserDeliveryMode
    from services.agent_runner.agent_host.daemon import build_checkpointer
    from services.agent_runner.agent_host.timeline.native import NativeTimelineWriter

    agent = create_agent(db_conn)
    machine = "runtime-timeline-reopen"
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agents_meta(id,status,machine) VALUES (%s,'idling',%s)", (agent, machine)
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
            "VALUES (%s,0,'meiva','birth')",
            (agent,),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) "
            "VALUES (%s,0,%s,true)",
            (agent, uuid4()),
        )
    _ = insert(db_conn, agent)
    host = uuid4()
    owner = await admit_hosted_runtime(aops_pool, agent, machine, host, db=database)
    assert owner is not None
    hints: list[int] = []

    async def committed(agent_id: int, head: int) -> None:
        assert agent_id == agent
        with database.connect() as conn:
            assert conn.execute(
                "SELECT last_seq FROM agent_runtime_streams WHERE agent_id=%s", (agent,)
            ).fetchone() == (head,)
        hints.append(head)

    parent = {"thread_id": str(agent), "checkpoint_ns": ""}
    messages: list[AIMessage] = []
    for revision in range(1, 4):
        writer = await build_checkpointer(
            aops_pool,
            checkpoint_interval=1,
            expected_owner=host,
            stage_timeline=NativeTimelineWriter(UserDeliveryMode.SDK),
            publish_timeline=committed,
        )
        messages.append(AIMessage(id=f"reply-{revision}", content=f"canary-body-{revision}"))
        checkpoint = empty_checkpoint()
        versions: ChannelVersions = {"messages": str(revision)}
        checkpoint["channel_values"]["messages"] = list(messages)
        checkpoint["channel_versions"].update(versions)
        saved = await writer.aput(
            bind_checkpoint_incarnation(
                {"configurable": {**parent, NATIVE_TIMELINE_TURN: revision}},
                owner,
            ),
            checkpoint,
            {"source": "loop", "step": revision},
            versions,
        )
        parent["checkpoint_id"] = str(saved.get("configurable", {})["checkpoint_id"])
    assert hints == [2, 4, 6]
    rows = db_conn.execute(
        "SELECT seq,kind,checkpoint_id FROM agent_runtime_events WHERE agent_id=%s ORDER BY seq",
        (agent,),
    ).fetchall()
    assert [row[0] for row in rows] == [1, 2, 3, 4, 5, 6]
    assert [row[1] for row in rows] == ["turn_opened", "reply"] * 3
    assert all("canary" not in repr(row) for row in rows)

    before = active_stream(db_conn, agent)
    assert before is not None
    checkpoint = empty_checkpoint()
    versions = {"messages": "4"}
    checkpoint["channel_values"]["messages"] = [messages[0], messages[2]]
    checkpoint["channel_versions"].update(versions)
    writer = await build_checkpointer(
        aops_pool,
        checkpoint_interval=1,
        expected_owner=host,
        stage_timeline=NativeTimelineWriter(UserDeliveryMode.SDK),
        publish_timeline=committed,
    )
    _ = await writer.aput(
        bind_checkpoint_incarnation({"configurable": {**parent, NATIVE_TIMELINE_TURN: 4}}, owner),
        checkpoint,
        {"source": "loop", "step": 4},
        versions,
    )
    after = active_stream(db_conn, agent)
    assert after is not None and after.context_id != before.context_id
    active_replies = [
        item.seq
        for item in page(db_conn, agent, after, first=1, last=after.last_seq)
        if item.kind == "reply"
    ]
    assert active_replies == [2, 6]
