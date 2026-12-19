"""Small pure/value helpers for recording a closed delivery turn."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from sqlite3 import Connection
from uuid import UUID

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox import sqlite_store
from base.agents.inbox.host_write import (
    InboundRequest,
    Insert,
    OperationKey,
    OriginPrincipal,
    decide_inbound,
    request_digest,
)
from base.agents.inbox.sqlite_store import HostInboundFact
from base.agents.messages.envelope import sender_class
from base.agents.messages.reply_intent import REPLY_VISIBILITY_RESEND
from base.db.sqlite.write import read_transaction
from base.lm.pricing import PriceBook
from base.log import logger
from services.agent_runner.agent_host.invocation.host_local import (
    CHAT_INBOUND_KINDS,
    HARNESS_HANDOFF_KIND,
    QUOTA_RETRY_KIND,
    QUOTA_RETRY_PREFIX,
    HarnessOutcomeStatus,
    HarnessTurnOutcome,
    HostLocalWrites,
    inbound_source,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnRecord,
    HostTurnResult,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProjectionGap,
    TurnObservation,
    projection_gap,
)
from services.agent_runner.agent_host.invocation.provider.usage_record import HostUsageRow
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    ReplyMode,
    TurnEvidencePlan,
)
from services.meiva_harness.record import CheckpointReference, read_harness_result


def with_times(
    observation: TurnObservation, started_at: datetime, ended_at: datetime
) -> TurnObservation:
    started = started_at.astimezone(UTC).isoformat()
    ended = ended_at.astimezone(UTC).isoformat()
    if started == observation.started_at and ended == observation.ended_at:
        return observation
    return replace(observation, started_at=started, ended_at=ended)


def fallback_observation(
    *,
    turn_key: str,
    accepted_keys: Sequence[str],
    started_at: datetime,
    now: datetime,
    outcome: HarnessTurnOutcome,
) -> TurnObservation:
    harness = outcome.harness
    completed = outcome.status is HarnessOutcomeStatus.COMPLETED
    provider_turn_id = (
        outcome.provider_turn_id if completed and outcome.provider_turn_id else turn_key
    )
    if harness == "meiva":
        result = ProjectedTurnResult(
            harness="meiva",
            session_id=outcome.session_id or "unavailable",
            provider_turn_id=provider_turn_id,
            checkpoint_id=(
                outcome.checkpoint_id if completed and outcome.checkpoint_id else turn_key
            ),
        )
    else:
        result = ProjectedTurnResult(
            harness=harness,  # pyright: ignore[reportArgumentType]
            session_id=outcome.session_id or "unavailable",
            provider_turn_id=provider_turn_id,
        )
    match outcome.status:
        case HarnessOutcomeStatus.COMPLETED:
            status = ProjectedTurnStatus.COMPLETED
            failure = None
            detail = None
        case HarnessOutcomeStatus.INTERRUPTED:
            status = ProjectedTurnStatus.INTERRUPTED
            failure = ProjectedTurnFailure.INTERRUPTED
            detail = outcome.detail
        case HarnessOutcomeStatus.NOT_SUBMITTED:
            status = ProjectedTurnStatus.FAILED
            failure = ProjectedTurnFailure.PROVIDER_FAILED
            detail = outcome.detail
        case _:
            status = ProjectedTurnStatus.FAILED
            failure = ProjectedTurnFailure.PROVIDER_FAILED
            detail = outcome.detail
    return TurnObservation(
        result,
        status,
        tuple(accepted_keys),
        "input",
        started_at.astimezone(UTC).isoformat(),
        now.astimezone(UTC).isoformat(),
        failure,
        detail,
    )


def normalize_observations(
    outcome: HarnessTurnOutcome,
    *,
    turn_key: str,
    accepted_keys: Sequence[str],
    started_at: datetime,
    now: datetime,
) -> list[TurnObservation]:
    allowed = set(accepted_keys)
    observations: list[TurnObservation] = []
    for item in outcome.observations:
        if not isinstance(item, TurnObservation):
            raise TypeError("A driver observation must be a TurnObservation")
        keys = tuple(key for key in item.input_keys if key in allowed)
        if item.input_keys and not keys:
            continue
        observations.append(replace(item, input_keys=keys) if keys != item.input_keys else item)
    if not observations:
        observations.append(
            fallback_observation(
                turn_key=turn_key,
                accepted_keys=accepted_keys,
                started_at=started_at,
                now=now,
                outcome=outcome,
            )
        )
    return observations


type ProjectionPlan = tuple[
    TurnObservation,
    RecordProfile,
    tuple[TimelineItem, ...],
    bool,
    ReplyMode,
    tuple[HostUsageRow, ...],
    bool,
    int | None,
]
type MeivaEvidence = Callable[
    [RecordProfile, TurnObservation, Sequence[int], datetime, PriceBook | None],
    tuple[str | None, tuple[HostUsageRow, ...]],
]


def build_projection_plans(
    conn: Connection,
    agent: UUID,
    observations: Sequence[TurnObservation],
    *,
    outcome: HarnessTurnOutcome,
    profile_for: Callable[[UUID, str], RecordProfile],
    meiva_evidence: MeivaEvidence,
    now: datetime,
    prices: PriceBook | None,
) -> tuple[list[ProjectionPlan], list[ProjectionGap]]:
    from services.agent_runner.agent_host.invocation.settlement.delivery_projection import (
        plan_turn_evidence,
        resolve_members,
    )

    plans: list[ProjectionPlan] = []
    gaps: list[ProjectionGap] = []
    for observation in observations:
        members = resolve_members(conn, observation)
        if not members:
            continue
        primary = members[0][0]
        member_ids = tuple(member[0] for member in members)
        profile = profile_for(agent, observation.result.harness)
        if observation.result.harness == "meiva":
            reply_text, usage = meiva_evidence(profile, observation, member_ids, now, prices)
            plans.append(
                (observation, profile, (), reply_text is not None, "naive", usage, False, None)
            )
        else:
            plan = plan_turn_evidence(
                conn,
                profile,
                observation,
                primary_inbox_id=primary,
                now=now,
                prices=prices,
            )
            observed = observation
            if plan.evidence_error is not None:
                if observation.status is ProjectedTurnStatus.COMPLETED:
                    observed = replace(
                        observation,
                        status=ProjectedTurnStatus.FAILED,
                        failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
                        failure_detail=plan.evidence_error,
                    )
                gaps.append(
                    projection_gap(
                        observation.result.harness,
                        observation.result.session_id,
                        f"record:{observation.turn_key}",
                        plan.evidence_error,
                        now,
                    )
                )
            live_work = outcome.work_steps if observation is observations[0] else ()
            work = live_work or plan.work_steps
            plans.append(
                (
                    observed,
                    profile,
                    work,
                    plan.has_reply,
                    plan.reply_mode,
                    plan.usage_rows,
                    plan.invalid_visibility,
                    member_ids[-1],
                )
            )
    return plans, gaps


def stage_reply_correction(
    conn: Connection, writes: HostLocalWrites, agent: UUID, settled: HostTurnRecord
) -> None:
    inbound = sqlite_store.read_inbound_fact(conn, agent, settled.inbox_id)
    if inbound is None or sender_class(inbound_source(inbound)) != "user":
        return
    result = settled.result
    if result is None:
        return
    delivery_key = result.input_keys[-1] if result.input_keys else settled.inbox_operation_id
    if settled.inbox_operation_id != delivery_key:
        return
    stage_delivery_reply_correction(conn, writes, agent, inbound)


def stage_delivery_reply_correction(
    conn: Connection,
    writes: HostLocalWrites,
    agent: UUID,
    inbound: HostInboundFact,
) -> None:
    if sender_class(inbound_source(inbound)) != "user":
        return
    _ = writes.stage_inbound(
        conn,
        InboundRequest(
            agent=agent,
            principal=OriginPrincipal("system"),
            operation_key=OperationKey(f"reply-visibility:{inbound.receipt.inbox_operation_id}"),
            kind="chat",
            content=REPLY_VISIBILITY_RESEND,
        ),
        target=agent,
    )


def record_stop_note(
    conn: Connection,
    agent: UUID,
    fact: HostInboundFact,
    *,
    shutdown: bool,
    outcome_status: HarnessOutcomeStatus,
    lost: tuple[str, ...],
) -> None:
    from services.agent_runner.agent_host.invocation.settlement.stop_note import stage_stop_note

    if not shutdown and not lost:
        return
    if shutdown and outcome_status is HarnessOutcomeStatus.INTERRUPTED:
        stage_stop_note(conn, agent, interrupted=fact, lost=lost)
    else:
        stage_stop_note(
            conn,
            agent,
            interrupted=None,
            lost=lost,
            key=f"host-turn-stopped:{fact.receipt.inbox_operation_id}",
        )


def meiva_plan(reply_text: str | None, usage: Sequence[HostUsageRow]) -> TurnEvidencePlan:
    return TurnEvidencePlan((), reply_text is not None, "naive", tuple(usage), reply_text)


def meiva_reply(
    database: object, result: ProjectedTurnResult, inbox_ids: Sequence[int]
) -> str | None:
    from pathlib import Path

    if not isinstance(database, Path) or not database.is_file() or result.checkpoint_id is None:
        return None
    for inbox_id in reversed(tuple(inbox_ids)):
        reference = CheckpointReference(checkpoint_id=result.checkpoint_id, inbox_id=inbox_id)
        try:
            with read_transaction(database, timeout_s=5.0) as harness:
                _, reply = read_harness_result(
                    harness,
                    session_id=result.session_id,
                    provider_turn_id=result.provider_turn_id,
                    evidence_ref=reference.model_dump_json(),
                )
        except (OSError, RuntimeError, ValueError) as error:
            logger.warning("Meiva checkpoint reply unavailable: {}", type(error).__name__)
        else:
            return reply
    return None


def synthetic_meiva_result(
    result: ProjectedTurnResult, evidence_ref: str, *, has_reply: bool
) -> HostTurnResult:
    return HostTurnResult(
        harness="meiva",
        session_id=result.session_id,
        provider_turn_id=result.provider_turn_id,
        evidence_ref=evidence_ref,
        reply_ref=evidence_ref if has_reply else None,
    )


def stage_quota_retry(conn: Connection, agent: UUID, facts: Sequence[HostInboundFact]) -> None:
    for fact in facts:
        if fact.kind not in CHAT_INBOUND_KINDS or fact.kind == HARNESS_HANDOFF_KIND:
            continue
        original = (
            fact.receipt.operation_key.value.removeprefix(QUOTA_RETRY_PREFIX).split(":")[0]
            if fact.kind == QUOTA_RETRY_KIND
            else str(fact.receipt.inbox_id)
        )
        request = InboundRequest(
            agent,
            fact.receipt.principal,
            OperationKey(f"{QUOTA_RETRY_PREFIX}{original}:{fact.receipt.inbox_operation_id}"),
            QUOTA_RETRY_KIND,
            fact.content,
            fact.payload_json,
            delivery=fact.delivery,
        )
        receipt = sqlite_store.read_receipt(conn, agent, request.principal, request.operation_key)
        decision = decide_inbound(receipt, request)
        if isinstance(decision, Insert):
            _ = sqlite_store.insert_inbound(conn, request, digest=request_digest(request))


__all__ = [
    "fallback_observation",
    "meiva_plan",
    "meiva_reply",
    "stage_delivery_reply_correction",
    "stage_quota_retry",
    "stage_reply_correction",
    "synthetic_meiva_result",
    "with_times",
]
