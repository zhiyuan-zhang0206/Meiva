from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_record_writer
from agent.runtime.external.harness_foreground import Handed
from agent.runtime.external.harness_inbox import reserve_head_batch
from agent.runtime.external.submission import commit_handed, mark_input_group
from base.agents.context import MeivaContext
from base.agents.inbox.rows import list_pending_inbounds
from base.agents.runtime_events import reader
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.fakes import system_clock
from base.db import create_agent
from base.events.live.bus import EventBus
from base.lm.harness import TurnOrigin, TurnStarted
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts

_MACHINE = "agy-inbox-ack"


def _pending_inputs(conn: psycopg.Connection) -> tuple[int, set[int]]:
    agent = create_agent(conn)
    with conn.transaction():
        _ = conn.execute(
            "INSERT INTO agents_meta(id,status,machine,harness) VALUES (%s,'idling',%s,'antigravity')",
            (agent, _MACHINE),
        )
        _ = conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
            "VALUES (%s,0,'antigravity','birth')",
            (agent,),
        )
        _ = conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) VALUES (%s,0,%s,true)",
            (agent, uuid4()),
        )
        inserted = conn.execute(
            "INSERT INTO inbound_messages (agent_id,content,kind,source) "
            "VALUES (%s,'same text','chat','user'),(%s,'same text','chat','user') RETURNING id",
            (agent, agent),
        ).fetchall()
    conn.commit()
    return agent, {row[0] for row in inserted if isinstance(row[0], int)}


def _sealed_events(conn: psycopg.Connection, agent: int, head: int) -> list[reader.EventRow]:
    stream = reader.active_stream(conn, agent)
    assert stream is not None and stream.last_seq == head
    return reader.page(conn, agent, stream, first=1, last=head) if head else []


def _assert_live_ack(
    conn: psycopg.Connection, agent: int, acknowledged: int, users: set[int]
) -> None:
    with conn.transaction():
        events = _sealed_events(conn, agent, 2)
        assert [event.kind for event in events] == ["turn_opened", "input_ack"]
        opening, ack = events
        assert opening.turn_id == ack.turn_id
        assert ack.has_inbox_input and ack.fact_ref == acknowledged
        assert {row.id for row in list_pending_inbounds(conn, agent) if row.id in users} == (
            users - {acknowledged}
        )


def _assert_recovery_ack(
    conn: psycopg.Connection, agent: int, inbound: int, users: set[int]
) -> None:
    with conn.transaction():
        recovered = _sealed_events(conn, agent, 3)[-1]
        assert recovered.kind == "input_ack" and recovered.fact_ref == inbound
        assert recovered.has_inbox_input and recovered.turn_id is None
        assert not any(row.id in users for row in list_pending_inbounds(conn, agent))


async def test_antigravity_ack_and_pending_commit_atomically_before_the_live_open(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    agent, user_ids = _pending_inputs(db_conn)
    session = str(uuid4())
    owner = await admit_record_writer(aops_pool, agent, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None
    observer = ExternalDrafts(
        aops_pool,
        owner,
        UserDeliveryMode.NAIVE,
        lambda _payload: None,
        None,
        bus=event_bus,
        clock=system_clock(),
    )
    published: list[int] = []

    async def publish(head: int) -> None:
        with db_conn.transaction():
            stream = reader.active_stream(db_conn, agent)
            assert stream is not None and stream.last_seq == head
        published.append(head)

    async def fail_after_writing(
        conn: psycopg.AsyncConnection,
        session_id: str | None,
        started: TurnStarted | None,
        ids: Sequence[int],
    ) -> int | None:
        _ = await observer.seal_external_input_ack(conn, session_id, started, ids)
        raise ValueError("rollback before acceptance commit")

    ctx = MeivaContext(
        ops_pool=aops_pool,
        original_incarnation=owner,
        harness=Harness.ANTIGRAVITY,
        publish_external_input_ack=publish,
    )
    claims = await reserve_head_batch(ctx, agent, direct=True)
    untouched, successful = (Handed.from_claim(row) for row in claims if row.id in user_ids)
    input_id = successful.inbound_id
    assert input_id is not None
    _ = await mark_input_group(
        ctx, agent, [input_id], successful.key, direct=True, attempts=successful.attempts
    )
    started = TurnStarted("agy-prompt-1", TurnOrigin.INPUT, (successful.key,), 1)
    failing = replace(ctx, seal_external_input_ack=fail_after_writing)
    with pytest.raises(ValueError, match="rollback before acceptance commit"):
        _ = await commit_handed(
            failing, agent, [successful], direct=True, input_ack=(session, started)
        )

    with db_conn.transaction():
        assert _sealed_events(db_conn, agent, 0) == []
        assert {row.id for row in list_pending_inbounds(db_conn, agent) if row.id in user_ids} == {
            untouched.inbound_id,
            input_id,
        }

    assert published == []
    ctx = replace(ctx, seal_external_input_ack=observer.seal_external_input_ack)
    for _ in range(2):
        assert await commit_handed(
            ctx, agent, [successful], direct=True, input_ack=(session, started)
        ) == {input_id}
    _assert_live_ack(db_conn, agent, input_id, user_ids)
    untouched_id = untouched.inbound_id
    assert untouched_id is not None
    _ = await mark_input_group(
        ctx, agent, [untouched_id], untouched.key, direct=True, attempts=untouched.attempts
    )
    assert await commit_handed(ctx, agent, [untouched], direct=True) == {untouched_id}
    _assert_recovery_ack(db_conn, agent, untouched_id, user_ids)
    assert published == [2, 3]
