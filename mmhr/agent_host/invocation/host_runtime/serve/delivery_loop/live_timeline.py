"""What the user sees of a session while it runs: its steps, streamed replies and read inputs."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import takewhile
from uuid import UUID

from base.api_contracts.conversation.timeline.timeline_v4 import (
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemStatus,
    TimelineItemV4,
)
from base.api_contracts.harness.arp.events import ArpEvent, TurnStarted
from base.api_contracts.harness.values import TimelineItem, work_item_id
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.events import MAX_SEQ
from base.lm.harness.session.transcript.call_order import (
    PlacedOutput,
    call_of_output,
    call_place,
)
from base.log import logger
from mmhr.agent_host.invocation.projected_turn import ProviderTurn
from mmhr.agent_host.invocation.provider.records.work_steps import (
    ProviderWorkSteps,
    appended_text,
)
from mmhr.agent_host.invocation.provider.reply_stream import ProviderReplyDrafts
from mmhr.domain.timeline.mapping import (
    PREVIEW_ITEM_PREFIX,
    normalize_utc_iso,
    timeline_item_write_from_item,
)
from mmhr.domain.timeline.v4_store import timeline_wire_item

from .lane_records import LaneRecords

_PREVIEW_SEQ_START = MAX_SEQ - (1 << 32)


@dataclass(slots=True)
class TurnView:
    """What the timeline shows of a running turn."""

    turn: TurnStarted
    selection: str
    provider_turn: ProviderTurn
    harness: Harness
    steps: ProviderWorkSteps
    drafts: ProviderReplyDrafts
    items: dict[str, TimelineItem] = field(default_factory=dict)
    previews: dict[str, TimelineItemV4] = field(default_factory=dict)
    revision: int = 0
    finished: bool = False

    def preview_id(self, item_id: str) -> str:
        return f"{PREVIEW_ITEM_PREFIX}{self.selection}:{item_id}"


@contextmanager
def _only_shown(agent: UUID) -> Generator[None]:
    """The session goes on without what fails in here. The record shows the turn when it ends."""
    try:
        yield
    except Exception:
        logger.opt(exception=True).error("Could not show the running turn of agent {}", agent)


# meiva:note
# The timeline is downstream of the session: nothing here raises, and nothing here returns what a
# lane could decide by.
@dataclass(frozen=True, slots=True)
class LiveTimeline:
    records: LaneRecords
    now: Callable[[], datetime]
    publish_item: Callable[[UUID, TimelineItemV4], None] | None
    publish_delta: Callable[[UUID, str, str, str], None] | None
    timeline_changed: Callable[[UUID], None] | None
    enrich_item: Callable[[UUID, TimelineItemV4], TimelineItemV4] | None = None

    def changed(self, agent: UUID) -> None:
        if self.timeline_changed is not None:
            with _only_shown(agent):
                self.timeline_changed(agent)

    async def _publish_enriched(self, agent: UUID, item: TimelineItemV4) -> None:
        if (
            self.enrich_item is not None
            and item.kind is TimelineItemKind.ASSISTANT_MESSAGE
            and "![" in item.payload
        ):
            item = await asyncio.to_thread(self.enrich_item, agent, item)
        self._publish(agent, item)

    def begin(
        self,
        agent: UUID,
        turn: TurnStarted,
        selection: str,
        provider_turn: ProviderTurn,
        harness: Harness,
    ) -> TurnView:
        async def publish(item: TimelineItem) -> None:
            await self._publish_step(agent, view, item)

        async def draft(block: str, text: str) -> None:
            await self._publish_draft(agent, view, work_item_id("assistant_message", block), text)

        view = TurnView(
            turn,
            selection,
            provider_turn,
            harness,
            ProviderWorkSteps(publish, clock=self.now),
            ProviderReplyDrafts(harness, draft),
        )
        return view

    async def observe(
        self, agent: UUID, view: TurnView, event: ArpEvent, keys: Collection[str]
    ) -> None:
        if view.finished or self.publish_item is None:
            return
        with _only_shown(agent):
            await view.drafts.observe(event, view.turn.turn_id, admitted=True)
            await view.steps.observe(
                event,
                (view.turn.turn_id, view.turn.generation),
                admitted=True,
                input_keys=keys,
                reply_proven=view.drafts.proves_reply(event),
            )

    def place_inputs(self, agent: UUID, view: TurnView, inbox_ids: Collection[int]) -> None:
        """Reserve live positions for the inbox rows entering this turn."""
        if self.publish_item is None:
            return
        with _only_shown(agent):
            for inbox_id in inbox_ids:
                item_id = f"inbox:{inbox_id}"
                if item_id not in view.previews:
                    reference = TimelineItem(
                        item_id=item_id, kind="user_message", payload="", inbound_id=inbox_id
                    )
                    self._publish(agent, self._preview(view, reference))

    async def finish(self, agent: UUID, view: TurnView) -> None:
        """Discard the turn's overlay before its record is shown."""
        if view.finished:
            return
        view.finished = True
        last = next(iter(view.previews.values()), None)
        view.previews.clear()
        view.items.clear()
        if last is not None:
            with _only_shown(agent):
                self._publish(
                    agent,
                    last.model_copy(
                        update={
                            "status": TimelineItemStatus.INTERRUPTED,
                            "payload": "",
                            "body_state": TimelineBodyState.UNAVAILABLE,
                        }
                    ),
                )

    async def close_left_open(self, agent: UUID, running_turn: str | None) -> None:
        """Close the steps of a turn that ended, or was killed, before they did.

        Only the running turn has open steps. A record read later can still complete them."""
        with _only_shown(agent):
            for item in await self.records.close_steps(agent, running_turn):
                await self._publish_enriched(agent, item)

    def _publish(self, agent: UUID, item: TimelineItemV4) -> None:
        if self.publish_item is None:
            self.changed(agent)
        else:
            self.publish_item(agent, item)

    async def _publish_draft(self, agent: UUID, view: TurnView, item_id: str, text: str) -> None:
        if not text or self.publish_delta is None:
            return
        opened = view.previews.get(item_id)
        if opened is None:
            at = normalize_utc_iso(self.now())
            opened = self._preview(
                view,
                TimelineItem(
                    item_id=item_id,
                    kind="assistant_message",
                    payload="",
                    activity_pending=True,
                    created_at=at,
                    started_at=at,
                    reply_mode="naive",
                ),
            )
            self._publish(agent, opened)
        if opened.status is TimelineItemStatus.STREAMING:
            self.publish_delta(agent, opened.item_id, opened.rev, text)

    def _preview(self, view: TurnView, item: TimelineItem) -> TimelineItemV4:
        before = view.previews.get(item.item_id)
        status = (
            TimelineItemStatus.STREAMING if item.activity_pending else TimelineItemStatus.COMPLETED
        )
        parent = call_of_output(item.item_id)
        write = timeline_item_write_from_item(
            item,
            item_id=view.preview_id(item.item_id),
            turn_id=view.selection,
            parent_item_id=None if parent is None else view.preview_id(parent),
            status=status,
            harness=view.harness,
            session_id=view.provider_turn.session_id,
            provider_turn_id=view.provider_turn.provider_turn_id,
        )
        if item.inbound_id is not None:
            write = replace(write, inbox_id=item.inbound_id)
        view.revision += 1
        # Preview sequence orders the overlay after history. Neither it nor the block-local
        # revision is a timeline cursor.
        seq = str(_PREVIEW_SEQ_START + len(view.previews)) if before is None else before.seq
        preview = timeline_wire_item(write, seq=seq, rev=str(view.revision))
        view.previews[item.item_id] = preview
        return preview

    def _place_call(self, agent: UUID, view: TurnView, item_id: str) -> TimelineItemV4:
        call = view.previews[item_id]
        ordered = sorted(view.previews.items(), key=lambda entry: int(entry[1].seq), reverse=True)
        outputs = list(
            takewhile(lambda entry: entry[1].kind is TimelineItemKind.TOOL_CALL_OUTPUT, ordered[1:])
        )
        beside = view.steps.calls_beside(item_id)
        place = call_place(
            (
                PlacedOutput(item_id, running=row.status is TimelineItemStatus.STREAMING)
                for item_id, row in outputs
            ),
            beside,
        )
        for output_id, output in outputs:
            if place is None:
                break
            moved = output.model_copy(update={"seq": str(int(output.seq) + 1)})
            view.previews[output_id] = moved
            self._publish(agent, moved)
            if output_id == place:
                call = call.model_copy(update={"seq": output.seq})
                view.previews[item_id] = call
                break
        return call

    async def _publish_step(self, agent: UUID, view: TurnView, item: TimelineItem) -> None:
        previous, view.items[item.item_id] = view.items.get(item.item_id), item
        appended = appended_text(previous, item)
        opened = view.previews.get(item.item_id)
        if appended is not None and opened is not None and self.publish_delta is not None:
            self.publish_delta(agent, opened.item_id, opened.rev, appended)
            return
        preview = self._preview(view, item)
        if opened is None and preview.kind is TimelineItemKind.TOOL_CALL:
            preview = self._place_call(agent, view, item.item_id)
        await self._publish_enriched(agent, preview)
