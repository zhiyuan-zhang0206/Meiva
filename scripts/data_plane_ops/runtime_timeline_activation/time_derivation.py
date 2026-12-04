from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID

from base.agents.history.timeline_item import ResolvedTimelineBody
from base.agents.runtime_events import reader
from base.agents.runtime_events.timing import TurnTiming
from base.api_contracts.runtime_event import (
    RuntimeBodyState,
    parse_utc_ms,
    truncate_utc_ms,
)

INTERVAL_KINDS = frozenset({"reasoning", "tool_call", "tool_result", "reply"})


def normalize_db_ts(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def is_missing_time(row: reader.EventRow) -> bool:
    return row.started_at is None or row.ended_at is None


def has_body_locator(row: reader.EventRow) -> bool:
    return (row.checkpoint_id is not None and row.end_pos is not None) or (
        row.binding_id is not None
    )


def parse_item_ts(body: ResolvedTimelineBody | None) -> tuple[datetime | None, str | None]:
    if body is None:
        return None, "unresolved"
    if body.body_state is not RuntimeBodyState.AVAILABLE:
        return None, body.body_state.value
    if body.item is None:
        return None, "missing_item"
    if not body.item.created_at:
        return None, "missing_created_at"
    try:
        return parse_utc_ms(body.item.created_at), None
    except ValueError:
        return None, "invalid_created_at"


def _row_date_bucket(
    row: reader.EventRow,
    epoch_starts: Mapping[int, datetime],
    *,
    turn_date: str | None = None,
) -> str:
    if row.started_at is not None:
        return normalize_db_ts(row.started_at).strftime("%Y-%m-%d")
    if turn_date is not None:
        return turn_date
    epoch_start = epoch_starts.get(row.epoch)
    if epoch_start is not None:
        return normalize_db_ts(epoch_start).strftime("%Y-%m-%d")
    return "unknown"


def select_work(
    rows: Sequence[reader.EventRow],
) -> tuple[
    list[list[reader.EventRow]],
    list[reader.EventRow],
    list[reader.EventRow],
    int,
]:
    turns_by_id: dict[UUID, list[reader.EventRow]] = defaultdict(list)
    turn_order: list[UUID] = []
    orphan_rows: list[reader.EventRow] = []
    for row in rows:
        if row.turn_id is None:
            orphan_rows.append(row)
            continue
        if row.turn_id not in turns_by_id:
            turn_order.append(row.turn_id)
        turns_by_id[row.turn_id].append(row)

    selected_turns: list[list[reader.EventRow]] = []
    selected_orphans: list[reader.EventRow] = []
    selected_body_rows: list[reader.EventRow] = []
    skipped = 0

    for turn_id in turn_order:
        group = turns_by_id[turn_id]
        if not any(is_missing_time(r) for r in group):
            skipped += len(group)
            continue
        selected_turns.append(group)
        selected_body_rows.extend(r for r in group if is_missing_time(r) and has_body_locator(r))

    for row in orphan_rows:
        if not is_missing_time(row):
            skipped += 1
            continue
        selected_orphans.append(row)
        if has_body_locator(row):
            selected_body_rows.append(row)

    return selected_turns, selected_orphans, selected_body_rows, skipped


def _measured_duration(row: reader.EventRow, body: ResolvedTimelineBody | None) -> timedelta | None:
    if body is None or body.item is None:
        return None
    item = body.item
    if row.kind == "reasoning":
        duration_ms = item.reasoning_ms
    elif row.kind == "tool_result" and row.checkpoint_id is not None:
        duration_ms = item.exec_ms
    else:
        return None
    return (
        timedelta(milliseconds=duration_ms)
        if duration_ms is not None and duration_ms >= 0
        else None
    )


def _derive_row_time(
    row: reader.EventRow,
    body: ResolvedTimelineBody | None,
    *,
    timing: TurnTiming | None,
    cursor_known: bool,
    closed: datetime | None,
) -> tuple[tuple[datetime, datetime] | None, str]:
    if not has_body_locator(row):
        return None, "no_body_locator"
    end, reason = parse_item_ts(body)
    if end is None:
        return None, reason or "unresolved"
    if row.kind not in INTERVAL_KINDS:
        return (end, end), ""
    return _derive_interval(row, body, end, timing=timing, cursor_known=cursor_known, closed=closed)


def _derive_interval(
    row: reader.EventRow,
    body: ResolvedTimelineBody | None,
    end: datetime,
    *,
    timing: TurnTiming | None,
    cursor_known: bool,
    closed: datetime | None,
) -> tuple[tuple[datetime, datetime] | None, str]:
    duration = _measured_duration(row, body)
    key = _call_identity(row)
    start = _known_block_start(timing, row.kind, key, cursor_known=cursor_known)
    if duration is not None and row.kind == "reasoning" and row.checkpoint_id is not None:
        return _measured_native_reasoning(start, end, duration)
    if duration is not None and (start is None or row.kind == "reasoning"):
        return (end - duration, end), ""
    if start is None or timing is None:
        return None, "missing_block_start"
    if end < max(start, timing.cursor) or (closed is not None and end > closed):
        return None, "time_out_of_order"
    return timing.complete(row.kind, end, call_key=key), ""


def _measured_native_reasoning(
    start: datetime | None, message_end: datetime, duration: timedelta
) -> tuple[tuple[datetime, datetime] | None, str]:
    if start is None or start + duration > message_end:
        return None, "missing_reasoning_interval"
    return (start, start + duration), ""


def _known_block_start(
    timing: TurnTiming | None, kind: str, key: str | None, *, cursor_known: bool
) -> datetime | None:
    if timing is None:
        return None
    if kind == "tool_result":
        return timing.call_end(key)
    return timing.start_for(kind) if cursor_known else None


def derive_turn_times(
    turn_rows: Sequence[reader.EventRow],
    resolved: Mapping[int, ResolvedTimelineBody],
    epoch_starts: Mapping[int, datetime],
    reasons: Counter[str],
    date_reasons: Counter[tuple[str, str]],
) -> tuple[dict[int, tuple[datetime, datetime]], int]:
    opened = next((row.started_at for row in turn_rows if row.kind == "turn_opened"), None)
    closed = next((row.ended_at for row in turn_rows if row.kind == "turn_ended"), None)
    turn_date = opened.astimezone(UTC).strftime("%Y-%m-%d") if opened is not None else None
    updates: dict[int, tuple[datetime, datetime]] = {}
    timing = TurnTiming(opened) if opened is not None else None
    cursor_known = False
    unresolved = 0
    for row in turn_rows:
        prior = timing.cursor if timing is not None else None
        pair = _stored_times(row)
        if pair is None:
            pair, reason = _derive_row_time(
                row,
                resolved.get(row.seq),
                timing=timing,
                cursor_known=cursor_known,
                closed=closed,
            )
            if pair is None or not _fits_turn(pair, opened=opened, closed=closed, latest=prior):
                unresolved += 1
                reason = reason or "time_out_of_turn"
                reasons[reason] += 1
                date_reasons[
                    (_row_date_bucket(row, epoch_starts, turn_date=turn_date), reason)
                ] += 1
                cursor_known = False
                continue
            updates[row.seq] = pair
        start, end = pair
        if timing is None:
            timing = TurnTiming(start)
        key = _call_identity(row)
        _ = timing.finish(row.kind, start, end, call_key=key)
        cursor_known = True
    return updates, unresolved


def _stored_times(row: reader.EventRow) -> tuple[datetime, datetime] | None:
    if row.started_at is None or row.ended_at is None:
        return None
    return truncate_utc_ms(row.started_at), truncate_utc_ms(row.ended_at)


def _call_identity(row: reader.EventRow) -> str | None:
    return str(row.block_id) if row.block_id is not None else None


def _fits_turn(
    pair: tuple[datetime, datetime],
    *,
    opened: datetime | None,
    closed: datetime | None,
    latest: datetime | None,
) -> bool:
    start, end = pair
    return (
        (opened is None or start >= opened)
        and (closed is None or end <= closed)
        and (latest is None or end >= latest)
    )


def derive_agent_desired_times(
    selected_turns: Sequence[Sequence[reader.EventRow]],
    selected_orphans: Sequence[reader.EventRow],
    resolved: Mapping[int, ResolvedTimelineBody],
    epoch_starts: Mapping[int, datetime],
) -> tuple[dict[int, tuple[datetime, datetime]], int, Counter[str], Counter[tuple[str, str]]]:
    desired: dict[int, tuple[datetime, datetime]] = {}
    reasons: Counter[str] = Counter()
    date_reasons: Counter[tuple[str, str]] = Counter()
    unresolved = 0
    groups = (*selected_turns, *((row,) for row in selected_orphans))
    for group in groups:
        updates, missing = derive_turn_times(group, resolved, epoch_starts, reasons, date_reasons)
        desired.update(updates)
        unresolved += missing
    return desired, unresolved, reasons, date_reasons
