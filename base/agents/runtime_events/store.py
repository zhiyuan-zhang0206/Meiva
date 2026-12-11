from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection, sql
from psycopg.types.json import Jsonb

from base.agents.incarnation.write_lease import lock_runtime_writer
from base.agents.runtime_events.model import (
    EffectIntent,
    EffectKind,
    SealBatch,
    SealEvent,
    TimelineConflictError,
    key_bytes,
)
from base.api_contracts.runtime_event import RuntimeEventKind
from base.db.rows import aquery_all, aquery_one
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError


@dataclass(frozen=True)
class _Head:
    last_seq: int
    epoch: int


@dataclass(frozen=True)
class _EventIdentity:
    source_key: bytes
    semantic_digest: bytes
    epoch: int
    context_id: UUID
    kind: str
    provenance: str
    visible: bool
    quote_eligible: bool


@dataclass(frozen=True)
class _BindingScope:
    binding_id: UUID
    epoch: int


@dataclass(frozen=True)
class _EffectCursor:
    last_no: int
    contiguous_acked: int


@dataclass(frozen=True)
class _Hole:
    effect_no: int


async def append_seal(
    pool: AsyncConnectionSource, incarnation: RuntimeIncarnation, batch: SealBatch
) -> int | None:
    async with async_write_transaction(pool) as conn:
        await lock_runtime_writer(conn, incarnation)
        return await append_under_owner_lock(conn, incarnation, batch)


async def append_under_owner_lock[Row](
    conn: AsyncConnection[Row], incarnation: RuntimeIncarnation, batch: SealBatch
) -> int | None:
    lease = incarnation.write_lease
    if lease is None or lease.epoch != batch.epoch:
        raise StaleIncarnationError("Runtime timeline requires the current epoch lease")
    return await append_runtime_batch_locked(conn, incarnation.agent_id, batch)


async def append_runtime_batch_locked[Row](
    conn: AsyncConnection[Row], agent_id: int, batch: SealBatch
) -> int | None:
    stream = await aquery_one(
        conn,
        _Head,
        "SELECT last_seq,epoch FROM agent_runtime_streams WHERE agent_id=%s AND active FOR UPDATE",
        (agent_id,),
    )
    if stream is None:
        return None
    if batch.epoch != stream.epoch and not any(
        event.kind is RuntimeEventKind.HARNESS_SWITCH for event in batch.events
    ):
        raise TimelineConflictError("Only a harness switch may advance the runtime stream epoch")
    head = await append_events(conn, agent_id, stream.last_seq, batch.events)
    if head != stream.last_seq:
        _ = await conn.execute(
            "UPDATE agent_runtime_streams SET last_seq=%s, epoch=%s, context_id=%s WHERE agent_id=%s",
            (head, batch.epoch, batch.context_id, agent_id),
        )
    for kind in EffectKind:
        intents = tuple(effect for effect in batch.effects if effect.kind is kind)
        if intents:
            await _register_effects(conn, agent_id, kind, intents)
    return head


async def append_events[Row](
    conn: AsyncConnection[Row], agent_id: int, head: int, events: Sequence[SealEvent]
) -> int:
    if not events:
        return head
    indexed = {
        row.source_key: row
        for row in await aquery_all(
            conn,
            _EventIdentity,
            "SELECT source_key,semantic_digest,epoch,context_id,kind,provenance,visible,quote_eligible "
            "FROM agent_runtime_events WHERE agent_id=%s AND source_key=ANY(%s)",
            (agent_id, [key_bytes(event.source_key) for event in events]),
        )
    }
    rows: list[tuple[object, ...]] = []
    bindings: set[_BindingScope] = set()
    for event in events:
        key = key_bytes(event.source_key)
        digest = bytes.fromhex(event.semantic_digest)
        candidate = _EventIdentity(
            key,
            digest,
            event.epoch,
            event.context_id,
            event.kind.value,
            event.provenance.value,
            event.visible,
            event.quote_eligible,
        )
        if (existing := indexed.get(key)) is not None:
            if existing != candidate:
                raise TimelineConflictError("A source key has different sealed semantics")
            continue
        indexed[key] = candidate
        head += 1
        if event.binding_id is not None:
            bindings.add(_BindingScope(event.binding_id, event.epoch))
        rows.append(
            (
                agent_id,
                head,
                event.epoch,
                event.context_id,
                event.kind.value,
                key,
                digest,
                event.turn_id,
                event.block_id,
                event.provenance.value,
                event.visible,
                event.quote_eligible,
                event.binding_id,
                event.checkpoint_id,
                event.start_pos,
                event.end_pos,
                event.block_pos,
                bytes.fromhex(event.anchor_digest) if event.anchor_digest else None,
                event.fact_ref,
                event.fact_code,
                key_bytes(event.related_key) if event.related_key else None,
                event.member_from,
                event.member_to,
                event.started_at,
                event.ended_at,
                Jsonb(event.turn_anchor.model_dump(mode="json")) if event.turn_anchor else None,
            )
        )
    if bindings:
        await _require_same_scope(conn, agent_id, bindings)
    if rows:
        await _insert_event_batch(conn, rows)
    return head


async def _require_same_scope[Row](
    conn: AsyncConnection[Row], agent_id: int, bindings: set[_BindingScope]
) -> None:
    matches = await aquery_all(
        conn,
        _BindingScope,
        "SELECT binding_id, epoch FROM runtime_record_bindings WHERE agent_id=%s AND binding_id=ANY(%s)",
        (agent_id, [scope.binding_id for scope in bindings]),
    )
    if set(matches) != bindings:
        raise TimelineConflictError("A record binding belongs to another source scope")


async def _insert_event_batch[Row](
    conn: AsyncConnection[Row], rows: list[tuple[object, ...]]
) -> None:
    values = sql.SQL("({})").format(sql.SQL(",").join([sql.Placeholder()] * len(rows[0])))
    _ = await conn.execute(
        sql.SQL(
            """
            INSERT INTO agent_runtime_events (
                agent_id, seq, epoch, context_id, kind, source_key, semantic_digest,
                turn_id, block_id, provenance, visible, quote_eligible, binding_id, checkpoint_id,
                start_pos, end_pos, block_pos, anchor_digest, fact_ref, fact_code,
                related_key, member_from, member_to, started_at, ended_at, turn_anchor
            ) VALUES {}
            """
        ).format(sql.SQL(",").join([values] * len(rows))),
        [value for row in rows for value in row],
    )


async def append_usage_effects[Row](
    conn: AsyncConnection[Row], agent_id: int, intents: tuple[EffectIntent, ...]
) -> None:
    if any(effect.kind is not EffectKind.USAGE for effect in intents):
        raise ValueError("A usage seal can only register usage effects")
    if intents:
        await _register_effects(conn, agent_id, EffectKind.USAGE, intents)


@dataclass(frozen=True)
class _EffectIdentity:
    business_key: str
    receipt_ref: UUID | None
    receipt_digest: bytes
    source_key: bytes | None
    delivery_mode: str | None


async def _register_effects[Row](
    conn: AsyncConnection[Row], agent_id: int, kind: EffectKind, intents: tuple[EffectIntent, ...]
) -> None:
    _ = await conn.execute(
        "INSERT INTO agent_runtime_effect_cursors (agent_id, kind) VALUES (%s,%s) ON CONFLICT DO NOTHING",
        (agent_id, kind.value),
    )
    cursor = await aquery_one(
        conn,
        _EffectCursor,
        "SELECT last_no,contiguous_acked FROM agent_runtime_effect_cursors WHERE agent_id=%s AND kind=%s FOR UPDATE",
        (agent_id, kind.value),
    )
    if cursor is None:
        raise ValueError("Incomplete runtime index state")
    known = {
        row.business_key: row
        for row in await aquery_all(
            conn,
            _EffectIdentity,
            "SELECT business_key,receipt_ref,receipt_digest,source_key,delivery_mode "
            "FROM agent_runtime_effects WHERE agent_id=%s AND kind=%s AND business_key=ANY(%s)",
            (agent_id, kind.value, [item.business_key for item in intents]),
        )
    }
    fresh: list[_EffectIdentity] = []
    for effect in intents:
        identity = _EffectIdentity(
            effect.business_key,
            effect.receipt_ref,
            bytes.fromhex(effect.receipt_digest),
            key_bytes(effect.source_key) if effect.source_key is not None else None,
            effect.delivery_mode.value if effect.delivery_mode is not None else None,
        )
        if (prior := known.get(effect.business_key)) is not None:
            if prior != identity:
                raise TimelineConflictError("An effect key has different sealed semantics")
            continue
        known[effect.business_key] = identity
        fresh.append(identity)
    if fresh:
        await _insert_effect_batch(conn, agent_id, kind, cursor.last_no, fresh)


async def _insert_effect_batch[Row](
    conn: AsyncConnection[Row],
    agent_id: int,
    kind: EffectKind,
    head: int,
    effects: list[_EffectIdentity],
) -> None:
    result = await conn.execute(
        """
        WITH inserted AS (
            INSERT INTO agent_runtime_effects (
                agent_id, kind, business_key, effect_no, receipt_ref, receipt_digest,
                source_key, delivery_mode, state
            )
            SELECT %(agent)s,%(kind)s,business_key,%(head)s + input_order,receipt_ref,
                receipt_digest,source_key,delivery_mode,
                CASE WHEN %(kind)s='usage' AND receipt_ref IS NULL
                     THEN 'missing_evidence' ELSE 'pending' END
            FROM unnest(%(keys)s::text[],%(refs)s::uuid[],%(digests)s::bytea[],
                        %(sources)s::bytea[],%(modes)s::text[]) WITH ORDINALITY
                AS batch(business_key,receipt_ref,receipt_digest,source_key,delivery_mode,input_order)
            WHERE %(kind)s <> 'publication' OR EXISTS (
                SELECT FROM agent_runtime_events e WHERE e.agent_id=%(agent)s
                    AND e.source_key=batch.source_key
                    AND e.visible AND e.kind='reply' AND e.provenance IN ('native','provider')
                    AND (e.binding_id IS NOT NULL OR e.checkpoint_id IS NOT NULL)
            )
            RETURNING effect_no
        )
        UPDATE agent_runtime_effect_cursors
        SET last_no=(SELECT max(effect_no) FROM inserted)
        WHERE agent_id=%(agent)s AND kind=%(kind)s AND (SELECT count(*) FROM inserted)=%(size)s
        """,
        {
            "agent": agent_id,
            "kind": kind.value,
            "head": head,
            "keys": [item.business_key for item in effects],
            "refs": [item.receipt_ref for item in effects],
            "digests": [item.receipt_digest for item in effects],
            "sources": [item.source_key for item in effects],
            "modes": [item.delivery_mode for item in effects],
            "size": len(effects),
        },
    )
    if result.rowcount != 1:
        raise TimelineConflictError("A publication effect needs an original visible reply")


@dataclass(frozen=True)
class PendingEffect:
    effect_no: int
    business_key: str
    receipt_ref: UUID | None
    receipt_digest: bytes
    source_key: bytes | None
    delivery_mode: str | None


async def mark_publication_missing_evidence(
    conn: AsyncConnection, agent_id: int, effect: PendingEffect
) -> None:
    await conn.execute(
        "UPDATE agent_runtime_effects SET state='missing_evidence' "
        "WHERE agent_id=%s AND kind='publication' AND effect_no=%s "
        "AND receipt_digest=%s AND state='pending'",
        (agent_id, effect.effect_no, effect.receipt_digest),
    )


async def acknowledge(
    conn: AsyncConnection, agent_id: int, kind: EffectKind, effect_no: int, digest: bytes
) -> int:
    cursor = await aquery_one(
        conn,
        _EffectCursor,
        "SELECT last_no,contiguous_acked FROM agent_runtime_effect_cursors WHERE agent_id=%s AND kind=%s FOR UPDATE",
        (agent_id, kind.value),
    )
    if cursor is None:
        raise TimelineConflictError("Unknown effect partition")
    result = await conn.execute(
        "UPDATE agent_runtime_effects SET state='acked' "
        "WHERE agent_id=%s AND kind=%s AND effect_no=%s AND receipt_digest=%s",
        (agent_id, kind.value, effect_no, digest),
    )
    if result.rowcount != 1:
        raise TimelineConflictError("The effect outcome does not match the sealed receipt")
    hole = await aquery_one(
        conn,
        _Hole,
        "SELECT effect_no FROM agent_runtime_effects WHERE agent_id=%s AND kind=%s "
        "AND effect_no>%s AND state<>'acked' ORDER BY effect_no LIMIT 1",
        (agent_id, kind.value, cursor.contiguous_acked),
    )
    watermark = cursor.last_no if hole is None else hole.effect_no - 1
    if watermark != cursor.contiguous_acked:
        await conn.execute(
            "UPDATE agent_runtime_effect_cursors SET contiguous_acked=%s WHERE agent_id=%s AND kind=%s",
            (watermark, agent_id, kind.value),
        )
    return watermark
