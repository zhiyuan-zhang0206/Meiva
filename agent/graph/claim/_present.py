"""Claim-node display logic: SSE event publishing for the frontend timeline.

Extracted from agent/graph/claim/node.py (Phase 2 display isolation).
"""

from __future__ import annotations

from langchain_core.messages import BaseMessage

from agent.graph.node_log import SNAPSHOT_CURSOR
from agent.state import BaseAgentState
from base.agents.context import MeivaContext
from base.agents.epochs.native_slice import apply_native_slice
from base.agents.history.timeline import build_timeline_items, tail_window
from base.events.live.projection import InboundCommitted, TimelineSnapshot
from base.native_process.turn_identity import ClaimedInput


# meiva:note
# Publish an incremental TimelineSnapshot for messages claimed in this batch before
# InboundCommitted fires, so the frontend renders the newly committed user message
# in the timeline before removing it from PendingStrip.
def publish_claimed_timeline_snapshot(
    ctx: MeivaContext,
    state: BaseAgentState,
    agent_id: int,
    new_msgs: list[BaseMessage],
) -> None:
    if ctx.event_publisher is None:
        raise RuntimeError("publish_claimed_timeline_snapshot requires ctx.event_publisher")
    if not new_msgs:
        return
    base_len = len(state.messages)
    combined = list(state.messages) + new_msgs
    delta, msg_count = build_timeline_items(
        combined,
        start=base_len,
        inputs=ctx.timestamp_policy(),
    )
    if not delta:
        return
    resources = ctx.hosted_resources
    observe_input = resources.observe_claimed_input if resources is not None else None
    if observe_input is not None:
        for item in delta:
            if item.kind == "inbound_chat":
                observe_input(
                    ClaimedInput(item.item_id, item.payload, item.source, item.inbound_id)
                )
    SNAPSHOT_CURSOR[agent_id] = len(combined)
    ctx.event_publisher.emit(
        TimelineSnapshot(
            agent_id=agent_id,
            items=[it.model_dump() for it in delta],
            msg_count=msg_count,
            claimed_inputs=True,
        ).model_dump_json()
    )


async def publish_inbound_committed(
    ctx: MeivaContext, agent_id: int, inbound_ids: list[int]
) -> None:
    """Publish one InboundCommitted SSE event per chat inbound that has been
    envelope-wrapped into state.messages, triggering frontend timeline reload."""
    assert ctx.event_publisher is not None, (  # noqa: S101
        "publish_inbound_committed requires ctx.event_publisher"
    )
    for inbound_id in inbound_ids:
        ctx.event_publisher.emit(
            InboundCommitted(agent_id=agent_id, inbound_id=inbound_id).model_dump_json()
        )


def publish_end_timeline_snapshot(
    ctx: MeivaContext,
    state: BaseAgentState,
    agent_id: int,
    new_msgs: list[BaseMessage],
) -> None:
    """Publish a TimelineSnapshot when claim routes the agent to END.

    When claim routes the agent to END (terminate / restart), no further node
    enters, so the enter-time TimelineSnapshot (published by node_lifecycle
    before dispatch) missed the lifecycle markers appended here (e.g. the
    "You are terminated" system note). Without this final snapshot the
    frontend sees the markers only after the next manual refresh — publish
    the post-dispatch state now so the frontend renders them immediately.

    ctx.event_publisher is already narrowed to non-None by the container-mode
    early-return at the top of claim_node_impl.
    """
    assert ctx.event_publisher is not None, (  # noqa: S101
        "publish_end_timeline_snapshot requires ctx.event_publisher"
    )
    combined = list(state.messages) + new_msgs
    items, msg_count = build_timeline_items(
        combined,
        inputs=ctx.timestamp_policy(),
    )
    window, _ = tail_window(
        apply_native_slice(items, ctx.native_epoch_slice),
        ctx.require_agent().read("display", "timeline_default_limit"),
    )
    # No system-prompt special-casing: this end-of-life snapshot is a rare
    # full-window publish, and 0.0 flows through the merge like any item.
    ctx.event_publisher.emit(
        TimelineSnapshot(
            agent_id=agent_id,
            items=[it.model_dump() for it in window],
            msg_count=msg_count,
        ).model_dump_json()
    )
