"""Projection reads, batch policy and Meiva checkpoint evidence used by the delivery service."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from uuid import UUID

from base.agents.inbox.sqlite_store import HostInboundFact
from base.db.sqlite.write import read_transaction
from base.host.boundary.untyped import object_sequence
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_archive
from base.log import logger
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostScopeCheck,
    PreviousTurn,
    inbound_content,
    is_compact_composer_command,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnRecord,
    HostTurnStatus,
    ProjectedTurn,
    ProjectedTurnStatus,
    TurnObservation,
)
from services.agent_runner.agent_host.invocation.provider.usage_record import HostUsageRow
from services.agent_runner.agent_host.invocation.settlement.delivery_evidence import (
    meiva_plan,
    meiva_reply,
    synthetic_meiva_result,
)
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    TurnEvidencePlan,
    latest_projected_turn,
    plan_turn_evidence,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
    read_projected_turn_inputs,
)
from services.meiva_harness.record import CheckpointReference, read_harness_result


def pending_batch(
    pending: Sequence[HostInboundFact], *, steering: bool
) -> tuple[HostInboundFact, ...]:
    """The next delivery batch; a composer compact command is always its own input."""
    for index, fact in enumerate(pending):
        if fact.kind != "chat" or not is_compact_composer_command(inbound_content(fact)):
            continue
        if index == 0:
            return () if steering else (fact,)
        return tuple(pending[:index])
    return tuple(pending)


def restore_pending(
    returned: Sequence[HostInboundFact], pending: Sequence[HostInboundFact]
) -> list[HostInboundFact]:
    merged = [*returned, *pending]
    merged.sort(key=lambda fact: fact.receipt.inbox_id)
    return merged


def _profile(
    profiles: Callable[[UUID, str], RecordProfile | None] | None, agent: UUID, harness: str
) -> RecordProfile:
    if profiles is not None:
        found = profiles(agent, harness)
        if found is not None:
            return found
    return RecordProfile(harness=harness)  # pyright: ignore[reportArgumentType]


def _read_checkpoint_entry(
    database: object,
    result: TurnObservation,
    inbox_id: int,
    extract_usage: Callable[[object, HostTurnRecord, PriceBook], tuple[HostUsageRow, ...]],
    prices: PriceBook,
) -> tuple[str | None, tuple[HostUsageRow, ...]] | None:
    from pathlib import Path

    if not isinstance(database, Path) or result.result.checkpoint_id is None:
        return None
    value = result.result
    reference = CheckpointReference(checkpoint_id=result.result.checkpoint_id, inbox_id=inbox_id)
    ref = reference.model_dump_json()
    try:
        with read_transaction(database, timeout_s=5.0) as harness:
            _, read = read_harness_result(
                harness,
                session_id=value.session_id,
                provider_turn_id=value.provider_turn_id,
                evidence_ref=ref,
            )
    except (OSError, RuntimeError, ValueError) as error:
        logger.warning("Meiva checkpoint result unavailable: {}", type(error).__name__)
        return None
    synthetic = HostTurnRecord(
        inbox_id=inbox_id,
        inbox_operation_id="",
        receipt_digest="",
        status=HostTurnStatus.COMPLETED,
        result=synthetic_meiva_result(value, ref, has_reply=read is not None),
    )
    try:
        with read_transaction(database, timeout_s=5.0) as harness:
            extracted = extract_usage(harness, synthetic, prices)
    except (OSError, RuntimeError, ValueError) as error:
        logger.warning("Meiva checkpoint usage unavailable: {}", type(error).__name__)
        extracted = ()
    return read, extracted


def meiva_evidence(
    profile: RecordProfile,
    observation: TurnObservation,
    inbox_ids: Sequence[int],
    now: datetime,
    prices: PriceBook | None,
) -> tuple[str | None, tuple[HostUsageRow, ...]]:
    database = profile.meiva_database
    result = observation.result
    if database is None or not database.is_file() or result.checkpoint_id is None or not inbox_ids:
        return None, ()
    from services.agent_runner.agent_host.invocation.host_runtime.interactions.usage_ledger import (
        extract_meiva_harness_turn_usage,
    )

    book = prices if prices is not None else PriceBook(load_archive(), {})

    def extract_usage(
        harness: object, synthetic: HostTurnRecord, book: PriceBook
    ) -> tuple[HostUsageRow, ...]:
        return extract_meiva_harness_turn_usage(
            harness,  # pyright: ignore[reportArgumentType]
            synthetic,
            prices=book,
            fallback_model=profile.fallback_model,
            fallback_time=now,
        )

    reply: str | None = None
    rows: dict[str, HostUsageRow] = {}
    for inbox_id in reversed(tuple(inbox_ids)):
        entry = _read_checkpoint_entry(database, observation, inbox_id, extract_usage, book)
        if entry is None:
            continue
        read, extracted = entry
        if reply is None:
            reply = read
        for row in extracted:
            rows.setdefault(row.call_id, row)
    return reply, tuple(rows.values())


def _plan_for_turn(
    writes: HostLocalWrites,
    agent: UUID,
    turn: ProjectedTurn,
    observation: TurnObservation,
    profiles: Callable[[UUID, str], RecordProfile | None] | None,
    now: datetime,
    prices: PriceBook | None,
) -> TurnEvidencePlan:
    with writes.local_turn_transaction(agent, write=False) as (conn, _):
        inputs = read_projected_turn_inputs(conn, turn.turn_key)
        if not inputs:
            raise LookupError("projected turn has no inbox members")
        primary = inputs[0]
        profile = _profile(profiles, agent, turn.result.harness)
        if turn.result.harness == "meiva":
            reply_text, usage = meiva_evidence(profile, observation, inputs, now, prices)
            return meiva_plan(reply_text, usage)
        return plan_turn_evidence(
            conn,
            profile,
            observation,
            primary_inbox_id=primary,
            now=now,
            prices=prices,
        )


def read_reply(
    writes: HostLocalWrites,
    agent: UUID,
    inbox_id: int,
    *,
    authorize: HostScopeCheck | None,
    profiles: Callable[[UUID, str], RecordProfile | None] | None,
    now: datetime,
    prices: PriceBook | None,
) -> str | None:
    with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (conn, _):
        turn = read_projected_turn_for_inbox(conn, inbox_id)
        if (
            turn is None
            or turn.status is not ProjectedTurnStatus.COMPLETED
            or turn.publication_id is None
        ):
            return None
    observation = TurnObservation(turn.result, turn.status, ("previous",), "input")
    try:
        plan = _plan_for_turn(writes, agent, turn, observation, profiles, now, prices)
    except (LookupError, OSError, RuntimeError, ValueError):
        return None
    return plan.reply_text


async def read_latest_reply(
    writes: HostLocalWrites,
    agent: UUID,
    *,
    authorize: HostScopeCheck | None,
    profiles: Callable[[UUID, str], RecordProfile | None] | None,
    now: datetime,
    prices: PriceBook | None,
) -> str | None:
    import asyncio

    with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (conn, _):
        rows = object_sequence(
            conn.execute(
                """
                SELECT i.inbox_id
                FROM host_projected_turn_inputs AS i
                JOIN host_projected_turns AS t ON t.turn_key = i.turn_key
                WHERE t.publication_id IS NOT NULL AND t.status = 'completed'
                ORDER BY i.inbox_id DESC LIMIT 1
                """
            ).fetchall()
        )
    match rows:
        case ():
            return None
        case ((int() as inbox_id),):
            pass
        case _:
            raise ValueError("Malformed projected reply row")
    return await asyncio.to_thread(
        read_reply,
        writes,
        agent,
        inbox_id,
        authorize=authorize,
        profiles=profiles,
        now=now,
        prices=prices,
    )


def previous_turn(
    writes: HostLocalWrites,
    agent: UUID,
    *,
    profiles: Callable[[UUID, str], RecordProfile | None] | None,
    now: datetime,
    prices: PriceBook | None,
) -> PreviousTurn | None:
    with writes.local_turn_transaction(agent, write=False) as (conn, _):
        turn = latest_projected_turn(conn)
        if turn is None or turn.status is not ProjectedTurnStatus.COMPLETED:
            return None
        inputs = read_projected_turn_inputs(conn, turn.turn_key)
        observation = TurnObservation(turn.result, turn.status, ("previous",), "input")
        profile = _profile(profiles, agent, turn.result.harness)
        primary = inputs[0] if inputs else 1
        if turn.result.harness == "meiva":
            return PreviousTurn(
                turn.result, meiva_reply(profile.meiva_database, turn.result, inputs)
            )
        plan = plan_turn_evidence(
            conn,
            profile,
            observation,
            primary_inbox_id=primary,
            now=now,
            prices=prices,
        )
        return PreviousTurn(turn.result, plan.reply_text)


__all__ = [
    "meiva_evidence",
    "previous_turn",
    "read_latest_reply",
    "read_reply",
]
