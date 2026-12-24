"""Settle the closed turns of a record, and show them on the timeline.

A driver hands over what a record or checkpoint says of a turn. `write_projection` expands its
delivery keys to the ordered inbox rows and records the turn, and then shows it from its evidence:
the reply and the work steps. Showing is downstream: it can fail, and be done again later from the
recorded turn alone, without a change to what was settled.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection

from base.agents.messages.reply_intent import invalid_reply_text
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind, TimelineItemStatus
from base.api_contracts.harness.values import TimelineItem
from base.log import logger
from meiva_meta_harness.agent_host.invocation.host_local import public_reply, public_reply_blocks
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedHarness,
    ProjectedTurn,
    ProjectedTurnStatus,
    TurnObservation,
    mask_keys,
    normalize_projected_timestamp,
)
from meiva_meta_harness.agent_host.invocation.provider.agy_record import (
    read_agy_turn_reply_blocks,
    read_agy_turn_reply_with_work,
)
from meiva_meta_harness.agent_host.invocation.provider.claude_record import (
    ClaudeRecordContext,
    read_claude_turn_reply,
    read_claude_turn_reply_with_work,
)
from meiva_meta_harness.agent_host.invocation.provider.codex_record import (
    CodexRecordAnalysis,
    read_codex_turn_reply,
    read_codex_turn_reply_with_work,
)
from meiva_meta_harness.agent_host.invocation.provider.record_analysis import (
    RecordAnalysisBatch,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    expand_members,
    resolve_members,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_inputs,
    write_projected_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.timeline_backlog import (
    NotShown,
    forget_missing_turn,
    record_missing_turn,
    show,
    show_item,
)
from meiva_meta_harness.agent_host.invocation.settlement.turn_rows import (
    attach_projected_reply_publication,
    later_turn_place,
    order_projected_rows,
    write_input_rows,
    write_status_row,
    write_step_rows,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4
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
    reply_text: str | None = None
    invalid_visibility: bool = False
    # Why the record does not tell what there is to show.
    missing: NotShown | None = None


# A turn that did not complete keeps the steps that were shown live.
NO_EVIDENCE = TurnEvidencePlan(work_steps=(), has_reply=False, reply_mode="prefix")


def external_evidence(
    profile: RecordProfile,
    turn: ProjectedTurn,
    input_key: str | None,
    *,
    analyses: RecordAnalysisBatch,
    input_keys: Callable[[], tuple[str, ...]],
) -> TurnEvidencePlan:
    home = profile.provider_home
    result = turn.result
    if home is None:
        raise ValueError(f"{profile.harness} record source is unavailable")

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
            context, result.provider_turn_id, input_key, public_text=project
        )
    elif isinstance(analysis, CodexRecordAnalysis):
        raw = (read_codex_turn_reply(analysis, result.provider_turn_id),)
        replay = read_codex_turn_reply_with_work(
            analysis, result.provider_turn_id, input_key, public_text=project
        )
    else:
        agy = analysis
        raw = read_agy_turn_reply_blocks(agy, result.provider_turn_id)
        replay = read_agy_turn_reply_with_work(
            agy,
            result.provider_turn_id,
            input_key,
            project_reply=lambda blocks: public_reply_blocks(blocks, "prefix"),
        )
    if replay is None:
        raise ValueError("Projected turn no longer contains the observed input")
    reply, work = replay
    reply_mode, stored_reply = _select_stored_reply(raw, reply)
    return TurnEvidencePlan(
        work,
        reply is not None,
        reply_mode,
        stored_reply,
        result.provider_status is None and any(map(invalid_reply_text, raw)),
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
    turn: ProjectedTurn, read: Callable[[], TurnEvidencePlan]
) -> TurnEvidencePlan:
    """What there is to show of `turn`, or why its record does not tell now."""
    if turn.status is not ProjectedTurnStatus.COMPLETED:
        return NO_EVIDENCE
    try:
        return read()
    except Exception as error:
        logger.opt(exception=error).warning(
            "Projected turn {} evidence unavailable: {}", turn.turn_key, type(error).__name__
        )
        return replace(NO_EVIDENCE, missing=NotShown.because(error))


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


def observed_turn(observation: TurnObservation) -> ProjectedTurn:
    """The turn as the store holds it once this observation is written, before any reply."""
    return ProjectedTurn(
        observation.turn_key,
        observation.status,
        observation.result,
        failure_reason=observation.failure_reason,
        failure_detail=mask_keys(observation.failure_detail),
        started_at=normalize_projected_timestamp(observation.started_at, "started_at"),
        ended_at=normalize_projected_timestamp(observation.ended_at, "ended_at"),
        origin=observation.origin,
    )


def write_projection(
    conn: Connection, observation: TurnObservation, evidence: TurnEvidencePlan, *, now: datetime
) -> ProjectedTurn:
    """Settle one turn, and show it."""
    members = resolve_members(conn, observation)
    turn = write_projected_turn(conn, observed_turn(observation), inbox_ids=members)
    return show_turn(conn, turn, evidence, now=now)


def show_turn(
    conn: Connection, turn: ProjectedTurn, evidence: TurnEvidencePlan, *, now: datetime
) -> ProjectedTurn:
    """Write the timeline rows of a recorded turn; what fails is left to the backlog."""
    shown = evidence.missing or show(
        conn, f"turn {turn.turn_key}", lambda: _write_rows(conn, turn, evidence, now)
    )
    if isinstance(shown, NotShown):
        record_missing_turn(conn, turn.turn_key, shown)
        _ = show_item(conn, _missing_note(turn, shown))
        return turn
    if forget_missing_turn(conn, turn.turn_key):
        _ = show_item(conn, _missing_note(turn, None))
    return shown


def _write_rows(
    conn: Connection, turn: ProjectedTurn, evidence: TurnEvidencePlan, now: datetime
) -> ProjectedTurn:
    steps, reply_step_id, reply = evidence.work_steps, None, evidence.reply_text
    publish = evidence.has_reply and turn.status is ProjectedTurnStatus.COMPLETED
    if publish:
        steps, reply_step_id, matched = _split_published_reply(
            evidence.work_steps, evidence.reply_text, evidence.reply_mode
        )
        # A naive reply is stored as shown; only a prefixed one keeps its raw marker.
        if evidence.reply_mode != "naive" and matched is not None:
            reply = matched
    # New rows go at the end, or directly before the turns that ended after this one.
    # A turn that was missing goes where the note about it is, also when a later turn still runs.
    note = TimelineStoreV4().get_item(conn, _note_id(turn))
    later = later_turn_place(conn, turn.turn_key, turn.ended_at)
    places = (later, None if note is None else int(note.seq))
    place = min((seq for seq in places if seq is not None), default=None)
    if place is not None:
        # One row for each step, and one more for a reply that is no step or for the status note.
        place = TimelineStoreV4().make_room(conn, place, len(evidence.work_steps) + 1)
    write_input_rows(conn, turn, read_projected_turn_inputs(conn, turn.turn_key))
    write_status_row(conn, turn, place)
    write_step_rows(conn, turn, steps, place)
    if publish:
        turn = attach_projected_reply_publication(
            conn,
            turn,
            mode=evidence.reply_mode,
            # A replayed turn keeps its record time.
            created_at=now if turn.ended_at is None else datetime.fromisoformat(turn.ended_at),
            reply_text=reply,
            preferred_item_id=reply_step_id,
            before_seq=place,
        )
    order_projected_rows(conn, turn, evidence.work_steps, reply_step_id)
    return turn


def _note_id(turn: ProjectedTurn) -> str:
    return f"turn:{turn.turn_key}:not-shown"


def _missing_note(turn: ProjectedTurn, missing: NotShown | None) -> TimelineItemWrite:
    """Say that a turn is not shown in full, and later that it is."""
    ended = "" if turn.ended_at is None else f" that ended at {turn.ended_at}"
    if missing is None:
        status, source = TimelineItemStatus.COMPLETED, "turn_shown"
        text = f"Part of the turn{ended} was missing here for a while. It is shown now."
    else:
        # The user may miss a reply, so this stands in the conversation as other failures do. The
        # status stays open, because `failed` could not become `completed` later.
        status, source = TimelineItemStatus.INTERRUPTED, "status:failed"
        text = (
            f"Part of the turn{ended} is missing here, so a reply may not be shown. The turn "
            "itself is recorded. The host tries to show it again after the next turn and when it "
            f"starts. Reason: {missing.reason}"
        )
    return TimelineItemWrite(
        item_id=_note_id(turn),
        kind=TimelineItemKind.SYSTEM_NOTE,
        status=status,
        note_type="platform_notice",
        source=source,
        show_timestamp=True,
        payload=text,
        created_at=turn.ended_at,
    )


__all__ = [
    "NO_EVIDENCE",
    "RecordProfile",
    "TurnEvidencePlan",
    "expand_members",
    "external_evidence",
    "observed_turn",
    "plan_turn_evidence",
    "show_turn",
    "write_projection",
]
