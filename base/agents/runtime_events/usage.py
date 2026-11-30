from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from uuid import NAMESPACE_URL, UUID, uuid5

from psycopg import AsyncConnection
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

    def digest(self) -> bytes:
        return sha256(b"runtime-usage-receipt:v1\0" + _SEALED_USAGE.dump_json(self)).digest()

    def locator(self) -> StagedUsage:
        return replace(self, status=UsageEvidenceStatus.PENDING.value, payload=None)

    def matches_digest(self, digest: bytes) -> bool:
        return digest == self.digest() or (
            self.harness != "meiva" and digest == self.locator().digest()
        )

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


def freeze_usage(origin: UsageOrigin, evidence: UsageEvidence) -> StagedUsage:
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
    )


async def stage_receipt[Row](
    conn: AsyncConnection[Row], receipt: StagedUsage, *, checkpoint_id: str | None = None
) -> StagedUsage:
    # meiva:link base/lm/usage/README.md
    parameters = {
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
        "checkpoint_id": checkpoint_id,
    }
    result = await conn.execute(
        """
        INSERT INTO agent_runtime_usage_receipts (
            receipt_id, agent_id, epoch, harness, session_id, generation, turn_id,
            business_key, model, status, payload, native_checkpoint_id
        ) VALUES (
            %(receipt_id)s, %(agent_id)s, %(epoch)s, %(harness)s, %(session_id)s, %(generation)s,
            %(turn_id)s, %(business_key)s, %(model)s, %(status)s, %(payload)s, %(checkpoint_id)s
        ) ON CONFLICT (agent_id, business_key) DO NOTHING
        """,
        parameters,
    )
    if result.rowcount == 1:
        return receipt
    existing = await fetch_receipt(conn, receipt.receipt_id, receipt.agent_id)
    if existing is None:
        raise RuntimeError("Usage receipt is missing after a business key conflict")
    if existing.locator() == receipt.locator() and receipt.harness != "meiva":
        if receipt.payload is None:
            return existing
        if existing.status == UsageEvidenceStatus.PENDING:
            _ = await conn.execute(
                "UPDATE agent_runtime_usage_receipts SET status=%s,payload=%s "
                "WHERE receipt_id=%s AND status='pending'",
                (receipt.status, receipt.payload, receipt.receipt_id),
            )
            return receipt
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
               business_key, model, status, payload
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
        WHERE b.binding_id=ANY(%s) AND b.state='active' AND EXISTS (
            SELECT 1 FROM agent_runtime_usage_receipts u
            WHERE u.agent_id=b.agent_id AND u.epoch=b.epoch AND u.harness=b.harness
              AND u.session_id=b.session_id AND u.seal_id IS NULL
        )
        """,
        (list(binding_ids),),
    )
    return {row.binding_id for row in rows}


@dataclass(frozen=True, slots=True)
class _Binding:
    binding_id: UUID


async def seal_external_receipts[Row](
    conn: AsyncConnection[Row], binding_id: UUID, seal_id: UUID
) -> tuple[EffectIntent, ...]:
    rows = await aquery_all(
        conn,
        StagedUsage,
        """
        SELECT u.receipt_id, u.agent_id, u.epoch, u.harness, u.session_id, u.generation, u.turn_id,
               u.business_key, u.model, u.status, u.payload
        FROM agent_runtime_usage_receipts u
        JOIN runtime_record_bindings b
          ON (u.agent_id,u.epoch,u.harness,u.session_id)=(b.agent_id,b.epoch,b.harness,b.session_id)
        WHERE b.binding_id=%s AND b.state='active' AND u.seal_id IS NULL
        ORDER BY u.turn_id,u.business_key LIMIT %s
        """,
        (binding_id, MAX_SEAL_EFFECTS),
    )
    if rows:
        _ = await conn.execute(
            "UPDATE agent_runtime_usage_receipts SET binding_id=%s, seal_id=%s "
            "WHERE receipt_id=ANY(%s) AND seal_id IS NULL",
            (binding_id, seal_id, [row.receipt_id for row in rows]),
        )
    return tuple(row.intent() for row in rows)
