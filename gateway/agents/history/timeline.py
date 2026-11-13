"""Timeline endpoint — /api/agents/{agent_id}/timeline.

Cold-load path only (page mount / agent switch). During a turn the frontend
updates from agent-published `timeline_snapshot` events; this endpoint just
serves the initial full view. Both render through the same
`base.agents.history.timeline.build_timeline_items`, so the cold load and the live
snapshots agree item-for-item.

This is a cold-load checkpoint reader (see `base.agents.history.checkpoint` for the shared
read contract). Read failures return 503; retained compact history has a
separate explicit endpoint and never substitutes for the live checkpoint.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from langchain_core.messages import BaseMessage
from pydantic import BaseModel

from base.agents.history.checkpoint import (
    CheckpointReadError,
    list_compact_boundary_checkpoint_ids,
    load_checkpoint_message_count,
    load_checkpoint_messages,
    load_checkpoint_messages_segment,
)
from base.agents.history.harness_messages import (
    has_harness_messages,
    load_harness_timeline_items,
)
from base.agents.history.timeline import TimelineItem, build_timeline_items, tail_window
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.agent_contract import reads_timeline_from_record
from base.db import Database, agent_exists
from gateway.agents.eval_guard import deny_isolated_result_read
from gateway.agents.history.configuration import request_timeline_read
from gateway.agents.history.cursor import (
    MAX_CURSOR_LENGTH,
    TimelineCursor,
    item_sort_key,
    parse_cursor,
)
from gateway.agents.history.paging import (
    STANDING_HEAD_NOTE_TAGS,
    Row,
    Selection,
    boundary_read_limit,
    depth_allows,
    initial_window,
    older_segment_available,
    window_before,
    window_or_cross,
)
from gateway.agents.history.read_inputs import TimelineRead
from gateway.agents.history.record_timeline import record_window_for
from gateway.agents.state import agent_harness
from gateway.http.config import gateway_state

router = APIRouter()
_log = logging.getLogger(__name__)


class TimelineResponse(BaseModel):
    """Cold-load timeline payload: one window of rendered items + the
    authoritative `msg_count` (len(state.messages)) + `has_more`.

    `msg_count` is surfaced (not inferred frontend-side from max rendered
    msg_idx) so the merge that preserves the single streaming "future
    partial" uses the exact boundary — a trailing message that renders to
    nothing would otherwise make an inferred count too low.

    The endpoint returns only a tail window (newest `limit` items); `before`
    pages further back for scroll-up history. `has_more` reports whether
    older items exist before the returned window.
    """

    items: list[TimelineItem]
    msg_count: int
    has_more: bool


class RetainedTimelineResponse(BaseModel):
    """One retained compact-history window, independent of live state.messages.

    The boundary identity describes the requested retained segment. Historical
    item cursors identify every item's own segment, including a crossed page.
    There is no live message count and these items must not merge into live state.
    """

    boundary_checkpoint_id: str | None
    items: list[TimelineItem]
    has_more: bool


def _read_unavailable(agent_id: int, exc: CheckpointReadError) -> HTTPException:
    _log.warning(
        "timeline checkpoint read unavailable for agent %s: %s (cause %s)",
        agent_id,
        type(exc).__name__,
        type(exc.__cause__).__name__,
    )
    return HTTPException(
        status_code=503, detail=f"Checkpoint history unavailable for agent {agent_id}"
    )


def _load_history_tail(
    db: Database,
    agent_id: int,
    boundary_ids: list[str],
    rank: int,
    limit: int,
    depth: int,
    *,
    read: TimelineRead,
) -> tuple[list[TimelineItem], bool]:
    """Load and window one exact older segment."""
    if rank > len(boundary_ids) or not depth_allows(rank, depth):
        return [], False
    items = _load_history_segment(
        db, agent_id, boundary_ids[rank - 1], rank, read=read, limit=limit
    )
    if not items:
        return [], False
    window, segment_has_more = tail_window(items, limit)
    return window, segment_has_more or older_segment_available(rank, len(boundary_ids), depth)


def _load_history_segment(
    db: Database,
    agent_id: int,
    checkpoint_id: str,
    rank: int,
    *,
    read: TimelineRead,
    limit: int | None = None,
    before: str | None = None,
) -> list[TimelineItem] | None:
    """Load and render one persisted segment; read/render failures stay visible."""
    _ = before
    if limit is None:
        limit = read.default_limit
    try:
        messages = load_checkpoint_messages_segment(db, agent_id, checkpoint_id)
    except CheckpointReadError as exc:
        raise _read_unavailable(agent_id, exc) from exc
    if not messages:
        return None
    prefix = f"s{rank}.{checkpoint_id}"
    items, _ = build_timeline_items(messages, inputs=read.rendering, segment_prefix=prefix)
    return items


def _load_boundary_ids(db: Database, agent_id: int, depth: int) -> list[str]:
    if depth == 0:
        return []
    try:
        return list_compact_boundary_checkpoint_ids(db, agent_id, limit=boundary_read_limit(depth))
    except CheckpointReadError as exc:
        raise _read_unavailable(agent_id, exc) from exc


def _load_current_message_count(db: Database, agent_id: int) -> int:
    try:
        return load_checkpoint_message_count(db, agent_id)
    except CheckpointReadError as exc:
        raise _read_unavailable(agent_id, exc) from exc


def _historical_window(
    db: Database,
    agent_id: int,
    cursor: TimelineCursor,
    limit: int,
    boundary_ids: list[str],
    depth: int,
    *,
    read: TimelineRead,
) -> tuple[list[TimelineItem], bool]:
    """Page one exact boundary; a stale display rank never selects content."""
    checkpoint_id = cursor.checkpoint_id
    if checkpoint_id is None:
        return [], False
    try:
        rank = boundary_ids.index(checkpoint_id) + 1
    except ValueError:
        return [], False
    if not depth_allows(rank, depth):
        return [], False
    segment_items = _load_history_segment(
        db, agent_id, checkpoint_id, rank, read=read, limit=limit, before=cursor.item_id()
    )
    if not segment_items:
        return [], False
    segment_prefix = f"s{rank}.{checkpoint_id}"
    older_available = older_segment_available(rank, len(boundary_ids), depth)
    page = window_or_cross(
        _rows(segment_items),
        cursor.item_id(segment_prefix),
        limit,
        older_available=older_available,
    )
    head = _picked(segment_items, page)
    if not page.crossed:
        return head, page.has_more
    if not older_available:
        return head, False

    # Release the requested segment before materializing the cross-segment
    # target. At most one checkpoint segment is resident during a request.
    del segment_items
    older_window, older_has_more = _load_history_tail(
        db, agent_id, boundary_ids, rank + 1, limit, depth, read=read
    )
    return [*head, *older_window], older_has_more


def load_current_messages(db: Database, agent_id: int) -> list[BaseMessage]:
    """Load live messages once for timeline and composed snapshot reads.

    Failed storage or reconstruction reads remain unavailable rather than
    masquerading as a successfully empty conversation.
    """
    try:
        return load_checkpoint_messages(db, agent_id)
    except CheckpointReadError as exc:
        raise _read_unavailable(agent_id, exc) from exc


def _compact_cutoff(checkpoint_items: Sequence[TimelineItem]) -> str | None:
    for it in checkpoint_items:
        if it.kind == "inbound_compact_summary" and it.created_at:
            return it.created_at
    return None


def _merge_cross_harness_items(
    checkpoint_items: Sequence[TimelineItem],
    harness_items: list[TimelineItem],
) -> list[TimelineItem]:
    if not checkpoint_items:
        return list(harness_items)
    if not harness_items:
        return list(checkpoint_items)

    compact_ts = _compact_cutoff(checkpoint_items)
    if compact_ts is not None:
        harness_items = [
            it for it in harness_items if it.created_at and it.created_at >= compact_ts
        ]
        if not harness_items:
            return list(checkpoint_items)

    prompt_item = (
        checkpoint_items[0]
        if checkpoint_items and checkpoint_items[0].kind == "system_prompt"
        else None
    )
    rest_checkpoint = checkpoint_items[1:] if prompt_item is not None else checkpoint_items
    merged_rest = list(rest_checkpoint) + list(harness_items)
    merged_rest.sort(key=lambda it: it.created_at or "")

    if prompt_item is not None:
        return [prompt_item, *merged_rest]
    return merged_rest


def load_current_timeline_items(
    db: Database,
    agent_id: int,
    *,
    inputs: TimestampPolicy,
    record_items: Sequence[TimelineItem] = (),
) -> list[TimelineItem]:
    with db.connect() as conn:
        harness = agent_harness(conn, agent_id)
        if harness != "meiva":
            from_record = reads_timeline_from_record(harness)
            harness_items = (
                list(record_items) if from_record else load_harness_timeline_items(conn, agent_id)
            )
            if not from_record and not has_harness_messages(conn, agent_id):
                return harness_items
            if from_record:
                return harness_items
            messages = load_current_messages(db, agent_id)
            if not messages:
                return harness_items
            items, _ = build_timeline_items(messages, inputs=inputs)
            return _merge_cross_harness_items(items, harness_items)
        messages = load_current_messages(db, agent_id)
        items, _ = build_timeline_items(messages, inputs=inputs)
        compact_ts = _compact_cutoff(items)
        if not has_harness_messages(conn, agent_id, since=compact_ts):
            return items
        harness_items = load_harness_timeline_items(conn, agent_id, since=compact_ts)
        return _merge_cross_harness_items(items, harness_items)


def _get_agent_harness(request: Request, agent_id: int) -> str:
    with gateway_state(request).db_pool.connection() as conn:
        return agent_harness(conn, agent_id)


def _require_agent(request: Request, agent_id: int) -> None:
    """404 for an agent id with no row."""
    with gateway_state(request).db_pool.connection() as conn:
        if not agent_exists(conn, agent_id):
            raise HTTPException(status_code=404, detail=f"agent {agent_id} not found")


def _current_items(
    request: Request,
    agent_id: int,
    messages: Sequence[BaseMessage],
    limit: int,
    before: str | None,
    *,
    read: TimelineRead,
) -> tuple[list[TimelineItem], int]:
    """The current segment's rendered, hydrated items in item-id order + msg_count."""
    _ = (request, agent_id, limit, before)
    items, msg_count = build_timeline_items(messages, inputs=read.rendering)
    items.sort(key=lambda it: item_sort_key(it.item_id))
    return items, msg_count


def _is_work_item(item: TimelineItem) -> bool:
    return item.kind in {"agent_reasoning", "agent_code", "code_output", "subagent_text"} or (
        item.kind == "agent_chat" and item.user_facing is False
    )


def _is_primary_item(item: TimelineItem) -> bool:
    if item.kind == "agent_chat":
        return item.user_facing is not False
    if item.kind == "inbound_chat":
        return item.source == "user"
    return False


# meiva:note
# The facts the windowing rules read of each rendered item, in order.
def _rows(items: Sequence[TimelineItem]) -> list[Row]:
    return [
        Row(
            item.item_id,
            item.kind,
            item.source in STANDING_HEAD_NOTE_TAGS,
            work=_is_work_item(item),
            primary=_is_primary_item(item),
        )
        for item in items
    ]


# meiva:note
# The items a windowing plan selected, in the plan's order.
def _picked(items: Sequence[TimelineItem], selection: Selection) -> list[TimelineItem]:
    return [items[i] for i in selection.indices]


def _head_response(
    request: Request,
    agent_id: int,
    messages: Sequence[BaseMessage],
    limit: int,
    boundary_ids: list[str],
    *,
    read: TimelineRead,
) -> TimelineResponse:
    """The head window (no cursor) of the current segment."""
    items, msg_count = _current_items(request, agent_id, messages, limit, None, read=read)
    tail, tail_has_more = tail_window(items, limit)
    window = initial_window(
        _rows(items),
        tail_size=len(tail),
        tail_has_more=tail_has_more,
        limit=limit,
        historical_segments_available=bool(boundary_ids),
    )
    return TimelineResponse(
        items=_picked(items, window), msg_count=msg_count, has_more=window.has_more
    )


def head_timeline(
    agent_id: int, request: Request, messages: Sequence[BaseMessage]
) -> TimelineResponse:
    """The default head window ``GET .../timeline`` serves, from loaded messages.

    For a composed read that already holds the live checkpoint's messages
    (``load_current_messages``) so it deserializes the checkpoint once.
    """
    _require_agent(request, agent_id)
    read = request_timeline_read(request)
    limit = read.default_limit
    harness = _get_agent_harness(request, agent_id)
    if harness != "meiva":
        return _external_harness_response(
            request, agent_id, limit, None, None, read=read, preloaded_messages=messages or None
        )
    return _meiva_harness_response(
        request, agent_id, limit, None, None, read=read, preloaded_messages=messages or None
    )


def _current_page_before(
    items: list[TimelineItem],
    cursor: TimelineCursor | None,
    limit: int,
    depth: int,
    boundary_ids: list[str],
    msg_count: int,
) -> TimelineResponse | list[TimelineItem]:
    """A `before=` page of the current segment; the head still to extend with older history
    when the page crosses into a compact-history segment."""
    if cursor is None or cursor.checkpoint_id is not None:
        return TimelineResponse(items=[], msg_count=msg_count, has_more=False)
    # Depth 0 is the compatibility posture: preserve the exact current-
    # segment paging rule, including pages that contain standing context.
    # No boundary query or history branch runs.
    rows = _rows(items)
    if depth == 0:
        window = window_before(rows, cursor.item_id(), limit)
        return TimelineResponse(
            items=_picked(items, window), msg_count=msg_count, has_more=window.has_more
        )
    older_available = bool(boundary_ids) and depth_allows(1, depth)
    page = window_or_cross(rows, cursor.item_id(), limit, older_available=older_available)
    head = _picked(items, page)
    if not page.crossed:
        return TimelineResponse(items=head, msg_count=msg_count, has_more=page.has_more)
    if not older_available:
        return TimelineResponse(items=head, msg_count=msg_count, has_more=False)
    return head


def _historical_response(
    db: Database,
    agent_id: int,
    before: str | None,
    cursor: TimelineCursor | None,
    limit: int,
    boundary_ids: list[str],
    *,
    read: TimelineRead,
) -> TimelineResponse | None:
    """The page of a historical or malformed `before=` request; None for a live-checkpoint read."""
    # Historical pages do not deserialize the live checkpoint. Its exact
    # message count comes from the five-byte channel header instead.
    if before is not None and cursor is None:
        return TimelineResponse(
            items=[], msg_count=_load_current_message_count(db, agent_id), has_more=False
        )
    if cursor is not None and cursor.checkpoint_id is not None:
        window, has_more = _historical_window(
            db, agent_id, cursor, limit, boundary_ids, read.compact_history, read=read
        )
        return TimelineResponse(
            items=window, msg_count=_load_current_message_count(db, agent_id), has_more=has_more
        )
    return None


def _external_harness_page_before(
    request: Request,
    agent_id: int,
    limit: int,
    before: str,
    cursor: TimelineCursor | None,
    harness_items: list[TimelineItem],
    harness_count: int,
    *,
    read: TimelineRead,
    preloaded_messages: Sequence[BaseMessage] | None = None,
    record_more: bool | None = None,
) -> TimelineResponse:
    if cursor is None:
        return TimelineResponse(items=[], msg_count=harness_count, has_more=False)

    db: Database = gateway_state(request).db
    depth = read.compact_history

    if cursor.checkpoint_id is not None:
        boundary_ids = _load_boundary_ids(db, agent_id, depth)
        early = _historical_response(db, agent_id, before, cursor, limit, boundary_ids, read=read)
        if early is not None:
            return early
        return TimelineResponse(items=[], msg_count=harness_count, has_more=False)

    cp_count = _load_current_message_count(db, agent_id)
    if cp_count == 0:
        if not cursor.is_harness:
            return TimelineResponse(items=[], msg_count=harness_count, has_more=False)
        if record_more is not None:
            return TimelineResponse(
                items=harness_items, msg_count=harness_count, has_more=record_more
            )
        window = window_before(_rows(harness_items), cursor.item_id(), limit)
        return TimelineResponse(
            items=_picked(harness_items, window),
            msg_count=harness_count,
            has_more=window.has_more,
        )

    messages = (
        preloaded_messages
        if preloaded_messages is not None
        else load_current_messages(db, agent_id)
    )
    items_cp, msg_count = _current_items(request, agent_id, messages, limit, before, read=read)
    boundary_ids = _load_boundary_ids(db, agent_id, depth)
    merged = _merge_cross_harness_items(items_cp, harness_items)
    total_msg_count = harness_count + msg_count
    if record_more is not None and cursor.is_harness:
        picked, more = tail_window(merged, limit)
        return TimelineResponse(
            items=picked, msg_count=total_msg_count, has_more=more or record_more
        )
    paged = _current_page_before(merged, cursor, limit, depth, boundary_ids, total_msg_count)
    if isinstance(paged, TimelineResponse):
        return paged
    del messages, items_cp, merged
    older_window, has_more = _load_history_tail(
        db, agent_id, boundary_ids, 1, limit, depth, read=read
    )
    return TimelineResponse(
        items=[*paged, *older_window], msg_count=total_msg_count, has_more=has_more
    )


def _external_harness_head(
    request: Request,
    agent_id: int,
    limit: int,
    harness_items: list[TimelineItem],
    harness_count: int,
    *,
    read: TimelineRead,
    preloaded_messages: Sequence[BaseMessage] | None = None,
    record_more: bool | None = None,
) -> TimelineResponse:
    db: Database = gateway_state(request).db
    cp_count = _load_current_message_count(db, agent_id)
    if cp_count == 0 and record_more is not None:
        return TimelineResponse(items=harness_items, msg_count=harness_count, has_more=record_more)
    if cp_count == 0:
        tail, tail_has_more = tail_window(harness_items, limit)
        window = initial_window(
            _rows(harness_items),
            tail_size=len(tail),
            tail_has_more=tail_has_more,
            limit=limit,
            historical_segments_available=False,
        )
        return TimelineResponse(
            items=_picked(harness_items, window), msg_count=harness_count, has_more=window.has_more
        )

    messages = (
        preloaded_messages
        if preloaded_messages is not None
        else load_current_messages(db, agent_id)
    )
    items_cp, msg_count = _current_items(request, agent_id, messages, limit, None, read=read)
    boundary_ids = _load_boundary_ids(db, agent_id, read.compact_history)
    merged = _merge_cross_harness_items(items_cp, harness_items)
    tail, tail_has_more = tail_window(merged, limit)
    window = initial_window(
        _rows(merged),
        tail_size=len(tail),
        tail_has_more=tail_has_more,
        limit=limit,
        historical_segments_available=bool(boundary_ids),
    )
    return TimelineResponse(
        items=_picked(merged, window),
        msg_count=harness_count + msg_count,
        has_more=window.has_more or bool(record_more),
    )


def _external_harness_response(
    request: Request,
    agent_id: int,
    limit: int,
    before: str | None,
    cursor: TimelineCursor | None,
    *,
    read: TimelineRead,
    preloaded_messages: Sequence[BaseMessage] | None = None,
) -> TimelineResponse:
    harness = _get_agent_harness(request, agent_id)
    record_more: bool | None = None
    if reads_timeline_from_record(harness):
        harness_items, harness_count, record_more = record_window_for(
            request, agent_id, harness, limit, before, cursor
        )
        return TimelineResponse(items=harness_items, msg_count=harness_count, has_more=record_more)
    with gateway_state(request).db_pool.connection() as conn:
        harness_items = load_harness_timeline_items(conn, agent_id)
        harness_count = len(harness_items)

    if before is not None:
        return _external_harness_page_before(
            request,
            agent_id,
            limit,
            before,
            cursor,
            harness_items,
            harness_count,
            read=read,
            preloaded_messages=preloaded_messages,
            record_more=record_more,
        )

    return _external_harness_head(
        request,
        agent_id,
        limit,
        harness_items,
        harness_count,
        read=read,
        preloaded_messages=preloaded_messages,
        record_more=record_more,
    )


def _meiva_harness_response(
    request: Request,
    agent_id: int,
    limit: int,
    before: str | None,
    cursor: TimelineCursor | None,
    *,
    read: TimelineRead,
    preloaded_messages: Sequence[BaseMessage] | None = None,
) -> TimelineResponse:
    depth = read.compact_history
    db: Database = gateway_state(request).db
    boundary_ids = _load_boundary_ids(db, agent_id, depth)

    early = _historical_response(db, agent_id, before, cursor, limit, boundary_ids, read=read)
    if early is not None:
        return early

    messages = (
        preloaded_messages
        if preloaded_messages is not None
        else load_current_messages(db, agent_id)
    )
    items_cp, msg_count = _current_items(request, agent_id, messages, limit, before, read=read)
    compact_ts = _compact_cutoff(items_cp)

    with gateway_state(request).db_pool.connection() as conn:
        has_harness = has_harness_messages(conn, agent_id, since=compact_ts)

    if not has_harness:
        if before is None:
            return _head_response(request, agent_id, messages, limit, boundary_ids, read=read)
        paged = _current_page_before(items_cp, cursor, limit, depth, boundary_ids, msg_count)
        if isinstance(paged, TimelineResponse):
            return paged
        del messages, items_cp
        older_window, has_more = _load_history_tail(
            db, agent_id, boundary_ids, 1, limit, depth, read=read
        )
        return TimelineResponse(
            items=[*paged, *older_window], msg_count=msg_count, has_more=has_more
        )

    with gateway_state(request).db_pool.connection() as conn:
        items_harness = load_harness_timeline_items(conn, agent_id, since=compact_ts)
    merged = _merge_cross_harness_items(items_cp, items_harness)

    if before is None:
        tail, tail_has_more = tail_window(merged, limit)
        window = initial_window(
            _rows(merged),
            tail_size=len(tail),
            tail_has_more=tail_has_more,
            limit=limit,
            historical_segments_available=bool(boundary_ids),
        )
        return TimelineResponse(
            items=_picked(merged, window), msg_count=msg_count, has_more=window.has_more
        )

    rows = _rows(merged)
    older_available = bool(boundary_ids) and depth_allows(1, depth)
    page = window_or_cross(
        rows, cursor.item_id() if cursor else "", limit, older_available=older_available
    )
    head = _picked(merged, page)
    if not page.crossed:
        return TimelineResponse(items=head, msg_count=msg_count, has_more=page.has_more)
    if not older_available:
        return TimelineResponse(items=head, msg_count=msg_count, has_more=False)
    del messages, items_cp, items_harness, merged
    older_window, has_more = _load_history_tail(
        db, agent_id, boundary_ids, 1, limit, depth, read=read
    )
    return TimelineResponse(items=[*head, *older_window], msg_count=msg_count, has_more=has_more)


@router.get("/api/agents/{agent_id}/timeline", dependencies=[Depends(deny_isolated_result_read)])
def get_timeline(
    agent_id: int,
    request: Request,
    # `limit`'s range stays a protective constant (import-time Query bound;
    # an earlier task exception inventory); the default *window* is
    # display.timeline_default_limit.
    limit: int | None = Query(default=None, ge=1, le=1000),
    before: str | None = Query(default=None),
) -> TimelineResponse:
    """Timeline = raw view of LangGraph state.messages, one window at a time.

    Default (no `before`) returns the newest `limit` items; an omitted
    `limit` resolves to the configured `display.timeline_default_limit`
    (50 by default). Pass
    `before=<oldest item_id you hold>` to fetch the previous window for
    scroll-up history loading. `has_more` reports whether older items exist
    before the returned window.

    One checkpoint segment is built at a time; windowing trims the payload +
    the frontend render. A checkpoint read failure returns 503. Retained
    compact boundaries remain independently readable via /timeline/retained.
    """
    read = request_timeline_read(request)
    if limit is None:
        limit = read.default_limit
    cursor = parse_cursor(before) if before is not None else None
    _require_agent(request, agent_id)
    harness = _get_agent_harness(request, agent_id)
    if harness != "meiva":
        return _external_harness_response(request, agent_id, limit, before, cursor, read=read)
    return _meiva_harness_response(request, agent_id, limit, before, cursor, read=read)


def _retained_cursor(before: str | None, checkpoint_id: str | None) -> TimelineCursor | None:
    if before is None:
        return None
    cursor = parse_cursor(before)
    if cursor is None or cursor.checkpoint_id is None:
        raise HTTPException(status_code=400, detail="Retained history requires a historical cursor")
    if checkpoint_id is not None and cursor.checkpoint_id != checkpoint_id:
        raise HTTPException(status_code=400, detail="Retained boundary and cursor do not match")
    return cursor


@router.get(
    "/api/agents/{agent_id}/timeline/retained", dependencies=[Depends(deny_isolated_result_read)]
)
def get_retained_timeline(
    agent_id: int,
    request: Request,
    limit: int | None = Query(default=None, ge=1, le=1000),
    checkpoint_id: str | None = Query(default=None, max_length=MAX_CURSOR_LENGTH),
    before: str | None = Query(default=None, max_length=MAX_CURSOR_LENGTH),
) -> RetainedTimelineResponse:
    """Read retained compact history explicitly, without reading the live head.

    Omit checkpoint_id for the newest retained boundary, or select an exact
    retained boundary. Page using the oldest returned historical item_id.
    Never resumes, rewrites, or repairs the agent's execution checkpoint.
    """
    with gateway_state(request).db_pool.connection() as conn:
        if not agent_exists(conn, agent_id):
            raise HTTPException(status_code=404, detail=f"agent {agent_id} not found")
    db: Database = gateway_state(request).db
    read = request_timeline_read(request)
    depth = read.compact_history
    boundary_ids = _load_boundary_ids(db, agent_id, depth)
    cursor = _retained_cursor(before, checkpoint_id)
    selected = cursor.checkpoint_id if cursor is not None else checkpoint_id
    if selected is None and not boundary_ids:
        return RetainedTimelineResponse(boundary_checkpoint_id=None, items=[], has_more=False)
    selected = selected or boundary_ids[0]
    if selected not in boundary_ids:
        raise HTTPException(status_code=404, detail="Retained compact boundary not found")
    if limit is None:
        limit = read.default_limit
    if cursor is not None:
        items, has_more = _historical_window(
            db, agent_id, cursor, limit, boundary_ids, depth, read=read
        )
    else:
        rank = boundary_ids.index(selected) + 1
        items, has_more = _load_history_tail(
            db, agent_id, boundary_ids, rank, limit, depth, read=read
        )
    return RetainedTimelineResponse(boundary_checkpoint_id=selected, items=items, has_more=has_more)
