import asyncio
import logging
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.agents.incarnation.prior_messages import (
    PriorChatPage,
    PriorChatPageUnavailableError,
    read_prior_chat,
    read_prior_chat_page,
)
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnGenerationMismatchError
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerScopeCheck

from .operator_contracts import OperatorTimelinePage

_log = logging.getLogger(__name__)


def read_prior_window(
    writes: OwnerLocalWrites, agent: UUID, generation: int, authorize: OwnerScopeCheck, cursor: str
) -> PriorChatPage:
    with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
        conn,
        state,
    ):
        if state.placement.generation != generation:
            raise OwnerTurnGenerationMismatchError("prior conversation placement changed")
        try:
            return read_prior_chat_page(conn, agent, generation, cursor)
        except SQLiteError as error:
            raise PriorChatPageUnavailableError("Prior message storage is unavailable") from error


def read_prior_messages(
    writes: OwnerLocalWrites, agent: UUID, generation: int, authorize: OwnerScopeCheck
) -> list[dict[str, str]]:
    with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
        conn,
        state,
    ):
        if state.placement.generation != generation:
            raise OwnerTurnGenerationMismatchError("prior conversation placement changed")
        try:
            return read_prior_chat(conn, agent, generation)
        except (ValueError, SQLiteError) as error:
            _log.warning("Operator prior conversation unavailable: %s", type(error).__name__)
            return []


def verify_prior_request(query: OperatorTimelinePage, authorize: OwnerScopeCheck | None) -> None:
    if query.order != "desc" or query.scope_generation is None or authorize is None:
        raise ValueError("prior message pages require a descending scoped timeline")
    if query.before_prior_id != "latest" and (
        query.before_id is not None or "after_id" in query.model_fields_set
    ):
        raise ValueError("prior and live cursors must be separate")


async def prior_window_page(
    writes: OwnerLocalWrites,
    agent: UUID,
    query: OperatorTimelinePage,
    authorize: OwnerScopeCheck | None,
) -> PriorChatPage:
    generation, cursor = query.scope_generation, query.before_prior_id
    if generation is None or cursor is None or authorize is None:
        raise ValueError("prior message page requires an authorized cursor scope")
    return await asyncio.to_thread(read_prior_window, writes, agent, generation, authorize, cursor)


async def prior_timeline_fields(
    writes: OwnerLocalWrites,
    agent: UUID,
    query: OperatorTimelinePage,
    next_id: int | None,
    authorize: OwnerScopeCheck | None,
) -> dict[str, object]:
    earliest = next_id is None if query.order == "desc" else query.after_id == 0
    if not earliest or authorize is None or query.scope_generation is None:
        return {}
    if query.before_prior_id is not None:
        return dict(await prior_window_page(writes, agent, query, authorize))
    messages = await asyncio.to_thread(
        read_prior_messages, writes, agent, query.scope_generation, authorize
    )
    return {"prior_messages": messages} if messages else {}
