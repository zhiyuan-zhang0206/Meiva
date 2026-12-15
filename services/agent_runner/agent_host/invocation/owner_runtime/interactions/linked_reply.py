import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from base.agents.inbox.sqlite_store import read_inbound_fact
from base.agents.incarnation.prior_messages import read_prior_chat_reply
from base.agents.to_user.document import read_workspace_document
from base.api_contracts.runtime_event import MAX_SEQ
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn_store import has_published_reply
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerScopeCheck

_IMPORT_ID = re.compile(r"[0-9a-f]{64}")
_DOC_PREFIXES = ("owner-doc", "host-doc")
_PRIOR_PREFIXES = ("owner-prior", "host-prior")
_LIVE_PREFIXES = ("owner-live", "host-live")
type ReplyReader = Callable[[UUID, int], Awaitable[str | None]]


@dataclass(frozen=True, slots=True)
class LinkedReply:
    writes: OwnerLocalWrites
    agent: UUID
    generation: int
    authorize: OwnerScopeCheck
    read_reply: ReplyReader | None

    async def text(self, source: str, workspace: Path) -> str | None:
        parts = source.split(":")
        agent = str(self.agent)
        if (
            len(parts) == 4
            and parts[0] in _DOC_PREFIXES
            and parts[1:3] == [agent, str(self.generation)]
        ):
            kind = parts[3]
            if kind in ("to-user", "ongoing"):
                return await asyncio.to_thread(self._document, workspace, kind)
            return None
        if parts[0] in _PRIOR_PREFIXES and parts[1:2] == [agent]:
            return await self._prior_text(parts)
        return await self._live_text(parts)

    async def _prior_text(self, parts: list[str]) -> str | None:
        if len(parts) != 3 or not _IMPORT_ID.fullmatch(parts[2]):
            return None
        return await asyncio.to_thread(self._prior, parts[2])

    async def _live_text(self, parts: list[str]) -> str | None:
        if (
            len(parts) != 5
            or parts[0] not in _LIVE_PREFIXES
            or parts[1:3] != [str(self.agent), str(self.generation)]
            or parts[4] != "1"
            or not parts[3].isascii()
            or not parts[3].isdecimal()
        ):
            return None
        inbox_id = int(parts[3])
        if not 0 < inbox_id <= MAX_SEQ or parts[3] != str(inbox_id):
            return None
        if not await asyncio.to_thread(self._published, inbox_id):
            return None
        return await self.read_reply(self.agent, inbox_id) if self.read_reply else None

    def _document(self, workspace: Path, kind: str) -> str | None:
        with self.writes.local_turn_transaction(
            self.agent, write=False, authorize=self.authorize
        ) as (_, state):
            if state.placement.generation == self.generation:
                content, _ = read_workspace_document(
                    workspace, "ongoing" if kind == "ongoing" else "to-user", max_bytes=1 << 20
                )
                return content
        return None

    def _prior(self, identity: str) -> str | None:
        with self.writes.local_turn_transaction(
            self.agent, write=False, authorize=self.authorize
        ) as (conn, state):
            if state.placement.generation == self.generation:
                return read_prior_chat_reply(conn, self.agent, self.generation, identity)
        return None

    def _published(self, inbox_id: int) -> bool:
        with self.writes.local_turn_transaction(
            self.agent, write=False, authorize=self.authorize
        ) as (conn, state):
            fact = read_inbound_fact(conn, self.agent, inbox_id)
            return (
                state.placement.generation == self.generation
                and fact is not None
                and fact.receipt.generation == self.generation
                and has_published_reply(conn, fact, self.generation)
            )
