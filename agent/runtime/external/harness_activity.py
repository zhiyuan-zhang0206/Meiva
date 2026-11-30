from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import replace

from base.agents.context import MeivaContext
from base.agents.model.harness_models import resolve_harness_catalog_model
from base.api_contracts.usage import (
    CaptureUsageBooking,
    ExternalUsageStage,
    ExternalUsageTurn,
    ScheduledUsageReceipt,
    UsageEvidence,
    UsageEvidenceStatus,
    UsageLedgerEntry,
    UsageLedgerWriteError,
    UsageReceiptSubmitter,
    UsageReceiptTarget,
)
from base.lm.catalog import ModelCatalog
from base.lm.harness import HarnessTurnFaultedError, TurnOrigin, TurnStarted, Usage
from base.lm.harness.engine import HarnessTurn
from base.lm.pricing.cache_writes import cache_write_tokens, default_write_ttl
from base.lm.pricing.usage_snapshot import UsagePricing
from base.lm.usage import UsageFields, vendor_of_model
from base.lm.usage.receipt import log_receipted_usage_fields
from base.log import logger


# meiva:note
# Usage is logged where every other agent turn logs it, with the harness name as the
# `source` so the two runtimes stay comparable. A turn whose provider reported no
# tokens is not logged at all: an all-zero row would read as a free call rather than
# as a provider that said nothing.
# meiva:link agent/graph/docs/harness-turn.md
def resolve_pricing_model(raw_model: str, catalog: ModelCatalog) -> str:
    return resolve_harness_catalog_model(raw_model, catalog.prices)


async def stage_turn_usage(
    ctx: MeivaContext,
    agent_id: int,
    model: str | None,
    turn: HarnessTurn,
    *,
    opening: ExternalUsageTurn | None = None,
) -> None:
    receipts = ctx.usage_receipts
    if await _stage_sealed_usage(ctx, agent_id, model, turn, opening):
        return
    if receipts is None:
        await asyncio.to_thread(log_turn_usage, ctx, agent_id, model, turn)
        return

    staged: list[Future[None]] = []

    def schedule(
        entry: UsageLedgerEntry, write: UsageReceiptSubmitter, observe: Callable[[], None]
    ) -> Future[None]:
        accepted = receipts.schedule(entry, write, observe)
        staged.append(accepted)
        return accepted

    # meiva:link base/lm/usage/README.md
    log_turn_usage(
        ctx, agent_id, model, turn, receipts=ScheduledUsageReceipt(receipts.write, schedule)
    )
    if staged:
        _ = await asyncio.shield(
            asyncio.gather(*(asyncio.wrap_future(job) for job in staged), return_exceptions=True)
        )


class TurnUsage:
    def __init__(
        self,
        ctx: MeivaContext,
        agent_id: int,
        model: Callable[[], str | None],
        session_id: Callable[[], str | None],
    ) -> None:
        self._ctx = ctx
        self._agent_id = agent_id
        self._model = model
        self._session_id = session_id
        self._openings: dict[str, ExternalUsageTurn] = {}

    async def opened(self, event: TurnStarted) -> None:
        stage = self._ctx.stage_external_usage
        session_id = self._session_id()
        if stage is None or session_id is None or event.generation <= 0:
            return
        model = _turn_pricing_model(self._ctx, self._model())
        key = _usage_identity(
            self._ctx, self._agent_id, session_id, event.generation, event.turn_id
        )
        locator = UsageEvidence(f"{key}:0", model, UsageEvidenceStatus.PENDING)
        catalog = self._ctx.require_catalog()
        ledger = catalog.usage_ledger() if catalog.usage_ledger is not None else None
        now = self._ctx.require_clock().now()
        pricing = (
            replace(
                UsagePricing.capture(model, catalog.prices, ledger, now, now),
                provider=vendor_of_model(model, catalog=catalog),
            ).encode()
            if ledger is not None
            else None
        )
        outcome = ExternalUsageTurn(
            session_id, event.generation, event.turn_id, (locator,), _record_key(event), pricing
        )
        self._openings[event.turn_id] = outcome
        _ = await stage(outcome)

    async def finished(self, turn: HarnessTurn) -> None:
        await stage_turn_usage(
            self._ctx,
            self._agent_id,
            self._model(),
            turn,
            opening=self._openings.pop(turn.turn_id, None),
        )

    async def faulted(self, fault: Exception) -> None:
        if not isinstance(fault, HarnessTurnFaultedError) or fault.outcome is None:
            return
        try:
            await self.finished(fault.outcome)
        except Exception as error:
            logger.warning(
                "Failed to record faulted harness usage ({error_type})",
                event="harness_usage_log_failed",
                error_type=type(error).__name__,
                agent_id=self._agent_id,
                turn_id=fault.outcome.turn_id,
            )


def _record_key(event: TurnStarted) -> str | None:
    if event.provider_turn_id is not None:
        return f"turn:{event.provider_turn_id}"
    if event.origin is TurnOrigin.INPUT and event.keys:
        return f"input:{event.keys[0]}"
    if event.record_start is not None:
        return f"position:{event.record_start}"
    return None


async def _stage_sealed_usage(
    ctx: MeivaContext,
    agent_id: int,
    model: str | None,
    turn: HarnessTurn,
    opening: ExternalUsageTurn | None,
) -> bool:
    stage = ctx.stage_external_usage
    if stage is None:
        return False
    captured: dict[str, UsageLedgerEntry] = {}

    def capture(entry: UsageLedgerEntry) -> None:
        captured[entry.call_id] = entry

    log_turn_usage(ctx, agent_id, model, turn, receipts=CaptureUsageBooking(capture))
    identity = _usage_identity(ctx, agent_id, turn.session_id or "", turn.generation, turn.turn_id)
    model_id = _turn_pricing_model(ctx, model)
    evidence = tuple(
        _external_evidence(f"{identity}:{index}", model_id, turn, captured)
        for index in range(max(1, len(_reported_units(turn))))
    )
    outcome = ExternalUsageTurn(turn.session_id or "", turn.generation, turn.turn_id, evidence)

    if opening is not None and (opening.session_id, opening.generation, opening.turn_id) == (
        outcome.session_id,
        outcome.generation,
        outcome.turn_id,
    ):
        outcome = replace(opening, evidence=evidence)
    handled = True

    async def persist() -> None:
        nonlocal handled
        if await stage(outcome) is not ExternalUsageStage.COMPATIBILITY:
            return
        if (fallback := ctx.usage_receipts) is None:
            handled = False
            return
        jobs = [
            fallback.schedule(entry, fallback.write, lambda: None) for entry in captured.values()
        ]
        if jobs:
            _ = await asyncio.gather(
                *(asyncio.wrap_future(job) for job in jobs), return_exceptions=True
            )

    resources = ctx.hosted_resources
    if resources is not None and resources.service is not None:
        task = resources.service.watch(persist(), name=f"usage-receipt-{agent_id}")
        await asyncio.shield(task)
    else:
        await persist()
    return handled


def _external_evidence(
    key: str, model: str, turn: HarnessTurn, captured: dict[str, UsageLedgerEntry]
) -> UsageEvidence:
    entry = captured.get(key)
    if entry is None:
        status = UsageEvidenceStatus.PENDING
    elif turn.is_error:
        status = UsageEvidenceStatus.FAULTED
    elif turn.interrupted:
        status = UsageEvidenceStatus.INTERRUPTED
    elif not entry.complete:
        status = UsageEvidenceStatus.PARTIAL
    else:
        status = UsageEvidenceStatus.COMPLETE
    return UsageEvidence(key, entry.model if entry is not None else model, status, entry)


def _turn_pricing_model(ctx: MeivaContext, model: str | None) -> str:
    return resolve_pricing_model(
        model or ctx.require_agent().brain.llm_model, ctx.require_catalog()
    )


def _usage_identity(
    ctx: MeivaContext, agent_id: int, session_id: str, generation: int, turn_id: str
) -> str:
    return f"harness:{ctx.harness.value}:{agent_id}:{session_id}:{generation}:{turn_id}"


def log_turn_usage(
    ctx: MeivaContext,
    agent_id: int,
    model: str | None,
    turn: HarnessTurn,
    *,
    receipts: UsageReceiptTarget | None = None,
) -> None:
    entries = _reported_units(turn)
    if not entries:
        return
    usage = turn.usage
    if turn.usage_uncertain:
        _warn_incomplete(ctx, agent_id, turn)
    catalog = ctx.require_catalog()
    pricing_model = _turn_pricing_model(ctx, model)
    source = ctx.harness.value
    identity = _usage_identity(ctx, agent_id, turn.session_id or "", turn.generation, turn.turn_id)
    now = ctx.require_clock().now()
    ttl = default_write_ttl(catalog.prices.vendor(pricing_model))
    write_error: UsageLedgerWriteError | None = None
    for index, (step_usage, calls) in enumerate(entries):
        try:
            write_5m, write_1h, write_30m = cache_write_tokens(
                {"cache_creation": step_usage.cache_creation_input_tokens}, default_ttl=ttl
            )
            fields = UsageFields(
                tok_in=step_usage.input_tokens,
                tok_out=step_usage.output_tokens,
                tok_cached=step_usage.cache_read_input_tokens or None,
                cache_write_5m=write_5m,
                cache_write_1h=write_1h,
                cache_write_30m=write_30m,
                source=source,
                for_agent_id=agent_id,
                calls=calls,
                complete=not turn.usage_uncertain,
                call_id=f"{identity}:{index}",
                unpriced_already_reported=index > 0,
            )
            _ = log_receipted_usage_fields(
                pricing_model,
                fields,
                usage_kind="agent",
                catalog=catalog,
                now=now,
                submit_receipt=receipts,
            )
        except UsageLedgerWriteError as error:
            if write_error is None:
                write_error = error
        except Exception as error:
            # meiva:note
            # A bill that cannot be priced is a hole in an accounting row; the reply it
            # describes is real either way. The turn has already finished by the time it
            # is logged, so a raise here deletes a reply the user paid for — a provider
            # that reports token counts in a shape the price book rejects must not cost
            # the answer, and the recorded warning keeps the gap visible.
            # meiva:link agent/graph/docs/harness-turn.md
            logger.warning(
                "[{label}] {body}",
                label="harness",
                event="harness_usage_log_failed",
                body=(
                    f"agent {agent_id}'s {ctx.harness.value} turn finished but its usage could not be "
                    f"priced: {error!r}"
                ),
                agent_id=agent_id,
                tok_in=usage.input_tokens,
                tok_out=usage.output_tokens,
                tok_cached=usage.cache_read_input_tokens,
                cache_write=usage.cache_creation_input_tokens,
            )

    if write_error is not None:
        raise write_error


def _reported_units(turn: HarnessTurn) -> list[tuple[Usage, int]]:
    usage = turn.usage
    if turn.usage_uncertain:
        return [(usage, max(turn.num_turns, 1))]
    if turn.steps:
        return [(step, 1) for step in turn.steps if step.input_tokens or step.output_tokens]
    return [(usage, max(turn.num_turns, 1))] if usage.input_tokens or usage.output_tokens else []


def _warn_incomplete(ctx: MeivaContext, agent_id: int, turn: HarnessTurn) -> None:
    usage = turn.usage
    logger.warning(
        "Incomplete provider usage for agent {agent_id}'s {source} turn {turn_id}",
        event="harness_usage_uncertain",
        agent_id=agent_id,
        source=ctx.harness.value,
        turn_id=turn.turn_id,
        tok_in=usage.input_tokens,
        tok_out=usage.output_tokens,
        tok_cached=usage.cache_read_input_tokens,
        cache_write=usage.cache_creation_input_tokens,
    )
