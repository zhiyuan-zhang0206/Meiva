from base64 import urlsafe_b64encode
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from psycopg import AsyncConnection

from base.agents.runtime_events.model import (
    EffectIntent,
    EffectKind,
    key_bytes,
    publication_receipt_digest,
)
from base.agents.runtime_events.record_publication import RecordPublicationBoundary
from base.agents.runtime_events.timing import ObservationLedger
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import aquery_all
from base.log import logger

_PENDING = "timeline-publication-pending:"
_REPORTED = "timeline-publication-unattributed:"
_DUPLICATE = "timeline-publication-duplicate:"
_OBSERVATION = "timeline-reply-observation:"


@dataclass(frozen=True)
class PendingPublication:
    fact_key: str
    source_key: bytes
    block_id: UUID
    turn_id: UUID | None
    start_pos: int
    end_pos: int
    reported: bool
    duplicate: bool
    text_digest: str

    def effect(self, mode: UserDeliveryMode) -> EffectIntent:
        business_key = self.fact_key.split(":", 2)[2]
        return EffectIntent(
            kind=EffectKind.PUBLICATION,
            source_key=urlsafe_b64encode(self.source_key).decode("ascii").rstrip("="),
            business_key=business_key,
            receipt_digest=publication_receipt_digest(
                business_key, self.source_key, mode.value
            ).hex(),
            delivery_mode=mode,
        )


async def remember_pending_publication(
    conn: AsyncConnection,
    binding_id: UUID,
    source_key: str,
    business_key: str,
    offset: int,
    text_digest: str,
) -> None:
    key = f"{_PENDING}{key_bytes(source_key).hex()}:{business_key}"
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_facts
            (binding_id, source_kind, fact_key, content_digest, source_offset)
        VALUES (%s, 'record', %s, %s, %s)
        ON CONFLICT (binding_id, source_kind, fact_key) DO NOTHING
        """,
        (binding_id, key, text_digest, offset),
    )


async def pending_publications(
    conn: AsyncConnection,
    binding_id: UUID,
) -> list[PendingPublication]:
    return await aquery_all(
        conn,
        PendingPublication,
        """
        SELECT f.fact_key,e.source_key,e.block_id,e.turn_id,e.start_pos,e.end_pos,
            reported.fact_key IS NOT NULL AS reported, duplicate.fact_key IS NOT NULL AS duplicate,
            f.content_digest AS text_digest
        FROM runtime_source_facts f
        JOIN runtime_record_bindings b USING (binding_id)
        JOIN runtime_source_watermarks w
          ON w.binding_id=f.binding_id AND w.source_kind='record'
        JOIN agent_runtime_events e
          ON e.agent_id=b.agent_id AND e.binding_id=b.binding_id
          AND e.source_key=decode(
            CASE WHEN f.fact_key LIKE %s THEN split_part(f.fact_key, ':', 2) END, 'hex')
        LEFT JOIN runtime_source_facts reported
          ON reported.binding_id=f.binding_id AND reported.source_kind='record'
          AND reported.fact_key=%s || substring(f.fact_key from %s)
        LEFT JOIN runtime_source_facts duplicate
          ON duplicate.binding_id=f.binding_id AND duplicate.source_kind='record'
          AND duplicate.fact_key=%s || substring(f.fact_key from %s)
        WHERE f.binding_id=%s AND f.source_kind='record' AND f.fact_key LIKE %s
          AND e.start_pos>=w.legacy_settled_cut
          AND NOT EXISTS (
            SELECT 1 FROM agent_runtime_effects p
            WHERE p.agent_id=e.agent_id AND p.kind='publication'
              AND p.business_key=substring(f.fact_key from '^[^:]*:[^:]*:(.*)$')
          )
        ORDER BY e.start_pos, e.seq
        """,
        (
            _PENDING + "%",
            _REPORTED,
            len(_PENDING) + 1,
            _DUPLICATE,
            len(_PENDING) + 1,
            binding_id,
            _PENDING + "%",
        ),
    )


@dataclass(frozen=True)
class _ConsumedObservation:
    fact_key: str
    source_offset: int
    content_digest: str


@dataclass(frozen=True)
class PublicationResolution:
    effects: tuple[EffectIntent, ...] = ()
    unresolved: tuple[PendingPublication, ...] = ()
    digest_mismatches: tuple[PendingPublication, ...] = ()


async def resolve_pending_publications(
    conn: AsyncConnection,
    binding_id: UUID,
    agent_id: int,
    mode: UserDeliveryMode,
    observations: ObservationLedger | None,
    *,
    boundary: RecordPublicationBoundary,
    ended_turn: UUID | None = None,
) -> PublicationResolution:
    if mode is UserDeliveryMode.SDK:
        return PublicationResolution()
    rows = await pending_publications(conn, binding_id)
    if not rows:
        return PublicationResolution()
    consumed = await _consumed_observations(conn, binding_id, rows)
    effects: list[EffectIntent] = []
    duplicates: list[PendingPublication] = []
    waiting: list[PendingPublication] = []
    published_blocks: set[UUID] = set()
    for row in rows:
        if row.duplicate:
            continue
        evidence = await _observe_publication(
            conn, binding_id, agent_id, row, observations, consumed
        )
        if evidence == "duplicate":
            duplicates.append(row)
        elif evidence == "confirmed" or (evidence == "unknown" and _after_input(row, boundary)):
            effects.append(row.effect(mode))
            published_blocks.add(row.block_id)
        else:
            waiting.append(row)
    _ = await _report_candidates(conn, binding_id, duplicates, prefix=_DUPLICATE)
    fallback = await _finish_unclaimed_replies(
        conn, binding_id, agent_id, observations, waiting, boundary, consumed, published_blocks
    )
    effects.extend(row.effect(mode) for row in fallback)
    unresolved = _remaining_unresolved(waiting, fallback, observations, agent_id, ended_turn)
    return PublicationResolution(
        tuple(effects),
        tuple(await _report_candidates(conn, binding_id, unresolved, prefix=_REPORTED)),
        tuple(fallback),
    )


def _remaining_unresolved(
    waiting: Sequence[PendingPublication],
    fallback: Sequence[PendingPublication],
    observations: ObservationLedger | None,
    agent_id: int,
    ended_turn: UUID | None,
) -> list[PendingPublication]:
    resolved = {row.fact_key for row in fallback}
    return [
        row
        for row in waiting
        if row.fact_key not in resolved
        and (ended_turn is not None or _closed_reply_turn(observations, agent_id, row) is not None)
    ]


@dataclass(frozen=True)
class _PublishedBlock:
    block_id: UUID
    turn_id: UUID | None


async def _finish_unclaimed_replies(
    conn: AsyncConnection,
    binding_id: UUID,
    agent_id: int,
    observations: ObservationLedger | None,
    waiting: Sequence[PendingPublication],
    boundary: RecordPublicationBoundary,
    consumed: dict[str, dict[str, _ConsumedObservation]],
    published_blocks: set[UUID],
) -> list[PendingPublication]:
    if observations is None:
        return []
    candidates: dict[tuple[str, UUID], list[PendingPublication]] = {}
    for row in waiting:
        if row.block_id in published_blocks or not _after_input(row, boundary):
            continue
        turn = _closed_reply_turn(observations, agent_id, row)
        if turn is not None and turn not in consumed[str(row.block_id)]:
            candidates.setdefault((turn, row.block_id), []).append(row)
    unique = [(turn, rows[0]) for (turn, _), rows in candidates.items() if len(rows) == 1]
    published = await _already_published_blocks(conn, binding_id, [row for _, row in unique])
    fallback: list[PendingPublication] = []
    for turn, row in unique:
        if _PublishedBlock(row.block_id, UUID(turn)) in published:
            continue
        if _PublishedBlock(row.block_id, None) in published:
            continue
        _ = await _consume_observation(conn, binding_id, row, turn)
        fallback.append(row)
    return fallback


def _closed_reply_turn(
    observations: ObservationLedger | None, agent_id: int, row: PendingPublication
) -> str | None:
    if observations is None:
        return None
    turn = str(row.turn_id) if row.turn_id is not None else None
    match = observations.match_reply(agent_id, str(row.block_id), turn)
    if match is not None and observations.turn_closed(match[0].turn_id):
        return match[0].turn_id
    return None


async def _already_published_blocks(
    conn: AsyncConnection, binding_id: UUID, rows: Sequence[PendingPublication]
) -> set[_PublishedBlock]:
    if not rows:
        return set()
    return set(
        await aquery_all(
            conn,
            _PublishedBlock,
            """
        SELECT DISTINCT e.block_id,e.turn_id
        FROM agent_runtime_events e JOIN agent_runtime_effects p USING (agent_id, source_key)
        WHERE e.binding_id=%s AND p.kind='publication' AND e.block_id=ANY(%s)
        """,
            (binding_id, [row.block_id for row in rows]),
        )
    )


def _after_input(row: PendingPublication, boundary: RecordPublicationBoundary) -> bool:
    return boundary.admission and boundary.offset is not None and row.start_pos > boundary.offset


async def _consumed_observations(
    conn: AsyncConnection, binding_id: UUID, rows: Sequence[PendingPublication]
) -> dict[str, dict[str, _ConsumedObservation]]:
    result: dict[str, dict[str, _ConsumedObservation]] = {}
    for saved in await aquery_all(
        conn,
        _ConsumedObservation,
        """
        SELECT fact_key,source_offset,content_digest FROM runtime_source_facts
        WHERE binding_id=%s AND source_kind='record' AND fact_key LIKE ANY(%s)
        """,
        (binding_id, list({_OBSERVATION + str(row.block_id) + ":%" for row in rows})),
    ):
        block, turn = saved.fact_key.removeprefix(_OBSERVATION).split(":")
        result.setdefault(block, {})[turn] = saved
    return result


async def _observe_publication(
    conn: AsyncConnection,
    binding_id: UUID,
    agent_id: int,
    row: PendingPublication,
    observations: ObservationLedger | None,
    consumed: dict[str, dict[str, _ConsumedObservation]],
) -> Literal["confirmed", "duplicate", "mismatch", "unknown"]:
    block = str(row.block_id)
    turn = str(row.turn_id) if row.turn_id is not None else None
    prior = consumed.setdefault(block, {})
    match = (
        observations.match_reply(agent_id, block, turn, row.text_digest)
        if observations is not None
        else None
    )
    if match is None:
        saved = prior.get(turn) if turn is not None else _unique_observation(prior)
        if saved is not None:
            return _prior_attribution(row, saved)
        if observations is not None and observations.match_reply(agent_id, block, turn) is not None:
            return "mismatch"
        return "unknown"
    identity, _ = match
    if (saved := prior.get(identity.turn_id)) is not None:
        return _prior_attribution(row, saved)
    prior[identity.turn_id] = await _consume_observation(conn, binding_id, row, identity.turn_id)
    return "confirmed"


async def _consume_observation(
    conn: AsyncConnection, binding_id: UUID, row: PendingPublication, turn: str
) -> _ConsumedObservation:
    key = f"{_OBSERVATION}{row.block_id}:{turn}"
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_facts
            (binding_id, source_kind, fact_key, content_digest, source_offset)
        VALUES (%s, 'record', %s, %s, %s)
        ON CONFLICT DO NOTHING
        """,
        (binding_id, key, row.text_digest, row.start_pos),
    )
    return _ConsumedObservation(key, row.start_pos, row.text_digest)


def _unique_observation(prior: dict[str, _ConsumedObservation]) -> _ConsumedObservation | None:
    return next(iter(prior.values())) if len(prior) == 1 else None


def _prior_attribution(
    row: PendingPublication, prior: _ConsumedObservation
) -> Literal["confirmed", "duplicate", "mismatch", "unknown"]:
    if row.text_digest != prior.content_digest:
        return "mismatch"
    return "confirmed" if row.start_pos == prior.source_offset else "duplicate"


async def _report_candidates(
    conn: AsyncConnection, binding_id: UUID, rows: Sequence[PendingPublication], *, prefix: str
) -> list[PendingPublication]:
    pending = [row for row in rows if prefix == _DUPLICATE or not row.reported]
    if pending:
        _ = await conn.execute(
            """
            INSERT INTO runtime_source_facts
                (binding_id, source_kind, fact_key, content_digest, source_offset)
            SELECT binding_id, source_kind, %s || substring(fact_key from %s),
                content_digest, source_offset
            FROM runtime_source_facts
            WHERE binding_id=%s AND source_kind='record' AND fact_key=ANY(%s)
            ON CONFLICT DO NOTHING
            """,
            (prefix, len(_PENDING) + 1, binding_id, [row.fact_key for row in pending]),
        )
    return pending


def warn_unattributed_publications(
    agent_id: int, rows: Sequence[PendingPublication], *, reason: str
) -> None:
    if rows:
        start = min(row.start_pos for row in rows)
        end = max(row.end_pos for row in rows)
        count = len({row.start_pos for row in rows})
        logger.warning(
            "Runtime publication attribution unresolved for agent {}: {} record rows in bytes [{}, {}) ({})",
            agent_id,
            count,
            start,
            end,
            reason,
            event="runtime_publication_unattributed",
            agent_id=agent_id,
            reason=reason,
            count=count,
            start_pos=start,
            end_pos=end,
        )


def warn_reply_digest_mismatches(agent_id: int, rows: Sequence[PendingPublication]) -> None:
    if rows:
        start = min(row.start_pos for row in rows)
        end = max(row.end_pos for row in rows)
        count = len({row.start_pos for row in rows})
        logger.warning(
            "Runtime publication used unique record rows for agent {} despite a reply digest mismatch: {} rows in bytes [{}, {})",
            agent_id,
            count,
            start,
            end,
            event="runtime_publication_digest_mismatch",
            agent_id=agent_id,
            count=count,
            start_pos=start,
            end_pos=end,
        )
