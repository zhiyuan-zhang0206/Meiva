"""Settle the closed turns of a record, and show them on the timeline.

A driver hands over what a record or checkpoint says of a turn. `write_projection` expands its
delivery keys to the ordered inbox rows and records the turn, and then shows it from its evidence:
the reply and the work steps. Showing is downstream: it can fail or wait, and be done later from the
recorded turn alone, without a change to what was settled. The turn says whether it is done.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from sqlite3 import Connection

from base.agents.messages.reply_intent import invalid_reply_text
from base.api_contracts.conversation.timeline_v4 import TimelineItemStatus
from base.api_contracts.harness.arp.jsonl import CommittedTurn
from base.api_contracts.harness.values import TimelineItem
from base.log import logger
from meiva_meta_harness.agent_host.invocation.host_local import public_reply, public_reply_blocks
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedHarness,
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnStatus,
    ProviderTurn,
    TurnObservation,
    mask_keys,
    normalize_projected_timestamp,
    provider_failure_detail,
)
from meiva_meta_harness.agent_host.invocation.provider.records.agy_record import (
    read_agy_turn_reply_blocks,
    read_agy_turn_reply_with_work,
)
from meiva_meta_harness.agent_host.invocation.provider.records.claude_record import (
    ClaudeRecordContext,
    count_rewritten_notes,
    read_claude_turn_reply_blocks,
    read_claude_turn_reply_with_work,
)
from meiva_meta_harness.agent_host.invocation.provider.records.codex_record import (
    CodexRecordAnalysis,
    read_codex_turn_reply,
    read_codex_turn_reply_with_work,
)
from meiva_meta_harness.agent_host.invocation.provider.records.record_analysis import (
    RecordAnalysisBatch,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    expand_members,
    resolve_members,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import read_open_turn
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    mark_published,
    read_projected_turn,
    read_projected_turn_inputs,
    write_projected_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.settled_input import is_stopped
from meiva_meta_harness.agent_host.invocation.settlement.timeline_display import (
    NotShown,
    around_open_rows,
    missing_place,
    note_missing,
    note_shown,
    open_rows,
    show,
)
from meiva_meta_harness.agent_host.invocation.settlement.turn_rows import (
    attach_projected_reply_publication,
    first_row_of,
    lacks_status_row,
    later_turns,
    order_projected_rows,
    step_rows,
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


class ReplyFault(StrEnum):
    """Why the record of a completed turn shows that its reply did not reach the user."""

    # The closing text has no valid visibility marker.
    UNMARKED = "unmarked"
    # Neither the reply nor a step is for the user. A question that the Agent asked is not in the
    # record.
    INVISIBLE = "invisible"


@dataclass(frozen=True, slots=True)
class TurnEvidencePlan:
    work_steps: tuple[TimelineItem, ...]
    has_reply: bool
    reply_mode: ReplyMode
    reply_text: str | None = None
    fault: ReplyFault | None = None
    # Texts between tool calls that Claude returned only as a summary, counted when there is a fault.
    rewritten_notes: int = 0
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
        raw = read_claude_turn_reply_blocks(context, result.provider_turn_id)
        replay = read_claude_turn_reply_with_work(
            context,
            result.provider_turn_id,
            input_key,
            project_reply=lambda blocks: public_reply_blocks(blocks, "prefix"),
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
    # A turn that the provider ended with an error could not reply.
    fault = None if result.provider_status is not None else _reply_fault(raw, reply, work)
    notes = (
        count_rewritten_notes(analysis, result.provider_turn_id)
        if fault is not None and isinstance(analysis, ClaudeRecordContext)
        else 0
    )
    return TurnEvidencePlan(work, reply is not None, reply_mode, stored_reply, fault, notes)


def _reply_fault(
    closing: Sequence[str], reply: str | None, work: Sequence[TimelineItem]
) -> ReplyFault | None:
    if any(map(invalid_reply_text, closing)):
        return ReplyFault.UNMARKED
    if reply is not None or any(
        step.kind == "assistant_message" and evaluate_item_visibility(step).user_facing
        for step in work
    ):
        return None
    return ReplyFault.INVISIBLE


def meiva_evidence(committed: CommittedTurn | None) -> TurnEvidencePlan:
    if committed is None:
        raise ValueError("The Meiva Harness record does not hold this turn")
    work = tuple(item for item in committed.items if item.kind != "user_message")
    # The harness can add a note of its own after the closing text.
    last = next((item for item in reversed(work) if item.kind != "system_note"), None)
    marked = last is not None and last.kind == "assistant_message" and last.explicit_visibility
    closing = (last.payload,) if last is not None and marked else ()
    return TurnEvidencePlan(
        work,
        committed.reply is not None,
        "naive",
        committed.reply,
        _reply_fault(closing, committed.reply, work),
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
    failure_detail = mask_keys(observation.failure_detail)
    if observation.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED:
        failure_detail = provider_failure_detail(
            observation.result.harness,
            failure_detail,
            source="delivery_projection",
            provider_status=observation.result.provider_status,
        )
    return ProjectedTurn(
        observation.turn_key,
        observation.status,
        observation.result,
        failure_reason=observation.failure_reason,
        failure_detail=failure_detail,
        started_at=normalize_projected_timestamp(observation.started_at, "started_at"),
        ended_at=normalize_projected_timestamp(observation.ended_at, "ended_at"),
        origin=observation.origin,
        published=False,
    )


def _cut_short(conn: Connection, inbox_ids: Collection[int]) -> bool:
    """Whether the Host ended the turn of these inputs while it ran, for the user or for itself."""
    running = read_open_turn(conn)
    if running is not None and running.stop is not None and set(running.inbox_ids) & set(inbox_ids):
        return True
    # A record can fold a stopped input into the next turn, which then has inputs of its own.
    return bool(inbox_ids) and all(is_stopped(conn, inbox_id) for inbox_id in inbox_ids)


def settled_turn(
    conn: Connection, observation: TurnObservation, inbox_ids: Collection[int]
) -> ProjectedTurn:
    """The turn as the store is to hold it: its record says how it ended, unless a stop cut it short.

    A harness whose turn is cut off can write that as an error, the same as one of its provider. So
    the Host goes by its own record: a turn that still ran when the user or the Host stopped it was
    interrupted, whatever the harness says of its failure. Once stored that stands for every later
    reading of the same record, also when the stop is settled and forgotten."""
    turn = observed_turn(observation)
    if turn.status is not ProjectedTurnStatus.FAILED:
        return turn
    cut_short = replace(
        turn,
        status=ProjectedTurnStatus.INTERRUPTED,
        failure_reason=ProjectedTurnFailure.INTERRUPTED,
        failure_detail=None,
    )
    if read_projected_turn(conn, turn.turn_key) == cut_short:
        return cut_short
    if not _cut_short(conn, inbox_ids):
        return turn
    logger.info(
        "A stop cut turn {} short; its harness recorded: {}",
        turn.turn_key,
        turn.failure_detail or "a failure without a reason",
    )
    return cut_short


def settle_projection(
    conn: Connection,
    observation: TurnObservation,
    *,
    members: Sequence[int] | None = None,
) -> tuple[ProjectedTurn, tuple[int, ...]]:
    """Settle one turn and its ordered inbox inputs, before showing it."""
    resolved_members = resolve_members(conn, observation) if members is None else tuple(members)
    settled = settled_turn(conn, observation, resolved_members)
    turn = write_projected_turn(conn, settled, inbox_ids=resolved_members)
    return turn, resolved_members


def write_projection(
    conn: Connection, observation: TurnObservation, evidence: TurnEvidencePlan, *, now: datetime
) -> ProjectedTurn | NotShown:
    """Settle one turn, and show it."""
    turn, _ = settle_projection(conn, observation)
    return show_turn(conn, turn, evidence, now=now)


def show_turn(
    conn: Connection, turn: ProjectedTurn, evidence: TurnEvidencePlan, *, now: datetime
) -> ProjectedTurn | NotShown:
    """Write the timeline rows of a recorded turn, or a note that they are missing. `NotShown` says
    that some of them are still to be written.

    A turn whose reply did not reach the user is published once that was looked into."""
    shown = (
        NotShown()
        if evidence.missing
        else show(conn, f"turn {turn.turn_key}", lambda: _write_rows(conn, turn, evidence, now))
    )
    if isinstance(shown, _Withheld) and shown.only_steps:
        # The reply is there. The rest comes when no turn runs, which is no fault to tell of.
        logger.info("Steps of turn {} wait until no row is open", turn.turn_key)
        return NotShown()
    if not isinstance(shown, ProjectedTurn):
        note_missing(
            conn,
            _missing_id(turn),
            "Part of this turn is not shown yet. It is saved and will appear after the next turn.",
            turn_id=turn.turn_key,
            provider_turn=ProviderTurn(turn.result.session_id, turn.result.provider_turn_id),
            created_at=turn.ended_at,
            # A row that is still open does not move, so the note comes after it until then.
            place=lambda: (
                None if open_rows(conn) else _place_in_record(conn, turn, evidence.work_steps)
            ),
        )
        return NotShown()
    note_shown(conn, _missing_id(turn))
    return shown if evidence.fault is not None else mark_published(conn, shown)


@dataclass(frozen=True, slots=True)
class _Withheld:
    """Rows of a turn that would move a row which is still open."""

    only_steps: bool


def _missing_id(turn: ProjectedTurn) -> str:
    return f"turn:{turn.turn_key}"


def _write_rows(
    conn: Connection, turn: ProjectedTurn, evidence: TurnEvidencePlan, now: datetime
) -> ProjectedTurn | _Withheld:
    """Write the rows of a turn where they belong.

    When that would move a row that is still open, only the rows that the turn has are written. The
    others wait for the time between two turns."""
    steps, reply_step_id, reply = evidence.work_steps, None, evidence.reply_text
    publish = evidence.has_reply and turn.status is ProjectedTurnStatus.COMPLETED
    if publish:
        steps, reply_step_id, matched = _split_published_reply(
            evidence.work_steps, evidence.reply_text, evidence.reply_mode
        )
        # A naive reply is stored as shown; only a prefixed one keeps its raw marker.
        if evidence.reply_mode != "naive" and matched is not None:
            reply = matched

    def write_reply(place: int | None) -> ProjectedTurn:
        return attach_projected_reply_publication(
            conn,
            turn,
            mode=evidence.reply_mode,
            # A replayed turn keeps its record time.
            created_at=now if turn.ended_at is None else datetime.fromisoformat(turn.ended_at),
            reply_text=reply,
            preferred_item_id=reply_step_id,
            before_seq=place,
        )

    def write_all() -> ProjectedTurn:
        # A reply that is no step has a row of its own.
        own_reply = publish and reply_step_id is None and turn.reply_item_id is None
        place = _make_place(conn, turn, evidence.work_steps, own_reply=own_reply)
        write_status_row(conn, turn, place)
        write_step_rows(conn, turn, steps, place)
        shown = write_reply(place) if publish else turn
        order_projected_rows(conn, shown, evidence.work_steps, reply_step_id)
        return shown

    shown = around_open_rows(conn, write_all)
    if shown is not None:
        return shown
    write_step_rows(conn, turn, steps, None, only_shown=True)
    replied = [step for step in evidence.work_steps if step.item_id == reply_step_id]
    if publish and any(step_rows(conn, turn, replied)):
        _ = write_reply(None)
        publish = False
    return _Withheld(only_steps=not publish and turn.status is ProjectedTurnStatus.COMPLETED)


def _make_place(
    conn: Connection,
    turn: ProjectedTurn,
    steps: Sequence[TimelineItem],
    *,
    own_reply: bool,
) -> int | None:
    """Close the inputs of a turn, and make room for the rows that it lacks; where they go.

    `own_reply` says that its reply needs a row that is none of the steps. A turn that lacks no row
    moves none, however often it is shown: each row that moves goes out to the clients again."""
    rows = step_rows(conn, turn, steps)
    first = min((int(row.seq) for row in rows if row is not None), default=None)
    write_input_rows(
        conn,
        turn,
        read_projected_turn_inputs(conn, turn.turn_key),
        _place_in_record(conn, turn, steps) if first is None else first,
    )
    place = _place_in_record(conn, turn, steps)
    lacking = rows.count(None) + own_reply + lacks_status_row(conn, turn)
    if place is None or lacking == 0:
        return place
    return TimelineStoreV4().make_room(conn, place, lacking)


def _place_in_record(
    conn: Connection, turn: ProjectedTurn, steps: Sequence[TimelineItem]
) -> int | None:
    """The row that the turn ends before; None for the end.

    It is the note about the turn, or the first row of a later turn that stands after its rows."""
    inputs = (
        TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
        for inbox_id in read_projected_turn_inputs(conn, turn.turn_key)
    )
    own = (
        int(row.seq)
        for row in (*step_rows(conn, turn, steps), *inputs)
        # An input that still waits gets its place now.
        if row is not None and row.status is not TimelineItemStatus.PENDING
    )
    later = first_row_of(conn, later_turns(conn, turn.turn_key), after_seq=max(own, default=0))
    places = (later, missing_place(conn, _missing_id(turn)))
    return min((seq for seq in places if seq is not None), default=None)


__all__ = [
    "NO_EVIDENCE",
    "RecordProfile",
    "ReplyFault",
    "TurnEvidencePlan",
    "expand_members",
    "external_evidence",
    "meiva_evidence",
    "observed_turn",
    "plan_turn_evidence",
    "settle_projection",
    "show_turn",
    "write_projection",
]
