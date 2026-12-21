"""Single-table Timeline v4 quote validation."""

from __future__ import annotations

import asyncio
from uuid import UUID

from base.api_contracts.conversation.quote import HostChatQuote
from base.api_contracts.conversation.timeline_v4 import TimelineBodyState, TimelineItemKind
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites, HostScopeCheck
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.domain.timeline.visibility import evaluate_assistant_visibility

_STORE = TimelineStoreV4()


async def valid_host_quote(
    writes: HostLocalWrites,
    user: OriginPrincipal,
    agent: UUID,
    quote: HostChatQuote,
    authorize: HostScopeCheck,
) -> bool:
    _ = user

    def check() -> bool:
        with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (conn, _):
            item = _STORE.get_item(conn, quote.source_item_id)
            if item is None or item.body_state is TimelineBodyState.UNAVAILABLE:
                return False
            if quote.role == "user":
                return item.kind is TimelineItemKind.USER_MESSAGE or (
                    item.kind is TimelineItemKind.SYSTEM_NOTE and item.note_type == "peer_message"
                )
            if item.kind is TimelineItemKind.ASSISTANT_MESSAGE:
                return evaluate_assistant_visibility(item).user_facing
            if item.kind is TimelineItemKind.SYSTEM_NOTE:
                return item.note_type != "peer_message"
            return item.kind in (
                TimelineItemKind.REASONING,
                TimelineItemKind.TOOL_CALL,
                TimelineItemKind.TOOL_CALL_OUTPUT,
            )

    return await asyncio.to_thread(check)
