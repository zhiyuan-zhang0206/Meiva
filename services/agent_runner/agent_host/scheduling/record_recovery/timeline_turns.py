from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from psycopg import AsyncConnection

from base.agents.history.runtime_locators import source_key
from base.agents.history.transcript_timeline.project import Projected, ProjectedItem
from base.agents.history.transcript_timeline.record.harness import input_wire_ids, wire_id
from base.agents.history.transcript_timeline.sent import (
    RecordInputScope,
    SealedSentSnapshot,
    load_sealed_sent_rows,
)
from base.agents.messages.harness_input_key import external_preparation_key
from base.agents.messages.inbound import InboundKind
from base.agents.runtime_events.model import SealEvent, key_bytes, turn_boundary_key
from base.agents.runtime_events.pickup_order import (
    RecordedPickupInput,
    SealedRecordRow,
    remember_pickup_order,
)
from base.agents.runtime_events.timing import (
    BlockIdentity,
    BlockObservation,
    ObservationLedger,
    reply_text_digest,
)
from base.api_contracts.runtime_event import RuntimeEventKind, parse_utc_ms
from base.db.rows import IdRow, aquery_all
from base.lm.harness.antigravity.transcript.input_store import ROW_KEY
from base.lm.harness.claude.transcript.window import merged_input_wire_ids
from base.lm.harness.session.transcript.entries import InputRow
from base.lm.harness.session.transcript.record_file import FileRow, stamp_of
from base.log import logger
from services.agent_runner.agent_host.runtime_timeline import (
    external_input_pickup_key,
    external_input_turn_id,
    timeline_id,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    PreparedSource,
    RecoveryBinding,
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


async def indexed_pickup_ids(
    conn: AsyncConnection, agent_id: int, projected: Projected
) -> set[int]:
    inbound_ids = {
        entry.item.inbound_id
        for entry in projected.items
        if entry.item.kind == "inbound_chat" and entry.item.inbound_id is not None
    }
    if not inbound_ids:
        return set()
    rows = await aquery_all(
        conn,
        IdRow,
        """
        SELECT DISTINCT e.fact_ref AS id FROM agent_runtime_events e
        JOIN agent_runtime_streams s ON s.agent_id=e.agent_id
        WHERE e.agent_id=%s AND e.visible AND e.seq>s.retention_floor
          AND e.kind='input_ack' AND e.block_id IS NOT NULL AND e.source_key=ANY(%s)
        """,
        (
            agent_id,
            [
                key_bytes(external_input_pickup_key(agent_id, inbound_id))
                for inbound_id in inbound_ids
            ],
        ),
    )
    return {row.id for row in rows}


def active_turn_uuid(observations: ObservationLedger | None, agent_id: int) -> UUID | None:
    if observations is None:
        return None
    active = observations.active_turn(agent_id)
    return UUID(active[0]) if active is not None else None


def min_agy_turn_offset(publication_start: int | None, projected: Projected) -> int:
    return max(
        publication_start or 0,
        max((offset for offset, _ in projected.input_positions), default=0),
    )


def _after_turn_watermark(
    row_ts: datetime | None,
    started_at: datetime | None,
    last_closed: datetime | None,
) -> bool:
    if row_ts is None or started_at is None:
        return False
    if row_ts < started_at.replace(microsecond=0):
        return False
    return last_closed is None or row_ts > last_closed.replace(microsecond=0)


def resolve_unassigned_agy_turn(
    observations: ObservationLedger | None,
    agent_id: int,
    kind: RuntimeEventKind,
    block: UUID,
    entry: ProjectedItem,
    row: FileRow,
    *,
    same_row_turn: UUID | None,
    min_offset: int,
    row_ts: datetime | None,
) -> tuple[BlockIdentity | None, BlockObservation | None, UUID | None]:
    live_match = match_unassigned_block(observations, agent_id, kind, block, entry)
    if live_match is not None:
        identity, reading = live_match
        return identity, reading, UUID(identity.turn_id)
    if kind is RuntimeEventKind.INPUT:
        return None, None, None
    turn = same_row_turn
    if turn is None and observations is not None and row.offset >= min_offset:
        active = observations.active_turn(agent_id)
        if active is not None:
            turn_id_str, started_at = active
            if _after_turn_watermark(row_ts, started_at, observations.last_closed_at(agent_id)):
                turn = UUID(turn_id_str)
    if turn is None:
        return None, None, None
    identity = BlockIdentity(str(turn), kind.value, str(block))
    reading = observations.get(identity) if observations is not None else None
    return identity, reading, turn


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


def resolve_entry_attribution(
    observations: ObservationLedger | None,
    *,
    harness: str,
    agent_id: int,
    kind: RuntimeEventKind,
    block: UUID,
    entry: ProjectedItem,
    row: FileRow,
    turn: UUID | None,
    identity: BlockIdentity | None,
    reply_digest: str | None,
    same_row_turn: UUID | None,
    min_offset: int,
    row_ts: datetime | None,
) -> tuple[BlockIdentity | None, BlockObservation | None, UUID | None]:
    reading = (
        observations.get(identity) if identity is not None and observations is not None else None
    )
    if turn is None and harness == "antigravity":
        identity, reading, turn = resolve_unassigned_agy_turn(
            observations,
            agent_id,
            kind,
            block,
            entry,
            row,
            same_row_turn=same_row_turn,
            min_offset=min_offset,
            row_ts=row_ts,
        )
    if reply_digest is not None:
        match = _admission_reply_observation(observations, agent_id, block, turn, reply_digest)
        if match is None:
            return None, None, turn
        identity, reading = match
        turn = UUID(identity.turn_id)
    return identity, reading, turn


def match_unassigned_block(
    observations: ObservationLedger | None,
    agent: int,
    kind: RuntimeEventKind,
    block: UUID,
    entry: ProjectedItem,
) -> tuple[BlockIdentity, BlockObservation] | None:
    if observations is None:
        return None
    if kind is RuntimeEventKind.REPLY:
        return observations.match_reply(agent, str(block), None, reply_text_digest(entry.text))
    return observations.match_record_block(agent, kind.value, str(block))


def record_input_locators(
    harness: str,
    rows: Sequence[FileRow],
    projected: Projected,
    row_digests: Mapping[int | None, str],
) -> tuple[tuple[int, str, str], ...]:
    verified = _agy_native_openings(rows, projected) if harness == "antigravity" else None
    return tuple(
        (offset, key, digest)
        for offset, key in projected.input_positions
        if (verified is None or (offset, key) in verified)
        and (digest := row_digests.get(offset)) is not None
    )


def _agy_native_openings(rows: Sequence[FileRow], projected: Projected) -> set[tuple[int, str]]:
    joined = {wire_id("antigravity", key) for _, key in projected.input_turns}
    return {
        (row.offset, wire)
        for row in rows
        if ROW_KEY not in row.row
        for wire in input_wire_ids("antigravity", (row,))
        if wire in joined
    }


@dataclass(frozen=True)
class RecordTurnIds:
    origin: str
    input_turns: dict[str, UUID]
    positions: tuple[tuple[int, UUID], ...] = ()
    preceding: UUID | None = None
    fixed_positions: dict[int, UUID] = field(default_factory=dict)
    implicit_continuation_only: bool = False

    def id_for(self, provider_turn: str | None, offset: int) -> UUID | None:
        if (fixed := self.fixed_positions.get(offset)) is not None:
            return fixed
        if provider_turn is not None and (exact := self.input_turns.get(provider_turn)) is not None:
            return exact
        if self.implicit_continuation_only:
            return self.preceding if provider_turn == "implicit" else None
        return next(
            (turn for position, turn in reversed(self.positions) if position <= offset),
            self.preceding,
        )


@dataclass(frozen=True)
class _OpenedTurn:
    turn_id: UUID


@dataclass(frozen=True)
class _PositionAnchor:
    turn_id: UUID
    record_start: int


async def record_turn_ids(
    conn: AsyncConnection, source: PreparedSource, origin: str, context: UUID, projected: Projected
) -> RecordTurnIds:
    binding = source.binding
    aliases = await _turn_aliases(conn, source, origin, context, projected)
    preceding = await _preceding_turn(conn, source)
    if binding.harness == "antigravity":
        return await _record_agy_turn(conn, source, origin, projected, aliases, preceding)
    positions = _turn_positions(projected, aliases)
    missing = {
        entry.turn
        for entry in projected.items
        if entry.turn not in aliases and (entry.turn != "implicit" or preceding is None)
    }
    if missing:
        anchor_positions = await _host_positions(conn, source, context, origin)
        positions = tuple(sorted({*positions, *anchor_positions}))
    turns = RecordTurnIds(origin, aliases, positions, preceding)
    if missing:
        logger.warning(
            "Using prior runtime turn for {} unresolved record turn(s) in agent {}",
            len(missing),
            binding.agent_id,
        )
    last = max(projected.items, key=lambda item: item.offset, default=None)
    provider = projected.active_turn or (last.turn if last is not None else None)
    latest = turns.id_for(provider, source.batch.cut.position)
    if latest is not None:
        await _remember_turn(conn, source, latest)
    return turns


async def _record_agy_turn(
    conn: AsyncConnection,
    source: PreparedSource,
    origin: str,
    projected: Projected,
    aliases: dict[str, UUID],
    preceding: UUID | None,
) -> RecordTurnIds:
    # meiva:link base/lm/harness/docs/transcript-projection.md
    if projected.input_positions:
        preceding = None
    turns = RecordTurnIds(origin, aliases, preceding=preceding, implicit_continuation_only=True)
    active = projected.active_turn or ("implicit" if not projected.input_positions else None)
    if (current := turns.id_for(active, source.batch.cut.position)) is not None:
        await _remember_turn(conn, source, current)
    return turns


async def _turn_aliases(
    conn: AsyncConnection, source: PreparedSource, origin: str, context: UUID, projected: Projected
) -> dict[str, UUID]:
    candidates = _candidate_ids(source, origin, projected)
    recorded = _recorded_claude_turns(source, projected)
    unconfirmed = {turn for provider, turn in candidates.items() if provider not in recorded}
    opened = await _opened_candidates(conn, source.binding.agent_id, context, unconfirmed)
    return {
        provider: turn
        for provider, turn in candidates.items()
        if provider in recorded or turn in opened
    }


def _candidate_ids(source: PreparedSource, origin: str, projected: Projected) -> dict[str, UUID]:
    binding = source.binding
    if binding.harness == "codex":
        return {
            entry.turn: timeline_id(origin, entry.turn)
            for entry in projected.items
            if entry.turn and entry.turn != "implicit"
        }
    return {
        turn: external_input_turn_id(origin, binding.process_generation, input_key)
        for turn, input_key in projected.input_turns
    }


def _recorded_claude_turns(source: PreparedSource, projected: Projected) -> set[str]:
    if source.binding.harness != "claude_code":
        return set()
    first_offsets: dict[str, int] = {}
    for offset, wire in projected.input_positions:
        _ = first_offsets.setdefault(wire, offset)
    return {
        provider
        for provider, key in projected.input_turns
        if first_offsets.get(wire_id(source.binding.harness, key), -1)
        >= source.watermark.handoff_end
    }


def _turn_positions(projected: Projected, aliases: dict[str, UUID]) -> tuple[tuple[int, UUID], ...]:
    positions: dict[UUID, int] = {}
    for entry in projected.items:
        if entry.turn is not None and (turn := aliases.get(entry.turn)) is not None:
            _ = positions.setdefault(turn, entry.offset)
    return tuple(sorted((position, turn) for turn, position in positions.items()))


async def _host_positions(
    conn: AsyncConnection, source: PreparedSource, context: UUID, origin: str
) -> tuple[tuple[int, UUID], ...]:
    rows = await aquery_all(
        conn,
        _PositionAnchor,
        """
        SELECT turn_id, (turn_anchor->>'record_start')::bigint AS record_start
        FROM agent_runtime_events
        WHERE agent_id=%s AND context_id=%s AND kind='turn_opened'
          AND turn_anchor->>'origin'=%s AND turn_anchor->>'record_start' IS NOT NULL
          AND (turn_anchor->>'record_start')::bigint < %s
        ORDER BY seq DESC
        LIMIT %s
        """,
        (
            source.binding.agent_id,
            context,
            origin,
            source.batch.cut.position,
            max(1, len(source.batch.candidates)),
        ),
    )
    return tuple((row.record_start, row.turn_id) for row in rows)


async def _opened_candidates(
    conn: AsyncConnection, agent_id: int, context: UUID, turns: Iterable[UUID]
) -> set[UUID]:
    keys = [
        key_bytes(source_key(agent_id, str(context), str(turn), "turn_opened")) for turn in turns
    ]
    if not keys:
        return set()
    rows = await aquery_all(
        conn,
        _OpenedTurn,
        """
        SELECT turn_id FROM agent_runtime_events
        WHERE agent_id=%s AND source_key=ANY(%s) AND kind='turn_opened'
        """,
        (agent_id, keys),
    )
    return {row.turn_id for row in rows}


async def _remember_turn(conn: AsyncConnection, source: PreparedSource, turn: UUID) -> None:
    cut = source.batch.cut
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_facts(binding_id,source_kind,fact_key,content_digest,source_offset)
        VALUES (%s,%s,%s,%s,%s)
        ON CONFLICT (binding_id, source_kind, fact_key) DO NOTHING
        """,
        (
            source.binding.binding_id,
            RECORD,
            record_turn_cut_key(source.binding.harness, cut.position, str(turn)),
            cut.anchor_digest,
            cut.position,
        ),
    )


async def _preceding_turn(conn: AsyncConnection, source: PreparedSource) -> UUID | None:
    result = await conn.execute(
        """
        SELECT substring(f.fact_key from '[^:]+$')::uuid
        FROM runtime_source_facts f
        WHERE f.binding_id=%s AND f.source_kind=%s AND f.source_offset=%s
          AND f.fact_key LIKE %s AND f.content_digest=%s
        ORDER BY f.fact_key LIMIT 1
        """,
        (
            source.binding.binding_id,
            RECORD,
            source.watermark.complete_position,
            record_turn_cut_key(source.binding.harness, source.watermark.complete_position, "%"),
            source.watermark.anchor_digest,
        ),
    )
    row = await result.fetchone()
    return row[0] if row is not None and isinstance(row[0], UUID) else None


def record_turn_cut_key(harness: str, position: int, suffix: str) -> str:
    prefix = "timeline-verified-turn" if harness == "antigravity" else "timeline-turn"
    return f"{prefix}:{position}:{suffix}"


@dataclass(frozen=True)
class RecordedInput:
    inbound_id: int
    offset: int
    block: int


def block_pos(entry: ProjectedItem) -> int:
    return int(entry.item.item_id.rsplit(".", 1)[-1])


async def recorded_inputs(
    conn: AsyncConnection,
    agent_id: int,
    projected: Projected,
    *,
    harness: str,
    rows: Sequence[FileRow],
    input_scope: RecordInputScope | None = None,
    snapshot: SealedSentSnapshot | None = None,
) -> list[RecordedInput]:
    inputs = [
        RecordedInput(entry.item.inbound_id, entry.offset, block_pos(entry))
        for entry in projected.items
        if entry.item.kind == "inbound_chat" and entry.item.inbound_id is not None
    ]
    if harness == "claude_code" and inputs:
        inputs.extend(
            await _merged_claude_inputs(conn, agent_id, rows, inputs, input_scope, snapshot)
        )
    return inputs


# meiva:link base/agents/history/docs/timeline/timeline.md
async def _ledger_inputs(
    conn: AsyncConnection,
    binding: RecoveryBinding,
    rows: Sequence[FileRow],
    ledger: Sequence[tuple[int, str]],
    snapshot: SealedSentSnapshot,
) -> list[RecordedInput]:
    if binding.harness != "antigravity" or not ledger:
        return []

    def wire(key: str) -> str:
        return wire_id(binding.harness, external_preparation_key(key))

    stamps = {row.offset: stamp_of(row.row.get("created_at")) for row in rows}
    offsets: dict[str, int] = {}
    wanted: dict[str, InputRow] = {}
    for offset, key in ledger:
        stamp = stamps.get(offset)
        if stamp is not None:
            offsets[wire(key)] = offset
            wanted[wire(key)] = InputRow(stamp)
    sent = await load_sealed_sent_rows(
        conn, binding.agent_id, wanted=wanted, wire_id=wire, snapshot=snapshot
    )
    found: list[RecordedInput] = []
    for row in sent.rows:
        offset = next((offsets[w] for key in row.input_keys if (w := wire(key)) in offsets), None)
        if offset is not None:
            found.append(RecordedInput(row.id, offset, 0))
    return found


# meiva:link base/agents/history/docs/timeline/timeline.md
async def sample_record_pickups(
    conn: AsyncConnection,
    source: PreparedSource,
    projected: Projected,
    rows: Sequence[FileRow],
    snapshot: SealedSentSnapshot,
) -> tuple[list[RecordedInput], list[RecordedInput]]:
    binding = source.binding
    inputs = await recorded_inputs(
        conn,
        binding.agent_id,
        projected,
        harness=binding.harness,
        rows=rows,
        input_scope=RecordInputScope(binding.epoch, binding.harness),
        snapshot=snapshot,
    )
    ledgered = await _ledger_inputs(
        conn,
        binding,
        (*rows, *source.timeline_relocated_inputs),
        source.timeline_input_keys,
        snapshot,
    )
    return inputs, ledgered


async def order_record_pickups(
    conn: AsyncConnection,
    binding: RecoveryBinding,
    rows: Sequence[FileRow],
    events: Sequence[SealEvent],
    observed_start: Callable[[SealEvent], datetime | None],
    inputs: Sequence[RecordedInput],
) -> None:
    recorded_at = {row.offset: row_ts(row) for row in rows}
    await remember_pickup_order(
        conn,
        binding.agent_id,
        binding.binding_id,
        [
            RecordedPickupInput(
                key_bytes(external_input_pickup_key(binding.agent_id, item.inbound_id)),
                item.offset,
                item.block,
            )
            for item in dict.fromkeys(inputs)
        ],
        [
            SealedRecordRow(
                key_bytes(event.source_key), recorded_at.get(event.start_pos), observed_start(event)
            )
            for event in events
            if event.visible and event.start_pos is not None
        ],
        sorted(
            {
                key_bytes(
                    turn_boundary_key(binding.agent_id, event.context_id, event.turn_id, "opened")
                )
                for event in events
                if event.turn_id is not None
            }
        ),
    )


def parse_ts(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return parse_utc_ms(raw)
    except ValueError:
        return None


def row_ts(row: FileRow) -> datetime | None:
    for name in ("timestamp", "created_at"):
        ts = parse_ts(row.row.get(name))
        if ts is not None:
            return ts
    return None


async def _merged_claude_inputs(
    conn: AsyncConnection,
    agent_id: int,
    rows: Sequence[FileRow],
    primaries: Sequence[RecordedInput],
    input_scope: RecordInputScope | None,
    snapshot: SealedSentSnapshot | None,
) -> list[RecordedInput]:
    at = {item.offset: item for item in primaries}
    positions: dict[str, RecordedInput] = {}
    for row in rows:
        primary = at.get(row.offset)
        if primary is not None:
            positions.update(dict.fromkeys(merged_input_wire_ids((row,)), primary))
    if not positions:
        return []
    sent = await load_sealed_sent_rows(
        conn,
        agent_id,
        wanted=merged_input_wire_ids(row for row in rows if row.offset in at),
        wire_id=lambda key: wire_id("claude_code", key),
        scope=input_scope,
        snapshot=snapshot,
    )
    merged: list[RecordedInput] = []
    for row in sent.rows:
        if row.kind != InboundKind.CHAT.value:
            continue
        found = next(
            (
                positions[wire]
                for key in row.input_keys
                if (wire := wire_id("claude_code", key)) in positions
            ),
            None,
        )
        if found is not None:
            merged.append(RecordedInput(row.id, found.offset, found.block))
    return merged
