"""Resolve workspace doc and Timeline v4 item references for file links."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from base.api_contracts.conversation.timeline_v4 import TimelineBodyState, TimelineItemKind
from meiva.support.to_user.document import read_workspace_document
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites, HostScopeCheck
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.domain.timeline.visibility import evaluate_assistant_visibility

_DOC_PREFIX = "host-doc"
_SCOPE = "0"
_STORE = TimelineStoreV4()
type ReplyReader = Callable[[UUID, int], Awaitable[str | None]]


@dataclass(frozen=True, slots=True)
class LinkedReply:
    writes: HostLocalWrites
    agent: UUID
    authorize: HostScopeCheck
    read_reply: ReplyReader | None = None

    async def text(self, source: str, workspace: Path) -> str | None:
        parts = source.split(":")
        agent = str(self.agent)
        if len(parts) == 4 and parts[0] == _DOC_PREFIX and parts[1:3] == [agent, _SCOPE]:
            return (
                await asyncio.to_thread(self._document, workspace)
                if parts[3] == "to-user"
                else None
            )
        return await asyncio.to_thread(self._item_text, source)

    def _document(self, workspace: Path) -> str | None:
        with self.writes.local_turn_transaction(self.agent, write=False, authorize=self.authorize):
            content, _ = read_workspace_document(workspace, "to-user", max_bytes=1 << 20)
            return content

    def _item_text(self, item_id: str) -> str | None:
        with self.writes.local_turn_transaction(
            self.agent, write=False, authorize=self.authorize
        ) as (conn, _):
            item = _STORE.get_item(conn, item_id)
            if (
                item is None
                or item.kind is not TimelineItemKind.ASSISTANT_MESSAGE
                or item.body_state is TimelineBodyState.UNAVAILABLE
            ):
                return None
            vis = evaluate_assistant_visibility(item)
            return vis.display_text if vis.user_facing else None
