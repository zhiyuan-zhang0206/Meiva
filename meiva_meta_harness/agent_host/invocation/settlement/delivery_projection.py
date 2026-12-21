"""Project closed delivery turns and write their publication, usage and sequence rows.

Drivers hand the service a closed record or checkpoint observation. This module expands the
combined delivery keys to their ordered inbox rows, reads the record/checkpoint evidence (reply,
work steps and usage) and writes the projected turn in the caller's transaction.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import TypedDict

from base.agents.messages.reply_intent import invalid_reply_text
from base.api_contracts.harness.values import TimelineItem
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_archive
from base.log import logger
from meiva_meta_harness.agent_host.invocation.directory_activity import record_directory_activity
from meiva_meta_harness.agent_host.invocation.host_local import public_reply, public_reply_blocks
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedHarness,
    ProjectedTurn,
    ProjectedTurnStatus,
    TurnObservation,
)
from meiva_meta_harness.agent_host.invocation.provider.agy_record import (
    read_agy_turn_call_rows,
    read_agy_turn_reply_blocks,
    read_agy_turn_reply_with_work,
)
from meiva_meta_harness.agent_host.invocation.provider.claude_record import (
    ClaudeRecordContext,
    read_claude_turn_call_rows,
    read_claude_turn_reply,
    read_claude_turn_reply_with_work,
)
from meiva_meta_harness.agent_host.invocation.provider.codex_record import (
    CodexRecordAnalysis,
    read_codex_turn_call_rows,
    read_codex_turn_reply,
    read_codex_turn_reply_with_work,
)
from meiva_meta_harness.agent_host.invocation.provider.record_analysis import (
    RecordAnalysisBatch,
)
from meiva_meta_harness.agent_host.invocation.provider.usage_record import (
    HostUsageRow,
    extract_agy_planner_usage,
    extract_claude_call_usage,
    extract_codex_call_usage,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    expand_members,
    resolve_members,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    attach_projected_reply_publication,
    write_projected_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.usage_rows import upsert_usage_rows
from meiva_meta_harness.domain.timeline.visibility import (
    evaluate_assistant_payload_visibility,
    evaluate_item_visibility,
)
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import PublicationMode

type ReplyMode = PublicationMode


@dataclass(frozen=True, slots=True)
class RecordProfile:
    harness: ProjectedHarness
    provider_home: Path | None = None
    workspace: Path | None = None
    fallback_model: str | None = None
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


class _UsageContext(TypedDict):
    session_id: str
    inbox_id: int
    fallback_model: str | None
    fallback_time: datetime
    prices: PriceBook


def _external_plan(
    profile: RecordProfile,
    observation: TurnObservation,
    *,
    analyses: RecordAnalysisBatch,
    input_keys: Callable[[], tuple[str, ...]],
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

    analysis = analyses.get(
        (profile.harness, home, profile.workspace, result.session_id), input_keys
    )
    if analysis is None:
        raise ValueError(
            "Codex rollout is missing"
            if profile.harness == "codex"
            else (
                "Claude session record is missing"
                if profile.harness == "claude_code"
                else "Antigravity record is missing"
            )
        )
    if isinstance(analysis, ClaudeRecordContext):
        context = analysis
        raw = (read_claude_turn_reply(context, result.provider_turn_id),)
        replay = read_claude_turn_reply_with_work(
            context, result.provider_turn_id, primary_key, public_text=project
        )
        usage = extract_claude_call_usage(
            read_claude_turn_call_rows(context, result.provider_turn_id),
            start=0,
            **usage_args,
        )
    elif isinstance(analysis, CodexRecordAnalysis):
        raw = (read_codex_turn_reply(analysis, result.provider_turn_id),)
        replay = read_codex_turn_reply_with_work(
            analysis, result.provider_turn_id, primary_key, public_text=project
        )
        usage = extract_codex_call_usage(
            read_codex_turn_call_rows(analysis, result.provider_turn_id),
            turn_id=result.provider_turn_id,
            **usage_args,
        )
    else:
        agy = analysis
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
    if replay is None:
        raise ValueError("Projected turn no longer contains the observed input")
    reply, work = replay
    reply_mode, stored_reply = _select_stored_reply(raw, reply)
    return TurnEvidencePlan(
        work,
        reply is not None,
        reply_mode,
        usage,
        stored_reply,
        observation.result.provider_status is None and any(map(invalid_reply_text, raw)),
    )


def _select_stored_reply(raw: Sequence[str], reply: str | None) -> tuple[ReplyMode, str | None]:
    if reply is None:
        return "prefix", None
    visible_raw = [
        block
        for block in raw
        if evaluate_assistant_payload_visibility(block, reply_mode="prefix").user_facing
    ]
    if len(visible_raw) == 1:
        return "prefix", visible_raw[0]
    if len(visible_raw) > 1:
        # Multi-block replies join already-stripped visible blocks; mark naive so later
        # lines are not re-evaluated as a single prefixed block.
        return "naive", reply
    return "prefix", reply


def plan_turn_evidence(
    profile: RecordProfile,
    observation: TurnObservation,
    *,
    analyses: RecordAnalysisBatch,
    input_keys: Callable[[], tuple[str, ...]],
    primary_inbox_id: int,
    now: datetime,
    prices: PriceBook | None = None,
) -> TurnEvidencePlan:
    if observation.status is not ProjectedTurnStatus.COMPLETED:
        return TurnEvidencePlan(work_steps=(), has_reply=False, reply_mode="prefix", usage_rows=())
    book = _default_prices() if prices is None else prices
    try:
        return _external_plan(
            profile,
            observation,
            analyses=analyses,
            input_keys=input_keys,
            primary_inbox_id=primary_inbox_id,
            now=now,
            prices=book,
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


def _split_published_reply(
    work_steps: tuple[TimelineItem, ...],
    reply_text: str | None,
    reply_mode: PublicationMode,
) -> tuple[tuple[TimelineItem, ...], str | None, str | None]:
    if reply_text is None:
        return work_steps, None, None
    target_vis = evaluate_assistant_payload_visibility(reply_text, reply_mode=reply_mode)
    for index in range(len(work_steps) - 1, -1, -1):
        item = work_steps[index]
        if item.kind != "assistant_message":
            continue
        vis = evaluate_item_visibility(item)
        if vis.user_facing and (
            item.payload == reply_text or vis.display_text == target_vis.display_text
        ):
            return (*work_steps[:index], *work_steps[index + 1 :]), item.item_id, item.payload
    return work_steps, None, None


def _published_at(observation: TurnObservation, now: datetime) -> datetime:
    """A reply is published when its record turn ended, so a replayed turn keeps its record time."""
    return now if observation.ended_at is None else datetime.fromisoformat(observation.ended_at)


def write_projection(
    conn: Connection,
    observation: TurnObservation,
    *,
    profile: RecordProfile,
    now: datetime,
    work_steps: tuple[TimelineItem, ...] = (),
    has_reply: bool = False,
    reply_mode: ReplyMode | None = None,
    reply_text: str | None = None,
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
    mode: PublicationMode = reply_mode or ("prefix" if profile.harness != "meiva" else "naive")
    publish = has_reply and observation.status is ProjectedTurnStatus.COMPLETED
    if publish:
        filtered_steps, preferred_reply_id, matched_raw = _split_published_reply(
            work_steps, reply_text, mode
        )
        stored_reply = matched_raw if matched_raw is not None else reply_text
    else:
        filtered_steps, preferred_reply_id, stored_reply = work_steps, None, reply_text
    stored = write_projected_turn(conn, turn, inbox_ids=member_ids, work_steps=filtered_steps)
    if publish and stored.status is ProjectedTurnStatus.COMPLETED:
        stored = attach_projected_reply_publication(
            conn,
            stored,
            mode=mode,
            created_at=_published_at(observation, now),
            reply_text=stored_reply,
            preferred_item_id=preferred_reply_id,
        )
    if usage_rows:
        _ = upsert_usage_rows(conn, usage_rows)
    record_directory_activity(conn, now)
    return stored


__all__ = [
    "RecordProfile",
    "TurnEvidencePlan",
    "expand_members",
    "plan_turn_evidence",
    "write_projection",
]
