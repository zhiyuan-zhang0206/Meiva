"""Settle the closed turns of a record, and show them on the timeline.

A driver hands over what a record or checkpoint says of a turn. `write_projection` expands its
delivery keys to the ordered inbox rows and records the turn, and then shows it from its evidence:
the reply and the work steps. Showing is downstream: it can fail or wait, and be done later from the
recorded turn alone, without a change to what was settled. The turn says whether it is done.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection

from base.agents.messages.reply_intent import invalid_reply_text
from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.untyped import object_of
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
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import read_open_turn
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    mark_published,
    read_projected_turn_inputs,
    write_projected_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.timeline_display import (
    NotShown,
    missing_place,
    note_missing,
    note_shown,
    show,
)
from meiva_meta_harness.agent_host.invocation.settlement.turn_rows import (
    attach_projected_reply_publication,
    later_turn_place,
    order_projected_rows,
    write_input_rows,
    write_status_row,
    write_step_rows,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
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
    # The record does not tell now what there is to show.
    missing: bool = False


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
    """What there is to show of `turn`, or that its record does not tell now."""
    if turn.status is not ProjectedTurnStatus.COMPLETED:
        return NO_EVIDENCE
    try:
        return read()
    except Exception as error:
        logger.opt(exception=error).error(
            "Projected turn {} evidence unavailable: {}", turn.turn_key, type(error).__name__
        )
        return replace(NO_EVIDENCE, missing=True)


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
    """The turn as the store holds it once this observation is written, before it is shown."""
    return ProjectedTurn(
        observation.turn_key,
        observation.status,
        observation.result,
        failure_reason=observation.failure_reason,
        failure_detail=mask_keys(observation.failure_detail),
        started_at=normalize_projected_timestamp(observation.started_at, "started_at"),
        ended_at=normalize_projected_timestamp(observation.ended_at, "ended_at"),
        origin=observation.origin,
        published=False,
    )


def write_projection(
    conn: Connection, observation: TurnObservation, evidence: TurnEvidencePlan, *, now: datetime
) -> ProjectedTurn | NotShown:
    """Settle one turn, and show it."""
    members = resolve_members(conn, observation)
    turn = write_projected_turn(conn, observed_turn(observation), inbox_ids=members)
    return show_turn(conn, turn, evidence, now=now)


def show_turn(
    conn: Connection, turn: ProjectedTurn, evidence: TurnEvidencePlan, *, now: datetime
) -> ProjectedTurn | NotShown:
    """Write the timeline rows of a recorded turn, or a note that they are missing.

    A reply without a valid marker is published once it was asked for again."""
    shown = (
        NotShown()
        if evidence.missing
        else show(conn, f"turn {turn.turn_key}", lambda: _write_rows(conn, turn, evidence, now))
    )
    if isinstance(shown, NotShown):
        note_missing(
            conn,
            _missing_id(turn),
            "Part of this turn is not shown yet. It is saved and will appear after the next turn.",
            turn_id=turn.turn_key,
            created_at=turn.ended_at,
        )
        return shown
    note_shown(conn, _missing_id(turn))
    return shown if evidence.invalid_visibility else mark_published(conn, shown)


def turn_runs(conn: Connection) -> bool:
    """Whether a turn runs or a row still grows.

    Whoever watches such a row appends to the revision they have, so no other row may move it."""
    # The first condition is the one of `idx_timeline_items_active`.
    growing = conn.execute(
        "SELECT 1 FROM timeline_items "
        "WHERE status IN ('pending', 'streaming') AND status = 'streaming' LIMIT 1"
    )
    return read_open_turn(conn) is not None or object_of(growing.fetchone) is not None


def _missing_id(turn: ProjectedTurn) -> str:
    return f"turn:{turn.turn_key}"


def _write_rows(
    conn: Connection, turn: ProjectedTurn, evidence: TurnEvidencePlan, now: datetime
) -> ProjectedTurn | NotShown:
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
    later = later_turn_place(conn, turn.turn_key, turn.ended_at)
    places = (later, missing_place(conn, _missing_id(turn)))
    place = min((seq for seq in places if seq is not None), default=None)
    if place is not None and turn_runs(conn):
        return NotShown()  # Room for the rows of a past turn is made between two turns.
    place = write_input_rows(conn, turn, read_projected_turn_inputs(conn, turn.turn_key), place)
    if place is not None:
        # One row for each step, and one more for a reply that is no step or for the status note.
        place = TimelineStoreV4().make_room(conn, place, len(evidence.work_steps) + 1)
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


__all__ = [
    "NO_EVIDENCE",
    "RecordProfile",
    "TurnEvidencePlan",
    "expand_members",
    "external_evidence",
    "observed_turn",
    "plan_turn_evidence",
    "show_turn",
    "turn_runs",
    "write_projection",
]
