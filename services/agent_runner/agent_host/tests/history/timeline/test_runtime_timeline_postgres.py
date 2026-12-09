from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

import psycopg
import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from psycopg_pool import AsyncConnectionPool
from pydantic import ValidationError

from agent.ownership.hosted import admit_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from base.agents.epochs.write import SwitchFacts, birth_epoch, harness_switch
from base.agents.history.runtime_locators import source_key
from base.agents.messages.kwargs import MeivaMsgType
from base.agents.runtime_events.model import (
    EffectIntent,
    EffectKind,
    IndexedEvent,
    SealBatch,
    TimelineConflictError,
)
from base.agents.runtime_events.reader import EventRow, active_stream, page
from base.agents.runtime_events.store import acknowledge, append_runtime_batch_locked
from base.agents.runtime_events.timing import TurnTiming
from base.api_contracts.runtime_event import (
    ActiveDraftBlock,
    RuntimeBodyState,
    RuntimeEventKind,
    RuntimeEventV2,
    RuntimeProvenance,
    RuntimeTextBody,
    format_utc_ms,
)
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.fakes import system_clock
from base.db import Database
from base.db.tests.identity_rows import create_agent
from base.db.transaction import async_write_transaction
from base.events.live.projection import (
    ChatDelta,
    ChatStart,
    ExecOutputChunk,
    ExecStart,
    LLMDone,
    ReasoningDelta,
    ReasoningStart,
    TimelineDraft,
)
from base.native_process.runtime_incarnation import RuntimeWriteLease, StaleIncarnationError
from base.native_process.turn_identity import HostedTurnResources, NativeTurn
from services.agent_runner.agent_host.runtime_timeline import NativeTimelineSeal, TimelineScope
from services.agent_runner.agent_host.timeline.drafts import NativeDrafts
from services.agent_runner.agent_host.timeline.native import project_native_messages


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
    ts = datetime(2026, 12, 4, 5, 0, tzinfo=UTC)
    first = IndexedEvent(
        epoch=0,
        context_id=context,
        kind=RuntimeEventKind.HISTORY_GAP,
        source_key=source_key(agent, "source", "first", "gap"),
        semantic_digest="00" * 32,
        provenance=RuntimeProvenance.HOST,
        visible=True,
        started_at=ts,
        ended_at=ts,
        fact_code=1,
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
    new = first.model_copy(update={"source_key": source_key(agent, "source", "new", "gap")})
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
            stage_timeline=NativeTimelineWriter(UserDeliveryMode.SDK, system_clock().now),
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
        stage_timeline=NativeTimelineWriter(UserDeliveryMode.SDK, system_clock().now),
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
    all_replies = [
        item.seq
        for item in page(db_conn, agent, after, first=1, last=after.last_seq)
        if item.kind == "reply"
    ]
    assert all_replies == [2, 4, 6]


def _seed_active_native_stream(db_conn: psycopg.Connection, machine: str) -> int:
    agent = create_agent(db_conn)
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
    return agent


async def test_harness_switch_rows_name_the_harnesses_model_and_reason(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool
) -> None:
    agent = create_agent(db_conn)
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agents_meta(id,status,machine) VALUES (%s,'idling','switch-text')",
            (agent,),
        )
        for statement, params in (
            birth_epoch(agent, harness="antigravity", model="gemini-4-neon"),
            *harness_switch(
                agent,
                SwitchFacts(
                    "claude_code",
                    "claude-sonnet-5-5",
                    "user",
                    "  Move to Claude Code.  ",
                    None,
                    None,
                ),
            ),
            *harness_switch(agent, SwitchFacts("codex", None, "self", None, None, None)),
        ):
            _ = db_conn.execute(statement, params)
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) "
            "VALUES (%s,0,%s,true)",
            (agent, uuid4()),
        )
    at = datetime(2026, 12, 8, 6, 32, tzinfo=UTC)
    for epoch in (1, 2):
        key = source_key(agent, "lifecycle", str(epoch), "harness_switch")
        marker = IndexedEvent(
            epoch=epoch,
            context_id=uuid4(),
            kind=RuntimeEventKind.HARNESS_SWITCH,
            visible=True,
            provenance=RuntimeProvenance.HOST,
            source_key=key,
            semantic_digest="ab" * 32,
            started_at=at,
            ended_at=at,
        )
        async with async_write_transaction(aops_pool) as conn:
            _ = await append_runtime_batch_locked(
                conn,
                agent,
                SealBatch(epoch=epoch, context_id=marker.context_id, events=(marker,)),
            )

    stream = active_stream(db_conn, agent)
    assert stream is not None
    texts = [
        body.text
        for row in page(db_conn, agent, stream, first=1, last=stream.last_seq)
        if isinstance(body := row.event().body, RuntimeTextBody)
    ]
    assert texts == [
        "Switched harness: antigravity -> claude_code (claude-sonnet-5-5)\n\nMove to Claude Code.",
        "Switched harness: claude_code -> codex",
    ]


async def test_cross_compaction_native_paging_deduplicates_standing_heads_and_supports_quote(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
    from langgraph.checkpoint.base import ChannelVersions, empty_checkpoint

    from agent.runtime.native.seal import NATIVE_TIMELINE_TURN
    from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
    from base.agents.messages.kwargs import MeivaMsgType, NoteTag
    from base.agents.runtime_events.reader import quote_event
    from base.api_contracts.user_delivery import UserDeliveryMode
    from services.agent_runner.agent_host.daemon import build_checkpointer
    from services.agent_runner.agent_host.timeline.native import NativeTimelineWriter

    machine = "runtime-timeline-cross-compact"
    agent = _seed_active_native_stream(db_conn, machine)
    host = uuid4()
    owner = await admit_hosted_runtime(aops_pool, agent, machine, host, db=database)
    assert owner is not None
    parent = {"thread_id": str(agent), "checkpoint_ns": ""}

    async def save_step(turn: int, msgs: list[BaseMessage]) -> None:
        async def noop_publish(_agent_id: int, _head: int) -> None:
            return None

        writer = await build_checkpointer(
            aops_pool,
            checkpoint_interval=1,
            expected_owner=host,
            stage_timeline=NativeTimelineWriter(UserDeliveryMode.SDK, system_clock().now),
            publish_timeline=noop_publish,
        )
        checkpoint = empty_checkpoint()
        versions: ChannelVersions = {"messages": str(turn)}
        checkpoint["channel_values"]["messages"] = list(msgs)
        checkpoint["channel_versions"].update(versions)
        saved = await writer.aput(
            bind_checkpoint_incarnation(
                {"configurable": {**parent, NATIVE_TIMELINE_TURN: turn}}, owner
            ),
            checkpoint,
            {"source": "loop", "step": turn},
            versions,
        )
        parent["checkpoint_id"] = str(saved.get("configurable", {})["checkpoint_id"])

    def _note(msg_id: str, text: str, tag: NoteTag) -> HumanMessage:
        return HumanMessage(
            id=msg_id,
            content=text,
            additional_kwargs={
                "meiva_msg_type": MeivaMsgType.SYSTEM_NOTE.value,
                "meiva_note_tag": tag.value,
            },
        )

    retained = AIMessage(id="reply-2", content="Retained answer 2")
    await save_step(
        1,
        [
            SystemMessage(id="sys-1", content="Prompt v1"),
            _note("note-1", "Agent #1", NoteTag.AGENT_ID),
            AIMessage(id="reply-1", content="Pre-compact answer 1"),
            _note("mid-note", "Recalled memory", NoteTag.MEMORY),
            retained,
        ],
    )
    before = active_stream(db_conn, agent)
    assert before is not None

    compact_req = HumanMessage(
        id="cmp-req-1",
        content="Compacted summary",
        additional_kwargs={
            "meiva_msg_type": MeivaMsgType.COMPACT_REQUEST.value,
            "meiva_compact_id": "cmp-run-1",
        },
    )
    await save_step(
        2,
        [
            SystemMessage(id="sys-2", content="Prompt v2"),
            _note("note-2", "Agent #1 refreshed", NoteTag.AGENT_ID),
            compact_req,
            retained,
            AIMessage(id="reply-3", content="Post-compact answer 3"),
        ],
    )
    after = active_stream(db_conn, agent)
    assert after is not None and after.context_id != before.context_id

    walked: list[EventRow] = []
    last = after.last_seq
    while last >= 1:
        first = max(1, last - 2)
        walked = [*page(db_conn, agent, after, first=first, last=last), *walked]
        last = first - 1

    non_turn = [
        (row.kind, row.context_id)
        for row in walked
        if row.kind not in {"turn_opened", "turn_ended"}
    ]
    assert non_turn == [
        ("reply", before.context_id),
        ("system_return", before.context_id),
        ("reply", before.context_id),
        ("prompt", after.context_id),
        ("standing_note", after.context_id),
        ("compact", after.context_id),
        ("reply", after.context_id),
    ]
    assert len({row.source_key for row in walked}) == len(walked)
    pre_compact_reply = next(
        row for row in walked if row.kind == "reply" and row.context_id == before.context_id
    )
    assert (
        quote_event(db_conn, agent, pre_compact_reply.source_key, pre_compact_reply.seq)
        == pre_compact_reply
    )


async def test_native_fork_marks_inherited_prefix_and_skips_parent_publications(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
    from langgraph.checkpoint.base import ChannelVersions, empty_checkpoint

    from agent.runtime.native.seal import NATIVE_TIMELINE_TURN
    from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
    from base.agents.messages.kwargs import MeivaMsgType, NoteTag
    from base.api_contracts.user_delivery import UserDeliveryMode
    from services.agent_runner.agent_host.daemon import build_checkpointer
    from services.agent_runner.agent_host.timeline.native import NativeTimelineWriter

    machine = "runtime-timeline-fork"
    child = _seed_active_native_stream(db_conn, machine)
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agents_meta SET birth_config = jsonb_build_object('user_delivery_mode', 'naive') "
            "WHERE id = %s",
            (child,),
        )
    host = uuid4()
    owner = await admit_hosted_runtime(aops_pool, child, machine, host, db=database)
    assert owner is not None
    parent_cfg = {"thread_id": str(child), "checkpoint_ns": ""}

    async def save_step(turn: int, msgs: list[BaseMessage]) -> None:
        async def noop_publish(_agent_id: int, _head: int) -> None:
            return None

        writer = await build_checkpointer(
            aops_pool,
            checkpoint_interval=1,
            expected_owner=host,
            stage_timeline=NativeTimelineWriter(UserDeliveryMode.NAIVE, system_clock().now),
            publish_timeline=noop_publish,
        )
        checkpoint = empty_checkpoint()
        versions: ChannelVersions = {"messages": str(turn)}
        checkpoint["channel_values"]["messages"] = list(msgs)
        checkpoint["channel_versions"].update(versions)
        saved = await writer.aput(
            bind_checkpoint_incarnation(
                {"configurable": {**parent_cfg, NATIVE_TIMELINE_TURN: turn}}, owner
            ),
            checkpoint,
            {"source": "loop", "step": turn},
            versions,
        )
        parent_cfg["checkpoint_id"] = str(saved.get("configurable", {})["checkpoint_id"])

    def _inbound(msg_id: str, text: str) -> HumanMessage:
        return HumanMessage(
            id=msg_id,
            content=text,
            additional_kwargs={
                "meiva_msg_type": MeivaMsgType.INBOUND.value,
                "meiva_source": "user",
            },
        )

    fork_note = HumanMessage(
        id="fork-marker-1",
        content="Forked from agent:1",
        additional_kwargs={
            "meiva_msg_type": MeivaMsgType.SYSTEM_NOTE.value,
            "meiva_note_tag": NoteTag.LIFECYCLE_FORK.value,
        },
    )
    turn1_msgs: list[BaseMessage] = [
        SystemMessage(id="sys-parent", content="Parent system prompt"),
        _inbound("parent-in", "Parent question"),
        AIMessage(id="parent-reply", content="Parent user-facing answer"),
        fork_note,
        _inbound("child-in-1", "Child question 1"),
        AIMessage(id="child-reply-1", content="Child own answer 1"),
    ]
    await save_step(1, turn1_msgs)
    await save_step(
        2,
        [
            *turn1_msgs,
            _inbound("child-in-2", "Child question 2"),
            AIMessage(id="child-reply-2", content="Child own answer 2"),
        ],
    )

    rows = db_conn.execute(
        "SELECT seq, kind, provenance, start_pos FROM agent_runtime_events "
        "WHERE agent_id = %s AND kind NOT IN ('turn_opened', 'turn_ended') ORDER BY seq",
        (child,),
    ).fetchall()
    assert [(row[1], row[2], row[3]) for row in rows] == [
        ("prompt", "inherited", 0),
        ("input", "inherited", 1),
        ("reply", "inherited", 2),
        ("system_return", "native", 3),
        ("input", "native", 4),
        ("reply", "native", 5),
        ("input", "native", 6),
        ("reply", "native", 7),
    ]
    pubs = db_conn.execute(
        "SELECT business_key FROM agent_runtime_effects "
        "WHERE agent_id = %s AND kind = 'publication' ORDER BY effect_no",
        (child,),
    ).fetchall()
    assert pubs == [("assistant:child-reply-1:0.0",), ("assistant:child-reply-2:0.0",)]


def test_native_reply_and_steered_input_timing_and_close_open_contract() -> None:
    async def _no_stop(_verb: Literal["restart"] | None) -> None:
        return None

    t0 = datetime(2026, 12, 4, 5, 0, 0, tzinfo=UTC)
    agent = 42
    scope = TimelineScope(
        epoch=0, context_id=uuid4(), mode=UserDeliveryMode.PREFIX.value, reference_ready=True
    )
    lease = RuntimeWriteLease(
        id=uuid4(),
        machine="unit-machine",
        harness="meiva",
        epoch=0,
        session_id=None,
        activation_version=1,
    )
    resources = HostedTurnResources(
        native_turn=NativeTurn(agent, lease.id, 1, _no_stop, started_at=t0)
    )
    now_box = [t0]
    emitted: list[str] = []
    drafts = NativeDrafts(
        scope,
        lease,
        resources,
        agent_id=agent,
        clock=Clock(ClockConfig("UTC", None, False), timers=SYSTEM_TIMERS, now=lambda: now_box[0]),
    )
    now_box[0] = t0 + timedelta(seconds=2)
    drafts(ReasoningStart(agent_id=agent, item_id="1.0").model_dump_json(), emitted.append)
    drafts(
        ReasoningDelta(agent_id=agent, item_id="1.0", content="first plan").model_dump_json(),
        emitted.append,
    )
    drafts(ChatStart(agent_id=agent, item_id="1.1").model_dump_json(), emitted.append)
    now_box[0] = t0 + timedelta(seconds=4)
    drafts(
        ChatDelta(
            agent_id=agent, item_id="1.1", content="Visible progress reply"
        ).model_dump_json(),
        emitted.append,
    )
    drafts(LLMDone(agent_id=agent).model_dump_json(), emitted.append)
    now_box[0] = t0 + timedelta(seconds=6)
    drafts(ReasoningStart(agent_id=agent, item_id="2.0").model_dump_json(), emitted.append)
    drafts(
        ReasoningDelta(
            agent_id=agent, item_id="2.0", content="continuing after visible reply"
        ).model_dump_json(),
        emitted.append,
    )
    drafts(LLMDone(agent_id=agent).model_dump_json(), emitted.append)
    drafts(ExecStart(agent_id=agent, item_id="2.1").model_dump_json(), emitted.append)
    drafts(
        ExecOutputChunk(agent_id=agent, item_id="2.1", content="running...").model_dump_json(),
        emitted.append,
    )
    now_box[0] = t0 + timedelta(seconds=8)
    assert drafts.close_open_blocks(emitted.append) is True

    parsed = [TimelineDraft.model_validate_json(r) for r in emitted]
    done_frames = [d for d in parsed if d.done is True]
    first_reply = next(d for d in done_frames if d.kind == "reply")
    second_reason = [d for d in done_frames if d.kind == "reasoning"][-1]
    closed_tool_res = next(d for d in done_frames if d.kind == "tool_result")
    assert (
        second_reason.started_at == first_reply.ended_at == format_utc_ms(t0 + timedelta(seconds=4))
    )
    assert closed_tool_res.ended_at == format_utc_ms(t0 + timedelta(seconds=8))


def test_native_persisted_reply_and_steered_input_start_rule() -> None:
    t0 = datetime(2026, 12, 4, 5, 0, 0, tzinfo=UTC)
    agent = 42
    scope = TimelineScope(
        epoch=0, context_id=uuid4(), mode=UserDeliveryMode.PREFIX.value, reference_ready=True
    )
    messages = [
        HumanMessage(
            content="Start",
            additional_kwargs={"meiva_created_at": format_utc_ms(t0), "meiva_inbound_id": 101},
        ),
        AIMessage(
            content=[
                {"type": "thinking", "thinking": "first plan"},
                {"type": "text", "text": "Visible progress reply"},
            ],
            additional_kwargs={
                "meiva_created_at": format_utc_ms(t0 + timedelta(seconds=4)),
                "meiva_block_ended_at": {
                    "0": format_utc_ms(t0 + timedelta(seconds=2)),
                    "1": format_utc_ms(t0 + timedelta(seconds=4)),
                },
            },
        ),
        AIMessage(
            content=[{"type": "thinking", "thinking": "continuing after visible reply"}],
            additional_kwargs={"meiva_created_at": format_utc_ms(t0 + timedelta(seconds=6))},
        ),
        HumanMessage(
            content="Also check logs",
            additional_kwargs={
                "meiva_created_at": format_utc_ms(t0 + timedelta(seconds=7)),
                "meiva_inbound_id": 102,
            },
        ),
        AIMessage(
            content=[{"type": "text", "text": "Final reply after steer"}],
            additional_kwargs={"meiva_created_at": format_utc_ms(t0 + timedelta(seconds=9))},
        ),
    ]
    persisted, _ = project_native_messages(
        agent, 0, scope.context_id, uuid4(), "ckpt-s3", messages, 0, scope, timing=TurnTiming(t0)
    )
    assert persisted[3].started_at == persisted[2].ended_at == t0 + timedelta(seconds=4)
    assert persisted[4].started_at == persisted[4].ended_at == t0 + timedelta(seconds=7)
    assert persisted[5].started_at == persisted[4].ended_at == t0 + timedelta(seconds=7)


def test_native_persistence_pairs_each_result_with_its_own_call() -> None:
    t0 = datetime(2026, 12, 4, 5, tzinfo=UTC)
    finish = [t0 + timedelta(seconds=second) for second in (1, 4, 6, 7)]
    context = uuid4()
    calls = AIMessage(
        id="assistant-with-two-calls",
        content="",
        tool_calls=[
            {"id": f"call-{index}", "name": "execute_code", "args": {"code": str(index)}}
            for index in (1, 2)
        ],
        additional_kwargs={
            "meiva_created_at": format_utc_ms(t0),
            "meiva_block_ended_at": {
                "0": format_utc_ms(finish[0]),
                "1": format_utc_ms(finish[1]),
            },
        },
    )
    outputs = [
        ToolMessage(
            id=f"output-{index}",
            tool_call_id=f"call-{index}",
            content=str(index),
            additional_kwargs={
                "meiva_msg_type": MeivaMsgType.EXEC_OUTPUT.value,
                "meiva_created_at": format_utc_ms(finish[index + 1]),
            },
        )
        for index in (1, 2)
    ]
    scope = TimelineScope(0, context, UserDeliveryMode.NAIVE.value, reference_ready=True)
    events, _ = project_native_messages(
        1, 0, context, uuid4(), "fixture", [calls, *outputs], 0, scope, timing=TurnTiming(t0)
    )
    assert [event.kind for event in events] == [
        RuntimeEventKind.TOOL_CALL,
        RuntimeEventKind.TOOL_CALL,
        RuntimeEventKind.TOOL_RESULT,
        RuntimeEventKind.TOOL_RESULT,
    ]
    assert [event.started_at for event in events[2:]] == finish[:2]


def test_runtime_event_and_draft_timestamp_validation_contracts() -> None:
    t0 = datetime(2026, 12, 4, 5, 0, 0, tzinfo=UTC)
    agent = 42
    with pytest.raises(ValidationError):
        _ = TimelineDraft(
            agent_id=agent,
            epoch=0,
            context_id="ctx-1",
            turn_id="turn-1",
            block_id="blk-1",
            kind="reasoning",
            delta_seq="1",
            op="append",
            text="",
            started_at=format_utc_ms(t0),
            ended_at=None,
            done=True,
        )
    with pytest.raises(ValidationError):
        _ = ActiveDraftBlock(
            turn_id="turn-1",
            block_id="blk-1",
            kind="reasoning",
            delta_seq="1",
            text="hi",
            started_at=format_utc_ms(t0),
            ended_at=None,
            done=True,
        )
    legacy = RuntimeEventV2(
        schema_version=2,
        agent_id=agent,
        seq="1",
        epoch=0,
        context_id="ctx-1",
        kind=RuntimeEventKind.TURN_OPENED,
        source_key="A" * 42 + "A",
        turn_id="turn-1",
        block_id=None,
        provenance=RuntimeProvenance.HOST,
        started_at=None,
        ended_at=None,
        body_state=RuntimeBodyState.NO_BODY,
    )
    assert legacy.started_at is None and legacy.ended_at is None
    with pytest.raises(ValidationError):
        _ = RuntimeEventV2(
            schema_version=2,
            agent_id=agent,
            seq="2",
            epoch=0,
            context_id="ctx-1",
            kind=RuntimeEventKind.TURN_OPENED,
            source_key="A" * 42 + "A",
            turn_id="turn-1",
            block_id=None,
            provenance=RuntimeProvenance.HOST,
            started_at=format_utc_ms(t0),
            ended_at=None,
            body_state=RuntimeBodyState.NO_BODY,
        )
