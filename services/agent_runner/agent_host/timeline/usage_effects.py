import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from uuid import UUID

from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from base.agents.history.checkpoint import CheckpointReadError
from base.agents.runtime_events.model import (
    MAX_SEAL_EFFECTS,
    EffectIntent,
    EffectKind,
    TimelineConflictError,
)
from base.agents.runtime_events.store import acknowledge, append_usage_effects
from base.agents.runtime_events.usage import (
    StagedUsage,
    UsageOrigin,
    fetch_receipt,
    freeze_usage,
    resolve_receipt,
    seal_recovered_receipt,
    usage_schema,
)
from base.api_contracts.usage import (
    UsageEvidence,
    UsageEvidenceStatus,
    UsageLedgerConflictError,
    UsageLedgerEntry,
    UsageLedgerWriteError,
)
from base.db import Database
from base.db.rows import aquery_all
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.db.usage_ledger import read_usage_row, same_sealed_usage, sealed_usage_writer
from base.lm.pricing.usage_snapshot import UsagePricing
from base.lm.usage.receipt import decode_receipt, encode_receipt
from base.log import logger
from services.agent_runner.agent_host.timeline.usage_recovery import (
    CheckpointUsageReader,
    RecoveryStatus,
    read_checkpoint_usage,
    recover_usage,
)


@dataclass(frozen=True, slots=True)
class UsageEffect:
    agent_id: int
    effect_no: int
    business_key: str
    receipt_ref: UUID
    receipt_digest: bytes


@dataclass(frozen=True, slots=True)
class UsageSettlement:
    read: Callable[[str], UsageLedgerEntry | None]
    write: Callable[[UsageLedgerEntry], bool]
    cluster: str
    checkpoint: CheckpointUsageReader | None = None

    def __call__(self, receipt: StagedUsage) -> bool:
        if receipt.payload is not None:
            frozen = decode_receipt(receipt.payload)
            if not _original_call(receipt, frozen, self.cluster):
                raise TimelineConflictError("Sealed usage does not identify the original call")
            try:
                _ = self.write(frozen)
            except UsageLedgerConflictError as exc:
                raise TimelineConflictError(
                    "Ledger usage conflicts with its sealed call evidence"
                ) from exc
            return True
        original = self.read(receipt.business_key)
        if original is None:
            return False
        frozen = (
            UsagePricing.decode(receipt.pricing).apply(original)
            if receipt.pricing is not None
            else None
        )
        if not _original_call(receipt, original, self.cluster) or (
            frozen is not None and not same_sealed_usage(original, frozen)
        ):
            raise TimelineConflictError("Ledger usage conflicts with its sealed call evidence")
        return True


def _original_call(receipt: StagedUsage, entry: UsageLedgerEntry, cluster: str) -> bool:
    return (
        entry.call_id,
        entry.agent_id,
        entry.cluster,
        entry.source or "meiva",
        entry.usage_kind,
    ) == (
        receipt.business_key,
        receipt.agent_id,
        cluster,
        receipt.harness,
        "agent",
    ) and receipt.model in (entry.model, entry.requested_model)


async def reconcile_usage_effect(
    pool: AsyncConnectionSource, settle: UsageSettlement, effect: UsageEffect
) -> bool:
    async with pool.connection() as conn:
        receipt = await fetch_receipt(conn, effect.receipt_ref, effect.agent_id)
    if (
        receipt is None
        or receipt.business_key != effect.business_key
        or not receipt.matches_digest(effect.receipt_digest)
    ):
        raise TimelineConflictError("Usage effect does not match its private receipt")
    if receipt.status == UsageEvidenceStatus.MISSING:
        return False
    if not await asyncio.to_thread(settle, receipt):
        if receipt.status != UsageEvidenceStatus.PENDING:
            return False
        receipt = await _recover_receipt(pool, receipt, effect, settle.checkpoint)
        if receipt.payload is None or not await asyncio.to_thread(settle, receipt):
            return False
    async with async_write_transaction(pool) as conn:
        _ = await acknowledge(
            conn, effect.agent_id, EffectKind.USAGE, effect.effect_no, effect.receipt_digest
        )
    return True


async def _recover_receipt(
    pool: AsyncConnectionSource,
    receipt: StagedUsage,
    effect: UsageEffect,
    checkpoint: CheckpointUsageReader | None,
) -> StagedUsage:
    result = await recover_usage(pool, receipt, checkpoint)
    if result is RecoveryStatus.WAITING:
        return receipt
    if result is RecoveryStatus.MISSING:
        resolved = replace(receipt, status=UsageEvidenceStatus.MISSING.value)
    else:
        entry = result[0]
        if not _original_call(receipt, entry, entry.cluster):
            raise TimelineConflictError("Recovered usage belongs to a different call")
        status = UsageEvidenceStatus.COMPLETE if entry.complete else UsageEvidenceStatus.PARTIAL
        resolved = replace(receipt, status=status.value, payload=encode_receipt(entry))
    async with async_write_transaction(pool) as conn:
        saved = await resolve_receipt(conn, resolved)
        if saved.status == UsageEvidenceStatus.MISSING:
            _ = await conn.execute(
                """
                UPDATE agent_runtime_effects SET state='missing_evidence'
                WHERE agent_id=%s AND kind='usage' AND effect_no=%s
                    AND receipt_digest=%s AND state='pending'
                """,
                (effect.agent_id, effect.effect_no, effect.receipt_digest),
            )
        elif saved.payload is not None and isinstance(result, tuple):
            await _append_recovered_steps(conn, saved, result[1:])
    return saved


async def _append_recovered_steps[Row](
    conn: AsyncConnection[Row], original: StagedUsage, entries: tuple[UsageLedgerEntry, ...]
) -> None:
    origin = UsageOrigin(
        original.agent_id,
        original.epoch,
        original.harness,
        original.session_id,
        original.generation,
        original.turn_id,
    )
    intents: list[EffectIntent] = []
    for entry in entries:
        evidence = UsageEvidence(entry.call_id, entry.model, UsageEvidenceStatus.COMPLETE, entry)
        receipt = freeze_usage(
            origin, evidence, record_key=original.record_key, pricing=original.pricing
        )
        if (intent := await seal_recovered_receipt(conn, original, receipt)) is not None:
            intents.append(intent)
    await append_usage_effects(conn, origin.agent_id, tuple(intents))


async def _pending_usage(
    pool: AsyncConnectionSource, machine: str, after: tuple[int, int]
) -> list[UsageEffect]:
    async with pool.connection() as conn:
        if not await usage_schema(conn):
            return []
        return await aquery_all(
            conn,
            UsageEffect,
            """
            SELECT e.agent_id,e.effect_no,e.business_key,e.receipt_ref,e.receipt_digest
            FROM agent_runtime_effects e
            JOIN agents_meta a ON a.id=e.agent_id
            WHERE a.machine=%s AND e.kind='usage' AND e.state='pending'
                AND (e.agent_id,e.effect_no)>(%s,%s)
            ORDER BY e.agent_id,e.effect_no LIMIT %s
            """,
            (machine, *after, MAX_SEAL_EFFECTS),
        )


async def reconcile_usage_page(
    pool: AsyncConnectionSource, machine: str, after: tuple[int, int], settle: UsageSettlement
) -> tuple[int, int]:
    effects = await _pending_usage(pool, machine, after)
    for effect in effects:
        try:
            _ = await reconcile_usage_effect(pool, settle, effect)
        except (TimelineConflictError, UsageLedgerWriteError) as exc:
            logger.warning(
                "Timeline usage for agent {} effect {} awaits reconciliation: {}",
                effect.agent_id,
                effect.effect_no,
                type(exc).__name__,
            )
        except CheckpointReadError as exc:
            logger.warning(
                "Timeline usage for agent {} effect {} skipped this pass: {}",
                effect.agent_id,
                effect.effect_no,
                exc,
            )
    if len(effects) == MAX_SEAL_EFFECTS:
        return (effects[-1].agent_id, effects[-1].effect_no)
    return (0, 0)


async def run_usage_worker(
    db: Database,
    machine: str,
    *,
    cluster: str,
    interval: float,
) -> None:
    ledger_pool = db.pool(min_size=0, max_size=1, timeout=interval, row_factory=dict_row)
    try:
        async with db.async_pool(
            AsyncConnectionPool, min_size=0, max_size=1, timeout=interval
        ) as pool:
            settle = UsageSettlement(
                partial(read_usage_row, ledger_pool.connection),
                sealed_usage_writer(ledger_pool.connection),
                cluster,
                checkpoint=partial(read_checkpoint_usage, ledger_pool.connection),
            )
            after = (0, 0)
            while True:
                try:
                    after = await reconcile_usage_page(pool, machine, after, settle)
                except (DatabaseError, PoolTimeout) as exc:
                    logger.warning("Timeline usage scan deferred: {}", type(exc).__name__)
                await asyncio.sleep(interval)
    finally:
        await asyncio.to_thread(ledger_pool.close)
