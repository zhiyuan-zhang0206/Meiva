"""Validate the durable sources attached to Host quotes."""

from __future__ import annotations

import asyncio
import posixpath
from pathlib import PurePosixPath
from urllib.parse import urlsplit
from uuid import UUID

from base.api_contracts.conversation.inbox.quote import (
    HostChatQuote,
    HostFileQuote,
    HostMessageQuote,
)
from base.api_contracts.conversation.timeline.timeline_v4 import (
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemV4,
)
from mmhr.agent_host.invocation.host_local import HostLocalWrites
from mmhr.domain.inbox.host_write import OriginPrincipal
from mmhr.domain.timeline.v4_store import TimelineStoreV4
from mmhr.domain.timeline.visibility import evaluate_assistant_visibility

_STORE = TimelineStoreV4()


def _valid_workspace_file_path(raw: str) -> bool:
    if not raw or not raw.strip() or not raw.isprintable():
        return False
    if "\\" in raw or "//" in raw or raw.startswith(("/", "~")):
        return False
    if urlsplit(raw).scheme:
        return False
    if ".." in PurePosixPath(raw).parts:
        return False
    normalized = posixpath.normpath(raw)
    return normalized not in ("", ".", "..") and not normalized.startswith("../")


def _is_admissible_file_source(item: TimelineItemV4 | None) -> bool:
    if item is None or item.body_state is TimelineBodyState.UNAVAILABLE:
        return False
    if item.kind is TimelineItemKind.ASSISTANT_MESSAGE:
        return evaluate_assistant_visibility(item).user_facing
    return item.kind in (
        TimelineItemKind.USER_MESSAGE,
        TimelineItemKind.SYSTEM_NOTE,
        TimelineItemKind.REASONING,
        TimelineItemKind.TOOL_CALL,
        TimelineItemKind.TOOL_CALL_OUTPUT,
    )


# What a person or a peer said to the Agent, though the Agent reads it as a system note.
_INBOUND_NOTES = frozenset({"peer_message", "question_answer"})


def _is_admissible_message_quote(item: TimelineItemV4 | None, quote: HostMessageQuote) -> bool:
    if item is None or item.body_state is TimelineBodyState.UNAVAILABLE:
        return False
    if quote.role == "user":
        return item.kind is TimelineItemKind.USER_MESSAGE or (
            item.kind is TimelineItemKind.SYSTEM_NOTE and item.note_type in _INBOUND_NOTES
        )
    if item.kind is TimelineItemKind.ASSISTANT_MESSAGE:
        return evaluate_assistant_visibility(item).user_facing
    if item.kind is TimelineItemKind.SYSTEM_NOTE:
        return item.note_type not in _INBOUND_NOTES
    return item.kind in (
        TimelineItemKind.REASONING,
        TimelineItemKind.TOOL_CALL,
        TimelineItemKind.TOOL_CALL_OUTPUT,
    )


async def valid_host_quote(
    writes: HostLocalWrites,
    user: OriginPrincipal,
    agent: UUID,
    quote: HostChatQuote,
) -> bool:
    _ = user
    if isinstance(quote, HostFileQuote):
        source_item_id = quote.source_item_id
        if source_item_id is None:
            return quote.via is None and _valid_workspace_file_path(quote.path)

        def check_file_source() -> bool:
            with writes.local_turn_transaction(agent, write=False) as (conn, _):
                return _is_admissible_file_source(_STORE.get_record_item(conn, source_item_id))

        return await asyncio.to_thread(check_file_source)

    source_item_id = quote.source_item_id
    if source_item_id is None:
        return True

    def check() -> bool:
        with writes.local_turn_transaction(agent, write=False) as (conn, _):
            return _is_admissible_message_quote(_STORE.get_record_item(conn, source_item_id), quote)

    return await asyncio.to_thread(check)
