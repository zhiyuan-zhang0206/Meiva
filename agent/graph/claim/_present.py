"""Claim-node display logic: the claimed chat inputs the host observes for its timeline.

Extracted from agent/graph/claim/node.py (Phase 2 display isolation).
"""

from __future__ import annotations

from langchain_core.messages import BaseMessage

from agent.state import BaseAgentState
from base.agents.context import MeivaContext
from base.agents.history.timeline import build_timeline_items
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
