from collections.abc import Sequence
from dataclasses import replace
from hashlib import sha256
from uuid import UUID

from langchain_core.messages import AIMessage, BaseMessage
from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict

from base.agents.history.transcript_timeline.record.harness import wire_id
from base.agents.incarnation.write_lease import lock_runtime_writer
from base.agents.runtime_events.model import EffectIntent
from base.agents.runtime_events.usage import (
    StagedUsage,
    UsageOrigin,
    external_turn_locator,
    freeze_usage,
    stage_external_receipts,
    stage_receipt,
    usage_schema,
)
from base.api_contracts.usage import (
    CaptureUsageBooking,
    ExternalUsageStage,
    ExternalUsageTurn,
    UsageEvidence,
    UsageEvidenceStatus,
    UsageLedger,
    UsageLedgerEntry,
)
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.lm.catalog import ModelCatalog
from base.lm.content import message_addl_kwargs
from base.lm.pricing.usage_snapshot import UsagePricing
from base.lm.usage import UsageOptions, log_usage_from_message
from base.lm.usage.receipt import decode_receipt
from base.log import logger
from base.native_process.runtime_incarnation import (
    RuntimeIncarnation,
    RuntimeWriteLease,
    StaleIncarnationError,
)


class _NativeEvidence(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    lease_id: str
    turn: int
    business_key: str | None
    model: str
    payload: str | None
    pricing: str | None = None


async def seal_native_receipts[Row](
    conn: AsyncConnection[Row],
    incarnation: RuntimeIncarnation,
    checkpoint_id: str,
    turn: int,
    messages: Sequence[BaseMessage],
) -> tuple[EffectIntent, ...]:
    lease = incarnation.write_lease
    if lease is None or lease.epoch is None or not await usage_schema(conn):
        return ()
    origin = UsageOrigin(
        incarnation.agent_id,
        lease.epoch,
        "meiva",
        str(lease.id),
        str(incarnation.generation),
        str(turn),
    )
    effects: list[EffectIntent] = []
    for message in messages:
        if not isinstance(message, AIMessage):
            continue
        raw = message_addl_kwargs(message).get("meiva_usage_evidence")
        if raw is None:
            continue
        marker = _NativeEvidence.model_validate(raw)
        if marker.lease_id != origin.session_id or marker.turn != turn:
            continue
        evidence = _native_evidence(marker, message.id, lease.id, turn)
        frozen = freeze_usage(origin, evidence, pricing=marker.pricing, checkpoint_id=checkpoint_id)
        stored = await stage_receipt(conn, frozen)
        effects.append(stored.intent())
    return tuple(effects)


def _native_evidence(
    marker: _NativeEvidence, message_id: str | None, lease_id: UUID, turn: int
) -> UsageEvidence:
    if marker.payload is not None:
        entry = decode_receipt(marker.payload.encode())
        status = UsageEvidenceStatus.COMPLETE if entry.complete else UsageEvidenceStatus.PARTIAL
        return UsageEvidence(entry.call_id, entry.model, status, entry)
    if marker.business_key is not None:
        return UsageEvidence(marker.business_key, marker.model, UsageEvidenceStatus.PENDING)
    identifier = f"missing:native:{lease_id}:{turn}:{message_id or 'unknown'}"
    return UsageEvidence(identifier, marker.model, UsageEvidenceStatus.MISSING)


async def stage_external_usage(
    pool: AsyncConnectionSource, incarnation: RuntimeIncarnation, outcome: ExternalUsageTurn
) -> ExternalUsageStage:
    lease = incarnation.write_lease
    try:
        origin = None
        locator = None
        if lease is not None:
            async with pool.connection() as conn:
                if await usage_schema(conn):
                    origin = _external_usage_origin(incarnation.agent_id, lease, outcome)
                    if origin is None:
                        return ExternalUsageStage.REJECTED
                    locator = await external_turn_locator(conn, origin)
        receipts = (
            _prepare_receipts(origin, outcome, locator)
            if origin is not None and locator is not None
            else []
        )
        async with async_write_transaction(pool) as conn:
            _ = await lock_runtime_writer(conn, incarnation)
            if origin is None:
                return ExternalUsageStage.COMPATIBILITY
            present = await (
                await conn.execute(
                    "SELECT 1 FROM agent_runtime_streams WHERE agent_id=%s AND active AND epoch=%s",
                    (incarnation.agent_id, origin.epoch),
                )
            ).fetchone()
            if present is None:
                return ExternalUsageStage.COMPATIBILITY
            if locator != await external_turn_locator(conn, origin):
                return ExternalUsageStage.DEFERRED
            await stage_external_receipts(conn, receipts)
        return ExternalUsageStage.STAGED
    except StaleIncarnationError:
        return ExternalUsageStage.REJECTED
    except (DatabaseError, PoolTimeout) as exc:
        logger.warning(
            "Usage receipt staging for agent {} deferred: {}",
            incarnation.agent_id,
            type(exc).__name__,
        )
        return ExternalUsageStage.DEFERRED


def _external_usage_origin(
    agent_id: int, lease: RuntimeWriteLease, turn: ExternalUsageTurn
) -> UsageOrigin | None:
    if (
        lease.epoch is None
        or lease.harness == "meiva"
        or (lease.session_id is not None and lease.session_id != turn.session_id)
        or not turn.session_id
        or turn.generation <= 0
    ):
        return None
    return UsageOrigin(
        agent_id, lease.epoch, lease.harness, turn.session_id, str(turn.generation), turn.turn_id
    )


def _prepare_receipts(
    origin: UsageOrigin, outcome: ExternalUsageTurn, locator: tuple[str | None, str | None]
) -> list[StagedUsage]:
    prior_key, prior_pricing = locator
    key = outcome.record_key
    if key is not None and key.startswith("input:"):
        key = "input:" + wire_id(origin.harness, key.removeprefix("input:"))
    if key is not None:
        key = "usage:" + sha256(key.encode()).hexdigest()
    if prior_key is not None and key is not None and prior_key != key:
        raise ValueError("A provider turn cannot change its record locator")
    record_key = prior_key or key
    pricing = prior_pricing or outcome.pricing
    snapshot = UsagePricing.decode(pricing) if pricing is not None else None
    receipts: list[StagedUsage] = []
    for evidence in outcome.evidence:
        booked = evidence
        if (
            snapshot is not None
            and evidence.entry is not None
            and snapshot.model == evidence.entry.model
        ):
            entry = replace(
                evidence.entry,
                occurred_at=snapshot.occurred_at,
                machine=snapshot.machine,
                cluster=snapshot.cluster,
                provider=snapshot.provider,
            )
            booked = replace(evidence, entry=snapshot.apply(entry))
        receipts.append(freeze_usage(origin, booked, record_key=record_key, pricing=pricing))
    return receipts


def recover_checkpoint_usage(
    receipt: StagedUsage, messages: Sequence[BaseMessage]
) -> UsageLedgerEntry | None:
    if receipt.pricing is None:
        return None
    for message in messages:
        if not isinstance(message, AIMessage):
            continue
        raw = message_addl_kwargs(message).get("meiva_usage_evidence")
        if raw is None:
            continue
        marker = _NativeEvidence.model_validate(raw)
        if (
            marker.lease_id == receipt.session_id
            and str(marker.turn) == receipt.turn_id
            and marker.business_key == receipt.business_key
            and marker.model == receipt.model
            and marker.pricing == receipt.pricing
        ):
            return _book_checkpoint_usage(receipt, message)
    return None


def _book_checkpoint_usage(receipt: StagedUsage, message: AIMessage) -> UsageLedgerEntry | None:
    if receipt.pricing is None:
        return None
    snapshot = UsagePricing.decode(receipt.pricing)
    ledger = UsageLedger(
        lambda _entry: False,
        lambda: snapshot.machine,
        snapshot.cluster,
        lambda: receipt.business_key,
    )
    catalog = ModelCatalog({}, {}, {}, snapshot.prices, usage_ledger=lambda: ledger)
    entries: list[UsageLedgerEntry] = []
    copy = message.model_copy(deep=True)
    _ = message_addl_kwargs(copy).pop("meiva_usage", None)
    _ = log_usage_from_message(
        copy,
        snapshot.model,
        catalog=catalog,
        now=snapshot.occurred_at,
        options=UsageOptions(
            for_agent_id=receipt.agent_id,
            call_id=receipt.business_key,
            priced_at=snapshot.priced_at,
            capture_booking=CaptureUsageBooking(entries.append),
        ),
    )
    return replace(entries[0], requested_model=receipt.model) if entries else None
