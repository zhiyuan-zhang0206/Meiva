from base64 import urlsafe_b64encode
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from psycopg import AsyncConnection

from base.agents.runtime_events.model import (
    EffectIntent,
    EffectKind,
    TimelineConflictError,
    key_bytes,
    publication_receipt_digest,
)
from base.agents.runtime_events.record_publication import (
    RECORDED_RECORD_INPUT,
    RecordPublicationBoundary,
)
from base.agents.runtime_events.timing import ObservationLedger
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import aquery_all
from base.log import logger

_PENDING = "timeline-publication-pending:"
_REPORTED = "timeline-publication-unattributed:"
_DUPLICATE = "timeline-publication-duplicate:"
_CONTRADICTED = "timeline-publication-contradicted:"
_OBSERVATION = "timeline-reply-observation:"


@dataclass(frozen=True)
class PendingPublication:
    fact_key: str
    source_key: bytes
    source_binding: UUID
    inherited: bool
    original_publication_offset: int | None
    block_id: UUID
    turn_id: UUID | None
    start_pos: int
    end_pos: int
    reported: bool
    duplicate: bool
    contradicted: bool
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


async def remember_pending_publications(
    conn: AsyncConnection,
    binding_id: UUID,
    publications: Sequence[tuple[EffectIntent, int, str]],
) -> None:
    rows = [
        (f"{_PENDING}{key_bytes(intent.source_key).hex()}:{intent.business_key}", digest, offset)
        for intent, offset, digest in publications
        if intent.source_key is not None
    ]
    if not rows:
        return
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_facts
            (binding_id, source_kind, fact_key, content_digest, source_offset)
        SELECT %s, 'record', fact_key, content_digest, source_offset
        FROM unnest(%s::text[],%s::text[],%s::bigint[]) WITH ORDINALITY
            AS item(fact_key,content_digest,source_offset,input_order)
        ORDER BY input_order
        ON CONFLICT (binding_id, source_kind, fact_key) DO NOTHING
        """,
        (
            binding_id,
            [key for key, _, _ in rows],
            [digest for _, digest, _ in rows],
            [offset for _, _, offset in rows],
        ),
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
            e.binding_id AS source_binding, e.binding_id<>b.binding_id AS inherited,
            CASE WHEN old_gate.source_offset IS NOT NULL
                THEN GREATEST(origin.legacy_settled_cut,old_gate.source_offset)
            END AS original_publication_offset,
            reported.fact_key IS NOT NULL AS reported, duplicate.fact_key IS NOT NULL AS duplicate,
            contradicted.fact_key IS NOT NULL AS contradicted, f.content_digest AS text_digest
        FROM runtime_source_facts f
        JOIN runtime_record_bindings b USING (binding_id)
        JOIN agent_runtime_events e
          ON e.agent_id=b.agent_id AND e.epoch=b.epoch
          AND e.source_key=decode(
            CASE WHEN f.fact_key LIKE %s THEN split_part(f.fact_key, ':', 2) END, 'hex')
        JOIN runtime_record_bindings owner ON owner.binding_id=e.binding_id
        JOIN runtime_source_watermarks origin
          ON origin.binding_id=e.binding_id AND origin.source_kind='record'
        LEFT JOIN runtime_source_facts old_gate
          ON old_gate.binding_id=e.binding_id AND old_gate.source_kind='record'
          AND old_gate.fact_key=%s
        LEFT JOIN runtime_source_facts reported
          ON reported.binding_id=f.binding_id AND reported.source_kind='record'
          AND reported.fact_key=%s || substring(f.fact_key from %s)
        LEFT JOIN runtime_source_facts duplicate
          ON duplicate.binding_id=f.binding_id AND duplicate.source_kind='record'
          AND duplicate.fact_key=%s || substring(f.fact_key from %s)
        LEFT JOIN runtime_source_facts contradicted
          ON contradicted.binding_id=f.binding_id AND contradicted.source_kind='record'
          AND contradicted.fact_key=%s || substring(f.fact_key from %s)
        WHERE f.binding_id=%s AND f.source_kind='record' AND f.fact_key LIKE %s
          AND NOT e.record_body_unavailable
          AND e.start_pos>=origin.legacy_settled_cut
          AND (e.binding_id=b.binding_id OR (
              owner.state='sealed' AND owner.session_id=b.session_id AND owner.harness=b.harness
              AND EXISTS (
                  SELECT 1 FROM runtime_source_facts original
                  WHERE original.binding_id=e.binding_id AND original.source_kind='record'
                    AND original.fact_key=f.fact_key AND original.content_digest=f.content_digest
              )
          ))
          AND NOT EXISTS (
            SELECT 1 FROM agent_runtime_effects p
            WHERE p.agent_id=e.agent_id AND p.kind='publication'
              AND p.business_key=substring(f.fact_key from '^[^:]*:[^:]*:(.*)$')
          )
        ORDER BY e.seq
        """,
        (
            _PENDING + "%",
            RECORDED_RECORD_INPUT,
            _REPORTED,
            len(_PENDING) + 1,
            _DUPLICATE,
            len(_PENDING) + 1,
            _CONTRADICTED,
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
    binding_id: UUID


@dataclass(frozen=True)
class PublicationResolution:
    effects: tuple[EffectIntent, ...] = ()
    unresolved: tuple[PendingPublication, ...] = ()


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
    consumed = await _consumed_observations(conn, rows)
    effects: list[EffectIntent] = []
    observed: list[_ConsumedObservation] = []
    duplicates: list[PendingPublication] = []
    waiting: list[PendingPublication] = []
    contradicted: list[PendingPublication] = []
    for row in rows:
        if row.duplicate:
            continue
        evidence = _observe_publication(agent_id, row, observations, consumed, observed)
        if evidence == "duplicate":
            duplicates.append(row)
        elif evidence == "confirmed" or (
            evidence == "unknown"
            and _record_only_attribution(row, boundary, observations, agent_id)
        ):
            effects.append(row.effect(mode))
        else:
            if evidence == "mismatch" and not row.contradicted:
                contradicted.append(row)
            if (
                evidence == "mismatch"
                or ended_turn is not None
                or _reply_turn_closed(observations, agent_id, row)
            ):
                waiting.append(row)
    await _seal_observations(conn, observed)
    _ = await _mark_candidates(conn, binding_id, duplicates, prefix=_DUPLICATE)
    _ = await _mark_candidates(conn, binding_id, contradicted, prefix=_CONTRADICTED)
    return PublicationResolution(
        tuple(effects),
        tuple(await _mark_candidates(conn, binding_id, waiting, prefix=_REPORTED)),
    )


def _reply_turn_closed(
    observations: ObservationLedger | None, agent_id: int, row: PendingPublication
) -> bool:
    if observations is None:
        return False
    turn = str(row.turn_id) if row.turn_id is not None else None
    if turn is not None and observations.turn_closed(turn):
        return True
    match = observations.match_reply(agent_id, str(row.block_id), turn)
    return match is not None and observations.turn_closed(match[0].turn_id)


def _record_only_attribution(
    row: PendingPublication,
    boundary: RecordPublicationBoundary,
    observations: ObservationLedger | None,
    agent_id: int,
) -> bool:
    turn = str(row.turn_id) if row.turn_id is not None else None
    offset = row.original_publication_offset if row.inherited else boundary.offset
    return (
        boundary.admission
        and offset is not None
        and row.start_pos > offset
        and not row.contradicted
        and (
            observations is None
            or not observations.has_turn_or_reply_observation(agent_id, turn, str(row.block_id))
        )
    )


async def _consumed_observations(
    conn: AsyncConnection, rows: Sequence[PendingPublication]
) -> dict[tuple[UUID, str], dict[str, _ConsumedObservation]]:
    result: dict[tuple[UUID, str], dict[str, _ConsumedObservation]] = {}
    for saved in await aquery_all(
        conn,
        _ConsumedObservation,
        """
        SELECT fact_key,source_offset,content_digest,binding_id FROM runtime_source_facts
        WHERE binding_id=ANY(%s) AND source_kind='record' AND fact_key LIKE ANY(%s)
        """,
        (
            list({row.source_binding for row in rows}),
            list({_OBSERVATION + str(row.block_id) + ":%" for row in rows}),
        ),
    ):
        block, turn = saved.fact_key.removeprefix(_OBSERVATION).split(":")
        result.setdefault((saved.binding_id, block), {})[turn] = saved
    return result


def _observe_publication(
    agent_id: int,
    row: PendingPublication,
    observations: ObservationLedger | None,
    consumed: dict[tuple[UUID, str], dict[str, _ConsumedObservation]],
    observed: list[_ConsumedObservation],
) -> Literal["confirmed", "duplicate", "mismatch", "unknown"]:
    block = str(row.block_id)
    turn = str(row.turn_id) if row.turn_id is not None else None
    prior = consumed.setdefault((row.source_binding, block), {})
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
    saved = _ConsumedObservation(
        f"{_OBSERVATION}{row.block_id}:{identity.turn_id}",
        row.start_pos,
        row.text_digest,
        row.source_binding,
    )
    observed.append(saved)
    prior[identity.turn_id] = saved
    return _prior_attribution(row, saved)


async def _seal_observations(
    conn: AsyncConnection, observed: Sequence[_ConsumedObservation]
) -> None:
    if observed and await _insert_observed_replies(conn, observed) != len(observed):
        raise TimelineConflictError("Publication evidence changed during record sealing")


async def _insert_observed_replies(
    conn: AsyncConnection, observed: Sequence[_ConsumedObservation]
) -> int:
    result = await conn.execute(
        """
        INSERT INTO runtime_source_facts
            (binding_id, source_kind, fact_key, content_digest, source_offset)
        SELECT binding_id, 'record', fact_key, content_digest, source_offset
        FROM unnest(%s::uuid[],%s::text[],%s::text[],%s::bigint[])
            AS batch(binding_id,fact_key,content_digest,source_offset)
        ON CONFLICT DO NOTHING
        """,
        (
            [item.binding_id for item in observed],
            [item.fact_key for item in observed],
            [item.content_digest for item in observed],
            [item.source_offset for item in observed],
        ),
    )
    return result.rowcount


async def remember_observed_record_reply(
    conn: AsyncConnection, binding_id: UUID, block: UUID, turn: str, offset: int, digest: str
) -> _ConsumedObservation:
    key = f"{_OBSERVATION}{block}:{turn}"
    observation = _ConsumedObservation(key, offset, digest, binding_id)
    if await _insert_observed_replies(conn, (observation,)):
        return observation
    (saved,) = await aquery_all(
        conn,
        _ConsumedObservation,
        "SELECT fact_key,source_offset,content_digest,binding_id FROM runtime_source_facts"
        " WHERE binding_id=%s AND source_kind='record' AND fact_key=%s",
        (binding_id, key),
    )
    return saved


def _unique_observation(prior: dict[str, _ConsumedObservation]) -> _ConsumedObservation | None:
    return next(iter(prior.values())) if len(prior) == 1 else None


def _prior_attribution(
    row: PendingPublication, prior: _ConsumedObservation
) -> Literal["confirmed", "duplicate", "mismatch", "unknown"]:
    if row.text_digest != prior.content_digest:
        return "mismatch"
    return "confirmed" if row.start_pos == prior.source_offset else "duplicate"


async def _mark_candidates(
    conn: AsyncConnection, binding_id: UUID, rows: Sequence[PendingPublication], *, prefix: str
) -> list[PendingPublication]:
    pending = [row for row in rows if prefix != _REPORTED or not row.reported]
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
