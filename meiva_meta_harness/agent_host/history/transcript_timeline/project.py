from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from base.api_contracts.harness.values import TimelineItem
from base.lm.harness.session.transcript.drafts import (
    DraftKind,
    InboundPart,
    SentInput,
    TimelineDraft,
    TurnClosed,
)
from base.lm.harness.session.transcript.entries import AnyEntry
from base.lm.harness.session.transcript.projection import Projector
from meiva_meta_harness.agent_host.history.transcript_timeline.identity import record_identity
from meiva_meta_harness.agent_host.history.transcript_timeline.items import ReplyPolicy, item_of

# meiva:note
# The timeline of one harness record as a function of its entries: what a record shows is computed from the
# record each time it is asked for and nothing about it is stored. The entries carry their row's byte offset
# as `order.seq` (the parser's `line`), and an item is named `h<offset>.<n>`, `n` counting the items one row
# yields: the file only grows, so the name is the same whichever way the row was reached (a cold read of a
# window, or the live reads that follow the file) and is ordered like the file. The one thing the entries
# cannot say is who a person's message came from: the inputs the host sent are given to `register` (their key and
# the timeline item of each inbox row they carried), and a row of the record whose id is one of theirs shows
# those items, one per message. The managed view hides unmatched inputs, which can include host context
# or recovery notes. A selected native session can show its human input and assistant text privately.
# A tool call with no result yet is shown as running (`activity_pending`) while the projection says
# it is still open: no later turn has begun and the record has not ended the turn. When its result arrives the
# same item is projected again without the flag. `RecordProjector` keeps what a read-after-read needs (the
# open turn, the unanswered calls) in memory only; a new one over the same rows gives the same items.
# meiva:link base/lm/harness/docs/transcript-projection.md

UNMATCHED = "unmatched"
_STREAMED_KINDS = (DraftKind.ASSISTANT_MESSAGE, DraftKind.REASONING)


@dataclass(frozen=True, slots=True)
class ProjectedItem:
    key: str
    offset: int
    item: TimelineItem
    turn: str | None
    call_id: str | None
    is_call: bool
    block: str | None = None
    text: str = ""
    at: str | None = None


# meiva:note
# `turn_start` is where the turn of the newest entry of the feed begins, counting what is not shown (an input of the
# host's own).
@dataclass(frozen=True, slots=True)
class Projected:
    items: tuple[ProjectedItem, ...]
    pending: tuple[ProjectedItem, ...]
    turns_closed: int
    opened_turns: frozenset[str]
    turn_start: int | None
    closed_turn_ids: tuple[str, ...] = ()
    closed_turn_offsets: tuple[int, ...] = ()
    input_turns: tuple[tuple[str, str], ...] = ()
    active_turn: str | None = None
    input_positions: tuple[tuple[int, str], ...] = ()


class RecordProjector:
    def __init__(
        self,
        *,
        policy: ReplyPolicy,
        render_tool: Callable[[str, Mapping[str, object]], str],
        wire_id: Callable[[str], str],
        native_session: bool = False,
    ) -> None:
        self._policy = policy
        self._render = render_tool
        self._wire_id = wire_id
        self._native_session = native_session
        self._projector = Projector()
        self._sent_items: dict[str, TimelineItem] = {}
        self._registered: set[str] = set()
        self._non_human: set[str] = set()
        self._open: dict[str, ProjectedItem] = {}

    def knows(self, key: str) -> bool:
        return key in self._registered

    def register(self, key: str, items: Sequence[TimelineItem]) -> None:
        refs = tuple(f"{key}:{index}" for index in range(len(items)))
        self._sent_items.update(zip(refs, items, strict=True))
        self._projector.register(
            SentInput(
                key=key,
                wire_id=self._wire_id(key),
                text="",
                parts=tuple(
                    InboundPart(ref=ref, text=item.payload)
                    for ref, item in zip(refs, items, strict=True)
                ),
            )
        )
        self._registered.add(key)

    def feed(self, entries: Iterable[AnyEntry], *, tail: bool, release_held: bool) -> Projected:
        projection = self._projector.feed(entries, release_held=release_held)
        for observed in projection.turns_observed:
            if observed.origin.value == "input":
                self._non_human.discard(observed.turn)
            else:
                self._non_human.add(observed.turn)
        unanswered: frozenset[str] = (
            frozenset(self._projector.unanswered_calls()) if tail else frozenset[str]()
        )
        every = projection.drafts
        drafts = sorted(
            (draft for draft in every if self._native_session or draft.source != UNMATCHED),
            key=lambda draft: (draft.order.seq, draft.order.sub, draft.slot),
        )
        made: list[ProjectedItem] = []
        counts: dict[int, int] = {}
        for draft in drafts:
            index = counts.get(draft.order.seq, 0)
            counts[draft.order.seq] = index + 1
            made.append(self._project(draft, index, unanswered))
        out = [*made, *self._settle_open(made, unanswered)]
        return Projected(
            items=tuple(out),
            pending=tuple(self._open.values()),
            turns_closed=len(projection.turns_closed),
            opened_turns=frozenset(observed.turn for observed in projection.turns_observed),
            turn_start=_turn_start(every),
            closed_turn_ids=tuple(closed.turn for closed in projection.turns_closed),
            closed_turn_offsets=_closed_turn_offsets(projection.turns_closed),
            input_turns=tuple(
                (item.turn, item.input_key)
                for item in projection.deliveries
                if item.turn is not None
                and not item.joined_running_turn
                and item.basis == "wire_id"
            ),
            active_turn=projection.active_turn,
        )

    # meiva:note
    # The calls shown as running that the projection now says are done: the same items, without the flag. A call
    # that is still open is remembered so the read that finds its result can settle it.
    def _settle_open(
        self, made: Sequence[ProjectedItem], unanswered: frozenset[str]
    ) -> list[ProjectedItem]:
        settled: list[ProjectedItem] = []
        for call_id, held in list(self._open.items()):
            if call_id not in unanswered:
                del self._open[call_id]
                if all(item.key != held.key for item in made):
                    settled.append(_settled(held))
        for item in made:
            if item.is_call and item.call_id is not None and item.call_id in unanswered:
                self._open[item.call_id] = item
        return settled

    def _native_session_update(self, draft: TimelineDraft, update: dict[str, object]) -> None:
        if not self._native_session or not draft.kind.is_top_level:
            return
        is_private_assistant = draft.kind is DraftKind.ASSISTANT_MESSAGE and draft.part_ref is None
        if draft.source == UNMATCHED or is_private_assistant:
            update["source"] = "native"
        if is_private_assistant:
            update["reply_mode"] = None
            update["explicit_visibility"] = None

    def _project(
        self, draft: TimelineDraft, index: int, unanswered: frozenset[str]
    ) -> ProjectedItem:
        item = item_of(
            draft,
            self._sent_items,
            non_human=draft.turn in self._non_human if draft.turn else False,
            policy=self._policy,
            render_tool=self._render,
        )
        is_call = draft.kind is DraftKind.TOOL_CALL
        update: dict[str, object] = {"item_id": f"h{draft.order.seq}.{index}"}
        self._native_session_update(draft, update)
        if item.created_at:
            update["created_at"] = _normalized(item.created_at)
        if is_call and draft.tool_use_id in unanswered:
            update["activity_pending"] = True
        return ProjectedItem(
            key=draft.key,
            offset=draft.order.seq,
            item=item.model_copy(update=update),
            turn=draft.turn,
            call_id=draft.tool_use_id,
            is_call=is_call,
            block=draft.block,
            text=draft.payload if draft.kind in _STREAMED_KINDS else "",
            at=_normalized(draft.at) if draft.at else (item.created_at or None),
        )


def _settled(held: ProjectedItem) -> ProjectedItem:
    return ProjectedItem(
        key=held.key,
        offset=held.offset,
        item=held.item.model_copy(update={"activity_pending": None}),
        turn=held.turn,
        call_id=held.call_id,
        is_call=True,
        at=held.at,
    )


def _normalized(stamp: str) -> str:
    try:
        return datetime.fromisoformat(stamp).isoformat()
    except ValueError:
        return stamp


def _closed_turn_offsets(closed: Sequence[TurnClosed]) -> tuple[int, ...]:
    return tuple(item.offset for item in closed if item.offset is not None)


def _turn_start(drafts: Sequence[TimelineDraft]) -> int | None:
    if not drafts:
        return None
    last = max(drafts, key=lambda draft: draft.order)
    return min(draft.order.seq for draft in drafts if draft.turn == last.turn)


def with_record_identity(
    item: TimelineItem,
    *,
    agent_id: int,
    harness: str,
    session: str,
    offset: int,
    entry_key: str,
) -> TimelineItem:
    if item.kind == "system_note":
        return item
    return item.model_copy(
        update={
            "source_message_id": record_identity(
                agent_id, harness, session, offset, item.inbound_id or entry_key
            )
        }
    )
