import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from base.agents.inbox.sqlite_store import read_inbound_fact
from base.agents.incarnation.prior_messages import read_prior_chat_reply
from base.api_contracts.runtime_event import MAX_SEQ
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn_store import has_published_reply
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerScopeCheck

_IMPORT_ID = re.compile(r"[0-9a-f]{64}")
type ReplyReader = Callable[[UUID, int], Awaitable[str | None]]


@dataclass(frozen=True, slots=True)
class LinkedReply:
    writes: OwnerLocalWrites
    agent: UUID
    generation: int
    authorize: OwnerScopeCheck
    read_reply: ReplyReader

    async def text(self, source: str) -> str | None:
        parts = source.split(":")
        agent = str(self.agent)
        if (
            len(parts) == 3
            and parts[:2] == ["owner-prior", agent]
            and _IMPORT_ID.fullmatch(parts[2])
        ):
            return await asyncio.to_thread(self._prior, parts[2])
        if (
            len(parts) != 5
            or parts[:3] != ["owner-live", agent, str(self.generation)]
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
        return await self.read_reply(self.agent, inbox_id)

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
