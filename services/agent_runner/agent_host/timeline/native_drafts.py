from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from pydantic import ValidationError

from base.api_contracts.runtime_event import TimelineDraftKind
from base.events.live.projection import (
    EVENT_ADAPTER,
    ChatDelta,
    ChatStart,
    CodeDelta,
    CodeStart,
    ExecOutput,
    ExecOutputChunk,
    ExecStart,
    ReasoningDelta,
    ReasoningStart,
    TimelineDraft,
)
from base.native_process.runtime_incarnation import RuntimeWriteLease
from base.native_process.turn_identity import HostedTurnResources
from services.agent_runner.agent_host.runtime_timeline import TimelineScope, timeline_id

MAX_DRAFT_BLOCKS = 512
CHUNK_SIZE = 16384


def chunk_text(text: str) -> list[str]:
    if not text:
        return [""]
    return [text[start : start + CHUNK_SIZE] for start in range(0, len(text), CHUNK_SIZE)]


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
        self, scope: TimelineScope, lease: RuntimeWriteLease, resources: HostedTurnResources
    ) -> None:
        self._scope = scope
        self._lease = lease
        self._resources = resources
        self._turn: int | None = None
        self._deltas: dict[str, tuple[TimelineDraftKind, int]] = {}

    def __call__(self, payload: str, enqueue: Callable[[str], None]) -> None:
        current = self._resources.native_turn
        if current is None:
            return
        if self._turn != current.turn:
            self._turn = current.turn
            self._deltas.clear()
        try:
            event = EVENT_ADAPTER.validate_json(payload)
        except ValidationError:
            return
        turn = timeline_id(str(self._lease.id), str(current.turn))
        self._dispatch(event, turn, enqueue)

    def _dispatch(self, event: object, turn: UUID, enqueue: Callable[[str], None]) -> None:
        if isinstance(event, ChatStart):
            _ = self._register(event.item_id, "reply")
        elif isinstance(event, (ReasoningStart, CodeStart, ExecStart)):
            self._start_block(
                event.agent_id, turn, event.item_id, _NATIVE_START_KINDS[type(event)], enqueue
            )
        elif isinstance(event, (ChatDelta, ReasoningDelta, CodeDelta)):
            self._emit_text(
                event.agent_id,
                turn,
                event.item_id,
                _NATIVE_DELTA_KINDS[type(event)],
                event.content,
                enqueue,
            )
        elif isinstance(event, ExecOutputChunk):
            self._emit_exec_chunk(event, turn, enqueue)
        elif isinstance(event, ExecOutput):
            self._finish_exec(event.agent_id, turn, event.item_id, event.content, enqueue)

    def _emit_exec_chunk(
        self, event: ExecOutputChunk, turn: UUID, enqueue: Callable[[str], None]
    ) -> None:
        if event.keepalive:
            if event.item_id not in self._deltas:
                self._start_block(event.agent_id, turn, event.item_id, "tool_result", enqueue)
            return
        self._emit_text(event.agent_id, turn, event.item_id, "tool_result", event.content, enqueue)

    def _register(self, item_id: str, kind: TimelineDraftKind) -> bool:
        if item_id in self._deltas:
            return False
        if len(self._deltas) >= MAX_DRAFT_BLOCKS:
            return False
        self._deltas[item_id] = (kind, 0)
        return True

    def _start_block(
        self,
        agent_id: int,
        turn: UUID,
        item_id: str,
        kind: TimelineDraftKind,
        enqueue: Callable[[str], None],
    ) -> None:
        if not self._register(item_id, kind):
            return
        self._deltas[item_id] = (kind, 1)
        signal = TimelineDraft(
            agent_id=agent_id,
            epoch=self._scope.epoch,
            context_id=str(self._scope.context_id),
            turn_id=str(turn),
            block_id=str(timeline_id(str(turn), item_id)),
            kind=kind,
            delta_seq="1",
            op="append",
            text="",
        )
        enqueue(signal.model_dump_json())

    def _emit_text(
        self,
        agent_id: int,
        turn: UUID,
        item_id: str,
        kind: TimelineDraftKind,
        content: str,
        enqueue: Callable[[str], None],
    ) -> None:
        entry = self._deltas.get(item_id)
        if entry is None:
            return
        recorded_kind, sequence = entry
        if recorded_kind != kind:
            return
        for start in range(0, len(content), CHUNK_SIZE):
            sequence += 1
            signal = TimelineDraft(
                agent_id=agent_id,
                epoch=self._scope.epoch,
                context_id=str(self._scope.context_id),
                turn_id=str(turn),
                block_id=str(timeline_id(str(turn), item_id)),
                kind=kind,
                delta_seq=str(sequence),
                op="append",
                text=content[start : start + CHUNK_SIZE],
            )
            enqueue(signal.model_dump_json())
        self._deltas[item_id] = (kind, sequence)

    def _finish_exec(
        self,
        agent_id: int,
        turn: UUID,
        item_id: str,
        content: str,
        enqueue: Callable[[str], None],
    ) -> None:
        entry = self._deltas.get(item_id)
        if entry is None:
            if not self._register(item_id, "tool_result"):
                return
            sequence = 0
        else:
            recorded_kind, sequence = entry
            if recorded_kind != "tool_result":
                return
        chunks = chunk_text(content)
        last_idx = len(chunks) - 1
        for idx, chunk in enumerate(chunks):
            sequence += 1
            signal = TimelineDraft(
                agent_id=agent_id,
                epoch=self._scope.epoch,
                context_id=str(self._scope.context_id),
                turn_id=str(turn),
                block_id=str(timeline_id(str(turn), item_id)),
                kind="tool_result",
                delta_seq=str(sequence),
                op="replace" if idx == 0 else "append",
                text=chunk,
                done=True if idx == last_idx else None,
            )
            enqueue(signal.model_dump_json())
        self._deltas[item_id] = ("tool_result", sequence)
