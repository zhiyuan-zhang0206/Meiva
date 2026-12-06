from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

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
from base.agents.history.runtime_locators import source_key
from base.agents.inbox.rows import list_pending_inbounds
from base.agents.incarnation.write_lease import lock_runtime_writer
from base.agents.runtime_events import reader
from base.agents.runtime_events.model import IndexedEvent
from base.agents.runtime_events.timing import reply_text_digest
from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import RuntimeEventKind, RuntimeProvenance, format_utc_ms
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.fakes import clock_over, system_clock
from base.clock.tests.manual_timers import ManualTimers
from base.db.tests.identity_rows import create_agent
from base.events.live.bus import EventBus
from base.events.live.projection import TimelineDraft
from base.lm.harness import (
    AssistantText,
    InputInContext,
    ReasoningDelta,
    TextBlockCompleted,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnOrigin,
    TurnStarted,
)
from services.agent_runner.agent_host.runtime_timeline import (
    append_batches,
    external_input_turn_id,
    external_timeline_origin,
    timeline_id,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import ZERO_CUT
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    BindingSpec,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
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
    with db_conn.transaction():
        timed = _sealed_events(db_conn, agent, 1)[0]
        assert timed.started_at is not None and timed.started_at == timed.ended_at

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
    async def fail_after_writing(
        conn: psycopg.AsyncConnection, ids: Sequence[int], mode: Literal["live", "recovery"]
    ) -> int | None:
        _ = await observer.seal_external_input_pickup(conn, ids, mode)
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
    with db_conn.transaction():
        recovered = _sealed_events(db_conn, agent, 1)[0]
        assert (recovered.started_at, recovered.ended_at) == (None, None)


async def test_steer_acceptance_starts_future_work_without_retiming_open_blocks(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path
) -> None:
    agent, _ = _pending_inputs(db_conn, Harness.CLAUDE_CODE)
    owner = await admit_record_writer(aops_pool, agent, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None
    timers = ManualTimers()
    published: list[str] = []
    observer = ExternalDrafts(
        aops_pool,
        owner,
        UserDeliveryMode.NAIVE,
        published.append,
        None,
        clock=clock_over(timers),
        durable_input_pickups=True,
    )
    ctx = MeivaContext(
        ops_pool=aops_pool,
        original_incarnation=owner,
        harness=Harness.CLAUDE_CODE,
        seal_external_input_pickup=observer.seal_external_input_pickup,
        publish_external_input_pickup=observer.publish_head,
    )
    session = "current-provider-session"
    turn = "open-provider-turn"
    _ = await observer.observe(TurnStarted(turn, TurnOrigin.INPUT, ("opening",), 4), session)
    timers.advance(1)
    _ = await observer.observe(ToolUse(turn, "running-tool", "Bash", {}), session)
    old = timers.now()
    selected = [Handed.from_claim(row) for row in await reserve_head_batch(ctx, agent, direct=True)]

    timers.advance(30 * 60)
    _ = await _mark(ctx, agent, selected[0])
    _ = await observer.observe(InputInContext(selected[0].key, turn, 3), session)
    _ = await observer.observe(ReasoningDelta(turn, "old work still open", "old-block"), session)

    timers.advance(3)
    first_acceptance = timers.now()
    assert await commit_handed(ctx, agent, selected[:1], direct=True) == set(selected[0].row_ids)
    _ = await observer.observe(InputInContext(selected[0].key, turn, 4), session)
    _ = await observer.observe(ReasoningDelta(turn, "same old block", "old-block"), session)
    _ = await observer.observe(AssistantText(turn, "first new work", block="fresh-one"), session)

    timers.advance(1)
    _ = await _mark(ctx, agent, selected[1])
    timers.advance(2)
    second_acceptance = timers.now()
    assert await commit_handed(ctx, agent, selected[1:], direct=True) == set(selected[1].row_ids)
    _ = await observer.observe(InputInContext(selected[1].key, turn, 4), session)
    _ = await observer.observe(AssistantText(turn, "second new work", block="fresh-two"), session)
    timers.advance(1)
    _ = await observer.observe(
        ToolResult(turn, "running-tool", False, "old tool finished"), session
    )

    by_text = {draft.text: draft for draft in map(TimelineDraft.model_validate_json, published)}
    assert by_text["first new work"].started_at == format_utc_ms(first_acceptance)
    assert by_text["second new work"].started_at == format_utc_ms(second_acceptance)
    assert by_text["old work still open"].started_at == format_utc_ms(old)
    assert by_text["same old block"].started_at == format_utc_ms(old)
    tool = by_text["old tool finished"]
    assert tool.started_at == format_utc_ms(old) and tool.ended_at == format_utc_ms(timers.now())
    assert {draft.turn_id for draft in by_text.values()} == {tool.turn_id}
    with db_conn.transaction():
        rows = _sealed_events(db_conn, agent, 3)
        assert [row.kind for row in rows] == ["turn_opened", "input_ack", "input_ack"]


async def test_cold_reply_order_needs_a_completed_live_block_before_pickup(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path
) -> None:
    harness = Harness.ANTIGRAVITY
    agent, users = _pending_inputs(db_conn, harness)
    owner = await admit_record_writer(aops_pool, agent, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None
    session, binding = str(uuid4()), uuid4()
    path = tmp_path / "transcript_full.jsonl"
    path.touch()
    store = RecordStore(aops_pool)
    assert await store.register(
        owner,
        BindingSpec(binding, agent, 0, session, harness.value, _MACHINE, 0, 1),
        sources=(
            SourceRegistration("record", session, path, "jsonl-v1", ZERO_CUT, ZERO_CUT, ZERO_CUT),
        ),
        writer_closed=True,
    )
    timers = ManualTimers()
    observer = ExternalDrafts(
        aops_pool,
        owner,
        UserDeliveryMode.NAIVE,
        lambda _item: None,
        None,
        clock=clock_over(timers),
        durable_input_pickups=True,
    )
    ctx = MeivaContext(
        ops_pool=aops_pool,
        original_incarnation=owner,
        harness=harness,
        seal_external_input_pickup=observer.seal_external_input_pickup,
    )
    opening, bridge = "opening", "live-turn"
    _ = await observer.observe(TurnStarted(bridge, TurnOrigin.INPUT, (opening,), 1), session)
    text = "<!-- metadata -->\n\nA visible reply"
    _ = await observer.observe(ReasoningDelta(bridge, "First work segment", "work-before"), session)
    timers.advance(11)
    _ = await observer.observe(AssistantText(bridge, text, block="agy:20", generation=1), session)
    _ = await observer.observe(TextDelta(bridge, text, "agy:30"), session)
    _ = await observer.observe(TextBlockCompleted(bridge, "agy:30", "reply"), session)
    _ = await observer.observe(TextDelta(bridge, text, "agy:40"), session)
    _ = await observer.observe(TextDelta(bridge, text, "agy:90"), session)
    _ = await observer.observe(ReasoningDelta(bridge, "Second work segment", "work-after"), session)
    timers.advance(3)
    _ = await observer.observe(AssistantText(bridge, text, block="agy:30", generation=1), session)
    _ = await observer.observe(AssistantText(bridge, text, block="agy:90", generation=1), session)
    _ = await observer.observe(
        AssistantText(bridge, text, block="agy:50", generation=1, record_only=True), session
    )
    _ = await observer.observe(AssistantText(bridge, text, block="agy:60", generation=2), session)
    _ = await observer.observe(
        AssistantText(bridge, text, block="agy:80", generation=1), str(uuid4())
    )
    selected = next(
        row for row in await reserve_head_batch(ctx, agent, direct=True) if row.id in users
    )
    timers.advance(6)
    _ = await _mark(ctx, agent, Handed.from_claim(selected))
    timers.advance(2)
    sealed_end = timers.now()
    _ = await observer.observe(AssistantText(bridge, text, block="agy:70", generation=1), session)
    await observer.finish(force=True)

    stream = reader.active_stream(db_conn, agent)
    assert stream is not None
    origin = external_timeline_origin(0, harness.value, session)
    turn = external_input_turn_id(origin, 1, opening)
    events = [
        IndexedEvent(
            epoch=0,
            context_id=stream.context_id,
            kind=RuntimeEventKind.REPLY,
            provenance=RuntimeProvenance.PROVIDER,
            turn_id=turn,
            block_id=timeline_id(origin, f"agy:{offset}"),
            visible=True,
            source_key=source_key(agent, origin, str(offset), "reply"),
            semantic_digest="a" * 64,
            binding_id=binding,
            start_pos=offset,
            end_pos=offset + 1,
            block_pos=0,
            anchor_digest="a" * 64,
            started_at=timers.now(),
            ended_at=sealed_end,
        )
        for offset in (20, 30, 40, 50, 60, 70, 80, 90)
    ]
    async with aops_pool.connection() as conn, conn.transaction():
        _ = await lock_runtime_writer(conn, owner)
        head = await append_batches(conn, owner, 0, stream.context_id, events, ())
    current = reader.active_stream(db_conn, agent)
    assert current is not None and head is not None
    reply_page = reader.page(
        conn=db_conn,
        agent_id=agent,
        stream=current,
        first=head - len(events) + 1,
        last=head,
        include_reply_order=True,
    )
    _assert_reply_order(
        reply_page, selected.id, text, timeline_id(origin, "work-after"), sealed_end
    )


def _assert_reply_order(
    reply_page: Sequence[reader.EventRow],
    inbound_id: int,
    text: str,
    next_work: UUID,
    sealed_end: datetime,
) -> None:
    assert [row.kind for row in reply_page] == ["reply"] * 8
    assert [row.reply_before_pickup_id for row in reply_page] == [
        inbound_id,
        inbound_id,
        None,
        None,
        None,
        None,
        None,
        inbound_id,
    ]
    assert reply_page[0].reply_order_digest == reply_text_digest(text)
    assert [(row.reply_before_work_block_id, row.ended_at) for row in reply_page] == [
        (anchor, sealed_end)
        for anchor in (next_work, next_work, None, None, None, None, None, None)
    ]
