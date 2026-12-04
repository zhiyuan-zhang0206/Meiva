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
_AMBIGUOUS = "timeline-publication-ambiguous:"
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
    ambiguous: bool

    def matches_turn(self, provider_turn: str) -> bool:
        return self.fact_key.split(":", 3)[2] == _provider_turn_key(provider_turn)

    def effect(self, mode: UserDeliveryMode) -> EffectIntent:
        business_key = self.fact_key.split(":", 3)[3]
        return EffectIntent(
            kind=EffectKind.PUBLICATION,
            source_key=urlsafe_b64encode(self.source_key).decode("ascii").rstrip("="),
            business_key=business_key,
            receipt_digest=publication_receipt_digest(
                business_key, self.source_key, mode.value
            ).hex(),
            delivery_mode=mode,
        )


def _provider_turn_key(provider_turn: str | None) -> str:
    return (
        "" if provider_turn is None else urlsafe_b64encode(provider_turn.encode()).decode("ascii")
    )


async def remember_pending_publication(
    conn: AsyncConnection,
    binding_id: UUID,
    source_key: str,
    business_key: str,
    offset: int,
    digest: str,
    provider_turn: str | None,
) -> None:
    key = f"{_PENDING}{key_bytes(source_key).hex()}:{_provider_turn_key(provider_turn)}:{business_key}"
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_facts
            (binding_id, source_kind, fact_key, content_digest, source_offset)
        VALUES (%s, 'record', %s, %s, %s)
        ON CONFLICT (binding_id, source_kind, fact_key) DO NOTHING
        """,
        (binding_id, key, digest, offset),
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
            reported.fact_key IS NOT NULL AS reported, ambiguous.fact_key IS NOT NULL AS ambiguous
        FROM runtime_source_facts f
        JOIN runtime_record_bindings b USING (binding_id)
        JOIN agent_runtime_events e
          ON e.agent_id=b.agent_id AND e.binding_id=b.binding_id
          AND e.source_key=decode(
            CASE WHEN f.fact_key LIKE %s THEN split_part(f.fact_key, ':', 2) END, 'hex')
        LEFT JOIN runtime_source_facts reported
          ON reported.binding_id=f.binding_id AND reported.source_kind='record'
          AND reported.fact_key=%s || substring(f.fact_key from %s)
        LEFT JOIN runtime_source_facts ambiguous
          ON ambiguous.binding_id=f.binding_id AND ambiguous.source_kind='record'
          AND ambiguous.fact_key=%s || substring(f.fact_key from %s)
        WHERE f.binding_id=%s AND f.source_kind='record' AND f.fact_key LIKE %s
          AND NOT EXISTS (
            SELECT 1 FROM agent_runtime_effects p
            WHERE p.agent_id=e.agent_id AND p.kind='publication'
              AND p.business_key=substring(f.fact_key from '^[^:]*:[^:]*:[^:]*:(.*)$')
          )
        ORDER BY e.start_pos, e.seq
        """,
        (
            _PENDING + "%",
            _REPORTED,
            len(_PENDING) + 1,
            _AMBIGUOUS,
            len(_PENDING) + 1,
            binding_id,
            _PENDING + "%",
        ),
    )


@dataclass(frozen=True)
class _ConsumedObservation:
    fact_key: str
    source_offset: int


@dataclass(frozen=True)
class PublicationResolution:
    effects: tuple[EffectIntent, ...] = ()
    ambiguous: tuple[PendingPublication, ...] = ()
    unresolved: tuple[PendingPublication, ...] = ()


async def resolve_pending_publications(
    conn: AsyncConnection,
    binding_id: UUID,
    agent_id: int,
    mode: UserDeliveryMode,
    observations: ObservationLedger | None,
    *,
    boundary: RecordPublicationBoundary | None = None,
    turn_ended: bool = False,
) -> PublicationResolution:
    if mode is UserDeliveryMode.SDK:
        return PublicationResolution()
    rows = await pending_publications(conn, binding_id)
    if not rows:
        return PublicationResolution()
    consumed = await _consumed_observations(conn, binding_id, rows)
    effects: list[EffectIntent] = []
    ambiguous: list[PendingPublication] = []
    waiting: list[PendingPublication] = []
    for row in rows:
        if row.ambiguous:
            continue
        evidence = await _observe_publication(
            conn, binding_id, agent_id, row, observations, consumed
        )
        if evidence == "conflict":
            ambiguous.append(row)
        elif evidence == "confirmed" or _after_input(row, boundary):
            effects.append(row.effect(mode))
        else:
            waiting.append(row)
    return PublicationResolution(
        tuple(effects),
        tuple(await _report_candidates(conn, binding_id, ambiguous, prefix=_AMBIGUOUS)),
        tuple(await _report_candidates(conn, binding_id, waiting, prefix=_REPORTED))
        if turn_ended
        else (),
    )


def _after_input(row: PendingPublication, boundary: RecordPublicationBoundary | None) -> bool:
    if boundary is None or boundary.offset is None:
        return False
    return row.start_pos >= boundary.offset or (
        boundary.provider_turn is not None and row.matches_turn(boundary.provider_turn)
    )


async def _consumed_observations(
    conn: AsyncConnection, binding_id: UUID, rows: Sequence[PendingPublication]
) -> dict[str, dict[str, int]]:
    result: dict[str, dict[str, int]] = {}
    for saved in await aquery_all(
        conn,
        _ConsumedObservation,
        """
        SELECT fact_key,source_offset FROM runtime_source_facts
        WHERE binding_id=%s AND source_kind='record' AND fact_key LIKE ANY(%s)
        """,
        (binding_id, list({_OBSERVATION + str(row.block_id) + ":%" for row in rows})),
    ):
        block, turn = saved.fact_key.removeprefix(_OBSERVATION).split(":")
        result.setdefault(block, {})[turn] = saved.source_offset
    return result


async def _observe_publication(
    conn: AsyncConnection,
    binding_id: UUID,
    agent_id: int,
    row: PendingPublication,
    observations: ObservationLedger | None,
    consumed: dict[str, dict[str, int]],
) -> Literal["confirmed", "conflict", "unknown"]:
    block = str(row.block_id)
    turn = str(row.turn_id) if row.turn_id is not None else None
    prior = consumed.setdefault(block, {})
    match = observations.match_reply(agent_id, block, turn) if observations is not None else None
    if match is None:
        if not prior:
            return "unknown"
        return "confirmed" if row.start_pos in prior.values() else "conflict"
    identity, reading = match
    if (offset := prior.get(identity.turn_id)) is not None:
        return "confirmed" if offset == row.start_pos else "conflict"
    if reading.ended_at is None:
        return "unknown"
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_facts
            (binding_id, source_kind, fact_key, content_digest, source_offset)
        SELECT binding_id, source_kind, %s, content_digest, source_offset
        FROM runtime_source_facts
        WHERE binding_id=%s AND source_kind='record' AND fact_key=%s
        ON CONFLICT DO NOTHING
        """,
        (f"{_OBSERVATION}{block}:{identity.turn_id}", binding_id, row.fact_key),
    )
    prior[identity.turn_id] = row.start_pos
    return "confirmed"


async def _report_candidates(
    conn: AsyncConnection, binding_id: UUID, rows: Sequence[PendingPublication], *, prefix: str
) -> list[PendingPublication]:
    pending = [row for row in rows if prefix == _AMBIGUOUS or not row.reported]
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
