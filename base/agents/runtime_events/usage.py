from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from uuid import NAMESPACE_URL, UUID, uuid5

from psycopg import AsyncConnection
from psycopg.rows import class_row
from pydantic import TypeAdapter

from base.agents.runtime_events.model import MAX_SEAL_EFFECTS, EffectIntent, EffectKind
from base.api_contracts.usage import UsageEvidence, UsageEvidenceStatus
from base.db.rows import aquery_all, aquery_one
from base.db.usage_ledger import same_sealed_usage
from base.deploy.schema.forward_markers import RUNTIME_USAGE_RECEIPTS
from base.lm.usage.receipt import decode_receipt, encode_receipt
from base.log import logger


@dataclass(frozen=True, slots=True)
class UsageOrigin:
    agent_id: int
    epoch: int
    harness: str
    session_id: str
    generation: str
    turn_id: str


@dataclass(frozen=True, slots=True)
class StagedUsage:
    receipt_id: UUID
    agent_id: int
    epoch: int
    harness: str
    session_id: str
    generation: str
    turn_id: str
    business_key: str
    model: str
    status: str
    payload: bytes | None
    record_key: str | None
    pricing: str | None
    native_checkpoint_id: str | None

    def digest(self) -> bytes:
        return sha256(b"runtime-usage-receipt:v1\0" + _SEALED_USAGE.dump_json(self)).digest()

    def locator(self) -> StagedUsage:
        return replace(self, status=UsageEvidenceStatus.PENDING.value, payload=None)

    def matches_digest(self, digest: bytes) -> bool:
        return digest == self.digest() or (digest == self.locator().digest())

    def intent(self) -> EffectIntent:
        return EffectIntent(
            kind=EffectKind.USAGE,
            business_key=self.business_key,
            receipt_digest=self.digest().hex(),
            receipt_ref=None if self.status == UsageEvidenceStatus.MISSING else self.receipt_id,
        )


_SEALED_USAGE = TypeAdapter(StagedUsage)


async def usage_schema[Row](conn: AsyncConnection[Row]) -> bool:
    return (
        await (
            await conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name=%s", (RUNTIME_USAGE_RECEIPTS,)
            )
        ).fetchone()
        is not None
    )


def freeze_usage(
    origin: UsageOrigin,
    evidence: UsageEvidence,
    *,
    record_key: str | None = None,
    pricing: str | None = None,
    checkpoint_id: str | None = None,
) -> StagedUsage:
    entry = evidence.entry
    if entry is not None and (
        entry.call_id != evidence.business_key
        or entry.agent_id != origin.agent_id
        or entry.model != evidence.model
        or (entry.source or "meiva") != origin.harness
        or entry.usage_kind != "agent"
    ):
        raise ValueError("Usage receipt disagrees with its original call identity")
    receipt_id = uuid5(NAMESPACE_URL, f"meiva:usage:{origin.agent_id}:{evidence.business_key}")
    return StagedUsage(
        receipt_id,
        origin.agent_id,
        origin.epoch,
        origin.harness,
        origin.session_id,
        origin.generation,
        origin.turn_id,
        evidence.business_key,
        evidence.model,
        evidence.status.value,
        encode_receipt(entry) if entry is not None else None,
        record_key,
        pricing,
        checkpoint_id,
    )


def _receipt_parameters(receipt: StagedUsage) -> dict[str, object]:
    return {
        "receipt_id": receipt.receipt_id,
        "agent_id": receipt.agent_id,
        "epoch": receipt.epoch,
        "harness": receipt.harness,
        "session_id": receipt.session_id,
        "generation": receipt.generation,
        "turn_id": receipt.turn_id,
        "business_key": receipt.business_key,
        "model": receipt.model,
        "status": receipt.status,
        "payload": receipt.payload,
        "checkpoint_id": receipt.native_checkpoint_id,
        "record_key": receipt.record_key,
        "pricing": receipt.pricing,
    }


_INSERT_RECEIPT = """
        INSERT INTO agent_runtime_usage_receipts (
            receipt_id, agent_id, epoch, harness, session_id, generation, turn_id,
            business_key, model, status, payload, native_checkpoint_id, record_key, pricing
        ) VALUES (
            %(receipt_id)s, %(agent_id)s, %(epoch)s, %(harness)s, %(session_id)s, %(generation)s,
            %(turn_id)s, %(business_key)s, %(model)s, %(status)s, %(payload)s, %(checkpoint_id)s,
            %(record_key)s, %(pricing)s
        ) ON CONFLICT (agent_id, business_key) DO NOTHING
"""


async def stage_receipt[Row](conn: AsyncConnection[Row], receipt: StagedUsage) -> StagedUsage:
    # meiva:link base/lm/usage/README.md
    result = await conn.execute(_INSERT_RECEIPT, _receipt_parameters(receipt))
    if result.rowcount == 1:
        return receipt
    return await _resolve_conflict(conn, receipt)


@dataclass(frozen=True, slots=True)
class _ReceiptID:
    receipt_id: UUID


async def stage_external_receipts[Row](
    conn: AsyncConnection[Row], receipts: Sequence[StagedUsage]
) -> None:
    if not receipts:
        return
    row = receipts[0]
    async with conn.cursor(row_factory=class_row(_ReceiptID)) as cur:
        _ = await cur.execute(
            """
        INSERT INTO agent_runtime_usage_receipts (
            receipt_id, agent_id, epoch, harness, session_id, generation, turn_id,
            business_key, model, status, payload, record_key, pricing
        )
        SELECT u.receipt_id, %s, %s, %s, %s, %s, %s,
               u.business_key, u.model, u.status, u.payload, u.record_key, u.pricing
        FROM unnest(%s::uuid[], %s::text[], %s::text[], %s::text[], %s::bytea[],
                    %s::text[], %s::text[]) WITH ORDINALITY
          AS u(receipt_id, business_key, model, status, payload, record_key, pricing, input_order)
        ORDER BY u.input_order
        ON CONFLICT (agent_id, business_key) DO NOTHING
        RETURNING receipt_id
        """,
            (
                row.agent_id,
                row.epoch,
                row.harness,
                row.session_id,
                row.generation,
                row.turn_id,
                [receipt.receipt_id for receipt in receipts],
                [receipt.business_key for receipt in receipts],
                [receipt.model for receipt in receipts],
                [receipt.status for receipt in receipts],
                [receipt.payload for receipt in receipts],
                [receipt.record_key for receipt in receipts],
                [receipt.pricing for receipt in receipts],
            ),
        )
        inserted = {row.receipt_id for row in await cur.fetchall()}
    for receipt in receipts:
        if receipt.receipt_id in inserted:
            inserted.remove(receipt.receipt_id)
        else:
            _ = await _resolve_conflict(conn, receipt)


async def _resolve_conflict[Row](conn: AsyncConnection[Row], receipt: StagedUsage) -> StagedUsage:
    existing = await fetch_receipt(conn, receipt.receipt_id, receipt.agent_id)
    if existing is None:
        raise RuntimeError("Usage receipt is missing after a business key conflict")
    if existing.locator() == receipt.locator() and receipt.harness != "meiva":
        if receipt.payload is None:
            return existing
        if existing.status == UsageEvidenceStatus.PENDING:
            return await resolve_receipt(conn, receipt)
    if not _equivalent(existing, receipt):
        logger.warning(
            "Sealed usage evidence conflicts for agent {agent_id} receipt {receipt_id}",
            event="runtime_usage_receipt_conflict",
            agent_id=receipt.agent_id,
            receipt_id=str(receipt.receipt_id),
        )
    return existing


def _equivalent(first: StagedUsage, second: StagedUsage) -> bool:
    if first == second:
        return True
    if (
        first.locator() != second.locator()
        or first.status != second.status
        or first.payload is None
        or second.payload is None
    ):
        return False
    return same_sealed_usage(decode_receipt(first.payload), decode_receipt(second.payload))


async def fetch_receipt[Row](
    conn: AsyncConnection[Row], receipt_id: UUID, agent_id: int
) -> StagedUsage | None:
    return await aquery_one(
        conn,
        StagedUsage,
        """
        SELECT receipt_id, agent_id, epoch, harness, session_id, generation, turn_id,
               business_key, model, status, payload, record_key, pricing, native_checkpoint_id
        FROM agent_runtime_usage_receipts WHERE receipt_id=%s AND agent_id=%s
        """,
        (receipt_id, agent_id),
    )


async def unsealed_bindings[Row](
    conn: AsyncConnection[Row], binding_ids: Sequence[UUID]
) -> set[UUID]:
    if not binding_ids or not await usage_schema(conn):
        return set()
    rows = await aquery_all(
        conn,
        _Binding,
        """
        SELECT b.binding_id FROM runtime_record_bindings b
        WHERE b.binding_id=ANY(%s) AND b.state IN ('active','recovering') AND EXISTS (
            SELECT 1 FROM agent_runtime_usage_receipts u
            WHERE u.agent_id=b.agent_id AND u.epoch=b.epoch AND u.harness=b.harness
              AND u.session_id=b.session_id AND u.generation=b.process_generation::text
              AND u.seal_id IS NULL AND EXISTS (
                  SELECT 1 FROM runtime_source_facts f
                  WHERE f.binding_id=b.binding_id AND f.source_kind='record'
                    AND f.fact_key=u.record_key
              )
        )
        """,
        (list(binding_ids),),
    )
    return {row.binding_id for row in rows}


@dataclass(frozen=True, slots=True)
class _Binding:
    binding_id: UUID


async def resolve_receipt[Row](conn: AsyncConnection[Row], receipt: StagedUsage) -> StagedUsage:
    updated = await conn.execute(
        "UPDATE agent_runtime_usage_receipts SET status=%s,payload=%s "
        "WHERE receipt_id=%s AND status='pending'",
        (receipt.status, receipt.payload, receipt.receipt_id),
    )
    if updated.rowcount == 1:
        return receipt
    saved = await fetch_receipt(conn, receipt.receipt_id, receipt.agent_id)
    if saved is None:
        raise RuntimeError("Usage receipt disappeared during resolution")
    return saved


async def external_turn_locator[Row](
    conn: AsyncConnection[Row], origin: UsageOrigin
) -> tuple[str | None, str | None]:
    row = await aquery_one(
        conn,
        _TurnLocator,
        """
            SELECT record_key,pricing FROM agent_runtime_usage_receipts
            WHERE (agent_id,epoch,harness,session_id,generation,turn_id)=(%s,%s,%s,%s,%s,%s)
            ORDER BY business_key LIMIT 1
            """,
        (
            origin.agent_id,
            origin.epoch,
            origin.harness,
            origin.session_id,
            origin.generation,
            origin.turn_id,
        ),
    )
    return (row.record_key, row.pricing) if row is not None else (None, None)


@dataclass(frozen=True, slots=True)
class _TurnLocator:
    record_key: str | None
    pricing: str | None


async def seal_external_receipts[Row](
    conn: AsyncConnection[Row], binding_id: UUID, seal_id: UUID, cut: int
) -> tuple[EffectIntent, ...]:
    rows = await aquery_all(
        conn,
        StagedUsage,
        """
        WITH proved AS (
            SELECT u.receipt_id, f.source_offset
            FROM runtime_record_bindings b
            JOIN runtime_source_watermarks w ON w.binding_id=b.binding_id AND w.source_kind='record'
            JOIN agent_runtime_usage_receipts u
              ON (u.agent_id,u.epoch,u.harness,u.session_id)=(b.agent_id,b.epoch,b.harness,b.session_id)
              AND u.generation=b.process_generation::text
            JOIN runtime_source_facts f ON f.binding_id=b.binding_id AND f.source_kind='record'
              AND f.fact_key=u.record_key
            WHERE b.binding_id=%s AND b.state IN ('active','recovering','sealed')
              AND u.seal_id IS NULL
              AND f.source_offset >= w.legacy_settled_cut AND f.source_offset < %s
            ORDER BY f.source_offset,u.business_key LIMIT %s
        )
        UPDATE agent_runtime_usage_receipts u SET binding_id=%s,seal_id=%s,record_start=p.source_offset
        FROM proved p WHERE u.receipt_id=p.receipt_id AND u.seal_id IS NULL
        RETURNING u.receipt_id,u.agent_id,u.epoch,u.harness,u.session_id,u.generation,u.turn_id,
                  u.business_key,u.model,u.status,u.payload,u.record_key,u.pricing,u.native_checkpoint_id
        """,
        (binding_id, cut, MAX_SEAL_EFFECTS, binding_id, seal_id),
    )
    return tuple(
        row.intent() for row in sorted(rows, key=lambda row: (row.turn_id, row.business_key))
    )


async def seal_recovered_receipt[Row](
    conn: AsyncConnection[Row], original: StagedUsage, receipt: StagedUsage
) -> EffectIntent | None:
    stored = await stage_receipt(conn, receipt)
    attached = await conn.execute(
        """
        UPDATE agent_runtime_usage_receipts child
        SET binding_id=parent.binding_id,seal_id=parent.seal_id,record_start=parent.record_start
        FROM agent_runtime_usage_receipts parent
        WHERE child.receipt_id=%s AND child.seal_id IS NULL
          AND parent.receipt_id=%s AND parent.seal_id IS NOT NULL
          AND (child.agent_id,child.epoch,child.harness,child.session_id,child.generation,child.turn_id,
               child.record_key,child.pricing)
            = (parent.agent_id,parent.epoch,parent.harness,parent.session_id,parent.generation,
               parent.turn_id,parent.record_key,parent.pricing)
        """,
        (stored.receipt_id, original.receipt_id),
    )
    return stored.intent() if attached.rowcount else None
