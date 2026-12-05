from collections.abc import Iterable
from dataclasses import dataclass, field
from uuid import UUID

from psycopg import AsyncConnection

from base.agents.history.runtime_locators import source_key
from base.agents.history.transcript_timeline.project import Projected
from base.agents.history.transcript_timeline.record.harness import wire_id
from base.agents.runtime_events.model import key_bytes
from base.db.rows import aquery_all
from base.log import logger
from services.agent_runner.agent_host.runtime_timeline import external_input_turn_id, timeline_id
from services.agent_runner.agent_host.scheduling.record_recovery.model import RECORD, PreparedSource


@dataclass(frozen=True)
class RecordTurnIds:
    origin: str
    input_turns: dict[str, UUID]
    positions: tuple[tuple[int, UUID], ...] = ()
    preceding: UUID | None = None
    fixed_positions: dict[int, UUID] = field(default_factory=dict)

    def id_for(self, provider_turn: str | None, offset: int) -> UUID | None:
        if (fixed := self.fixed_positions.get(offset)) is not None:
            return fixed
        if provider_turn is not None and (exact := self.input_turns.get(provider_turn)) is not None:
            return exact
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
            _cut_key_prefix(cut.position) + str(turn),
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
            _cut_key_prefix(source.watermark.complete_position) + "%",
            source.watermark.anchor_digest,
        ),
    )
    row = await result.fetchone()
    return row[0] if row is not None and isinstance(row[0], UUID) else None


def _cut_key_prefix(position: int) -> str:
    return f"timeline-turn:{position}:"
