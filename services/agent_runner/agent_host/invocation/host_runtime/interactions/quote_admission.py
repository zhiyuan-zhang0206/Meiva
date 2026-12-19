import asyncio
from sqlite3 import Connection
from typing import Literal, NamedTuple
from uuid import UUID

from base.agents.inbox.host_write import OriginPrincipal
from base.agents.inbox.sqlite_store import read_inbound_fact
from base.agents.incarnation.prior_messages import read_prior_chat_role
from base.agents.messages.quote import HostChatQuote
from base.agents.to_user.delivery.sqlite_store import has_publication_reference
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites, HostScopeCheck
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    has_projected_reply,
    read_projected_turn_for_inbox,
)

_PRIOR_PREFIX = "host-prior"
_LIVE_PREFIX = "host-live"
# A `host-live:` locator keeps a fixed `0` where the retired placement generation stood (see
# `linked_reply`), so quotes already stored in messages stay valid.
_SCOPE = "0"


def _table_exists(conn: Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


class _LiveRef(NamedTuple):
    """A parsed `host-live:<agent>:0:<inbox>:<side>[:<item>]` locator.

    `side` is `"0"` (the input), `"1"` (the reply) or `"work"` (one work step, named by
    `work_item`); a malformed locator parses to no reference at all.
    """

    inbox_id: int
    side: str
    work_item: str


def _live_ref(source_item_id: str, agent: str) -> _LiveRef | None:
    parts = source_item_id.split(":", 5)
    if len(parts) < 5 or parts[0] != _LIVE_PREFIX or parts[1:3] != [agent, _SCOPE]:
        return None
    raw_id = parts[3]
    if not raw_id.isascii() or not raw_id.isdecimal():
        return None
    inbox_id = int(raw_id)
    if inbox_id <= 0 or str(inbox_id) != raw_id:
        return None
    if len(parts) == 6:
        if parts[4] != "work" or not parts[5]:
            return None
        return _LiveRef(inbox_id, "work", parts[5])
    return _LiveRef(inbox_id, parts[4], "") if parts[4] in ("0", "1") else None


def _side_role(side: str) -> Literal["user", "assistant"]:
    return "user" if side == "0" else "assistant"


def _valid_imported_history_quote(conn: Connection, quote: HostChatQuote) -> bool:
    return (
        quote.role == "assistant"
        and _table_exists(conn, "agent_publications")
        and has_publication_reference(conn, quote.source_item_id)
    )


def _valid_live_host_quote(
    writes: HostLocalWrites,
    agent: UUID,
    ref: _LiveRef,
    authorize: HostScopeCheck,
) -> bool:
    with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (conn, _):
        fact = read_inbound_fact(conn, agent, ref.inbox_id)
        if fact is None:
            return False
        if ref.side == "work":
            return _has_work_step(conn, ref.inbox_id, ref.work_item)
        if not fact.content:
            return False
        return ref.side == "0" or has_projected_reply(conn, ref.inbox_id)


async def valid_host_quote(
    writes: HostLocalWrites,
    user: OriginPrincipal,
    agent: UUID,
    quote: HostChatQuote,
    authorize: HostScopeCheck,
) -> bool:
    _ = user
    locator = quote.source_item_id.split(":", 5)
    if len(locator) == 3 and locator[0] == _PRIOR_PREFIX and locator[1] == str(agent):

        def prior_role() -> Literal["user", "assistant"] | None:
            with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
                conn,
                _,
            ):
                return read_prior_chat_role(conn, agent, locator[2])

        return await asyncio.to_thread(prior_role) == quote.role

    if locator[0] == _LIVE_PREFIX:
        ref = _live_ref(quote.source_item_id, str(agent))
        if ref is None or ref.inbox_id > MAX_SEQ or quote.role != _side_role(ref.side):
            return False
        return await asyncio.to_thread(_valid_live_host_quote, writes, agent, ref, authorize)

    attached = (
        len(locator) == 5
        and locator[:3] == ["host-attached", str(agent), "publication"]
        and locator[4] == "1"
        and quote.role == "assistant"
    )
    if locator[0] == "host-attached" and not attached:
        return False

    def imported_history() -> bool:
        with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            if attached:
                return _table_exists(conn, "agent_publications") and has_publication_reference(
                    conn, locator[3]
                )
            return _valid_imported_history_quote(conn, quote)

    return await asyncio.to_thread(imported_history)


def _has_work_step(conn: Connection, inbox_id: int, item_id: str) -> bool:
    if not item_id or not _table_exists(conn, "host_projected_work_steps"):
        return False
    turn = read_projected_turn_for_inbox(conn, inbox_id)
    if turn is None:
        return False
    return (
        object_of(
            conn.execute(
                """
                SELECT 1 FROM host_projected_work_steps
                WHERE turn_key = ? AND item_id = ?
                """,
                (turn.turn_key, item_id),
            ).fetchone
        )
        is not None
    )
