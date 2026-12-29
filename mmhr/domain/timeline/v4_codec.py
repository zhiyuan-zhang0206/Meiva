"""Pure Timeline v4 row decoding, page-budget trimming, and query-argument checks."""

from __future__ import annotations

from typing import TypeGuard

from base.api_contracts.conversation.timeline.timeline_v4 import (
    MAX_TIMELINE_PAGE_LIMIT,
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
    TimelineItemV4,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from mmhr.domain.timeline.visibility import evaluate_assistant_visibility

SELECT_COLUMNS = (
    "seq, rev, item_id, turn_id, parent_item_id, kind, status, note_type, "
    "note_harness, source, show_timestamp, payload, body_state, "
    "created_at, started_at, ended_at, inbox_id, meta_json, source_key"
)


def _optional_str(value: object, name: str) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise TypeError(f"Expected str or None for {name}")


def _optional_int(value: object, name: str) -> int | None:
    if value is None or type(value) is int:
        return value
    raise TypeError(f"Expected int or None for {name}")


def _is_row_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _require_str(value: object, name: str) -> str:
    if isinstance(value, str):
        return value
    raise TypeError(f"Expected str for {name}")


def _require_int(value: object, name: str) -> int:
    if type(value) is int:
        return value
    raise TypeError(f"Expected int for {name}")


def _require_flag(value: object, name: str) -> bool:
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise TypeError(f"Expected 0 or 1 for {name}")


def _optional_harness(value: object) -> Harness | None:
    if value is None:
        return None
    return Harness(_require_str(value, "note_harness"))


def row_to_item(row: object) -> tuple[TimelineItemV4, str | None]:
    """Decode one 19-column `timeline_items` SQLite row tuple into `(item, source_key)`."""
    if not _is_row_tuple(row) or len(row) != 19:
        raise TypeError("Malformed timeline_items row")
    (
        seq,
        rev,
        item_id,
        turn_id,
        parent_item_id,
        kind,
        status,
        note_type,
        note_harness,
        source,
        show_timestamp,
        payload,
        body_state,
        created_at,
        started_at,
        ended_at,
        inbox_id,
        meta_json,
        source_key,
    ) = row
    item = TimelineItemV4(
        seq=str(_require_int(seq, "seq")),
        rev=str(_require_int(rev, "rev")),
        item_id=_require_str(item_id, "item_id"),
        turn_id=_optional_str(turn_id, "turn_id"),
        parent_item_id=_optional_str(parent_item_id, "parent_item_id"),
        kind=TimelineItemKind(_require_str(kind, "kind")),
        status=TimelineItemStatus(_require_str(status, "status")),
        note_type=_optional_str(note_type, "note_type"),
        note_harness=_optional_harness(note_harness),
        source=_optional_str(source, "source"),
        show_timestamp=_require_flag(show_timestamp, "show_timestamp"),
        payload=_require_str(payload, "payload"),
        body_state=TimelineBodyState(_require_str(body_state, "body_state")),
        created_at=_optional_str(created_at, "created_at"),
        started_at=_optional_str(started_at, "started_at"),
        ended_at=_optional_str(ended_at, "ended_at"),
        inbox_id=_optional_int(inbox_id, "inbox_id"),
        meta=TimelineItemMeta.model_validate_json(_require_str(meta_json, "meta_json")),
    )
    return item, _optional_str(source_key, "source_key")


def trim_to_budget(
    items: list[TimelineItemV4], max_bytes: int
) -> tuple[list[TimelineItemV4], bool]:
    """Keep leading items while their serialized UTF-8 byte count stays within `max_bytes`."""
    kept: list[TimelineItemV4] = []
    used = 0
    for item in items:
        size = len(item.model_dump_json().encode("utf-8"))
        if kept and used + size > max_bytes:
            return kept, True
        kept.append(item)
        used += size
    return kept, False


def validate_page_args(
    *, before_seq: int | None, after_seq: int | None, limit: int, max_bytes: int
) -> None:
    """Validate mutually exclusive pagination cursors and page bounds."""
    if before_seq is not None and after_seq is not None:
        raise ValueError("before_seq and after_seq are mutually exclusive")
    if before_seq is not None and before_seq <= 0:
        raise ValueError("before_seq must be positive")
    if after_seq is not None and after_seq < 0:
        raise ValueError("after_seq must be non-negative")
    if not 1 <= limit <= MAX_TIMELINE_PAGE_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_TIMELINE_PAGE_LIMIT}")
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")


def seq_of(row: object) -> int:
    """Extract the integer `seq` column from a raw `timeline_items` row tuple."""
    if not _is_row_tuple(row):
        raise TypeError("Malformed timeline_items row")
    return _require_int(row[0], "seq")


def is_for_user(item: TimelineItemV4) -> bool:
    """Whether this assistant message counts towards what the user has not read."""
    return (
        evaluate_assistant_visibility(item).user_facing
        or item.body_state is TimelineBodyState.UNAVAILABLE
    )
