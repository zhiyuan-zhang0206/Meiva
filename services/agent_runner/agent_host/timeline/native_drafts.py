from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from pydantic import ValidationError

from base.agents.history.timeline_item import TimelineItem
from base.agents.runtime_events.live_drafts import RuntimeDraftSnapshot, clear_live_drafts
from base.agents.runtime_events.timing import ObservationLedger
from base.api_contracts.runtime_event import TimelineDraftKind
from base.clock import Clock
from base.events.live.bus import EventBus
from base.events.live.projection import (
    EVENT_ADAPTER,
    Cancelled,
    ChatDelta,
    ChatStart,
    CodeDelta,
    CodeStart,
    Error,
    ExecOutput,
    ExecOutputChunk,
    ExecStart,
    LLMDone,
    ReasoningDelta,
    ReasoningStart,
    TimelineSnapshot,
)
from base.native_process.runtime_incarnation import RuntimeWriteLease
from base.native_process.turn_identity import HostedTurnResources
from services.agent_runner.agent_host.runtime_timeline import (
    TimelineScope,
    native_block_id,
    timeline_id,
)
from services.agent_runner.agent_host.timeline.live_tracker import LiveBlockTracker
from services.agent_runner.agent_host.timeline.live_tracker import now_utc as _now_utc

_NATIVE_START_KINDS: dict[type, TimelineDraftKind] = {
    ReasoningStart: "reasoning",
    CodeStart: "tool_call",
    ExecStart: "tool_result",
}
_NATIVE_DELTA_KINDS: dict[type, TimelineDraftKind] = {
    ChatDelta: "reply",
    ReasoningDelta: "reasoning",
    CodeDelta: "tool_call",
}


class NativeDrafts:
    def __init__(
        self,
        scope: TimelineScope,
        lease: RuntimeWriteLease,
        resources: HostedTurnResources,
        *,
        agent_id: int | None = None,
        bus: EventBus | None = None,
        clock: Clock,
        observations: ObservationLedger | None = None,
    ) -> None:
        self._scope = scope
        self._lease = lease
        self._resources = resources
        self._agent_id = agent_id
        self._bus = bus
        self._clock = clock
        self._observations = observations
        self._previous_tracker: LiveBlockTracker | None = None
        self._turn: int | None = None
        self._context_version = 0
        self._tracker: LiveBlockTracker | None = None
        self._snapshot_dirty = False
        self._snapshot_force = False

    def __call__(self, payload: str, enqueue: Callable[[str], None]) -> None:
        current = self._resources.native_turn
        if current is None:
            return
        try:
            event = EVENT_ADAPTER.validate_json(payload)
        except ValidationError:
            return
        now = _now_utc(self._clock)
        if self._turn != current.turn or self._tracker is None:
            if self._tracker is not None:
                _ = self._tracker.close_all(now=now, enqueue=enqueue)
                self._previous_tracker = self._tracker
            self._turn = current.turn
            turn_uuid = timeline_id(str(self._lease.id), str(current.turn))
            self._agent_id = event.agent_id
            self._tracker = LiveBlockTracker(
                agent_id=event.agent_id,
                epoch=self._scope.epoch,
                context_id=str(self._scope.context_id),
                turn_id=str(turn_uuid),
                turn_started_at=current.started_at if current.started_at is not None else now,
                observations=self._observations,
            )
            self._snapshot_dirty = False
            self._snapshot_force = False
        self._context_version = current.context_version
        self._dispatch(event, self._tracker, now, enqueue)

    def snapshot(self) -> RuntimeDraftSnapshot | None:
        return None if self._tracker is None else self._tracker.snapshot()

    async def flush_snapshot(self, *, force: bool = False) -> None:
        if self._previous_tracker is not None:
            await self._previous_tracker.stop_snapshots()
            self._previous_tracker = None
        tracker = self._tracker
        if self._bus is None or tracker is None or (not self._snapshot_dirty and not force):
            return
        should_force = force or self._snapshot_force
        self._snapshot_dirty = False
        self._snapshot_force = False
        await tracker.sync_snapshot(self._bus, force=should_force, clock=self._clock)

    def close_open_blocks(self, enqueue: Callable[[str], None]) -> bool:
        tracker = self._tracker
        if tracker is None:
            return False
        changed = tracker.close_all(now=_now_utc(self._clock), enqueue=enqueue)
        if changed:
            self._mark_dirty(force=True)
        return changed

    async def finish(self) -> None:
        if self._previous_tracker is not None:
            await self._previous_tracker.stop_snapshots()
        if self._tracker is not None:
            await self._tracker.stop_snapshots()
        if self._bus is not None and self._agent_id is not None:
            _ = await clear_live_drafts(self._bus, self._agent_id)
        self._turn = None
        self._tracker = None
        self._previous_tracker = None
        self._snapshot_dirty = False
        self._snapshot_force = False

    def _block_id(self, tracker: LiveBlockTracker, item_id: str) -> str:
        return str(native_block_id(tracker.turn_id, self._context_version, item_id))

    def _mark_dirty(self, *, force: bool = False) -> None:
        self._snapshot_dirty = True
        if force:
            self._snapshot_force = True

    def _start_block(
        self,
        tracker: LiveBlockTracker,
        block_id: str,
        kind: TimelineDraftKind,
        *,
        now: datetime,
        enqueue: Callable[[str], None],
        call_key: str | None = None,
    ) -> None:
        _ = tracker.close_open("reasoning", "tool_call", "reply", now=now, enqueue=enqueue)
        if not tracker.has_block(block_id, kind):
            tracker.activate_streaming(block_id, kind, now=now, enqueue=enqueue)
            _ = tracker.emit(
                block_id, kind, "", replace=False, now=now, enqueue=enqueue, call_key=call_key
            )
            self._mark_dirty(force=True)

    def _claim_inputs(
        self,
        event: TimelineSnapshot,
        tracker: LiveBlockTracker,
        now: datetime,
        enqueue: Callable[[str], None],
    ) -> None:
        for raw in event.items:
            if raw.get("kind") != "inbound_chat":
                continue
            item = TimelineItem.model_validate(raw)
            block_id = self._block_id(tracker, item.item_id)
            if tracker.has_block(block_id, "input"):
                continue
            _ = tracker.close_open("reasoning", "tool_call", "reply", now=now, enqueue=enqueue)
            _ = tracker.emit(
                block_id,
                "input",
                item.payload,
                replace=True,
                done=True,
                now=now,
                enqueue=enqueue,
                source=item.source,
                inbound_id=item.inbound_id,
            )
            self._mark_dirty(force=True)

    def _dispatch(
        self,
        event: object,
        tracker: LiveBlockTracker,
        now: datetime,
        enqueue: Callable[[str], None],
    ) -> None:
        if isinstance(event, TimelineSnapshot) and event.claimed_inputs:
            self._claim_inputs(event, tracker, now, enqueue)
        elif isinstance(event, ChatStart):
            if tracker.close_open("reasoning", "tool_call", "reply", now=now, enqueue=enqueue):
                self._mark_dirty(force=True)
            _ = tracker.register_pending(self._block_id(tracker, event.item_id), "reply", now=now)
        elif isinstance(event, (ReasoningStart, CodeStart, ExecStart)):
            kind = _NATIVE_START_KINDS[type(event)]
            call_key = self._exec_call_key(event, tracker) if isinstance(event, ExecStart) else None
            self._start_block(
                tracker,
                self._block_id(tracker, event.item_id),
                kind,
                now=now,
                enqueue=enqueue,
                call_key=call_key,
            )
        elif isinstance(event, (ChatDelta, ReasoningDelta, CodeDelta)):
            kind = _NATIVE_DELTA_KINDS[type(event)]
            block_id = self._block_id(tracker, event.item_id)
            if tracker.has_block(block_id, kind):
                tracker.activate_streaming(block_id, kind, now=now, enqueue=enqueue)
                _ = tracker.emit(
                    block_id, kind, event.content, replace=False, now=now, enqueue=enqueue
                )
                self._mark_dirty()
        elif isinstance(event, ExecOutputChunk):
            self._emit_exec_chunk(event, tracker, now, enqueue)
        elif isinstance(event, ExecOutput):
            block_id = self._block_id(tracker, event.item_id)
            _ = tracker.emit(
                block_id,
                "tool_result",
                event.content,
                replace=True,
                done=True,
                now=now,
                enqueue=enqueue,
                call_key=self._exec_call_key(event, tracker),
            )
            self._mark_dirty(force=True)
        elif isinstance(event, (LLMDone, Error, Cancelled)):
            kinds: tuple[TimelineDraftKind, ...] = (
                ("reasoning", "tool_call", "reply")
                if isinstance(event, LLMDone)
                else ("reasoning", "tool_call", "reply", "tool_result")
            )
            if tracker.close_open(*kinds, now=now, enqueue=enqueue):
                self._mark_dirty(force=True)

    def _exec_call_key(
        self, event: ExecStart | ExecOutput, tracker: LiveBlockTracker
    ) -> str | None:
        return self._block_id(tracker, event.call_item_id) if event.call_item_id else None

    def _emit_exec_chunk(
        self,
        event: ExecOutputChunk,
        tracker: LiveBlockTracker,
        now: datetime,
        enqueue: Callable[[str], None],
    ) -> None:
        block_id = self._block_id(tracker, event.item_id)
        if event.keepalive:
            if not tracker.has_block(block_id, "tool_result"):
                _ = tracker.close_open("reasoning", "tool_call", "reply", now=now, enqueue=enqueue)
                tracker.activate_streaming(block_id, "tool_result", now=now, enqueue=enqueue)
                _ = tracker.emit(
                    block_id, "tool_result", "", replace=False, now=now, enqueue=enqueue
                )
                self._mark_dirty(force=True)
            return
        if tracker.has_block(block_id, "tool_result"):
            _ = tracker.emit(
                block_id, "tool_result", event.content, replace=False, now=now, enqueue=enqueue
            )
            self._mark_dirty()
