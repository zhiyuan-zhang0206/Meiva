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
