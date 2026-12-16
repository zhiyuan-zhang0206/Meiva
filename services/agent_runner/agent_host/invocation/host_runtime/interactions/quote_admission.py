import asyncio
import json
from collections.abc import Mapping, Sequence
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from base.agents.inbox.host_write import OriginPrincipal
from base.agents.inbox.sqlite_store import read_inbound_fact
from base.agents.incarnation.prior_messages import read_prior_chat_role
from base.agents.messages.quote import HostChatQuote, quoted_context
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_store import has_published_reply
from services.agent_runner.agent_host.invocation.host_turn_types import HostScopeCheck

_PRIOR_PREFIX = "host-prior"
_LIVE_PREFIX = "host-live"
_USER_HISTORY_KINDS = frozenset({"input", "inbound_chat"})
_NON_QUOTABLE_HISTORY_KINDS = frozenset({"turn_opened", "turn_ended", "compact", "attachment"})


def _table_exists(conn: Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def _valid_imported_history_quote(conn: Connection, quote: HostChatQuote) -> bool:
    source_id = quote.source_item_id
    if quote.role == "assistant" and _table_exists(conn, "agent_publications"):
        if (
            object_of(
                conn.execute(
                    """
                    SELECT 1 FROM agent_publications
                    WHERE source_key = ? AND (content IS NOT NULL OR runtime_source_key IS NOT NULL)
                    LIMIT 1
                    """,
                    (source_id,),
                ).fetchone
            )
            is not None
        ):
            return True
        if source_id.isascii() and source_id.isdecimal():
            pub_id = int(source_id)
            if (
                0 < pub_id <= MAX_SEQ
                and str(pub_id) == source_id
                and object_of(
                    conn.execute(
                        """
                        SELECT 1 FROM agent_publications
                        WHERE id = ? AND (content IS NOT NULL OR runtime_source_key IS NOT NULL)
                        LIMIT 1
                        """,
                        (pub_id,),
                    ).fetchone
                )
                is not None
            ):
                return True
    if _table_exists(conn, "legacy_offline_facts"):
        event_row = object_of(
            conn.execute(
                """
                SELECT source_json FROM legacy_offline_facts
                WHERE source_table = 'agent_runtime_events'
                  AND json_extract(source_json, '$.source_key') = ?
                LIMIT 1
                """,
                (source_id,),
            ).fetchone
        )
        match event_row:
            case (str() as raw_json,):
                parsed = object_of(json.loads, raw_json)
                if is_object_dict(parsed):
                    kind = parsed.get("kind")
                    if isinstance(kind, str) and kind not in _NON_QUOTABLE_HISTORY_KINDS:
                        expected_role: Literal["user", "assistant"] = (
                            "user" if kind in _USER_HISTORY_KINDS else "assistant"
                        )
                        return quote.role == expected_role
            case _:
                pass
        if (
            quote.role == "assistant"
            and object_of(
                conn.execute(
                    """
                    SELECT 1 FROM legacy_offline_facts
                    WHERE source_table = 'agent_publications'
                      AND json_extract(source_json, '$.source_key') = ?
                    LIMIT 1
                    """,
                    (source_id,),
                ).fetchone
            )
            is not None
        ):
            return True
    return False


async def valid_host_quote(
    writes: HostLocalWrites,
    operator: OriginPrincipal,
    agent: UUID,
    generation: int,
    quote: HostChatQuote,
    authorize: HostScopeCheck,
) -> bool:
    _ = operator
    locator = quote.source_item_id.split(":", 5)
    if len(locator) == 3 and locator[0] == _PRIOR_PREFIX and locator[1] == str(agent):

        def prior_role() -> Literal["user", "assistant"] | None:
            with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
                conn,
                _,
            ):
                return read_prior_chat_role(conn, agent, generation, locator[2])

        return await asyncio.to_thread(prior_role) == quote.role

    if locator[0] == _LIVE_PREFIX:
        if (
            len(locator) < 5
            or locator[1:3] != [str(agent), str(generation)]
            or not locator[3].isascii()
            or not locator[3].isdecimal()
        ):
            return False
        inbox_id = int(locator[3])
        if not 0 < inbox_id <= MAX_SEQ or str(inbox_id) != locator[3]:
            return False

        is_work = len(locator) == 6 and locator[4] == "work" and bool(locator[5])
        if is_work:
            if quote.role != "assistant":
                return False
            work_item_id = locator[5]

            def current_work_step() -> bool:
                with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
                    conn,
                    state,
                ):
                    fact = read_inbound_fact(conn, agent, inbox_id)
                    if (
                        state.placement.generation != generation
                        or fact is None
                        or fact.receipt.generation != generation
                    ):
                        return False
                    return _has_work_step(conn, generation, inbox_id, work_item_id)

            return await asyncio.to_thread(current_work_step)

        if len(locator) != 5 or (locator[4], quote.role) not in {
            ("0", "user"),
            ("1", "assistant"),
        }:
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
                    return True
                return has_published_reply(conn, fact, generation)

        return await asyncio.to_thread(current_message)

    def imported_history() -> bool:
        with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            state,
        ):
            if state.placement.generation != generation:
                return False
            return _valid_imported_history_quote(conn, quote)

    return await asyncio.to_thread(imported_history)


def _has_work_step(conn: Connection, generation: int, inbox_id: int, item_id: str) -> bool:
    if not item_id or not _table_exists(conn, "host_turn_work_items"):
        return False
    return (
        object_of(
            conn.execute(
                """
                SELECT 1 FROM host_turn_work_items
                WHERE generation = ? AND inbox_id = ? AND item_id = ?
                """,
                (generation, inbox_id, item_id),
            ).fetchone
        )
        is not None
    )


def parse_external_quote(quote_json: str | None) -> HostChatQuote | None:
    if quote_json is None:
        return None
    return HostChatQuote.model_validate_json(quote_json)


def format_external_inbox_content(content: str, quote_json: str | None) -> str:
    return quoted_context(content, parse_external_quote(quote_json))


def valid_external_quote(
    entries: Sequence[Mapping[str, object]], agent_uuid: str, quote: HostChatQuote
) -> bool:
    parts = quote.source_item_id.split(":", 5)
    if (
        len(parts) < 5
        or parts[0] != _LIVE_PREFIX
        or parts[1] != agent_uuid
        or parts[2] != "0"
        or not parts[3].isascii()
        or not parts[3].isdecimal()
    ):
        return False
    seq_id = int(parts[3])
    if seq_id <= 0 or str(seq_id) != parts[3]:
        return False
    target = next((row for row in entries if row.get("inbox_id") == seq_id), None)
    if target is None:
        return False
    if len(parts) == 6 and parts[4] == "work" and parts[5]:
        if quote.role != "assistant":
            return False
        work_items = target.get("work_items")
        return is_object_list(work_items) and any(
            is_object_dict(step) and step.get("item_id") == parts[5] for step in work_items
        )
    if len(parts) != 5:
        return False
    if parts[4] == "0":
        return (
            quote.role == "user"
            and target.get("entry_kind") != "display_to_user"
            and isinstance(target.get("input"), str)
            and bool(target.get("input"))
        )
    return parts[4] == "1" and quote.role == "assistant" and target.get("reply") is not None


def check_external_send_quote(
    conn: Connection,
    entries: Sequence[Mapping[str, object]],
    id_map: Mapping[int, int],
    agent_uuid: str,
    op_key: str,
    quote: HostChatQuote,
) -> tuple[int, int, bool] | bool | None:
    existing = object_of(
        conn.execute(
            "SELECT id FROM external_agent_inbox WHERE agent_uuid = ? AND operation_key = ?",
            (agent_uuid, op_key),
        ).fetchone
    )
    if isinstance(existing, tuple) and existing and isinstance(existing[0], int):
        return existing[0], id_map.get(existing[0], existing[0]), False
    return True if valid_external_quote(entries, agent_uuid, quote) else None
