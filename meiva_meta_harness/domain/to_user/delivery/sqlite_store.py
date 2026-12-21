"""Publication persistence backed directly by Timeline v4 `timeline_items`."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Final, Literal

from base.api_contracts.conversation.timeline_v4 import (
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemStatus,
    TimelineItemV4,
)
from base.api_contracts.conversation.user_delivery import PublishMessage
from meiva_meta_harness.domain.timeline.mapping import publication_item_write
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4

PublicationMode = Literal["naive", "prefix", "bridge"]
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
MAX_PUBLICATION_ID: Final = 2**63 - 1
_STORE: Final = TimelineStoreV4()


class PublicationKeyConflictError(ValueError):
    def __init__(self, publication_id: int) -> None:
        self.publication_id = publication_id
        super().__init__("This publication key already identifies a different publication")


class PublicationIdExhaustedError(RuntimeError): ...


@dataclass(frozen=True, slots=True)
class StoredPublication:
    id: int
    source_key: str
    mode: PublicationMode
    created_at: datetime
    item_id: str = ""
    content: str | None = None
    suggestions: tuple[str, ...] = ()
    replayed: bool = False


def latest_publication_id(conn: sqlite3.Connection) -> int:
    return _STORE.latest_assistant_message_seq(conn, user_facing_only=True)


def latest_publication_seq(conn: sqlite3.Connection) -> int:
    return _STORE.latest_assistant_message_seq(conn, user_facing_only=True)


def timeline_head_seq(conn: sqlite3.Connection) -> int:
    return _STORE.latest_item_seq(conn)


def has_publication_reference(conn: sqlite3.Connection, reference: str) -> bool:
    """Check an assistant message publication key, item_id, or seq for a quotable body."""
    return _STORE.has_publication_reference(conn, reference)


def append_inline_publication(
    conn: sqlite3.Connection,
    key: str,
    content: str,
    *,
    created_at: datetime,
    suggestions: tuple[str, ...] = (),
) -> StoredPublication:
    if not isinstance(key, str) or not key:
        raise ValueError("A publication needs a business key")
    if created_at.utcoffset() is None:
        raise ValueError("A publication needs a timestamp with a valid UTC offset")
    message = PublishMessage(content=content, suggestions=list(suggestions))
    if message.content != content:
        raise ValueError("Malformed publication")
    canonical_at = created_at.astimezone(UTC)
    existing = _STORE.get_item_by_source_key(conn, key)
    wanted = StoredPublication(
        0,
        key,
        "naive",
        canonical_at,
        item_id=f"pub:{key}",
        content=content,
        suggestions=tuple(suggestions),
    )
    if existing is not None:
        stored = _from_item(existing, key)
        if replace(stored, id=0, created_at=_EPOCH, item_id="") != replace(
            wanted, id=0, created_at=_EPOCH, item_id=""
        ):
            raise PublicationKeyConflictError(stored.id)
        return replace(stored, replayed=True)
    if _STORE.latest_item_seq(conn) >= MAX_PUBLICATION_ID:
        raise PublicationIdExhaustedError("No publication id is left after the imported maximum")
    item = _STORE.append_item(
        conn,
        publication_item_write(
            item_id=f"pub:{key}",
            source_key=key,
            content=content,
            created_at=canonical_at,
            reply_mode="naive",
            suggestions=tuple(suggestions),
            status=TimelineItemStatus.COMPLETED,
            body_state=TimelineBodyState.AVAILABLE,
        ),
    )
    return _from_item(item, key)


def publication_by_key(conn: sqlite3.Connection, key: str) -> StoredPublication | None:
    item = _STORE.get_item_by_source_key(conn, key)
    if item is None or item.kind is not TimelineItemKind.ASSISTANT_MESSAGE:
        return None
    return _from_item(item, key)


def publication_by_id(conn: sqlite3.Connection, publication_id: int) -> StoredPublication | None:
    item = _STORE.get_item_by_seq(conn, publication_id)
    if item is None or item.kind is not TimelineItemKind.ASSISTANT_MESSAGE:
        return None
    source_key = item.meta.legacy_ref or item.item_id
    return _from_item(item, source_key)


def _from_item(item: TimelineItemV4, source_key: str) -> StoredPublication:
    mode: PublicationMode = item.meta.reply_mode or "naive"
    return StoredPublication(
        id=int(item.seq),
        source_key=source_key,
        mode=mode,
        created_at=datetime.fromisoformat(item.created_at) if item.created_at else _EPOCH,
        item_id=item.item_id,
        content=item.payload if item.body_state is not TimelineBodyState.UNAVAILABLE else None,
        suggestions=item.meta.suggestions or (),
    )
