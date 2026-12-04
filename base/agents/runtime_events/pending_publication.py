from base64 import urlsafe_b64encode
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection

from base.agents.runtime_events.model import (
    EffectIntent,
    EffectKind,
    key_bytes,
    publication_receipt_digest,
)
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import aquery_all
from base.log import logger

_PENDING = "timeline-publication-pending:"
_REPORTED = "timeline-publication-unattributed:"


@dataclass(frozen=True)
class PendingPublication:
    fact_key: str
    source_key: bytes
    block_id: UUID
    turn_id: UUID | None
    start_pos: int
    end_pos: int
    reported: bool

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
            reported.fact_key IS NOT NULL AS reported
        FROM runtime_source_facts f
        JOIN runtime_record_bindings b USING (binding_id)
        JOIN agent_runtime_events e
          ON e.agent_id=b.agent_id AND e.binding_id=b.binding_id
          AND e.source_key=decode(
            CASE WHEN f.fact_key LIKE %s THEN split_part(f.fact_key, ':', 2) END, 'hex')
        LEFT JOIN runtime_source_facts reported
          ON reported.binding_id=f.binding_id AND reported.source_kind='record'
          AND reported.fact_key=%s || substring(f.fact_key from %s)
        WHERE f.binding_id=%s AND f.source_kind='record' AND f.fact_key LIKE %s
          AND NOT EXISTS (
            SELECT 1 FROM agent_runtime_effects p
            WHERE p.agent_id=e.agent_id AND p.kind='publication'
              AND p.business_key=substring(f.fact_key from '^[^:]*:[^:]*:[^:]*:(.*)$')
          )
        ORDER BY e.start_pos, e.seq
        """,
        (_PENDING + "%", _REPORTED, len(_PENDING) + 1, binding_id, _PENDING + "%"),
    )


async def mark_unattributed_publications(
    conn: AsyncConnection, binding_id: UUID, rows: Sequence[PendingPublication]
) -> list[PendingPublication]:
    pending = [row for row in rows if not row.reported]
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
            (_REPORTED, len(_PENDING) + 1, binding_id, [row.fact_key for row in pending]),
        )
    return pending


def warn_unattributed_publications(agent_id: int, rows: Sequence[PendingPublication]) -> None:
    if rows:
        start = min(row.start_pos for row in rows)
        end = max(row.end_pos for row in rows)
        count = len({row.start_pos for row in rows})
        logger.warning(
            "Runtime publication attribution unresolved for agent {}: {} record rows in bytes [{}, {})",
            agent_id,
            count,
            start,
            end,
            event="runtime_publication_unattributed",
            agent_id=agent_id,
            count=count,
            start_pos=start,
            end_pos=end,
        )
