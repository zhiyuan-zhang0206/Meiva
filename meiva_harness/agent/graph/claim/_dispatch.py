# meiva:note
# Per-kind inbound dispatch for the claim node.
#
# Chat appends an envelope; compaction replaces history with its summary.

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from uuid import UUID

from langchain_core.messages import BaseMessage

from base.agents.messages.inbound import PASSIVE_INBOUND_KEY, ClaimedInbound, InboundKind
from base.log import logger
from meiva_harness.agent import state as _state
from meiva_harness.agent.graph.hooks import compact
from meiva_harness.agent.graph.hooks.compact import conversation_messages
from meiva_harness.agent.messages import NoteTag, has_conversation
from meiva_harness.agent.preparation.inbound import context_message, system_note_tag
from meiva_harness.agent.preparation.inbound import is_human_wake_item as is_human_wake_item
from meiva_harness.agent.preparation.inbound import prepare_chat_inbound as prepare_chat_inbound
from meiva_harness.agent.preparation.inbound import (
    prepare_heartbeat_inbound as prepare_heartbeat_inbound,
)
from meiva_harness.agent.preparation.inbound import (
    prepare_system_note_inbound as prepare_system_note_inbound,
)
from meiva_harness.context.turn.run import HarnessContext
from meiva_harness.lm.catalog import require_model_catalog


@dataclass
class BatchState:
    """Mutable accumulator carried through one dispatch pass.

    Initialised with the inheritable channel values from AgentState; mutated
    in-place by the per-kind handlers during dispatch_batch().
    """

    new_msgs: list[BaseMessage] = field(default_factory=list[BaseMessage])
    compact_requested: bool = False
    compact_summary: str | None = None
    interrupted: bool = False
    committed_chat_ids: list[int] = field(default_factory=list[int])
    quiet_notes: int = 0


async def _handle_chat(
    ctx: HarnessContext,
    item: ClaimedInbound,
    st: BatchState,
) -> None:
    """CHAT inbound: wrap as HumanMessage, append to state, mark committed."""
    st.new_msgs.extend(prepare_chat_inbound(ctx, item))
    st.committed_chat_ids.append(item.id)


# meiva:note
# SYSTEM_NOTE inbound: render as a system note (system_marker), not chat.
async def _handle_system_note(
    ctx: HarnessContext,
    item: ClaimedInbound,
    st: BatchState,
) -> None:
    tag = system_note_tag(item.payload)
    st.new_msgs.extend(prepare_system_note_inbound(ctx, item))
    passive = item.payload is not None and item.payload.get(PASSIVE_INBOUND_KEY) is True
    if tag is NoteTag.LIFECYCLE_INTERRUPT and passive:
        st.quiet_notes += 1


# meiva:note
# COMPACT_REQUEST: run the compaction LLM to generate the summary. A request that cannot be satisfied ends in a failure note, not an exception (see `_record_compact_request_failure`). An empty conversation is a normal state for a user-issued /compact (fresh agent), not a fault: consumed as a logged no-op. Past the no-op check the handler ends by overwriting the batch's summary or recording a failure. A newer summary overwrites an earlier one; a failed request supersedes nothing, and the earlier run is still applied. The compaction call can fail (provider error, empty output, a stalled or truncated stream); an exception that is none of those is a programming error and propagates. Only what the auto path retries (an empty summary, a transient provider error) is asked again, since a stall or protocol failure repeats on the same request. When the request cannot be satisfied the batch carries on: the history stays as it is, a system note says why, and the chats claimed beside the request are still delivered. The request row is already consumed ('done'), so the requester asks again after reading the note.
async def _handle_compact_request(
    ctx: HarnessContext,
    agent_id: UUID,
    state: _state.AgentState,
    st: BatchState,
) -> None:
    assert ctx.llm is not None, "_handle_compact_request requires ctx.llm"  # noqa: S101
    st.compact_requested = True
    if not has_conversation(state.messages):
        logger.info(
            "[{label}] {body}",
            label="compact-request",
            body="request consumed as no-op: no conversation to compress",
            event="compact_request",
        )
        return
    try:
        summary = await compact.summarize_with_retries(
            state.messages,
            ctx.llm,
            ctx.require_agent(),
            inputs=ctx.timestamp_policy(),
            agent_id=agent_id,
            catalog=require_model_catalog(ctx.require_catalog()),
            now=ctx.require_clock().now,
            label="compact-request",
            event="compact_request",
            minimum_chars=0,
            content_count=len(conversation_messages(state.messages)),
        )
    except Exception as e:
        cause = e.__cause__
        failure = (
            cause
            if isinstance(e, compact.CompactionFailedError) and isinstance(cause, Exception)
            else e
        )
        if not compact.compaction_failure(failure):
            raise
        _record_compact_request_failure(ctx, failure, st)
        return
    logger.info(
        "[{label}] {body}",
        label="compact-request",
        body=f"request summary {len(summary)} chars",
        event="compact_request",
    )
    st.compact_summary = summary


# meiva:note
# A compact request that could not produce a summary leaves the history as it was and says why
# in a system note, so the requester and the timeline both see the cause. The batch goes on: the
# chats claimed beside the request are delivered, and a batch with nothing else to answer idles.
def _record_compact_request_failure(
    ctx: HarnessContext,
    failure: Exception,
    st: BatchState,
) -> None:
    reason = compact.describe_failure(failure)
    logger.warning(
        "[{label}] {body}",
        label="compact-request",
        event="compact_request",
        body=f"request not applied: {reason}",
    )
    st.new_msgs.append(compact.compact_failure_note(ctx, reason))
    st.quiet_notes += 1


# meiva:note
# INTERRUPT: the control row of an external harness's interrupt; stop in-flight work, idle.
#
#     The history note and the message come as their own rows ahead of it, so it adds no marker.
async def _handle_interrupt(st: BatchState) -> None:
    st.interrupted = True


async def handle_heartbeat(ctx: HarnessContext, item: ClaimedInbound, st: BatchState) -> None:
    """HEARTBEAT: check-in delivered as a system note."""
    st.new_msgs.extend(prepare_heartbeat_inbound(ctx, item))


async def _dispatch_item(
    ctx: HarnessContext,
    state: _state.AgentState,
    agent_id: UUID,
    item: ClaimedInbound,
    st: BatchState,
) -> None:
    """Route one claimed inbound to its handler by kind."""
    kind = item.kind
    if kind == InboundKind.CHAT:
        await _handle_chat(ctx, item, st)
    elif kind == InboundKind.SYSTEM_NOTE:
        await _handle_system_note(ctx, item, st)
    elif kind == InboundKind.CONTEXT:
        st.new_msgs.append(context_message(ctx, item))
    elif kind == InboundKind.COMPACT_REQUEST:
        await _handle_compact_request(ctx, agent_id, state, st)
    elif kind == InboundKind.INTERRUPT:
        await _handle_interrupt(st)
    elif kind == InboundKind.HEARTBEAT:
        await handle_heartbeat(ctx, item, st)
    else:
        raise ValueError(f"Unknown inbound kind: {kind!r} (id={item.id})")


async def dispatch_batch(
    ctx: HarnessContext,
    state: _state.AgentState,
    agent_id: UUID,
    batch: list[ClaimedInbound],
    st: BatchState,
) -> None:
    """Dispatch each claimed inbound selected for this batch."""
    for item in batch:
        await _dispatch_item(ctx, state, agent_id, item, st)


def _is_continuation_item(item: ClaimedInbound) -> bool:
    return item.kind in (
        InboundKind.CONTEXT,
        InboundKind.COMPACT_REQUEST,
        InboundKind.INTERRUPT,
    )


# meiva:note
# A human-sourced chat flips `non_human_wake`
# to `False` for the remainder of the run. Mid-run continuation/control mechanics
# (`COMPACT_REQUEST`, `INTERRUPT`) and
# mid-run secondary arrivals preserve the active run's polarity; waking from idle on purely
# non-human inbounds sets `True`.
# meiva:link meiva_harness/agent/docs/state.md
def resolve_non_human_wake(
    state: _state.AgentState,
    batch: Sequence[ClaimedInbound],
    st: BatchState,
) -> bool:
    has_compact = st.compact_summary is not None
    dispatched = [item for item in batch if not (has_compact and item.kind == InboundKind.CHAT)]
    if any(is_human_wake_item(item) for item in dispatched):
        return False
    if dispatched and all(_is_continuation_item(item) for item in dispatched):
        return state.non_human_wake
    return state.non_human_wake if (state.turn_active and not state.halted) else True
