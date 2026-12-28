"""What the user sees of a session while it runs: its steps, streamed replies and read inputs."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind, TimelineItemV4
from base.api_contracts.harness.arp.events import ArpEvent, TurnStarted
from base.api_contracts.harness.values import TimelineItem, work_item_id
from base.log import logger
from meiva_meta_harness.agent_host.invocation.projected_turn import ProviderTurn
from meiva_meta_harness.agent_host.invocation.provider.records.work_steps import (
    ProviderWorkSteps,
    appended_text,
)
from meiva_meta_harness.agent_host.invocation.provider.reply_stream import ProviderReplyDrafts

from .lane_records import LaneRecords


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
    # The `rev` of each row that text is appended to, or None for one that nobody can watch: the
    # timeline refused it, or it is final. Its whole text is saved when it is complete.
    stream_revs: dict[str, str | None] = field(default_factory=dict)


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
        with _only_shown(agent):
            await view.drafts.observe(event, view.turn.turn_id, admitted=True)
            await view.steps.observe(
                event,
                (view.turn.turn_id, view.turn.generation),
                admitted=True,
                input_keys=keys,
                reply_proven=view.drafts.proves_reply(event),
            )

    async def finish(self, agent: UUID, view: TurnView) -> None:
        """Save the open text of a turn, which lives only in memory, before its record is read."""
        with _only_shown(agent):
            await view.steps.finish()

    async def close_left_open(self, agent: UUID, running_turn: str | None) -> None:
        """Close the steps of a turn that ended, or was killed, before they did.

        Only the running turn has open steps. A record read later can still complete them."""
        with _only_shown(agent):
            for item in await self.records.close_steps(agent, running_turn):
                await self._publish_enriched(agent, item)

    async def mark_delivered(self, agent: UUID, inbox_ids: Sequence[int]) -> None:
        with _only_shown(agent):
            for item in await self.records.mark_delivered(agent, inbox_ids):
                self._publish(agent, item)

    def _publish(self, agent: UUID, item: TimelineItemV4) -> None:
        if self.publish_item is None:
            self.changed(agent)
        else:
            self.publish_item(agent, item)

    async def _publish_draft(self, agent: UUID, view: TurnView, item_id: str, text: str) -> None:
        if not text or self.publish_delta is None or self.publish_item is None:
            return
        if item_id not in view.stream_revs:
            stored = await self.records.open_reply(
                agent,
                item_id,
                turn_id=view.selection,
                provider_turn=view.provider_turn,
                harness=view.harness,
            )
            view.stream_revs[item_id] = None if stored is None else stored.rev
            if stored is not None:
                self.publish_item(agent, stored)
        rev = view.stream_revs[item_id]
        if rev is not None:
            self.publish_delta(agent, item_id, rev, text)

    async def _publish_step(self, agent: UUID, view: TurnView, item: TimelineItem) -> None:
        previous, view.items[item.item_id] = view.items.get(item.item_id), item
        if self.publish_item is None:
            self.changed(agent)
            return
        appended = appended_text(previous, item)
        if appended is not None and item.item_id in view.stream_revs:
            rev = view.stream_revs[item.item_id]
            if rev is not None and self.publish_delta is not None:
                self.publish_delta(agent, item.item_id, rev, appended)
            return
        saved = await self.records.save_step(
            agent,
            item,
            turn_id=view.selection,
            provider_turn=view.provider_turn,
            harness=view.harness,
            beside=view.steps.calls_beside(item.item_id),
        )
        stored = saved[-1] if saved else None
        for moved in saved[:-1]:
            if view.stream_revs.get(moved.item_id) is not None:
                view.stream_revs[moved.item_id] = moved.rev
            await self._publish_enriched(agent, moved)
        if item.activity_pending:
            view.stream_revs[item.item_id] = None if stored is None else stored.rev
        else:
            _ = view.stream_revs.pop(item.item_id, None)
        if stored is not None:
            await self._publish_enriched(agent, stored)
