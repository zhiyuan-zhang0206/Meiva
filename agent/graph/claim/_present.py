"""Claim-node display logic: SSE event publishing for the frontend timeline.

Extracted from agent/graph/claim/node.py (Phase 2 display isolation).
"""

from __future__ import annotations

from langchain_core.messages import BaseMessage

from agent.state import BaseAgentState
from base.agents.context import MeivaContext
from base.agents.history.timeline import build_timeline_items
from base.events.live.projection import InboundCommitted
from base.native_process.turn_identity import ClaimedInput


def observe_claimed_inputs(
    ctx: MeivaContext,
    state: BaseAgentState,
    new_msgs: list[BaseMessage],
) -> None:
    resources = ctx.hosted_resources
    observer = resources.observe_claimed_input if resources is not None else None
    if not new_msgs or observer is None:
        return
    delta, _ = build_timeline_items(
        [*state.messages, *new_msgs],
        start=len(state.messages),
        inputs=ctx.timestamp_policy(),
    )
    for item in delta:
        if item.kind == "inbound_chat":
            observer(
                ClaimedInput(
                    item.item_id,
                    item.payload,
                    item.source,
                    item.inbound_id,
                    browser_send_id=item.browser_send_id,
                )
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
