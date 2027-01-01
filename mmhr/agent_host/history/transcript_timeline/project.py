from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from base.api_contracts.harness.values import TimelineItem
from base.lm.harness.session.transcript.drafts import (
    DraftKind,
    InboundPart,
    SentInput,
    TimelineDraft,
)
from base.lm.harness.session.transcript.entries import AnyEntry
from base.lm.harness.session.transcript.projection import Projector
from mmhr.agent_host.history.transcript_timeline.items import ReplyPolicy, item_of

# meiva:note
# The timeline of one harness record as a function of its entries: what a record shows is computed from the
# record each time it is asked for and nothing about it is stored. The entries carry their row's byte offset
# as `order.seq` (the parser's `line`), and an item is named `h<offset>.<n>`, `n` counting the items one row
# yields: the file only grows, so the name is the same whichever way the row was reached and is ordered like the
# file. The one thing the entries cannot say is who a person's message came from: the inputs the host sent are given
# to `register` (their key and the timeline item of each inbox row they carried), and a row of the record whose id is
# one of theirs shows those items, one per message. Unmatched inputs are hidden: they can include host context or
# recovery notes.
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


@dataclass(frozen=True, slots=True)
class Projected:
    items: tuple[ProjectedItem, ...]
    input_turns: tuple[tuple[str, str], ...] = ()
    input_offsets: tuple[tuple[int, str], ...] = ()


class RecordProjector:
    def __init__(
        self,
        *,
        policy: ReplyPolicy,
        render_tool: Callable[[str, Mapping[str, object]], str],
        wire_id: Callable[[str], str],
    ) -> None:
        self._policy = policy
        self._render = render_tool
        self._wire_id = wire_id
        self._projector = Projector()
        self._sent_items: dict[str, TimelineItem] = {}
        self._non_human: set[str] = set()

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

    def feed(self, entries: Sequence[AnyEntry]) -> Projected:
        projection = self._projector.feed(entries, release_held=True)
        for observed in projection.turns_observed:
            if observed.origin.value == "input":
                self._non_human.discard(observed.turn)
            else:
                self._non_human.add(observed.turn)
        drafts = sorted(
            (draft for draft in projection.drafts if draft.source != UNMATCHED),
            key=lambda draft: (draft.order.seq, draft.order.sub, draft.slot),
        )
        made: list[ProjectedItem] = []
        counts: dict[int, int] = {}
        for draft in drafts:
            index = counts.get(draft.order.seq, 0)
            counts[draft.order.seq] = index + 1
            made.append(self._project(draft, index))
        offsets = {entry.key: entry.order.seq for entry in entries}
        return Projected(
            items=tuple(made),
            input_turns=tuple(
                (item.turn, item.input_key)
                for item in projection.deliveries
                if item.turn is not None
                and not item.joined_running_turn
                and item.basis == "wire_id"
            ),
            input_offsets=tuple(
                (offsets[item.entry_key], item.input_key)
                for item in projection.deliveries
                if item.basis == "wire_id"
            ),
        )

    def _project(self, draft: TimelineDraft, index: int) -> ProjectedItem:
        item = item_of(
            draft,
            self._sent_items,
            non_human=draft.turn in self._non_human if draft.turn else False,
            policy=self._policy,
            render_tool=self._render,
        )
        is_call = draft.kind is DraftKind.TOOL_CALL
        update: dict[str, object] = {"item_id": f"h{draft.order.seq}.{index}"}
        if item.created_at:
            update["created_at"] = _normalized(item.created_at)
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


def _normalized(stamp: str) -> str:
    try:
        return datetime.fromisoformat(stamp).isoformat()
    except ValueError:
        return stamp
