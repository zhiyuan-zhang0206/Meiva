from collections.abc import Sequence
from uuid import UUID

from langchain_core.messages import AIMessage, BaseMessage
from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict

from base.agents.incarnation.write_lease import lock_runtime_writer
from base.agents.runtime_events.model import EffectIntent
from base.agents.runtime_events.usage import UsageOrigin, freeze_usage, stage_receipt, usage_schema
from base.api_contracts.usage import ExternalUsageTurn, UsageEvidence, UsageEvidenceStatus
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.lm.content import message_addl_kwargs
from base.lm.usage.receipt import decode_receipt
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError


class _NativeEvidence(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    lease_id: str
    turn: int
    business_key: str | None
    model: str
    payload: str | None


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
        frozen = freeze_usage(origin, evidence)
        stored = await stage_receipt(conn, frozen, checkpoint_id=checkpoint_id)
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
) -> bool:
    lease = incarnation.write_lease
    if (
        lease is None
        or lease.epoch is None
        or lease.harness == "meiva"
        or (lease.session_id is not None and lease.session_id != outcome.session_id)
    ):
        return False
    origin = UsageOrigin(
        incarnation.agent_id,
        lease.epoch,
        lease.harness,
        outcome.session_id,
        str(outcome.generation),
        outcome.turn_id,
    )
    try:
        async with async_write_transaction(pool) as conn:
            _ = await lock_runtime_writer(conn, incarnation)
            present = await (
                await conn.execute(
                    "SELECT 1 FROM agent_runtime_streams WHERE agent_id=%s",
                    (incarnation.agent_id,),
                )
            ).fetchone()
            if present is None:
                return False
            for evidence in outcome.evidence:
                _ = await stage_receipt(conn, freeze_usage(origin, evidence))
        return True
    except (DatabaseError, PoolTimeout, StaleIncarnationError) as exc:
        logger.warning(
            "Usage receipt staging for agent {} deferred: {}",
            incarnation.agent_id,
            type(exc).__name__,
        )
        return False
