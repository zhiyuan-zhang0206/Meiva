from collections.abc import Callable

from pydantic import ValidationError

from base.events.live.projection import EVENT_ADAPTER, ChatDelta, ChatStart, TimelineDraft
from base.native_process.runtime_incarnation import RuntimeWriteLease
from base.native_process.turn_identity import HostedTurnResources
from services.agent_runner.agent_host.runtime_timeline import TimelineScope, timeline_id

_MAX_DRAFT_BLOCKS = 128


class NativeDrafts:
    def __init__(
        self, scope: TimelineScope, lease: RuntimeWriteLease, resources: HostedTurnResources
    ) -> None:
        self._scope = scope
        self._lease = lease
        self._resources = resources
        self._turn: int | None = None
        self._deltas: dict[str, int] = {}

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
        if not isinstance(event, (ChatStart, ChatDelta)):
            return
        if isinstance(event, ChatStart):
            if len(self._deltas) < _MAX_DRAFT_BLOCKS:
                self._deltas.setdefault(event.item_id, 0)
            return
        sequence = self._deltas.get(event.item_id)
        if sequence is None:
            return
        turn = timeline_id(str(self._lease.id), str(current.turn))
        for start in range(0, len(event.content), 16384):
            sequence += 1
            signal = TimelineDraft(
                agent_id=event.agent_id,
                epoch=self._scope.epoch,
                context_id=str(self._scope.context_id),
                turn_id=str(turn),
                block_id=str(timeline_id(str(turn), event.item_id)),
                delta_seq=str(sequence),
                op="append",
                text=event.content[start : start + 16384],
            )
            enqueue(signal.model_dump_json())
        self._deltas[event.item_id] = sequence
