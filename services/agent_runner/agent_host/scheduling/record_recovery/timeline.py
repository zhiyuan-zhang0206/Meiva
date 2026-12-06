from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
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
from base.agents.history.transcript_timeline.sent import (
    RecordInputScope,
    load_sealed_sent_rows,
    sent_inputs,
)
from base.agents.messages.inbound import EXTERNAL_TIMELINE_PENDING, InboundKind
from base.agents.runtime_events.model import (
    EffectIntent,
    IndexedEvent,
    SealEvent,
    UntimedRecoveredEvent,
    key_bytes,
)
from base.agents.runtime_events.pending_publication import (
    PublicationResolution,
    remember_pending_publication,
    resolve_pending_publications,
)
from base.agents.runtime_events.record_publication import (
    RecordPublicationBoundary,
    record_publication_start,
)
from base.agents.runtime_events.timing import (
    BlockIdentity,
    BlockObservation,
    ObservationLedger,
    TurnTiming,
    reply_text_digest,
)
from base.api_contracts.runtime_event import (
    RuntimeEventKind,
    RuntimeProvenance,
    parse_utc_ms,
)
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import aquery_all
from base.lm.harness.antigravity.transcript.input_store import ROW_KEY
from base.lm.harness.claude.transcript.window import merged_input_wire_ids
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.runtime_timeline import (
    TimelineScope,
    active_scope,
    append_batches,
    external_timeline_origin,
    item_kind,
    publication_intent,
    timeline_id,
)
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import StaleSourceError
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    PreparedSource,
    RecoveryBinding,
    TimelinePending,
    TimelineSeal,
)
from services.agent_runner.agent_host.scheduling.record_recovery.timeline_turns import (
    RecordTurnIds,
    indexed_pickup_ids,
    match_unassigned_block,
    record_input_locators,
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
    *,
    context: UUID,
) -> dict[UUID, ExistingTurnTiming]:
    unique = list(dict.fromkeys(turn_ids))
    if not unique:
        return {}
    keys = [
        key_bytes(source_key(agent_id, str(context), str(turn), kind))
        for turn in unique
        for kind in ("turn_opened", "turn_ended")
    ]
    rows = await aquery_all(
        conn,
        _ExistingEventTimeRow,
        """
        SELECT turn_id, kind, block_id, started_at, ended_at
        FROM (
            SELECT seq, turn_id, kind, block_id, started_at, ended_at
            FROM agent_runtime_events WHERE agent_id=%s AND source_key=ANY(%s)
            UNION ALL
            SELECT seq, turn_id, kind, block_id, started_at, ended_at
            FROM agent_runtime_events WHERE agent_id=%s AND turn_id=ANY(%s)
              AND block_id IS NOT NULL
        ) AS turn_events
        ORDER BY seq
        """,
        (agent_id, keys, agent_id, unique),
    )
    by_turn: dict[UUID, list[_ExistingEventTimeRow]] = {}
    for row in rows:
        by_turn.setdefault(row.turn_id, []).append(row)
    return {turn_id: _summarize_turn_timing(group) for turn_id, group in by_turn.items()}


@dataclass(frozen=True)
class RecordTimeline:
    mode: UserDeliveryMode
    unread: UnreadRows
    observations: ObservationLedger | None = None

    async def __call__(
        self, conn: AsyncConnection, incarnation: RuntimeIncarnation, source: PreparedSource
    ) -> TimelineSeal:
        lease = incarnation.write_lease
        binding = source.binding
        if (
            source.watermark.source_kind != RECORD
            or binding.state != "active"
            or lease is None
            or lease.epoch != binding.epoch
            or not (source.batch.candidates or source.timeline_pending)
        ):
            return TimelineSeal()
        scope = await active_scope(conn, incarnation.agent_id, self.mode)
        if scope is None:
            return TimelineSeal()
        if scope.epoch != binding.epoch:
            logger.warning(
                "Record binding for agent {} epoch {} cannot write to stream epoch {}",
                binding.agent_id,
                binding.epoch,
                scope.epoch,
            )
            raise StaleSourceError("the runtime stream and active record binding epochs differ")
        rows, projected = await self._project(conn, source, scope)
        origin = external_timeline_origin(binding.epoch, binding.harness, binding.session_id)
        context = scope.context_id
        pending_turns = {pending.start: pending.turn_id for pending, _ in source.timeline_pending}
        turns = await record_turn_ids(conn, source, origin, context, projected)
        turns = replace(turns, fixed_positions=pending_turns)
        turn_uuids = _file_fallback_turns(projected, turns, self.observations)
        existing_turns = await load_existing_turn_timings(
            conn, binding.agent_id, turn_uuids, context=context
        )
        settlement = _RecordSettlement(
            {c.main_offset: c.content_digest for c in source.batch.candidates}
            | {pending.start: pending.digest for pending, _ in source.timeline_pending}
        )
        boundary = await record_publication_start(
            conn,
            binding.binding_id,
            source.watermark.legacy_settled_cut,
            record_input_locators(binding.harness, rows, projected, settlement.row_digests),
        )
        settlement.configure_publication(boundary, source.watermark.legacy_settled_cut)
        pickup_ids = await indexed_pickup_ids(conn, binding.agent_id, projected)
        events, effects = index_record_rows(
            binding,
            boundary.offset,
            scope,
            context,
            turns,
            rows,
            projected,
            pickup_ids=pickup_ids,
            existing_turns=existing_turns,
            observations=self.observations,
            settlement=settlement,
        )
        head = await append_batches(conn, incarnation, binding.epoch, context, events, effects)
        resolution = await self._resolve_publications(conn, binding, scope, boundary, settlement)
        published_head = await append_batches(
            conn, incarnation, binding.epoch, context, (), resolution.effects
        )
        await clear_external_timeline_pending(
            conn,
            binding.agent_id,
            projected,
            harness=binding.harness,
            rows=rows,
            input_scope=RecordInputScope(binding.epoch, binding.harness),
        )
        return TimelineSeal(
            published_head if published_head is not None else head,
            tuple(settlement.matched),
            tuple(sorted(settlement.pending)),
            tuple(settlement.file_derived.items()),
            sum(isinstance(event, UntimedRecoveredEvent) for event in events),
            resolution.unresolved,
        )

    async def _resolve_publications(
        self,
        conn: AsyncConnection,
        binding: RecoveryBinding,
        scope: TimelineScope,
        boundary: RecordPublicationBoundary,
        settlement: _RecordSettlement,
    ) -> PublicationResolution:
        if not boundary.admission:
            return PublicationResolution()
        await settlement.remember_publications(conn, binding.binding_id)
        return await resolve_pending_publications(
            conn,
            binding.binding_id,
            binding.agent_id,
            UserDeliveryMode(scope.mode),
            self.observations,
            boundary=boundary,
        )

    async def _project(
        self,
        conn: AsyncConnection,
        source: PreparedSource,
        scope: TimelineScope,
    ) -> tuple[tuple[FileRow, ...], Projected]:
        binding = source.binding
        candidates = (*source.batch.candidates, *(row for _, row in source.timeline_pending))
        rows = tuple(
            FileRow(item.main_offset, item.record_end, item.data)
            for item in candidates
            if item.main_offset is not None and item.record_end is not None
        )
        projection_rows = {row.offset: row for row in (*source.timeline_prefix, *rows)}
        projected = await project_record_rows(
            conn,
            binding.agent_id,
            binding.harness,
            tuple(projection_rows[pos] for pos in sorted(projection_rows)),
            input_keys=dict(source.timeline_input_keys),
            reasoning_ms=dict(source.timeline_reasoning_ms),
            mode=scope.mode,
            unread=self.unread,
            input_scope=RecordInputScope(binding.epoch, binding.harness),
        )
        if source.timeline_prefix:
            settled_offsets = {row.offset for row in rows}
            projected = replace(
                projected,
                items=tuple(item for item in projected.items if item.offset in settled_offsets),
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
    input_scope: RecordInputScope | None = None,
) -> Projected:
    known_reasoning = reasoning_ms or {}
    authoritative_agy = harness == "antigravity" and input_scope is not None
    enriched_rows: list[FileRow] = []
    for row in rows:
        key = None if authoritative_agy else input_keys.get(row.offset)
        remove_candidate = authoritative_agy and ROW_KEY in row.row
        ms = known_reasoning.get(row.offset)
        if key is None and ms is None and not remove_candidate:
            enriched_rows.append(row)
        else:
            updated = dict(row.row)
            if remove_candidate:
                _ = updated.pop(ROW_KEY)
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
        scope=input_scope,
    )
    inputs = sent_inputs(sent.rows, scope=input_scope)
    return project_confirmed_rows(
        projection_rows,
        harness,
        policy=ReplyPolicy(mode == "prefix", mode),
        render_tool=format_tool_use,
        unread=unread,
        load_sent=lambda _until, _wanted: inputs,
    )


async def clear_external_timeline_pending(
    conn: AsyncConnection,
    agent_id: int,
    projected: Projected,
    *,
    harness: str,
    rows: Sequence[FileRow],
    input_scope: RecordInputScope | None = None,
) -> None:
    inputs = [
        (entry.offset, entry.item.inbound_id)
        for entry in projected.items
        if entry.item.kind == "inbound_chat" and entry.item.inbound_id is not None
    ]
    inbound_ids = {inbound_id for _, inbound_id in inputs}
    if harness == "claude_code" and inputs:
        offsets = {offset for offset, _ in inputs}
        inbound_ids.update(await _merged_claude_inputs(conn, agent_id, rows, offsets, input_scope))
    if not inbound_ids:
        return
    _ = await conn.execute(
        "UPDATE inbound_messages SET payload = payload - %s "
        "WHERE agent_id = %s AND id = ANY(%s) AND (payload ? %s)",
        (EXTERNAL_TIMELINE_PENDING, agent_id, list(inbound_ids), EXTERNAL_TIMELINE_PENDING),
    )


async def _merged_claude_inputs(
    conn: AsyncConnection,
    agent_id: int,
    rows: Sequence[FileRow],
    offsets: set[int],
    input_scope: RecordInputScope | None,
) -> list[int]:
    merged = merged_input_wire_ids(row for row in rows if row.offset in offsets)
    if not merged:
        return []
    sent = await load_sealed_sent_rows(
        conn,
        agent_id,
        wanted=merged,
        wire_id=lambda key: wire_id("claude_code", key),
        scope=input_scope,
    )
    return [row.id for row in sent.rows if row.kind == InboundKind.CHAT.value]


def _parse_ts(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return parse_utc_ms(raw)
    except ValueError:
        return None


def _row_ts(row: FileRow) -> datetime | None:
    for name in ("timestamp", "created_at"):
        ts = _parse_ts(row.row.get(name))
        if ts is not None:
            return ts
    return None


def _entry_ts(entry: ProjectedItem, row: FileRow, kind: RuntimeEventKind) -> datetime | None:
    for raw in (entry.at, entry.item.created_at):
        ts = _parse_ts(raw)
        if ts is not None:
            return ts
    return None if kind in _CONTENT_BLOCK_KINDS else _row_ts(row)


def _block_identity(
    entry: ProjectedItem, kind: RuntimeEventKind, origin: str, turn: UUID | None
) -> tuple[int, UUID, BlockIdentity | None]:
    block = int(entry.item.item_id.rsplit(".", 1)[-1])
    key = entry.call_id or entry.block or f"{entry.key}/{block}"
    if kind is RuntimeEventKind.INPUT and entry.item.inbound_id is not None:
        key = f"input/{entry.item.inbound_id}"
    block_id = timeline_id(origin, key)
    return block, block_id, BlockIdentity(str(turn), kind.value, str(block_id)) if turn else None


def _file_fallback_turns(
    projected: Projected, turns: RecordTurnIds, observations: ObservationLedger | None
) -> list[UUID]:
    result: set[UUID] = set()
    for entry in projected.items:
        kind = item_kind(entry.item)
        turn = turns.id_for(entry.turn, entry.offset)
        if kind is None or turn is None:
            continue
        _, _, identity = _block_identity(entry, kind, turns.origin, turn)
        if observations is None or identity is None or observations.get(identity) is None:
            result.add(turn)
    return list(result)


@dataclass(slots=True)
class _RecordSettlement:
    row_digests: dict[int | None, str]
    matched: set[BlockIdentity] = field(default_factory=set)
    pending: set[str] = field(default_factory=set)
    file_derived: dict[str, int] = field(default_factory=dict)
    publication_floor: int | None = None
    unattributed: list[tuple[EffectIntent, int, str]] = field(default_factory=list)

    def configure_publication(self, boundary: RecordPublicationBoundary, floor: int) -> None:
        if boundary.admission:
            self.publication_floor = floor

    async def remember_publications(self, conn: AsyncConnection, binding_id: UUID) -> None:
        for intent, offset, text_digest in self.unattributed:
            if intent.source_key is not None:
                await remember_pending_publication(
                    conn,
                    binding_id,
                    intent.source_key,
                    intent.business_key,
                    offset,
                    text_digest,
                )

    def attribute_reply(
        self,
        intent: EffectIntent,
        offset: int,
        text_digest: str | None,
        publication_start: int | None,
    ) -> bool:
        if self.publication_floor is None:
            return _after_publication_boundary(offset, publication_start)
        if offset >= self.publication_floor and text_digest is not None:
            self.unattributed.append((intent, offset, text_digest))
        return False

    def admit(
        self,
        row: FileRow,
        identity: BlockIdentity | None,
        reading: BlockObservation | None,
        observations: ObservationLedger | None,
    ) -> bool:
        if identity is None or observations is None:
            return True
        if reading is not None and reading.ended_at is not None:
            self.matched.add(identity)
            return True
        if reading is not None or (
            identity.kind in _CONTENT_BLOCK_KINDS
            and observations.active_upper_bound(identity.turn_id) is not None
        ):
            self.defer(row, UUID(identity.turn_id))
            return False
        return True

    def count_fallback(
        self,
        identity: BlockIdentity | None,
        observed: BlockObservation | None,
        timing: tuple[datetime, datetime] | None,
    ) -> None:
        if identity is not None and observed is None and timing is not None:
            self.file_derived[identity.turn_id] = self.file_derived.get(identity.turn_id, 0) + 1

    def defer(self, row: FileRow, turn: UUID) -> None:
        self.pending.add(
            TimelinePending(row.offset, row.end, self.row_digests[row.offset], turn).ref()
        )


@dataclass
class _RecordTimes:
    existing: Mapping[UUID, ExistingTurnTiming]
    clocks: dict[UUID, TurnTiming]
    observations: ObservationLedger | None

    def _clock(self, turn: UUID, existing: ExistingTurnTiming) -> TurnTiming | None:
        if (clock := self.clocks.get(turn)) is not None:
            return clock
        if existing.opened_at is None:
            return None
        clock = TurnTiming(
            existing.opened_at,
            cursor=existing.cursor,
            call_ended=existing.call_ended,
            last_call_ended=existing.last_call_ended,
        )
        self.clocks[turn] = clock
        return clock

    def for_entry(
        self,
        entry: ProjectedItem,
        row: FileRow,
        turn: UUID | None,
        kind: RuntimeEventKind,
        key: str,
        reading: BlockObservation | None,
        *,
        provider_time_only: bool,
    ) -> tuple[datetime, datetime] | None:
        existing = self.existing.get(turn) if turn is not None else None
        clock = self._clock(turn, existing) if turn is not None and existing is not None else None
        if not provider_time_only and reading is not None and reading.ended_at is not None:
            if clock is not None:
                _ = clock.finish(kind.value, reading.started_at, reading.ended_at, call_key=key)
            return reading.started_at, reading.ended_at
        end = _row_ts(row) if provider_time_only else _entry_ts(entry, row, kind)
        if end is None:
            return None
        if clock is None or existing is None or turn is None:
            return _timestamp_without_span(kind, end)
        return self._file_span(turn, clock, existing.ended_at, kind, end, key)

    def _file_span(
        self,
        turn: UUID,
        clock: TurnTiming,
        upper: datetime | None,
        kind: RuntimeEventKind,
        end: datetime,
        key: str,
    ) -> tuple[datetime, datetime] | None:
        if upper is None and self.observations is not None:
            upper = self.observations.active_upper_bound(str(turn))
        if upper is None:
            return clock.complete(kind.value, end, call_key=key)
        upper = max(clock.turn_started_at, upper)
        if clock.cursor > upper:
            return None
        return clock.complete(kind.value, min(end, upper), call_key=key)


def _timestamp_without_span(
    kind: RuntimeEventKind, at: datetime
) -> tuple[datetime, datetime] | None:
    return (at, at) if kind not in _CONTENT_BLOCK_KINDS else None


def index_record_rows(
    binding: RecoveryBinding,
    publication_start: int | None,
    scope: TimelineScope,
    context: UUID,
    turns: RecordTurnIds,
    rows: Sequence[FileRow],
    projected: Projected,
    *,
    pickup_ids: set[int],
    existing_turns: Mapping[UUID, ExistingTurnTiming] | None = None,
    observations: ObservationLedger | None = None,
    settlement: _RecordSettlement | None = None,
) -> tuple[list[SealEvent], list[EffectIntent]]:
    by_offset = {row.offset: row for row in rows}
    times = _RecordTimes(existing_turns or {}, {}, observations)
    events: list[SealEvent] = []
    effects: list[EffectIntent] = []
    for entry in projected.items:
        row = by_offset.get(entry.offset)
        kind = item_kind(entry.item)
        if row is None or kind is None:
            continue
        turn = turns.id_for(entry.turn, entry.offset)
        block, block_id, identity = _block_identity(entry, kind, turns.origin, turn)
        reply_digest = _admitted_reply_digest(settlement, entry, kind, row.offset)
        reading = _observation(identity, observations)
        if turn is None and binding.harness == "antigravity":
            live_match = match_unassigned_block(
                observations, binding.agent_id, kind, block_id, entry
            )
            identity, reading, turn = _reply_attribution(live_match, turn)
        if reply_digest is not None:
            match = _admission_reply_observation(
                observations, binding.agent_id, block_id, turn, reply_digest
            )
            identity, reading, turn = _reply_attribution(match, turn)
        if settlement is not None and not settlement.admit(row, identity, reading, observations):
            continue
        visible = entry.item.inbound_id not in pickup_ids
        timing = times.for_entry(
            entry, row, turn, kind, str(block_id), reading, provider_time_only=not visible
        )
        if settlement is not None:
            settlement.count_fallback(identity, reading, timing)
        event = _located_event(
            entry,
            binding,
            context,
            turns.origin,
            row,
            turn,
            kind,
            block=block,
            block_id=block_id,
            times=timing,
            visible=visible,
        )
        if event is None:
            continue
        events.append(event)
        intent = _reply_intent(
            entry,
            binding,
            scope,
            event,
            row,
            settlement,
            publication_start,
            reply_digest,
        )
        if intent is not None:
            effects.append(intent)
    return events, effects


def _reply_intent(
    entry: ProjectedItem,
    binding: RecoveryBinding,
    scope: TimelineScope,
    event: SealEvent,
    row: FileRow,
    settlement: _RecordSettlement | None,
    publication_start: int | None,
    text_digest: str | None,
) -> EffectIntent | None:
    if event.kind is not RuntimeEventKind.REPLY:
        return None
    business_key = reply_key(binding.harness, entry.key, binding.session_id)
    intent = publication_intent(entry.item, event.source_key, business_key, scope)
    if intent is None:
        return None
    if settlement is None:
        return intent if _after_publication_boundary(row.offset, publication_start) else None
    return (
        intent
        if settlement.attribute_reply(intent, row.offset, text_digest, publication_start)
        else None
    )


def _after_publication_boundary(offset: int, start: int | None) -> bool:
    return start is not None and offset >= start


def _observation(
    identity: BlockIdentity | None, observations: ObservationLedger | None
) -> BlockObservation | None:
    if identity is None or observations is None:
        return None
    return observations.get(identity)


def _admitted_reply_digest(
    settlement: _RecordSettlement | None,
    entry: ProjectedItem,
    kind: RuntimeEventKind,
    offset: int,
) -> str | None:
    floor = settlement.publication_floor if settlement is not None else None
    if kind is RuntimeEventKind.REPLY and floor is not None and offset >= floor:
        return reply_text_digest(entry.text)
    return None


def _admission_reply_observation(
    observations: ObservationLedger | None,
    agent: int,
    block: UUID,
    turn: UUID | None,
    digest: str,
) -> tuple[BlockIdentity, BlockObservation] | None:
    if observations is None:
        return None
    return observations.match_reply(
        agent, str(block), str(turn) if turn is not None else None, digest
    )


def _reply_attribution(
    match: tuple[BlockIdentity, BlockObservation] | None, turn: UUID | None
) -> tuple[BlockIdentity | None, BlockObservation | None, UUID | None]:
    if match is None:
        return None, None, turn
    identity, reading = match
    return identity, reading, UUID(identity.turn_id)


def _located_event(
    entry: ProjectedItem,
    binding: RecoveryBinding,
    context: UUID,
    origin: str,
    row: FileRow,
    turn: UUID | None,
    kind: RuntimeEventKind,
    *,
    block: int,
    block_id: UUID,
    times: tuple[datetime, datetime] | None,
    visible: bool,
) -> SealEvent | None:
    if not visible and (times is None or turn is None):
        return None
    anchor = anchor_digest(row.row)
    entity = f"{entry.key}/{block}" if visible else f"{entry.key}/{block}/pickup-timing"
    key = source_key(binding.agent_id, origin, entity, kind.value)
    fields = {
        "epoch": binding.epoch,
        "context_id": context,
        "kind": kind,
        "source_key": key,
        "semantic_digest": anchor,
        "provenance": RuntimeProvenance.INBOUND
        if kind is RuntimeEventKind.INPUT
        else RuntimeProvenance.PROVIDER,
        "turn_id": turn,
        "block_id": block_id,
        "visible": visible,
        "quote_eligible": visible and not entry.item.activity_pending,
        "binding_id": binding.binding_id,
        "start_pos": row.offset,
        "end_pos": row.end,
        "block_pos": block,
        "anchor_digest": anchor,
    }
    if times is None:
        return UntimedRecoveredEvent.model_validate(fields)
    started_at, ended_at = times
    return IndexedEvent.model_validate({**fields, "started_at": started_at, "ended_at": ended_at})
