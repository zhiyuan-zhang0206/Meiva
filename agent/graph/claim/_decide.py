from __future__ import annotations

from dataclasses import dataclass
from typing import TypeGuard

from langchain_core.messages import AnyMessage, BaseMessage, RemoveMessage
from langgraph.types import Command

from agent import state as _state
from agent.db import finalize_claimed_inbounds
from agent.db.native_settlement import defer_native_attempts
from agent.graph.claim._batch import defer_chats_to_pending
from agent.graph.claim._dispatch import BatchState
from agent.graph.claim._routing import ClaimGoto, Routing
from agent.graph.hooks.compact import (
    build_compact_transition,
    emit_compaction_monitoring,
    stamp_compact_boundary,
)
from agent.hooks.compact_anchor import closing_of
from agent.hooks.compact_events import emit_compact_finished
from agent.hooks.history_dump import dump_history, history_dump_note
from agent.nodes import BEFORE_TURN, CLAIM, END, INIT_CONTEXT
from base.agents.context import MeivaContext
from base.agents.messages.kwargs import MeivaMsgType, read_meiva_kwargs
from base.events.live.projection import CompactDone, CompactionStatus
from base.native_process.runtime_incarnation import RowDisposition
from base.paths import workspace_dir


@dataclass(frozen=True)
class _Outcome:
    command: Command[ClaimGoto]
    publish_end_snapshot: bool = False


# meiva:link agent/graph/docs/context-window/replacement.md
def _markers_only(messages: list[BaseMessage]) -> list[BaseMessage]:
    return [
        message
        for message in messages
        if read_meiva_kwargs(message).get("meiva_msg_type") == MeivaMsgType.SYSTEM_NOTE.value
    ]


# meiva:link agent/graph/docs/context-window/replacement.md
def _interrupt_outcome(ctx: MeivaContext, agent_id: int, st: BatchState) -> _Outcome:
    if st.compact_payload is not None and st.compact_payload[2] is not None:
        emit_compact_finished(
            ctx.event_publisher,
            agent_id,
            st.compact_payload[2],
            finished_at=ctx.require_clock().now(),
            status=CompactionStatus.REPLACED,
        )
    if st.committed_chat_ids:
        return _Outcome(
            command=Command[ClaimGoto](
                update={"messages": st.new_msgs, "halted": False},
                goto=BEFORE_TURN,
            )
        )
    return _Outcome(
        command=Command[ClaimGoto](
            update={"messages": st.new_msgs, "halted": True},
            goto=CLAIM,
        )
    )


def _is_any_message(msg: BaseMessage) -> TypeGuard[AnyMessage]:
    return not isinstance(msg, RemoveMessage)


# meiva:link agent/graph/docs/context-window/replacement.md
async def _compact_outcome(
    ctx: MeivaContext, state: _state.AgentState, agent_id: int, st: BatchState
) -> _Outcome:
    if st.compact_payload is None:
        raise RuntimeError("decide compact path requires a compact payload")
    summary_text, compact_kind, compact_run_id = st.compact_payload
    if ctx.event_publisher is None:
        raise RuntimeError("decide compact path requires ctx.event_publisher")
    emit_compaction_monitoring(
        state.messages,
        summary_text,
        agent_id=agent_id,
        compact_kind=compact_kind,
        compact=state.compact,
    )
    now = ctx.require_clock().now()
    ctx.event_publisher.emit(CompactDone(agent_id=agent_id).model_dump_json())
    emit_compact_finished(
        ctx.event_publisher,
        agent_id,
        compact_run_id,
        finished_at=now,
        status=CompactionStatus.SUCCESS,
    )
    await stamp_compact_boundary(
        ctx.ops_pool,
        agent_id,
        state,
        closing=closing_of(summary_text),
        understanding_enabled=ctx.require_agent().read("agent", "understanding_enabled"),
        timers=ctx.require_clock(),
    )
    if st.committed_chat_ids:
        await _defer_compacted_chats(ctx, agent_id, st.committed_chat_ids)
        st.new_msgs = _markers_only(st.new_msgs)
        st.committed_chat_ids = []
    if ctx.native_turn is None:
        await finalize_claimed_inbounds(
            ctx.ops_pool, agent_id, incarnation=ctx.original_incarnation
        )
    halted = st.restart_preserves_idle and not st.committed_chat_ids
    dump_path = dump_history(
        state.messages,
        workspace_dir(agent_id, home=ctx.require_meiva_home()),
        ctx.require_agent().history_dump,
        now=now,
    )
    if dump_path is not None:
        st.new_msgs.append(
            history_dump_note(dump_path, created_at=now, inputs=ctx.timestamp_policy())
        )
    extra_msgs = [m for m in st.new_msgs if _is_any_message(m)]
    summary_kwargs: dict[str, str] = {
        "meiva_msg_type": compact_kind,
        "meiva_created_at": now.isoformat(),
    }
    if compact_run_id is not None:
        summary_kwargs["meiva_compact_id"] = compact_run_id
    transition = build_compact_transition(
        summary_text,
        resume=st.next_goto,
        extra_msgs=extra_msgs,
        summary_kwargs={"additional_kwargs": summary_kwargs},
        inputs=ctx.timestamp_policy(),
    )
    return _Outcome(
        command=Command[ClaimGoto](
            update={
                "messages": transition["messages"],
                "context_reset": transition["context_reset"],
                "halted": halted,
                "compact": state.compact.next_segment(),
            },
            goto=INIT_CONTEXT,
        )
    )


async def _defer_compacted_chats(ctx: MeivaContext, agent_id: int, row_ids: list[int]) -> None:
    turn = ctx.native_turn
    if turn is None:
        await defer_chats_to_pending(
            ctx.ops_pool, agent_id, row_ids, incarnation=ctx.original_incarnation
        )
        return
    if ctx.ops_pool is None:
        raise RuntimeError("Native deferred input requires its operations pool")
    attempts = turn.unsettled_attempts(row_ids)
    await defer_native_attempts(ctx.ops_pool, ctx.require_original_incarnation(agent_id), attempts)
    for attempt in attempts:
        turn.record(attempt, RowDisposition.DEFER)


def _fallthrough_outcome(st: BatchState, *, agent_idle: bool) -> _Outcome:

    publish_snapshot = st.next_goto == END and bool(st.new_msgs)
    halted = st.restart_preserves_idle and not st.committed_chat_ids
    goto = BEFORE_TURN if st.committed_chat_ids and st.next_goto == CLAIM else st.next_goto
    # meiva:note
    # A batch whose only messages are quiet notes (a failed compaction request, a stop's passive
    # interrupt note) has nothing to answer: an agent that was idle stays idle, the notes now in its
    # history, until the next inbound. An agent in the middle of a turn goes on to read them and decide.
    if agent_idle and goto == BEFORE_TURN and st.quiet_notes and len(st.new_msgs) == st.quiet_notes:
        goto = CLAIM
        halted = True
    return _Outcome(
        command=Command[ClaimGoto](
            update={
                "messages": st.new_msgs,
                "halted": halted,
            },
            goto=goto,
        ),
        publish_end_snapshot=publish_snapshot,
    )


def _veto_reentry(routing: Routing, st: BatchState) -> bool:
    return (
        routing.terminate_vetoed_by_pending
        and not st.committed_chat_ids
        and st.compact_payload is None
    )


async def decide(
    ctx: MeivaContext,
    state: _state.AgentState,
    agent_id: int,
    st: BatchState,
    routing: Routing,
) -> _Outcome:
    if st.interrupted and routing.interrupt_applies:
        return _interrupt_outcome(ctx, agent_id, st)

    if _veto_reentry(routing, st):
        return _Outcome(
            command=Command[ClaimGoto](
                update={"messages": st.new_msgs, "halted": False},
                goto=CLAIM,
            )
        )

    if st.compact_payload is not None:
        return await _compact_outcome(ctx, state, agent_id, st)

    return _fallthrough_outcome(st, agent_idle=state.halted)
