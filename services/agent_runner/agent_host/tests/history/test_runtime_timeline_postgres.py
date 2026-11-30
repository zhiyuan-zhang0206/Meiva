from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime
from base.agents.history.runtime_locators import source_key
from base.agents.runtime_events.model import (
    EffectIntent,
    EffectKind,
    IndexedEvent,
    SealBatch,
    TimelineConflictError,
)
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
    db_conn.commit()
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
