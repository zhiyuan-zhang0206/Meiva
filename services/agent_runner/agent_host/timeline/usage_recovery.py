# meiva:link base/lm/usage/README.md

import asyncio
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from uuid import UUID

from psycopg import Connection
from psycopg.rows import DictRow

from base.agents.history.delta_read_compat import as_messages, reconstruct_delta_messages
from base.agents.history.postgres.checkpoint_postgres_walks import HistoryPostgresSaver
from base.agents.runtime_events.usage import StagedUsage
from base.api_contracts.agent_contract import harness_billing_of_source
from base.api_contracts.usage import UsageLedgerEntry
from base.db.rows import aquery_all, aquery_one
from base.db.transaction import AsyncConnectionSource
from base.lm.harness import Usage
from base.lm.harness.session.transcript.record_file import (
    MAX_BLOCK_BYTES,
    RecordReadBudgetError,
)
from base.lm.pricing.cache_writes import cache_write_tokens, default_write_ttl
from base.lm.pricing.usage_snapshot import UsagePricing
from base.log import logger
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    BYTES_PREFIX,
    IDENTITY_PREFIX,
    ReadBudget,
    SourceCandidate,
    SourceUnprovenError,
    read_sealed_rows,
    record_bytes_key,
    record_fact_key,
    record_identity,
)
from services.agent_runner.agent_host.timeline.usage import recover_checkpoint_usage
from services.agent_runner.agent_host.timeline.usage_provider import (
    WitnessedRow,
    codex_turn_superseded,
    read_provider_usage,
)


class RecoveryStatus(Enum):
    WAITING = "waiting"
    MISSING = "missing"


type UsageRecovery = tuple[UsageLedgerEntry, ...] | RecoveryStatus
_RECORD_REPLAY = ReadBudget(MAX_BLOCK_BYTES, 4096, MAX_BLOCK_BYTES)


@dataclass(frozen=True, slots=True)
class _OriginRecord:
    binding_id: UUID
    locator: str
    record_start: int
    complete_position: int
    retired: bool


@dataclass(frozen=True, slots=True)
class _RecordWitness:
    fact_key: str
    content_digest: str
    source_offset: int
    first_sealed_order: int


type CheckpointUsageReader = Callable[[StagedUsage], UsageLedgerEntry | None]


async def recover_usage(
    pool: AsyncConnectionSource, receipt: StagedUsage, checkpoint: CheckpointUsageReader | None
) -> UsageRecovery:
    if receipt.native_checkpoint_id is None:
        return await _external_usage(pool, receipt)
    if checkpoint is None or receipt.pricing is None:
        return RecoveryStatus.MISSING
    recovered = await asyncio.to_thread(checkpoint, receipt)
    return (recovered,) if recovered is not None else RecoveryStatus.MISSING


def read_checkpoint_usage(
    connect: Callable[[], AbstractContextManager[Connection[DictRow]]], receipt: StagedUsage
) -> UsageLedgerEntry | None:
    with connect() as conn:
        reader = HistoryPostgresSaver(conn=conn)
        checkpoint = reader.get_tuple(
            {
                "configurable": {
                    "thread_id": str(receipt.agent_id),
                    "checkpoint_ns": "",
                    "checkpoint_id": receipt.native_checkpoint_id,
                }
            }
        )
        if checkpoint is None:
            return None
        _ = reconstruct_delta_messages(reader, checkpoint)
        messages = as_messages(checkpoint.checkpoint["channel_values"].get("messages"))
    return recover_checkpoint_usage(receipt, messages)


async def _external_usage(pool: AsyncConnectionSource, receipt: StagedUsage) -> UsageRecovery:
    async with pool.connection() as conn:
        source = await aquery_one(
            conn,
            _OriginRecord,
            """
            SELECT b.binding_id,w.locator,u.record_start,w.complete_position,
                   coalesce(w.range_end=w.complete_position,false) AS retired
            FROM agent_runtime_usage_receipts u
            JOIN runtime_record_bindings b ON b.binding_id=u.binding_id
              AND (b.agent_id,b.epoch,b.harness,b.session_id)=(u.agent_id,u.epoch,u.harness,u.session_id)
              AND b.process_generation::text=u.generation
            JOIN runtime_source_watermarks w ON w.binding_id=b.binding_id AND w.source_kind='record'
            WHERE u.receipt_id=%s
            """,
            (receipt.receipt_id,),
        )
    if source is None:
        return RecoveryStatus.MISSING
    verified = await _verified_rows(pool, source, receipt.harness)
    if isinstance(verified, RecoveryStatus):
        return verified
    rows, more, earlier_keys = verified
    report = read_provider_usage(receipt.harness, rows, earlier_keys)
    if not report.closed:
        return _unclosed_usage(receipt, source, rows, more=more)
    if report.identityless_units:
        logger.warning(
            "Antigravity usage recovery used exact record bytes for planner rows without provider identity",
            event="runtime_usage_identityless_planner",
            agent_id=receipt.agent_id,
            receipt_id=str(receipt.receipt_id),
            count=report.identityless_units,
        )
    prefix, _, suffix = receipt.business_key.rpartition(":")
    index = int(suffix) if suffix.isascii() and suffix.isdecimal() else -1
    if not 0 <= index < len(report.units) or receipt.pricing is None:
        return RecoveryStatus.MISSING
    price = UsagePricing.decode(receipt.pricing)
    # meiva:link base/lm/usage/README.md
    if index == 0:
        return tuple(
            _external_entry(replace(receipt, business_key=f"{prefix}:{step}"), price, tokens, calls)
            for step, (tokens, calls) in enumerate(report.units)
        )
    tokens, calls = report.units[index]
    return (_external_entry(receipt, price, tokens, calls),)


def _unclosed_usage(
    receipt: StagedUsage, source: _OriginRecord, rows: Sequence[WitnessedRow], *, more: bool
) -> RecoveryStatus:
    if receipt.harness == "codex" and codex_turn_superseded(rows, receipt.turn_id):
        logger.warning(
            "Codex usage evidence missing for agent {} receipt {}: "
            "the record started another turn without a terminal row for the original turn",
            receipt.agent_id,
            receipt.receipt_id,
        )
        return RecoveryStatus.MISSING
    return RecoveryStatus.MISSING if source.retired or more else RecoveryStatus.WAITING


async def _verified_rows(
    pool: AsyncConnectionSource, source: _OriginRecord, harness: str
) -> tuple[list[WitnessedRow], bool, set[str]] | RecoveryStatus:
    try:
        candidates, more = await asyncio.to_thread(
            read_sealed_rows,
            Path(source.locator),
            source.record_start,
            source.complete_position,
            _RECORD_REPLAY,
        )
    except RecordReadBudgetError:
        return RecoveryStatus.MISSING
    except (FileNotFoundError, SourceUnprovenError):
        return RecoveryStatus.MISSING if source.retired else RecoveryStatus.WAITING
    except OSError:
        return RecoveryStatus.WAITING
    witnesses = await _matching_witnesses(pool, source.binding_id, harness, candidates)
    expected = {(row.source_offset, row.content_digest) for row in witnesses}
    seal_orders = {
        (row.fact_key, row.source_offset, row.content_digest): row.first_sealed_order
        for row in witnesses
    }
    earlier_keys = _earlier_record_keys(harness, candidates, witnesses)
    rows: list[WitnessedRow] = []
    for row in candidates:
        start, end = row.main_offset, row.record_end
        if start is None or end is None or (start, row.content_digest) not in expected:
            return RecoveryStatus.MISSING if source.retired else RecoveryStatus.WAITING
        identity = record_identity(harness, row.data) if harness == "codex" else None
        seal_order = seal_orders.get((identity, start, row.content_digest)) if identity else None
        rows.append(WitnessedRow(start, end, row.data, row.content_digest, seal_order))
    return rows, more, earlier_keys


async def _matching_witnesses(
    pool: AsyncConnectionSource,
    binding_id: UUID,
    harness: str,
    candidates: Sequence[SourceCandidate],
) -> list[_RecordWitness]:
    keys = {
        key
        for row in candidates
        for key in (row.key, record_fact_key(harness, row), record_bytes_key(row))
    }
    positions = [row.main_offset for row in candidates if row.main_offset is not None]
    if not positions:
        return []
    async with pool.connection() as conn:
        witnesses = [
            proof
            for proof in await aquery_all(
                conn,
                _RecordWitness,
                """
                SELECT fact_key,content_digest,source_offset,first_sealed_order
                FROM runtime_source_facts
                WHERE binding_id=%s AND source_kind='record' AND NOT retired_record_witness
                  AND source_offset BETWEEN %s AND %s
                  AND (fact_key ~ '^[0-9]+$' OR starts_with(fact_key,%s)
                       OR starts_with(fact_key,%s))
                """,
                (binding_id, min(positions), max(positions), IDENTITY_PREFIX, BYTES_PREFIX),
            )
            if proof.fact_key in keys
        ]
        if harness == "antigravity":
            missing = {
                identity
                for row in candidates
                if (identity := record_identity(harness, row.data)) is not None
            } - {proof.fact_key for proof in witnesses}
            if missing:
                witnesses.extend(
                    await aquery_all(
                        conn,
                        _RecordWitness,
                        """
                        SELECT fact_key,content_digest,source_offset,first_sealed_order
                        FROM runtime_source_facts
                        WHERE binding_id=%s AND source_kind='record' AND NOT retired_record_witness
                          AND fact_key=ANY(%s)
                        """,
                        (binding_id, list(missing)),
                    )
                )
        return witnesses


def _earlier_record_keys(
    harness: str, candidates: Sequence[SourceCandidate], witnesses: Sequence[_RecordWitness]
) -> set[str]:
    if harness != "antigravity" or not candidates:
        return set()
    opening = candidates[0]
    identity = record_identity(harness, opening.data)
    opening_order = min(
        (
            w.first_sealed_order
            for w in witnesses
            if w.fact_key == identity
            or (w.source_offset, w.content_digest) == (opening.main_offset, opening.content_digest)
        ),
        default=None,
    )
    return {
        witness.fact_key
        for witness in witnesses
        if opening_order is not None and witness.first_sealed_order < opening_order
    }


def _external_entry(
    receipt: StagedUsage, price: UsagePricing, usage: Usage, calls: int
) -> UsageLedgerEntry:
    vendor = price.prices.vendor(receipt.model)
    writes = cache_write_tokens(
        {"cache_creation": usage.cache_creation_input_tokens}, default_ttl=default_write_ttl(vendor)
    )
    return price.apply(
        UsageLedgerEntry(
            call_id=receipt.business_key,
            occurred_at=price.occurred_at,
            agent_id=receipt.agent_id,
            machine=price.machine,
            cluster=price.cluster,
            source=receipt.harness,
            billing=harness_billing_of_source(receipt.harness).value,
            usage_kind="agent",
            model=receipt.model,
            requested_model=None,
            provider=price.provider,
            provider_request_id=None,
            calls=calls,
            complete=True,
            tokens_in=usage.input_tokens,
            tokens_out=usage.output_tokens,
            tokens_reasoning=0,
            cache_read=usage.cache_read_input_tokens or None,
            cache_write_5m=writes[0] or None,
            cache_write_1h=writes[1] or None,
            cache_write_30m=writes[2] or None,
            cost_usd=None,
            price_snapshot={},
            price_source=None,
        )
    )
