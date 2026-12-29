"""Claim-node display logic: the claimed chat inputs the host observes for its timeline.

Extracted from meiva_harness/agent/graph/claim/node.py (Phase 2 display isolation).
"""

from __future__ import annotations

from langchain_core.messages import BaseMessage

from meiva_harness.agent.state import BaseAgentState
from meiva_harness.context.turn.resources import ClaimedInput
from meiva_harness.context.turn.run import HarnessContext
from meiva_harness.history.timeline import build_timeline_items


def observe_claimed_inputs(
    ctx: HarnessContext,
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
        if item.kind == "user_message":
            observer(
                ClaimedInput(
                    item.item_id,
                    item.payload,
                    item.source,
                    item.inbound_id,
                    browser_send_id=item.browser_send_id,
                )
            )
