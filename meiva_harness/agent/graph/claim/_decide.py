from __future__ import annotations

from dataclasses import dataclass
from typing import TypeGuard
from uuid import UUID

from langchain_core.messages import AnyMessage, BaseMessage, RemoveMessage
from langgraph.types import Command

from base.native_process.runtime_incarnation import RowDisposition
from meiva.support.context import MeivaContext
from meiva_harness.agent import state as _state
from meiva_harness.agent.graph.claim._dispatch import BatchState
from meiva_harness.agent.graph.claim._routing import ClaimGoto, Routing
from meiva_harness.agent.graph.hooks.compact import (
    build_compact_transition,
    emit_compaction_monitoring,
)
from meiva_harness.agent.hooks.history_dump import dump_history, history_dump_note
from meiva_harness.agent.nodes import BEFORE_TURN, CLAIM, INIT_CONTEXT
from meiva_harness.messages.kwargs import MeivaMsgType, read_meiva_kwargs


@dataclass(frozen=True)
class _Outcome:
    command: Command[ClaimGoto]


# meiva:link meiva_harness/agent/graph/docs/context-window/replacement.md
def _markers_only(messages: list[BaseMessage]) -> list[BaseMessage]:
    return [
        message
        for message in messages
        if read_meiva_kwargs(message).get("meiva_msg_type") == MeivaMsgType.SYSTEM_NOTE.value
    ]


# meiva:link meiva_harness/agent/graph/docs/context-window/replacement.md
def _interrupt_outcome(st: BatchState) -> _Outcome:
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


# meiva:link meiva_harness/agent/graph/docs/context-window/replacement.md
async def _compact_outcome(
    ctx: MeivaContext, state: _state.AgentState, agent_id: UUID, st: BatchState
) -> _Outcome:
    if st.compact_summary is None:
        raise RuntimeError("decide compact path requires a compact summary")
    summary_text = st.compact_summary
    compact_kind = MeivaMsgType.COMPACT_REQUEST.value
    emit_compaction_monitoring(
        state.messages,
        summary_text,
        agent_id=agent_id,
        compact_kind=compact_kind,
        compact=state.compact,
    )
    now = ctx.require_clock().now()
    if st.committed_chat_ids:
        _defer_compacted_chats(ctx, st.committed_chat_ids)
        st.new_msgs = _markers_only(st.new_msgs)
        st.committed_chat_ids = []
    halted = st.restart_preserves_idle and not st.committed_chat_ids
    dump_path = dump_history(
        state.messages,
        ctx.agent_workspace(),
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


def _defer_compacted_chats(ctx: MeivaContext, row_ids: list[int]) -> None:
    turn = ctx.meiva_harness_turn
    if turn is None:
        return
    for attempt in turn.unsettled_attempts(row_ids):
        turn.record(attempt, RowDisposition.DEFER)


def _fallthrough_outcome(st: BatchState, *, agent_idle: bool) -> _Outcome:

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
    )


async def decide(
    ctx: MeivaContext,
    state: _state.AgentState,
    agent_id: UUID,
    st: BatchState,
    routing: Routing,
) -> _Outcome:
    if st.interrupted and routing.interrupt_applies:
        return _interrupt_outcome(st)

    if st.compact_summary is not None:
        return await _compact_outcome(ctx, state, agent_id, st)

    return _fallthrough_outcome(st, agent_idle=state.halted)
