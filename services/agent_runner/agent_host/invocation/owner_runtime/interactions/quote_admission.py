import asyncio
from typing import Literal
from uuid import UUID

from base.agents.inbox.owner_write import OriginPrincipal
from base.agents.inbox.sqlite_store import read_inbound_fact
from base.agents.incarnation.prior_messages import read_prior_chat_role
from base.agents.messages.quote import OwnerChatQuote
from base.api_contracts.runtime_event import MAX_SEQ
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn_store import has_published_reply
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerScopeCheck

_PRIOR_PREFIXES = ("owner-prior", "host-prior")
_LIVE_PREFIXES = ("owner-live", "host-live")


async def valid_owner_quote(
    writes: OwnerLocalWrites,
    operator: OriginPrincipal,
    agent: UUID,
    generation: int,
    quote: OwnerChatQuote,
    authorize: OwnerScopeCheck,
) -> bool:
    locator = quote.source_item_id.split(":")
    if len(locator) == 3 and locator[0] in _PRIOR_PREFIXES and locator[1] == str(agent):

        def prior_role() -> Literal["user", "assistant"] | None:
            with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
                conn,
                _,
            ):
                return read_prior_chat_role(conn, agent, generation, locator[2])

        return await asyncio.to_thread(prior_role) == quote.role
    if (
        len(locator) != 5
        or locator[0] not in _LIVE_PREFIXES
        or locator[1:3] != [str(agent), str(generation)]
        or not locator[3].isascii()
        or not locator[3].isdecimal()
    ):
        return False
    inbox_id = int(locator[3])
    if not 0 < inbox_id <= MAX_SEQ or str(inbox_id) != locator[3]:
        return False

    if (locator[4], quote.role) not in {("0", "user"), ("1", "assistant")}:
        return False

    def current_message() -> bool:
        with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            state,
        ):
            fact = read_inbound_fact(conn, agent, inbox_id)
            if (
                state.placement.generation != generation
                or fact is None
                or fact.receipt.generation != generation
                or not fact.content
            ):
                return False
            if quote.role == "user":
                return fact.receipt.principal == operator
            return has_published_reply(conn, fact, generation)

    return await asyncio.to_thread(current_message)
