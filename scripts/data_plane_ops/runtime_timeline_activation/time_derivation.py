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

CONTENT_BLOCK_KINDS = frozenset(
    {"input", "reasoning", "tool_call", "tool_result", "reply", "narration", "attachment"}
)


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
    *,
    force: bool,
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
        if not force and not any(is_missing_time(r) for r in group):
            skipped += len(group)
            continue
        selected_turns.append(group)
        selected_body_rows.extend(r for r in group if has_body_locator(r))

    for row in orphan_rows:
        if not force and not is_missing_time(row):
            skipped += 1
            continue
        selected_orphans.append(row)
        if has_body_locator(row):
            selected_body_rows.append(row)

    return selected_turns, selected_orphans, selected_body_rows, skipped


def _collect_turn_timestamps(
    turn_rows: Sequence[reader.EventRow],
    resolved: Mapping[int, ResolvedTimelineBody],
) -> tuple[dict[int, datetime], dict[int, str]]:
    parsed: dict[int, datetime] = {}
    errors: dict[int, str] = {}
    for row in turn_rows:
        if not has_body_locator(row):
            continue
        ts, err = parse_item_ts(resolved.get(row.seq))
        if ts is not None:
            parsed[row.seq] = ts
        elif err is not None:
            errors[row.seq] = err
    return parsed, errors


def _infer_turn_started_at(
    turn_rows: Sequence[reader.EventRow],
    parsed_by_seq: Mapping[int, datetime],
    resolved: Mapping[int, ResolvedTimelineBody],
    opened_row: reader.EventRow | None,
) -> datetime:
    if opened_row is not None and opened_row.started_at is not None:
        return truncate_utc_ms(opened_row.started_at)
    first_resolved = next(r for r in turn_rows if r.seq in parsed_by_seq)
    first_ts = parsed_by_seq[first_resolved.seq]
    first_body = resolved.get(first_resolved.seq)
    first_item = first_body.item if first_body is not None else None
    if (
        first_resolved.kind == "reasoning"
        and first_item is not None
        and first_item.reasoning_ms is not None
        and first_item.reasoning_ms > 0
    ):
        return truncate_utc_ms(first_ts - timedelta(milliseconds=first_item.reasoning_ms))
    return first_ts


def _refine_raw_end(
    row: reader.EventRow,
    raw_end: datetime,
    *,
    idx: int,
    turn_rows: Sequence[reader.EventRow],
    parsed_by_seq: Mapping[int, datetime],
    resolved: Mapping[int, ResolvedTimelineBody],
    timing: TurnTiming,
    last_content_seq: int | None,
    existing_turn_ended_at: datetime | None,
) -> datetime:
    body = resolved.get(row.seq)
    item = body.item if body is not None else None
    if (
        row.checkpoint_id is not None
        and row.kind == "reasoning"
        and item is not None
        and item.reasoning_ms is not None
        and item.reasoning_ms >= 0
        and any(
            parsed_by_seq.get(later.seq) == raw_end
            for later in turn_rows[idx + 1 :]
            if later.checkpoint_id == row.checkpoint_id
        )
    ):
        raw_end = min(
            raw_end,
            truncate_utc_ms(timing.cursor + timedelta(milliseconds=item.reasoning_ms)),
        )
    if (
        row.seq == last_content_seq
        and existing_turn_ended_at is not None
        and raw_end < existing_turn_ended_at
    ):
        raw_end = existing_turn_ended_at
    return raw_end


def _derive_single_row(
    idx: int,
    row: reader.EventRow,
    *,
    turn_rows: Sequence[reader.EventRow],
    parsed_by_seq: Mapping[int, datetime],
    reason_by_seq: Mapping[int, str],
    resolved: Mapping[int, ResolvedTimelineBody],
    epoch_starts: Mapping[int, datetime],
    turn_date: str,
    timing: TurnTiming,
    last_content_seq: int | None,
    existing_turn_ended_at: datetime | None,
    reasons: Counter[str],
    date_reasons: Counter[tuple[str, str]],
) -> tuple[datetime, datetime] | None:
    if row.kind == "turn_opened":
        return timing.turn_started_at, timing.turn_started_at
    if row.kind == "turn_ended":
        return None
    if not has_body_locator(row):
        return timing.cursor, timing.cursor
    raw_end = parsed_by_seq.get(row.seq)
    if raw_end is None:
        reason = reason_by_seq.get(row.seq, "unresolved")
        reasons[reason] += 1
        date_reasons[(_row_date_bucket(row, epoch_starts, turn_date=turn_date), reason)] += 1
        return None
    refined = _refine_raw_end(
        row,
        raw_end,
        idx=idx,
        turn_rows=turn_rows,
        parsed_by_seq=parsed_by_seq,
        resolved=resolved,
        timing=timing,
        last_content_seq=last_content_seq,
        existing_turn_ended_at=existing_turn_ended_at,
    )
    call_key = (
        str(row.block_id)
        if row.block_id is not None and row.kind in ("tool_call", "tool_result")
        else None
    )
    return timing.complete(row.kind, refined, call_key=call_key)


def _count_unresolved_missing(
    turn_rows: Sequence[reader.EventRow],
    epoch_starts: Mapping[int, datetime],
    reason_by_seq: Mapping[int, str],
    reasons: Counter[str],
    date_reasons: Counter[tuple[str, str]],
) -> int:
    unresolved = 0
    for row in turn_rows:
        if is_missing_time(row):
            unresolved += 1
            reason = reason_by_seq.get(row.seq, "no_resolved_body")
            reasons[reason] += 1
            date_reasons[(_row_date_bucket(row, epoch_starts), reason)] += 1
    return unresolved


def _turn_boundaries(
    turn_rows: Sequence[reader.EventRow],
    parsed_by_seq: Mapping[int, datetime],
    resolved: Mapping[int, ResolvedTimelineBody],
) -> tuple[datetime, reader.EventRow | None, datetime | None, int | None]:
    opened_row = next((r for r in turn_rows if r.kind == "turn_opened"), None)
    ended_row = next((r for r in reversed(turn_rows) if r.kind == "turn_ended"), None)
    turn_started_at = _infer_turn_started_at(turn_rows, parsed_by_seq, resolved, opened_row)
    existing_turn_ended_at = (
        truncate_utc_ms(ended_row.ended_at)
        if ended_row is not None and ended_row.ended_at is not None
        else None
    )
    last_content_seq = next(
        (
            r.seq
            for r in reversed(turn_rows)
            if r.kind in CONTENT_BLOCK_KINDS and r.seq in parsed_by_seq
        ),
        None,
    )
    return turn_started_at, ended_row, existing_turn_ended_at, last_content_seq


def derive_turn_times(
    turn_rows: Sequence[reader.EventRow],
    resolved: Mapping[int, ResolvedTimelineBody],
    epoch_starts: Mapping[int, datetime],
    reasons: Counter[str],
    date_reasons: Counter[tuple[str, str]],
) -> tuple[dict[int, tuple[datetime, datetime]], int]:
    parsed_by_seq, reason_by_seq = _collect_turn_timestamps(turn_rows, resolved)
    if not parsed_by_seq:
        return {}, _count_unresolved_missing(
            turn_rows, epoch_starts, reason_by_seq, reasons, date_reasons
        )

    turn_started_at, ended_row, existing_turn_ended_at, last_content_seq = _turn_boundaries(
        turn_rows, parsed_by_seq, resolved
    )
    turn_date = turn_started_at.astimezone(UTC).strftime("%Y-%m-%d")
    timing = TurnTiming(turn_started_at)
    updates: dict[int, tuple[datetime, datetime]] = {}
    unresolved = 0
    for idx, row in enumerate(turn_rows):
        pair = _derive_single_row(
            idx,
            row,
            turn_rows=turn_rows,
            parsed_by_seq=parsed_by_seq,
            reason_by_seq=reason_by_seq,
            resolved=resolved,
            epoch_starts=epoch_starts,
            turn_date=turn_date,
            timing=timing,
            last_content_seq=last_content_seq,
            existing_turn_ended_at=existing_turn_ended_at,
            reasons=reasons,
            date_reasons=date_reasons,
        )
        if pair is not None:
            updates[row.seq] = pair
        elif row.kind != "turn_ended":
            unresolved += 1

    if ended_row is not None:
        end_ts = (
            max(timing.cursor, existing_turn_ended_at)
            if existing_turn_ended_at is not None
            else timing.cursor
        )
        updates[ended_row.seq] = (end_ts, end_ts)
    return updates, unresolved


def derive_agent_desired_times(
    rows: Sequence[reader.EventRow],
    selected_turns: Sequence[Sequence[reader.EventRow]],
    selected_orphans: Sequence[reader.EventRow],
    resolved: Mapping[int, ResolvedTimelineBody],
    epoch_starts: Mapping[int, datetime],
) -> tuple[dict[int, tuple[datetime, datetime]], int, Counter[str], Counter[tuple[str, str]]]:
    desired: dict[int, tuple[datetime, datetime]] = {}
    reasons: Counter[str] = Counter()
    date_reasons: Counter[tuple[str, str]] = Counter()
    unresolved = 0
    for group in selected_turns:
        turn_updates, turn_unresolved = derive_turn_times(
            group, resolved, epoch_starts, reasons, date_reasons
        )
        desired.update(turn_updates)
        unresolved += turn_unresolved

    earliest_by_context = _earliest_by_context(rows, desired)
    for row in selected_orphans:
        if has_body_locator(row):
            ts, err = parse_item_ts(resolved.get(row.seq))
            if ts is not None:
                desired[row.seq] = (ts, ts)
            else:
                unresolved += 1
                reason = err or "unresolved"
                reasons[reason] += 1
                date_reasons[(_row_date_bucket(row, epoch_starts), reason)] += 1
        elif row.kind == "context_membership" and row.context_id in earliest_by_context:
            ts = earliest_by_context[row.context_id]
            desired[row.seq] = (ts, ts)
        else:
            unresolved += 1
            reasons["no_body_locator"] += 1
            date_reasons[(_row_date_bucket(row, epoch_starts), "no_body_locator")] += 1
    return desired, unresolved, reasons, date_reasons


def _earliest_by_context(
    rows: Sequence[reader.EventRow],
    desired: Mapping[int, tuple[datetime, datetime]],
) -> dict[UUID, datetime]:
    earliest: dict[UUID, datetime] = {}
    for row in rows:
        pair = desired.get(row.seq)
        candidate = (
            pair[0]
            if pair is not None
            else (truncate_utc_ms(row.started_at) if row.started_at is not None else None)
        )
        if candidate is not None and (
            row.context_id not in earliest or candidate < earliest[row.context_id]
        ):
            earliest[row.context_id] = candidate
    return earliest


def diff_time_updates(
    agent_id: int,
    rows: Sequence[reader.EventRow],
    desired: Mapping[int, tuple[datetime, datetime]],
) -> tuple[list[tuple[datetime, datetime, int, int]], int]:
    row_by_seq = {row.seq: row for row in rows}
    to_write: list[tuple[datetime, datetime, int, int]] = []
    unchanged = 0
    for seq, (started_at, ended_at) in sorted(desired.items()):
        existing = row_by_seq[seq]
        if (
            existing.started_at is not None
            and existing.ended_at is not None
            and normalize_db_ts(existing.started_at) == started_at
            and normalize_db_ts(existing.ended_at) == ended_at
        ):
            unchanged += 1
        else:
            to_write.append((started_at, ended_at, agent_id, seq))
    return to_write, unchanged
