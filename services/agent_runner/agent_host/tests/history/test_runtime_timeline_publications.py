import asyncio
from contextlib import suppress
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from base.agents.runtime_events.model import publication_receipt_digest
from base.agents.runtime_events.reader import reference_delivery_active
from base.agents.runtime_events.store import PendingEffect
from base.agents.to_user.delivery.reference import record_reference
from base.agents.to_user.delivery.store import record_publication
from base.api_contracts.user_delivery import PublishMessage, UserDeliveryMode
from base.clock.tests.fakes import system_clock
from base.db import Database
from base.db.tests.identity_rows import create_agent
from base.deploy.schema.forward_markers import RUNTIME_PUBLICATION_REFERENCE, RUNTIME_TIMELINE_INDEX
from base.events.live.bus import EventBus
from services.agent_runner.agent_host.timeline.runtime_timeline_effects import (
    publication_settler,
    reconcile_publication_page,
    run_publication_worker,
)


@pytest.mark.parametrize(
    "missing",
    [
        (),
        (RUNTIME_PUBLICATION_REFERENCE,),
        (RUNTIME_TIMELINE_INDEX,),
        (RUNTIME_PUBLICATION_REFERENCE, RUNTIME_TIMELINE_INDEX),
    ],
)
def test_reference_delivery_without_an_active_stream(
    db_conn: psycopg.Connection, missing: tuple[str, ...]
) -> None:
    with db_conn.transaction(force_rollback=True):
        if missing:
            removed = db_conn.execute(
                "DELETE FROM schema_migrations WHERE name = ANY(%s)", (list(missing),)
            )
            assert removed.rowcount == len(missing)
            _ = db_conn.execute(
                "ALTER TABLE agent_runtime_streams RENAME TO test_unavailable_runtime_streams"
            )
        assert not reference_delivery_active(db_conn, 0)


@pytest.mark.parametrize("existing", ["none", "legacy", "matching_reference"])
async def test_reference_worker(
    database: Database, db_conn: psycopg.Connection, event_bus: EventBus, existing: str
) -> None:
    agent = create_agent(db_conn)
    machine = "timeline-publication-worker"
    _ = db_conn.execute(
        "INSERT INTO agents_meta(id,status,machine) VALUES (%s,'idling',%s)",
        (agent, machine),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
        "VALUES (%s,0,'meiva','birth') ON CONFLICT DO NOTHING",
        (agent,),
    )
    context = uuid4()
    _ = db_conn.execute(
        "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active,last_seq) "
        "VALUES (%s,0,%s,true,2)",
        (agent, context),
    )
    assert reference_delivery_active(db_conn, agent)
    _ = db_conn.execute(
        "INSERT INTO agent_runtime_effect_cursors(agent_id,kind,last_no) VALUES (%s,'publication',2)",
        (agent,),
    )
    clock = system_clock()
    original_id = None
    if existing == "legacy":
        original, _ = record_publication(
            db_conn,
            agent,
            "auto-1",
            PublishMessage(content="Legacy snapshot", suggestions=[]),
            mode=UserDeliveryMode.NAIVE,
            created_at=clock.now(),
        )
        original_id = original.id
    for seq in [1, 2]:
        key, business_key = bytes([seq]) * 32, f"auto-{seq}"
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,"
            "semantic_digest,provenance,visible,quote_eligible,started_at,ended_at,checkpoint_id,"
            "start_pos,end_pos,block_pos,anchor_digest) "
            "VALUES (%s,%s,0,%s,'reply',%s,%s,'native',true,true,"
            "'2026-12-04T05:00:00.000Z','2026-12-04T05:00:00.000Z','receipt-key',0,1,0,%s)",
            (agent, seq, context, key, bytes(32), bytes(32)),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_effects "
            "(agent_id,kind,business_key,effect_no,receipt_digest,source_key,delivery_mode,state) "
            "VALUES (%s,'publication',%s,%s,%s,%s,'naive','pending')",
            (agent, business_key, seq, publication_receipt_digest(business_key, key, "naive"), key),
        )
    if existing == "matching_reference":
        original_ref = record_reference(
            db_conn,
            agent,
            "auto-1",
            bytes([1]) * 32,
            mode=UserDeliveryMode.NAIVE,
            created_at=clock.now(),
        )
        original_id = original_ref.id
    db_conn.commit()
    worker = asyncio.create_task(
        run_publication_worker(database, clock, event_bus, machine, interval=0.2, budget=1),
    )
    try:
        for _ in range(25):
            await asyncio.sleep(0.1)
            if db_conn.execute(
                "SELECT state FROM agent_runtime_effects WHERE agent_id=%s AND effect_no=2",
                (agent,),
            ).fetchone() == ("acked",):
                break
        _assert_publications(db_conn, agent, existing, original_id)
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker


def _assert_publications(
    db_conn: psycopg.Connection, agent: int, existing: str, original_id: int | None
) -> None:
    assert db_conn.execute(
        "SELECT content, runtime_source_key FROM agent_publications "
        "WHERE agent_id=%s AND source_key='auto-2'",
        (agent,),
    ).fetchone() == (None, bytes([2]) * 32)
    legacy = existing == "legacy"
    assert db_conn.execute(
        "SELECT state FROM agent_runtime_effects WHERE agent_id=%s ORDER BY effect_no",
        (agent,),
    ).fetchall() == [("missing_evidence" if legacy else "acked",), ("acked",)]
    assert db_conn.execute(
        "SELECT contiguous_acked FROM agent_runtime_effect_cursors "
        "WHERE agent_id=%s AND kind='publication'",
        (agent,),
    ).fetchone() == (0 if legacy else 2,)
    first = db_conn.execute(
        "SELECT id,content,runtime_source_key FROM agent_publications "
        "WHERE agent_id=%s AND source_key='auto-1'",
        (agent,),
    ).fetchone()
    assert first is not None
    if original_id is not None:
        assert first[0] == original_id
    assert first[1:] == (("Legacy snapshot", None) if legacy else (None, bytes([1]) * 32))
    notices = db_conn.execute(
        "SELECT body FROM notification_events WHERE agent_id=%s",
        (agent,),
    ).fetchall()
    if legacy:
        assert notices.count(("A reply is ready to read.",)) == 1
    else:
        assert notices == [("A reply is ready to read.",)] * 2


def _seed_publications(
    db_conn: psycopg.Connection, machine: str, count: int, *, poison: int | None = None
) -> int:
    agent = create_agent(db_conn)
    _ = db_conn.execute(
        "INSERT INTO agents_meta(id,status,machine) VALUES (%s,'idling',%s)", (agent, machine)
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
        "VALUES (%s,0,'meiva','birth') ON CONFLICT DO NOTHING",
        (agent,),
    )
    context = uuid4()
    _ = db_conn.execute(
        "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active,last_seq) "
        "VALUES (%s,0,%s,true,%s)",
        (agent, context, count),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_runtime_effect_cursors(agent_id,kind,last_no) "
        "VALUES (%s,'publication',%s)",
        (agent, count),
    )
    for seq in range(1, count + 1):
        key, business_key = bytes([seq]) * 32, f"auto-{seq}"
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,"
            "semantic_digest,provenance,visible,quote_eligible,started_at,ended_at,checkpoint_id,"
            "start_pos,end_pos,block_pos,anchor_digest) "
            "VALUES (%s,%s,0,%s,'reply',%s,%s,'native',true,true,"
            "'2026-12-04T05:00:00.000Z','2026-12-04T05:00:00.000Z','receipt-key',0,1,0,%s)",
            (agent, seq, context, key, bytes(32), bytes(32)),
        )
        digest = (
            bytes(32) if seq == poison else publication_receipt_digest(business_key, key, "naive")
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_effects "
            "(agent_id,kind,business_key,effect_no,receipt_digest,source_key,delivery_mode,state) "
            "VALUES (%s,'publication',%s,%s,%s,%s,'naive','pending')",
            (agent, business_key, seq, digest, key),
        )
    return agent


async def test_a_poison_publication_stops_only_its_own_agent(
    database: Database,
    db_conn: psycopg.Connection,
    event_bus: EventBus,
    caplog: pytest.LogCaptureFixture,
) -> None:
    machine = "timeline-publication-poison"
    poisoned = _seed_publications(db_conn, machine, 3, poison=2)
    healthy = _seed_publications(db_conn, machine, 1)
    db_conn.commit()
    settled: list[tuple[int, int]] = []

    with database.pool(min_size=0, max_size=1, timeout=2) as publish_pool:
        settle = publication_settler(publish_pool, system_clock(), event_bus)

        async def counted(agent_id: int, effect: PendingEffect) -> bytes | None:
            settled.append((agent_id, effect.effect_no))
            return await settle(agent_id, effect)

        async with database.async_pool(
            AsyncConnectionPool, min_size=0, max_size=1, timeout=2
        ) as pool:
            for _ in range(3):
                assert await reconcile_publication_page(pool, machine, 0, 10, counted) == 0

    assert settled == [(poisoned, 1), (poisoned, 2), (healthy, 1), (poisoned, 2), (poisoned, 2)]
    assert db_conn.execute(
        "SELECT agent_id,effect_no,state FROM agent_runtime_effects "
        "WHERE agent_id = ANY(%s) ORDER BY agent_id,effect_no",
        ([poisoned, healthy],),
    ).fetchall() == [
        (poisoned, 1, "acked"),
        (poisoned, 2, "pending"),
        (poisoned, 3, "pending"),
        (healthy, 1, "acked"),
    ]
    skipped = [r.getMessage() for r in caplog.records if "skipped this pass" in r.getMessage()]
    assert len(skipped) == 3
    assert all(
        m.startswith(
            f"[timeline-publications] agent {poisoned} skipped this pass: TimelineConflictError"
        )
        for m in skipped
    )
