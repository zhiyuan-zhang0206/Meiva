from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from psycopg import AsyncConnection

from base.agents.history.runtime_locators import anchor_digest, source_key
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.project import Projected, ProjectedItem
from base.agents.history.transcript_timeline.record.harness import (
    input_wire_ids,
    reply_key,
    wire_id,
)
from base.agents.history.transcript_timeline.record.read import project_confirmed_rows
from base.agents.history.transcript_timeline.sent import load_sealed_sent_rows, sent_inputs
from base.agents.messages.inbound import EXTERNAL_TIMELINE_PENDING
from base.agents.runtime_events.model import EffectIntent, IndexedEvent
from base.agents.runtime_events.timing import TurnTiming
from base.api_contracts.runtime_event import (
    RuntimeEventKind,
    RuntimeProvenance,
    parse_utc_ms,
    truncate_utc_ms,
)
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import aquery_all
from base.lm.harness.antigravity.transcript.input_store import ROW_KEY
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.runtime_timeline import (
    TimelineScope,
    active_scope,
    append_batches,
    external_timeline_origin,
    item_kind,
    publication_intent,
    timeline_id,
    turn_event,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    PreparedSource,
    RecoveryBinding,
)
from services.agent_runner.agent_host.scheduling.record_recovery.timeline_turns import (
    RecordTurnIds,
    record_turn_ids,
)

_CONTENT_BLOCK_KINDS = frozenset(
    {
        RuntimeEventKind.REASONING,
        RuntimeEventKind.REPLY,
        RuntimeEventKind.TOOL_CALL,
        RuntimeEventKind.TOOL_RESULT,
    }
)


@dataclass(frozen=True)
class ExistingTurnTiming:
    opened_at: datetime | None
    ended_at: datetime | None
    cursor: datetime | None
    call_ended: Mapping[str, datetime]
    last_call_ended: datetime | None


@dataclass(frozen=True)
class _ExistingEventTimeRow:
    turn_id: UUID
    kind: str
    block_id: UUID | None
    started_at: datetime | None
    ended_at: datetime | None


def _summarize_turn_timing(group: Sequence[_ExistingEventTimeRow]) -> ExistingTurnTiming:
    opened_at = next(
        (r.started_at for r in group if r.kind == "turn_opened" and r.started_at is not None),
        None,
    )
    ended_at = next(
        (r.ended_at for r in reversed(group) if r.kind == "turn_ended" and r.ended_at is not None),
        None,
    )
    cursor: datetime | None = opened_at
    call_ended: dict[str, datetime] = {}
    last_call_ended: datetime | None = None
    for r in group:
        if r.kind == "turn_ended" or r.ended_at is None:
            continue
        if cursor is None or r.ended_at > cursor:
            cursor = r.ended_at
        if r.kind == "tool_call":
            last_call_ended = r.ended_at
            if r.block_id is not None:
                call_ended[str(r.block_id)] = r.ended_at
    return ExistingTurnTiming(
        opened_at=opened_at,
        ended_at=ended_at,
        cursor=cursor,
        call_ended=call_ended,
        last_call_ended=last_call_ended,
    )


async def load_existing_turn_timings(
    conn: AsyncConnection,
    agent_id: int,
    turn_ids: Sequence[UUID],
) -> dict[UUID, ExistingTurnTiming]:
    unique = list(dict.fromkeys(turn_ids))
    if not unique:
        return {}
    rows = await aquery_all(
        conn,
        _ExistingEventTimeRow,
        """
        SELECT turn_id, kind, block_id, started_at, ended_at
        FROM agent_runtime_events
        WHERE agent_id=%s AND turn_id=ANY(%s)
        ORDER BY seq
        """,
        (agent_id, unique),
    )
    by_turn: dict[UUID, list[_ExistingEventTimeRow]] = {}
    for row in rows:
        by_turn.setdefault(row.turn_id, []).append(row)
    return {turn_id: _summarize_turn_timing(group) for turn_id, group in by_turn.items()}


@dataclass(frozen=True)
class RecordTimeline:
    mode: UserDeliveryMode
    unread: UnreadRows

    async def __call__(
        self, conn: AsyncConnection, incarnation: RuntimeIncarnation, source: PreparedSource
    ) -> int | None:
        lease = incarnation.write_lease
        binding = source.binding
        if (
            source.watermark.source_kind != RECORD
            or binding.state != "active"
            or lease is None
            or lease.epoch != binding.epoch
            or not source.batch.candidates
        ):
            return None
        scope = await active_scope(conn, incarnation.agent_id, self.mode)
        if scope is None:
            return None
        rows, projected = await self._project(conn, source, scope)
        origin = external_timeline_origin(binding.epoch, binding.harness, binding.session_id)
        context = (
            scope.context_id if scope.epoch == binding.epoch else timeline_id(origin, "context")
        )
        turns = await record_turn_ids(conn, source, origin, projected)
        turn_uuids = [
            turns.id_for(entry.turn) for entry in projected.items if entry.turn is not None
        ] + [turns.id_for(closed) for closed in projected.closed_turn_ids]
        existing_turns = await load_existing_turn_timings(conn, binding.agent_id, turn_uuids)
        events, effects = index_record_rows(
            binding,
            source.watermark.legacy_settled_cut,
            scope,
            context,
            turns,
            rows,
            projected,
            existing_turns=existing_turns,
        )
        head = await append_batches(conn, incarnation, binding.epoch, context, events, effects)
        await clear_external_timeline_pending(conn, binding.agent_id, projected)
        return head

    async def _project(
        self,
        conn: AsyncConnection,
        source: PreparedSource,
        scope: TimelineScope,
    ) -> tuple[tuple[FileRow, ...], Projected]:
        binding = source.binding
        rows = tuple(
            FileRow(item.main_offset, item.record_end, item.data)
            for item in source.batch.candidates
            if item.main_offset is not None and item.record_end is not None
        )
        projected = await project_record_rows(
            conn,
            binding.agent_id,
            binding.harness,
            rows,
            input_keys=dict(source.timeline_input_keys),
            reasoning_ms=dict(source.timeline_reasoning_ms),
            mode=scope.mode,
            unread=self.unread,
        )
        return rows, projected


async def project_record_rows(
    conn: AsyncConnection,
    agent_id: int,
    harness: str,
    rows: Sequence[FileRow],
    *,
    input_keys: dict[int, str],
    reasoning_ms: Mapping[int, int] | None = None,
    mode: str,
    unread: UnreadRows,
) -> Projected:
    known_reasoning = reasoning_ms or {}
    enriched_rows: list[FileRow] = []
    for row in rows:
        key = input_keys.get(row.offset)
        ms = known_reasoning.get(row.offset)
        if key is None and ms is None:
            enriched_rows.append(row)
        else:
            updated = dict(row.row)
            if key is not None:
                updated[ROW_KEY] = key
            if ms is not None:
                updated["meiva_reasoning_ms"] = ms
            enriched_rows.append(FileRow(row.offset, row.end, updated))
    projection_rows = tuple(enriched_rows)
    sent = await load_sealed_sent_rows(
        conn,
        agent_id,
        wanted=input_wire_ids(harness, projection_rows),
        wire_id=lambda key: wire_id(harness, key),
    )
    inputs = sent_inputs(sent.rows)
    return project_confirmed_rows(
        projection_rows,
        harness,
        policy=ReplyPolicy(mode == "prefix", mode),
        render_tool=format_tool_use,
        unread=unread,
        load_sent=lambda _until, _wanted: inputs,
    )


async def clear_external_timeline_pending(
    conn: AsyncConnection, agent_id: int, projected: Projected
) -> None:
    inbound_ids = list(
        dict.fromkeys(
            entry.item.inbound_id
            for entry in projected.items
            if entry.item.kind == "inbound_chat" and entry.item.inbound_id is not None
        )
    )
    if not inbound_ids:
        return
    _ = await conn.execute(
        "UPDATE inbound_messages SET payload = payload - %s "
        "WHERE agent_id = %s AND id = ANY(%s) AND (payload ? %s)",
        (EXTERNAL_TIMELINE_PENDING, agent_id, inbound_ids, EXTERNAL_TIMELINE_PENDING),
    )


def _parse_ts(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return parse_utc_ms(raw)
    except ValueError:
        return None


def _row_ts(row: FileRow) -> datetime | None:
    for field in ("timestamp", "created_at"):
        ts = _parse_ts(row.row.get(field))
        if ts is not None:
            return ts
    return None


def _entry_ts(entry: ProjectedItem, row: FileRow, fallback: datetime) -> datetime:
    for raw in (entry.at, entry.item.created_at):
        ts = _parse_ts(raw)
        if ts is not None:
            return ts
    return _row_ts(row) or fallback


@dataclass(frozen=True)
class _PrescannedEntries:
    entries: list[tuple[ProjectedItem, FileRow, UUID | None, RuntimeEventKind]]
    earliest_by_turn: dict[UUID, datetime]
    last_content_idx_by_turn: dict[UUID, int]


def _prescan_record_entries(
    projected: Projected,
    by_offset: Mapping[int, FileRow],
    turns: RecordTurnIds,
    default_now: datetime,
) -> _PrescannedEntries:
    resolved_entries: list[tuple[ProjectedItem, FileRow, UUID | None, RuntimeEventKind]] = []
    earliest_by_turn: dict[UUID, datetime] = {}
    last_content_idx_by_turn: dict[UUID, int] = {}
    for entry in projected.items:
        row = by_offset.get(entry.offset)
        kind = item_kind(entry.item)
        if row is None or kind is None:
            continue
        turn = turns.id_for(entry.turn) if entry.turn else None
        idx = len(resolved_entries)
        resolved_entries.append((entry, row, turn, kind))
        if turn is not None:
            ts = _entry_ts(entry, row, default_now)
            if turn not in earliest_by_turn:
                earliest_by_turn[turn] = ts
            if kind in _CONTENT_BLOCK_KINDS:
                last_content_idx_by_turn[turn] = idx
    return _PrescannedEntries(resolved_entries, earliest_by_turn, last_content_idx_by_turn)


def _get_or_create_turn_timing(
    turn_clocks: dict[UUID, TurnTiming],
    turn: UUID,
    *,
    known_existing: Mapping[UUID, ExistingTurnTiming],
    earliest_by_turn: Mapping[UUID, datetime],
    fallback_start: datetime,
) -> TurnTiming:
    timing = turn_clocks.get(turn)
    if timing is not None:
        return timing
    existing = known_existing.get(turn)
    start = (
        existing.opened_at
        if existing is not None and existing.opened_at is not None
        else earliest_by_turn.get(turn, fallback_start)
    )
    timing = TurnTiming(
        start,
        cursor=existing.cursor if existing is not None else None,
        call_ended=existing.call_ended if existing is not None else None,
        last_call_ended=existing.last_call_ended if existing is not None else None,
    )
    turn_clocks[turn] = timing
    return timing


def _resolve_entry_times(
    idx: int,
    entry: ProjectedItem,
    row: FileRow,
    turn: UUID | None,
    kind: RuntimeEventKind,
    block_id: UUID,
    *,
    prescanned: _PrescannedEntries,
    turn_clocks: dict[UUID, TurnTiming],
    known_existing: Mapping[UUID, ExistingTurnTiming],
    default_now: datetime,
) -> tuple[datetime, datetime, TurnTiming | None]:
    if turn is None:
        at = _entry_ts(entry, row, default_now)
        return at, at, None
    timing = _get_or_create_turn_timing(
        turn_clocks,
        turn,
        known_existing=known_existing,
        earliest_by_turn=prescanned.earliest_by_turn,
        fallback_start=default_now,
    )
    raw_end = _entry_ts(entry, row, timing.cursor)
    existing = known_existing.get(turn)
    if (
        prescanned.last_content_idx_by_turn.get(turn) == idx
        and existing is not None
        and existing.ended_at is not None
        and raw_end < existing.ended_at
    ):
        raw_end = existing.ended_at
    call_key = (
        str(block_id)
        if kind in (RuntimeEventKind.TOOL_CALL, RuntimeEventKind.TOOL_RESULT)
        else None
    )
    started_at, ended_at = timing.complete(kind.value, raw_end, call_key=call_key)
    return started_at, ended_at, timing


def _closed_turn_end_at(
    turn: UUID,
    row_end: datetime | None,
    *,
    turn_clocks: Mapping[UUID, TurnTiming],
    known_existing: Mapping[UUID, ExistingTurnTiming],
    default_now: datetime,
) -> datetime:
    timing = turn_clocks.get(turn)
    existing = known_existing.get(turn)
    candidates = [
        ts
        for ts in (
            timing.cursor if timing is not None else None,
            existing.ended_at if existing is not None else None,
            existing.cursor if existing is not None else None,
            row_end,
        )
        if ts is not None
    ]
    return max(candidates) if candidates else default_now


def _closed_turn_events(
    binding: RecoveryBinding,
    context: UUID,
    turns: RecordTurnIds,
    projected: Projected,
    by_offset: Mapping[int, FileRow],
    *,
    turn_clocks: Mapping[UUID, TurnTiming],
    known_existing: Mapping[UUID, ExistingTurnTiming],
    default_now: datetime,
) -> list[IndexedEvent]:
    closed_offsets = projected.closed_turn_offsets
    out: list[IndexedEvent] = []
    for pos, closed in enumerate(projected.closed_turn_ids):
        turn = turns.id_for(closed)
        row_end = (
            _row_ts(by_offset[closed_offsets[pos]])
            if pos < len(closed_offsets) and closed_offsets[pos] in by_offset
            else None
        )
        end_at = _closed_turn_end_at(
            turn,
            row_end,
            turn_clocks=turn_clocks,
            known_existing=known_existing,
            default_now=default_now,
        )
        out.append(
            turn_event(binding.agent_id, binding.epoch, context, turn, boundary="ended", at=end_at)
        )
    return out


def index_record_rows(
    binding: RecoveryBinding,
    legacy_settled_cut: int,
    scope: TimelineScope,
    context: UUID,
    turns: RecordTurnIds,
    rows: Sequence[FileRow],
    projected: Projected,
    *,
    existing_turns: Mapping[UUID, ExistingTurnTiming] | None = None,
    fallback_now: datetime | None = None,
) -> tuple[list[IndexedEvent], list[EffectIntent]]:
    by_offset = {row.offset: row for row in rows}
    known_existing = existing_turns or {}
    default_now = (
        truncate_utc_ms(fallback_now)
        if fallback_now is not None
        else datetime(1970, 1, 1, tzinfo=UTC)
    )
    prescanned = _prescan_record_entries(projected, by_offset, turns, default_now)
    turn_clocks: dict[UUID, TurnTiming] = {}
    events: list[IndexedEvent] = []
    effects: list[EffectIntent] = []
    known_turns: dict[str, None] = {}
    for idx, (entry, row, turn, kind) in enumerate(prescanned.entries):
        block_id = timeline_id(
            turns.origin,
            entry.call_id
            or entry.block
            or f"{entry.key}/{int(entry.item.item_id.rsplit('.', 1)[-1])}",
        )
        started_at, ended_at, timing = _resolve_entry_times(
            idx,
            entry,
            row,
            turn,
            kind,
            block_id,
            prescanned=prescanned,
            turn_clocks=turn_clocks,
            known_existing=known_existing,
            default_now=default_now,
        )
        if turn is not None and timing is not None and entry.turn not in known_turns:
            events.append(
                turn_event(
                    binding.agent_id,
                    binding.epoch,
                    context,
                    turn,
                    boundary="opened",
                    at=timing.turn_started_at,
                )
            )
            if entry.turn is not None:
                known_turns[entry.turn] = None
        event = _located_event(
            entry,
            binding,
            context,
            turns.origin,
            row,
            turn,
            kind,
            started_at=started_at,
            ended_at=ended_at,
        )
        events.append(event)
        if kind is RuntimeEventKind.REPLY and row.offset >= legacy_settled_cut:
            business_key = reply_key(binding.harness, entry.key, binding.session_id)
            intent = publication_intent(entry.item, event.source_key, business_key, scope)
            if intent is not None:
                effects.append(intent)

    events.extend(
        _closed_turn_events(
            binding,
            context,
            turns,
            projected,
            by_offset,
            turn_clocks=turn_clocks,
            known_existing=known_existing,
            default_now=default_now,
        )
    )
    return events, effects


def _located_event(
    entry: ProjectedItem,
    binding: RecoveryBinding,
    context: UUID,
    origin: str,
    row: FileRow,
    turn: UUID | None,
    kind: RuntimeEventKind,
    *,
    started_at: datetime,
    ended_at: datetime,
) -> IndexedEvent:
    block = int(entry.item.item_id.rsplit(".", 1)[-1])
    anchor = anchor_digest(row.row)
    key = source_key(binding.agent_id, origin, f"{entry.key}/{block}", kind.value)
    return IndexedEvent(
        epoch=binding.epoch,
        context_id=context,
        kind=kind,
        source_key=key,
        semantic_digest=anchor,
        provenance=RuntimeProvenance.INBOUND
        if kind is RuntimeEventKind.INPUT
        else RuntimeProvenance.PROVIDER,
        turn_id=turn,
        block_id=timeline_id(origin, entry.call_id or entry.block or f"{entry.key}/{block}"),
        visible=True,
        quote_eligible=not entry.item.activity_pending,
        binding_id=binding.binding_id,
        start_pos=row.offset,
        end_pos=row.end,
        block_pos=block,
        anchor_digest=anchor,
        started_at=started_at,
        ended_at=ended_at,
    )
