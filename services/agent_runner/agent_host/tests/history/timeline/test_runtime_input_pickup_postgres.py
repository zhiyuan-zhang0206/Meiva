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
from agent.runtime.external.harness_inbox import (
    delivery_recovery_rows,
    requeue_handed,
    reserve_head_batch,
)
from agent.runtime.external.submission import commit_handed, mark_input_group, repair_legacy_pickups
from base.agents.context import MeivaContext
from base.agents.inbox.rows import list_pending_inbounds
from base.agents.runtime_events import reader
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.fakes import system_clock
from base.db import create_agent
from base.events.live.bus import EventBus
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts

_MACHINE = "external-inbox-pickup"


def _pending_inputs(conn: psycopg.Connection, harness: Harness) -> tuple[int, set[int]]:
    agent = create_agent(conn)
    with conn.transaction():
        _ = conn.execute(
            "INSERT INTO agents_meta(id,status,machine,harness) VALUES (%s,'idling',%s,%s)",
            (agent, _MACHINE, harness.value),
        )
        _ = conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
            "VALUES (%s,0,%s,'birth')",
            (agent, harness.value),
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


def _assert_pickup(
    conn: psycopg.Connection, agent: int, first_id: int, other_id: int, head: int
) -> None:
    with conn.transaction():
        events = _sealed_events(conn, agent, head)
        assert [(entry.kind, entry.fact_ref, entry.turn_id) for entry in events] == [
            ("input_ack", first_id, None)
        ]
        assert events[0].has_inbox_input
        assert {row.id for row in list_pending_inbounds(conn, agent)} == {other_id}
        assert {
            row.id
            for row in list_pending_inbounds(
                conn, agent, pickup_shadow_ids=(first_id,), pickup_shadow_limit=128
            )
        } == {
            first_id,
            other_id,
        }


async def _mark(ctx: MeivaContext, agent: int, handed: Handed) -> int | None:
    return await mark_input_group(
        ctx, agent, handed.row_ids, handed.key, direct=True, attempts=handed.attempts
    )


@pytest.mark.parametrize("harness", [Harness.ANTIGRAVITY, Harness.CLAUDE_CODE, Harness.CODEX])
async def test_selected_external_pickup_precedes_provider_acceptance_and_survives_retry(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    tmp_path: Path,
    harness: Harness,
) -> None:
    agent, users = _pending_inputs(db_conn, harness)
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
            _ = _sealed_events(db_conn, agent, head)
        published.append(head)

    ctx = MeivaContext(
        ops_pool=aops_pool,
        original_incarnation=owner,
        harness=harness,
        seal_external_input_pickup=observer.seal_external_input_pickup,
        publish_external_input_pickup=publish,
    )
    rows = await reserve_head_batch(ctx, agent, direct=True)
    first, other = (Handed.from_claim(row) for row in rows if row.id in users)
    first_id, other_id = first.row_ids[0], other.row_ids[0]
    with db_conn.transaction():
        assert {row.id for row in list_pending_inbounds(db_conn, agent)} == users
    await _assert_atomic_pickup(ctx, observer, db_conn, agent, first, users)
    assert published == []
    _ = await _mark(ctx, agent, first)
    _assert_pickup(db_conn, agent, first_id, other_id, 1)

    await requeue_handed(ctx, agent, [first])
    _assert_pickup(db_conn, agent, first_id, other_id, 1)
    retry = [row for row in await reserve_head_batch(ctx, agent, direct=True) if row.id == first_id]
    current = Handed.from_claim(retry[0])
    _ = await _mark(ctx, agent, current)
    assert await commit_handed(ctx, agent, [current], direct=True) == {first_id}
    assert published == [1]
    _assert_pickup(db_conn, agent, first_id, other_id, 1)


async def _assert_atomic_pickup(
    ctx: MeivaContext,
    observer: ExternalDrafts,
    db_conn: psycopg.Connection,
    agent: int,
    selected: Handed,
    users: set[int],
) -> None:
    async def fail_after_writing(conn: psycopg.AsyncConnection, ids: Sequence[int]) -> int | None:
        _ = await observer.seal_external_input_pickup(conn, ids)
        raise ValueError("rollback before pickup commit")

    failing = replace(ctx, seal_external_input_pickup=fail_after_writing)
    with pytest.raises(ValueError, match="rollback before pickup commit"):
        _ = await _mark(failing, agent, selected)
    with db_conn.transaction():
        assert _sealed_events(db_conn, agent, 0) == []
        assert {row.id for row in list_pending_inbounds(db_conn, agent)} == users


@pytest.mark.parametrize("already_accepted", [False, True])
async def test_upgrade_repairs_authorized_claim_but_keeps_a_reservation_pending(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    tmp_path: Path,
    already_accepted: bool,
) -> None:
    harness = Harness.ANTIGRAVITY
    agent, users = _pending_inputs(db_conn, harness)
    owner = await admit_record_writer(aops_pool, agent, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner, harness=harness)
    rows = await reserve_head_batch(ctx, agent, direct=True)
    selected, reserved = (Handed.from_claim(row) for row in rows if row.id in users)
    _ = await _mark(ctx, agent, selected)
    if already_accepted:
        assert await commit_handed(ctx, agent, [selected], direct=True) == set(selected.row_ids)
    claimed, accepted = await delivery_recovery_rows(
        ctx, agent, include_deferred=True, direct=True, repair_pickups=True
    )
    assert bool(accepted) == already_accepted
    stored = [*accepted, *claimed]

    observer = ExternalDrafts(
        aops_pool,
        owner,
        UserDeliveryMode.NAIVE,
        lambda _payload: None,
        None,
        bus=event_bus,
        clock=system_clock(),
    )
    upgraded = replace(ctx, seal_external_input_pickup=observer.seal_external_input_pickup)
    await repair_legacy_pickups(upgraded, agent, stored)
    await repair_legacy_pickups(upgraded, agent, stored)
    _assert_pickup(db_conn, agent, selected.row_ids[0], reserved.row_ids[0], 1)
