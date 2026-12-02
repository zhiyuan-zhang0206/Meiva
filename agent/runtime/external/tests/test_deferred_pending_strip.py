# meiva:link agent/graph/docs/harness-foreground.md

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import replace

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from agent.ownership.tests.ownership_support import admit_owner, agent_row
from agent.runtime.external.harness_foreground import Handed
from agent.runtime.external.harness_inbox import (
    claimed_deliverable,
    requeue_handed,
)
from agent.runtime.external.tests.harness_support import (
    FakeEngine,
    in_a_turn,
    input_key,
    insert_row,
    row_status,
    run_turn,
    runtime,
    scalar,
)
from agent.runtime.external.tests.harness_support import hosted_resources as hosted_resources
from base.agents.context import MeivaContext
from base.agents.inbox.rows import list_pending_inbounds
from base.agents.messages.inbound import (
    EXTERNAL_DEFERRED,
    EXTERNAL_LATE_RECORD_CHECK,
    EXTERNAL_TIMELINE_PENDING,
)
from base.agents.model.birth_config import (
    EXTERNAL_PREPARATION_BIRTH_VERSION,
    EXTERNAL_PREPARATION_BIRTH_VERSION_KEY,
)
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.events.live.tests.live_capture import LiveEvents
from base.host.boundary.json_values import is_object_dict
from base.lm.harness import BridgeEvent, HarnessInput, InputLost, Reconciliation
from base.native_process.turn_identity import HostedTurnResources


def _seed_external_agent(db_conn: psycopg.Connection) -> int:
    agent_id = agent_row(db_conn)
    _ = db_conn.execute(
        "UPDATE agents_meta SET harness='antigravity', "
        "birth_config = COALESCE(birth_config, '{}'::jsonb) || %s "
        "WHERE id=%s",
        (
            Jsonb({EXTERNAL_PREPARATION_BIRTH_VERSION_KEY: EXTERNAL_PREPARATION_BIRTH_VERSION}),
            agent_id,
        ),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id, seq, harness, switched_by, started_at) "
        "VALUES (%s, 0, 'antigravity', 'birth', now())",
        (agent_id,),
    )
    db_conn.commit()
    return agent_id


async def _admitted_runtime(
    engine: FakeEngine,
    *,
    aops_pool: AsyncConnectionPool,
    hosted_resources: HostedTurnResources,
    agent_id: int,
    database_gate: ProcessDbGate,
    event_bus: EventBus,
    live_events: LiveEvents,
) -> MeivaContext:
    owner = await admit_owner(aops_pool, agent_id, database_gate)
    return replace(
        runtime(
            engine,
            ops_pool=aops_pool,
            hosted_resources=hosted_resources,
            agent_id=agent_id,
            database_gate=database_gate,
            event_bus=event_bus,
            publisher=live_events.publisher,
        ),
        original_incarnation=owner,
    )


def _payload(db_conn: psycopg.Connection, inbound_id: int) -> dict[str, object]:
    db_conn.commit()
    row = db_conn.execute(
        "SELECT payload FROM inbound_messages WHERE id=%s", (inbound_id,)
    ).fetchone()
    value = scalar(row)
    assert is_object_dict(value)
    return value


async def _committed_ids(live_events: LiveEvents) -> list[int]:
    ids: list[int] = []
    for event in await live_events.object_events():
        if event.get("role") == "inbound_committed":
            inbound_id = event.get("inbound_id")
            if isinstance(inbound_id, int) and not isinstance(inbound_id, bool):
                ids.append(inbound_id)
    return ids


async def test_direct_unknown_reconciliation_clears_pending_strip_and_notifies_ui_once(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    hosted_resources: HostedTurnResources,
    database_gate: ProcessDbGate,
    event_bus: EventBus,
    live_events: LiveEvents,
) -> None:
    agent_id = _seed_external_agent(db_conn)
    deferred_row = insert_row(db_conn, agent_id, "chat", "user", "status update")
    key = input_key(deferred_row)
    _ = db_conn.execute(
        "UPDATE inbound_messages SET status='claimed', claimed_at=now(), "
        "payload=jsonb_build_object('harness_input_key', %s::text) WHERE id=%s",
        (key, deferred_row),
    )
    db_conn.commit()
    assert [row.id for row in list_pending_inbounds(db_conn, agent_id)] == [deferred_row]

    engine = FakeEngine()
    engine.records = {key: Reconciliation.UNKNOWN}
    rt = await _admitted_runtime(
        engine,
        aops_pool=aops_pool,
        hosted_resources=hosted_resources,
        agent_id=agent_id,
        database_gate=database_gate,
        event_bus=event_bus,
        live_events=live_events,
    )
    async with asyncio.timeout(20):
        _ = await run_turn(rt, agent_id, direct=True)

    assert row_status(db_conn, deferred_row) == "claimed"
    assert _payload(db_conn, deferred_row).get(EXTERNAL_DEFERRED) is True
    assert list_pending_inbounds(db_conn, agent_id) == []
    assert await _committed_ids(live_events) == [deferred_row]

    followup = insert_row(db_conn, agent_id, "chat", "user", "next question")
    assert [row.id for row in list_pending_inbounds(db_conn, agent_id)] == [followup]

    engine2 = FakeEngine()
    engine2.records = {key: Reconciliation.UNKNOWN}
    rt2 = await _admitted_runtime(
        engine2,
        aops_pool=aops_pool,
        hosted_resources=hosted_resources,
        agent_id=agent_id,
        database_gate=database_gate,
        event_bus=event_bus,
        live_events=live_events,
    )
    async with asyncio.timeout(20):
        _ = await run_turn(rt2, agent_id, direct=True)

    assert row_status(db_conn, followup) == "done"
    assert row_status(db_conn, deferred_row) == "claimed"
    assert list_pending_inbounds(db_conn, agent_id) == []
    assert deferred_row not in await _committed_ids(live_events)


async def test_direct_deferred_row_settles_to_done_on_late_record_in_context(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    hosted_resources: HostedTurnResources,
    database_gate: ProcessDbGate,
    event_bus: EventBus,
    live_events: LiveEvents,
) -> None:
    agent_id = _seed_external_agent(db_conn)
    row = insert_row(db_conn, agent_id, "chat", "user", "reconcile later")
    key = input_key(row)
    _ = db_conn.execute(
        "UPDATE inbound_messages SET status='claimed', claimed_at=now(), payload=%s WHERE id=%s",
        (
            Jsonb(
                {
                    "harness_input_key": key,
                    EXTERNAL_DEFERRED: True,
                    EXTERNAL_LATE_RECORD_CHECK: {"attempt": key},
                }
            ),
            row,
        ),
    )
    db_conn.commit()
    assert list_pending_inbounds(db_conn, agent_id) == []

    engine = FakeEngine()
    engine.record_inputs = {key: "reconcile later"}
    engine.records = {key: Reconciliation.IN_CONTEXT}
    rt = await _admitted_runtime(
        engine,
        aops_pool=aops_pool,
        hosted_resources=hosted_resources,
        agent_id=agent_id,
        database_gate=database_gate,
        event_bus=event_bus,
        live_events=live_events,
    )
    assert [
        item.id
        for item in await claimed_deliverable(rt, agent_id, include_deferred=False, direct=True)
    ] == [row]

    async with asyncio.timeout(20):
        _ = await run_turn(rt, agent_id, direct=True)

    assert row_status(db_conn, row) == "done"
    payload = _payload(db_conn, row)
    assert EXTERNAL_DEFERRED not in payload
    assert EXTERNAL_LATE_RECORD_CHECK not in payload
    assert list_pending_inbounds(db_conn, agent_id) == []


async def test_direct_input_lost_defers_clears_pending_strip_and_notifies_ui(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    hosted_resources: HostedTurnResources,
    database_gate: ProcessDbGate,
    event_bus: EventBus,
    live_events: LiveEvents,
) -> None:
    agent_id = _seed_external_agent(db_conn)
    row = insert_row(db_conn, agent_id, "chat", "user", "lost after handover")
    assert [item.id for item in list_pending_inbounds(db_conn, agent_id)] == [row]

    def lose(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
        return [InputLost(inputs[0].key, 1)]

    engine = FakeEngine(script=lose)
    rt = await _admitted_runtime(
        engine,
        aops_pool=aops_pool,
        hosted_resources=hosted_resources,
        agent_id=agent_id,
        database_gate=database_gate,
        event_bus=event_bus,
        live_events=live_events,
    )
    async with asyncio.timeout(20):
        _ = await run_turn(rt, agent_id, direct=True)

    assert row_status(db_conn, row) == "claimed"
    assert _payload(db_conn, row).get(EXTERNAL_DEFERRED) is True
    assert list_pending_inbounds(db_conn, agent_id) == []
    assert await _committed_ids(live_events) == [row]


async def test_requeue_handed_clears_deferred_and_late_check_flags(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    hosted_resources: HostedTurnResources,
    database_gate: ProcessDbGate,
    event_bus: EventBus,
    live_events: LiveEvents,
) -> None:
    agent_id = _seed_external_agent(db_conn)
    row = insert_row(db_conn, agent_id, "chat", "user", "retry me")
    key = input_key(row)
    _ = db_conn.execute(
        "UPDATE inbound_messages SET status='claimed', claimed_at=now(), payload=%s WHERE id=%s",
        (
            Jsonb(
                {
                    "harness_input_key": key,
                    EXTERNAL_DEFERRED: True,
                    EXTERNAL_LATE_RECORD_CHECK: {"attempt": key},
                }
            ),
            row,
        ),
    )
    db_conn.commit()
    assert list_pending_inbounds(db_conn, agent_id) == []

    rt = await _admitted_runtime(
        FakeEngine(),
        aops_pool=aops_pool,
        hosted_resources=hosted_resources,
        agent_id=agent_id,
        database_gate=database_gate,
        event_bus=event_bus,
        live_events=live_events,
    )
    await requeue_handed(rt, agent_id, [Handed(key, row)])

    assert row_status(db_conn, row) == "pending"
    payload = _payload(db_conn, row)
    assert EXTERNAL_DEFERRED not in payload
    assert EXTERNAL_LATE_RECORD_CHECK not in payload
    assert [item.id for item in list_pending_inbounds(db_conn, agent_id)] == [row]


async def test_timeline_v2_external_chat_marks_timeline_pending_and_stays_in_pending_strip(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    hosted_resources: HostedTurnResources,
    database_gate: ProcessDbGate,
    event_bus: EventBus,
    live_events: LiveEvents,
) -> None:
    from base.agents.messages.kwargs import NoteTag
    from base.deploy.schema.forward_markers import RUNTIME_TIMELINE_INDEX

    agent_id = _seed_external_agent(db_conn)
    _ = db_conn.execute(
        "INSERT INTO schema_migrations (name) VALUES (%s) ON CONFLICT DO NOTHING",
        (RUNTIME_TIMELINE_INDEX,),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_runtime_streams (agent_id, epoch, context_id, active) "
        "VALUES (%s, 0, gen_random_uuid(), TRUE)",
        (agent_id,),
    )
    db_conn.commit()

    chat_row = insert_row(db_conn, agent_id, "chat", "user", "hello timeline v2")
    note_row = insert_row(
        db_conn,
        agent_id,
        "system_note",
        "system",
        "fyi",
        payload=f'{{"note_tag": "{NoteTag.LIFECYCLE_RESTART.value}"}}',
    )
    assert [item.id for item in list_pending_inbounds(db_conn, agent_id)] == [chat_row]

    def accept(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
        return in_a_turn([item.key for item in inputs], "done")

    rt = await _admitted_runtime(
        FakeEngine(script=accept),
        aops_pool=aops_pool,
        hosted_resources=hosted_resources,
        agent_id=agent_id,
        database_gate=database_gate,
        event_bus=event_bus,
        live_events=live_events,
    )
    async with asyncio.timeout(20):
        _ = await run_turn(rt, agent_id, direct=True)

    assert row_status(db_conn, chat_row) == "done"
    assert row_status(db_conn, note_row) == "done"
    assert _payload(db_conn, chat_row).get(EXTERNAL_TIMELINE_PENDING) is True
    assert EXTERNAL_TIMELINE_PENDING not in _payload(db_conn, note_row)
    assert [item.id for item in list_pending_inbounds(db_conn, agent_id)] == [chat_row]


async def test_v1_external_chat_and_closed_epoch_do_not_linger_in_pending_strip(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    hosted_resources: HostedTurnResources,
    database_gate: ProcessDbGate,
    event_bus: EventBus,
    live_events: LiveEvents,
) -> None:
    agent_id = _seed_external_agent(db_conn)
    chat_row = insert_row(db_conn, agent_id, "chat", "user", "v1 chat")

    def accept(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
        return in_a_turn([item.key for item in inputs], "done")

    rt = await _admitted_runtime(
        FakeEngine(script=accept),
        aops_pool=aops_pool,
        hosted_resources=hosted_resources,
        agent_id=agent_id,
        database_gate=database_gate,
        event_bus=event_bus,
        live_events=live_events,
    )
    async with asyncio.timeout(20):
        _ = await run_turn(rt, agent_id, direct=True)

    assert row_status(db_conn, chat_row) == "done"
    assert EXTERNAL_TIMELINE_PENDING not in _payload(db_conn, chat_row)
    assert list_pending_inbounds(db_conn, agent_id) == []

    stale_row = insert_row(db_conn, agent_id, "chat", "user", "stale epoch row")
    _ = db_conn.execute(
        "UPDATE inbound_messages SET status='done', payload=%s WHERE id=%s",
        (Jsonb({EXTERNAL_TIMELINE_PENDING: True, "external_attempt_epoch": 0}), stale_row),
    )
    db_conn.commit()
    assert [item.id for item in list_pending_inbounds(db_conn, agent_id)] == [stale_row]

    _ = db_conn.execute(
        "UPDATE agent_harness_epochs SET ended_at=now() WHERE agent_id=%s AND seq=0",
        (agent_id,),
    )
    db_conn.commit()
    assert list_pending_inbounds(db_conn, agent_id) == []


async def test_commit_handed_strips_external_timeline_pending_when_already_sealed_mid_turn(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    hosted_resources: HostedTurnResources,
    database_gate: ProcessDbGate,
    event_bus: EventBus,
    live_events: LiveEvents,
) -> None:
    from base.deploy.schema.forward_markers import RUNTIME_TIMELINE_INDEX

    agent_id = _seed_external_agent(db_conn)
    _ = db_conn.execute(
        "INSERT INTO schema_migrations (name) VALUES (%s) ON CONFLICT DO NOTHING",
        (RUNTIME_TIMELINE_INDEX,),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_runtime_streams (agent_id, epoch, context_id, active) "
        "VALUES (%s, 0, gen_random_uuid(), TRUE)",
        (agent_id,),
    )
    chat_row = insert_row(
        db_conn,
        agent_id,
        "chat",
        "user",
        "sealed mid-turn before ack 2",
        payload=f'{{"{EXTERNAL_TIMELINE_PENDING}": false}}',
    )
    db_conn.commit()

    def accept(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
        return in_a_turn([item.key for item in inputs], "done")

    rt = await _admitted_runtime(
        FakeEngine(script=accept),
        aops_pool=aops_pool,
        hosted_resources=hosted_resources,
        agent_id=agent_id,
        database_gate=database_gate,
        event_bus=event_bus,
        live_events=live_events,
    )
    async with asyncio.timeout(20):
        _ = await run_turn(rt, agent_id, direct=True)

    assert row_status(db_conn, chat_row) == "done"
    assert EXTERNAL_TIMELINE_PENDING not in _payload(db_conn, chat_row)
    assert list_pending_inbounds(db_conn, agent_id) == []
