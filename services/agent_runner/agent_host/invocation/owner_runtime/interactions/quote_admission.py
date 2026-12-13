import asyncio
from typing import Literal
from uuid import UUID

from base.agents.inbox.owner_write import OriginPrincipal
from base.agents.inbox.sqlite_store import read_inbound_fact
from base.agents.incarnation.prior_messages import read_prior_chat_role
from base.agents.messages.quote import OwnerChatQuote
from base.api_contracts.runtime_event import MAX_SEQ
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerScopeCheck


async def valid_owner_quote(
    writes: OwnerLocalWrites,
    turns: OwnerTurnExecutor,
    operator: OriginPrincipal,
    agent: UUID,
    generation: int,
    quote: OwnerChatQuote,
    authorize: OwnerScopeCheck,
) -> bool:
    locator = quote.source_item_id.split(":")
    if len(locator) == 3 and locator[:2] == ["owner-prior", str(agent)]:

        def prior_role() -> Literal["user", "assistant"] | None:
            with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
                conn,
                _,
            ):
                return read_prior_chat_role(conn, agent, generation, locator[2])

        return await asyncio.to_thread(prior_role) == quote.role
    if (
        len(locator) != 5
        or locator[:3] != ["owner-live", str(agent), str(generation)]
        or not locator[3].isascii()
        or not locator[3].isdecimal()
    ):
        return False
    inbox_id = int(locator[3])
    if not 0 < inbox_id <= MAX_SEQ or str(inbox_id) != locator[3]:
        return False

    def current_input() -> bool:
        with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            fact = read_inbound_fact(conn, agent, inbox_id)
            return (
                fact is not None
                and fact.receipt.generation == generation
                and fact.content != ""
                and (quote.role == "assistant" or fact.receipt.principal == operator)
            )

    if not await asyncio.to_thread(current_input):
        return False
    if locator[4] == "0":
        return quote.role == "user"
    if locator[4] != "1" or quote.role != "assistant":
        return False
    try:
        return bool(await turns.read_reply(agent, inbox_id))
    except (LookupError, OSError, RuntimeError, ValueError):
        return False
