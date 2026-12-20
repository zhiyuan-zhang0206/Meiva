"""Project closed delivery turns and write their publication, usage and sequence rows.

Drivers hand the service a closed record or checkpoint observation. This module expands the
combined delivery keys to their ordered inbox rows, reads the record/checkpoint evidence (reply,
work steps and usage) and writes the projected turn in the caller's transaction.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import TypedDict

from base.agents.history.timeline_item import TimelineItem
from base.agents.to_user.delivery.sqlite_store import PublicationMode
from base.db.sqlite.schemas.meiva_harness import MEIVA_HARNESS_DB
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_archive
from base.log import logger
from meiva.input_composer.reply_visibility import invalid_reply_text
from services.agent_runner.agent_host.invocation.directory_activity import (
    record_directory_activity,
)
from services.agent_runner.agent_host.invocation.host_local import (
    public_reply,
    public_reply_blocks,
)
from services.agent_runner.agent_host.invocation.projected_turn import (
    ProjectedHarness,
    ProjectedTurn,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
)
from services.agent_runner.agent_host.invocation.provider.agy_record import (
    analyze_agy_record,
    read_agy_turn_call_rows,
    read_agy_turn_reply_blocks,
    read_agy_turn_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.claude_record import (
    load_claude_context,
    read_claude_turn_call_rows,
    read_claude_turn_reply,
    read_claude_turn_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.codex_record import (
    analyze_codex_record,
    read_codex_turn_call_rows,
    read_codex_turn_reply,
    read_codex_turn_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.usage_record import (
    HostUsageRow,
    extract_agy_planner_usage,
    extract_claude_call_usage,
    extract_codex_call_usage,
)
from services.agent_runner.agent_host.invocation.settlement.delivery_store import (
    expand_members,
    read_delivery_batches,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    attach_projected_reply_publication,
    read_inbox_operation_ids,
    record_input_keys,
    write_projected_turn,
)
from services.agent_runner.agent_host.invocation.settlement.usage_rows import upsert_usage_rows
from services.meiva_harness.record import CheckpointReference, read_harness_result

type ReplyMode = PublicationMode


@dataclass(frozen=True, slots=True)
class RecordProfile:
    harness: ProjectedHarness
    provider_home: Path | None = None
    workspace: Path | None = None
    fallback_model: str | None = None
    meiva_database: Path | None = None
    meiva_thread_id: str | None = None


@dataclass(frozen=True, slots=True)
class TurnEvidencePlan:
    work_steps: tuple[TimelineItem, ...]
    has_reply: bool
    reply_mode: ReplyMode
    usage_rows: tuple[HostUsageRow, ...]
    reply_text: str | None = None
    invalid_visibility: bool = False
    evidence_error: str | None = None


def _default_prices() -> PriceBook:
    return PriceBook(load_archive(), {})


def resolve_members(conn: Connection, observation: TurnObservation) -> tuple[int, ...]:
    return expand_members(observation, read_delivery_batches(conn), read_inbox_operation_ids(conn))


class _UsageContext(TypedDict):
    session_id: str
    inbox_id: int
    fallback_model: str | None
    fallback_time: datetime
    prices: PriceBook


def _external_plan(
    profile: RecordProfile,
    observation: TurnObservation,
    keys: Sequence[str],
    *,
    primary_inbox_id: int,
    now: datetime,
    prices: PriceBook,
) -> TurnEvidencePlan:
    home = profile.provider_home
    result = observation.result
    if home is None:
        raise ValueError(f"{profile.harness} record source is unavailable")
    primary_key = observation.input_keys[0] if observation.input_keys else None
    usage_args: _UsageContext = {
        "session_id": result.session_id,
        "inbox_id": primary_inbox_id,
        "fallback_model": profile.fallback_model,
        "fallback_time": now,
        "prices": prices,
    }

    def project(text: str) -> str | None:
        return public_reply(text, "prefix")

    if profile.harness == "claude_code":
        if profile.workspace is None:
            raise ValueError("Claude workspace is missing")
        context = load_claude_context(home, profile.workspace, result.session_id, keys)
        if context is None:
            raise ValueError("Claude session record is missing")
        raw = (read_claude_turn_reply(context, result.provider_turn_id),)
        replay = read_claude_turn_reply_with_work(
            context, result.provider_turn_id, primary_key, public_text=project
        )
        usage = extract_claude_call_usage(
            read_claude_turn_call_rows(context, result.provider_turn_id),
            start=0,
            **usage_args,
        )
    elif profile.harness == "codex":
        analysis = analyze_codex_record(home, result.session_id, keys)
        if analysis is None:
            raise ValueError("Codex rollout is missing")
        raw = (read_codex_turn_reply(analysis, result.provider_turn_id),)
        replay = read_codex_turn_reply_with_work(
            analysis, result.provider_turn_id, primary_key, public_text=project
        )
        usage = extract_codex_call_usage(
            read_codex_turn_call_rows(analysis, result.provider_turn_id),
            turn_id=result.provider_turn_id,
            **usage_args,
        )
    elif profile.harness == "antigravity":
        agy = analyze_agy_record(home, result.session_id, keys)
        if agy is None:
            raise ValueError("Antigravity record is missing")
        raw = read_agy_turn_reply_blocks(agy, result.provider_turn_id)
        replay = read_agy_turn_reply_with_work(
            agy,
            result.provider_turn_id,
            primary_key,
            project_reply=lambda blocks: public_reply_blocks(blocks, "prefix"),
        )
        usage = extract_agy_planner_usage(
            read_agy_turn_call_rows(agy, result.provider_turn_id),
            start=0,
            **usage_args,
        )
    else:
        raise ValueError(f"Unsupported external projection profile {profile.harness!r}")
    if replay is None:
        raise ValueError("Projected turn no longer contains the observed input")
    reply, work = replay
    return TurnEvidencePlan(
        work,
        reply is not None,
        "prefix",
        usage,
        reply,
        observation.result.provider_status is None and any(map(invalid_reply_text, raw)),
    )


def plan_turn_evidence(
    conn: Connection,
    profile: RecordProfile,
    observation: TurnObservation,
    *,
    primary_inbox_id: int,
    now: datetime,
    prices: PriceBook | None = None,
) -> TurnEvidencePlan:
    if observation.status is not ProjectedTurnStatus.COMPLETED:
        return TurnEvidencePlan(work_steps=(), has_reply=False, reply_mode="prefix", usage_rows=())
    keys = record_input_keys(conn)
    book = _default_prices() if prices is None else prices
    try:
        return _external_plan(
            profile, observation, keys, primary_inbox_id=primary_inbox_id, now=now, prices=book
        )
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        logger.opt(exception=error).warning(
            "Projected turn {} evidence unavailable: {}",
            observation.turn_key,
            type(error).__name__,
        )
        return TurnEvidencePlan(
            work_steps=(),
            has_reply=False,
            reply_mode="prefix",
            usage_rows=(),
            reply_text=None,
            evidence_error=f"{type(error).__name__}: {error}"
            if str(error)
            else type(error).__name__,
        )


def write_projection(
    conn: Connection,
    observation: TurnObservation,
    *,
    profile: RecordProfile,
    now: datetime,
    work_steps: tuple[TimelineItem, ...] = (),
    has_reply: bool = False,
    reply_mode: ReplyMode | None = None,
    usage_rows: Sequence[HostUsageRow] = (),
) -> ProjectedTurn | None:
    member_ids = resolve_members(conn, observation)
    turn = ProjectedTurn(
        observation.turn_key,
        observation.status,
        observation.result,
        failure_reason=observation.failure_reason,
        failure_detail=observation.failure_detail,
        started_at=observation.started_at,
        ended_at=observation.ended_at,
        origin=observation.origin,
    )
    stored = write_projected_turn(conn, turn, inbox_ids=member_ids, work_steps=work_steps)
    mode: PublicationMode = reply_mode or ("prefix" if profile.harness != "meiva" else "naive")
    if has_reply and stored.status is ProjectedTurnStatus.COMPLETED:
        stored = attach_projected_reply_publication(conn, stored, mode=mode, created_at=now)
    if usage_rows:
        _ = upsert_usage_rows(conn, usage_rows)
    record_directory_activity(conn, now)
    return stored


def meiva_reply(
    database: Path, result: ProjectedTurnResult, inbox_ids: Sequence[int]
) -> str | None:
    if not database.is_file() or result.checkpoint_id is None:
        return None
    for inbox_id in reversed(tuple(inbox_ids)):
        reference = CheckpointReference(checkpoint_id=result.checkpoint_id, inbox_id=inbox_id)
        try:
            with MEIVA_HARNESS_DB.read(database, timeout_s=5.0) as harness:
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


__all__ = [
    "RecordProfile",
    "TurnEvidencePlan",
    "expand_members",
    "meiva_reply",
    "plan_turn_evidence",
    "resolve_members",
    "write_projection",
]
