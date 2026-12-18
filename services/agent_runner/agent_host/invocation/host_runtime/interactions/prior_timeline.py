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
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_types import HostScopeCheck

from .operator_contracts import OperatorTimelinePage

_log = logging.getLogger(__name__)


def read_prior_window(
    writes: HostLocalWrites, agent: UUID, authorize: HostScopeCheck, cursor: str
) -> PriorChatPage:
    with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (conn, _):
        try:
            return read_prior_chat_page(conn, agent, cursor)
        except SQLiteError as error:
            raise PriorChatPageUnavailableError("Prior message storage is unavailable") from error


def read_prior_messages(
    writes: HostLocalWrites, agent: UUID, authorize: HostScopeCheck
) -> list[dict[str, str]]:
    with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (conn, _):
        try:
            return read_prior_chat(conn, agent)
        except (ValueError, SQLiteError) as error:
            _log.warning("Operator prior conversation unavailable: %s", type(error).__name__)
            return []


def verify_prior_request(query: OperatorTimelinePage, authorize: HostScopeCheck | None) -> None:
    if query.order != "desc" or authorize is None:
        raise ValueError("prior message pages require a descending scoped timeline")
    if query.before_prior_id != "latest" and (
        query.before_id is not None or "after_id" in query.model_fields_set
    ):
        raise ValueError("prior and live cursors must be separate")


async def prior_window_page(
    writes: HostLocalWrites,
    agent: UUID,
    query: OperatorTimelinePage,
    authorize: HostScopeCheck | None,
) -> PriorChatPage:
    cursor = query.before_prior_id
    if cursor is None or authorize is None:
        raise ValueError("prior message page requires an authorized cursor scope")
    return await asyncio.to_thread(read_prior_window, writes, agent, authorize, cursor)


async def prior_timeline_fields(
    writes: HostLocalWrites,
    agent: UUID,
    query: OperatorTimelinePage,
    next_id: int | None,
    authorize: HostScopeCheck | None,
) -> dict[str, object]:
    earliest = next_id is None if query.order == "desc" else query.after_id == 0
    if not earliest or authorize is None:
        return {}
    if query.before_prior_id is not None:
        return dict(await prior_window_page(writes, agent, query, authorize))
    messages = await asyncio.to_thread(read_prior_messages, writes, agent, authorize)
    return {"prior_messages": messages} if messages else {}
