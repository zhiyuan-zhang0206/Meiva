"""A bounded cache of replies, work and input timestamps replayed for settled turns."""

from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from uuid import UUID

from base.agents.history.timeline_item import TimelineItem
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
)

type OwnerWorkOutput = tuple[str | None, tuple[TimelineItem, ...]]
type ReplayKey = tuple[UUID, int, int, str, HostTurnResult]


@dataclass(frozen=True, slots=True)
class Replay:
    work: OwnerWorkOutput | None = None
    reply: str | None = None
    timestamp: tuple[str | None] | None = None


class SettledReplayCache:
    def __init__(self) -> None:
        self._entries: OrderedDict[ReplayKey, Replay] = OrderedDict()
        self._lock = Lock()

    def get(self, key: ReplayKey | None) -> Replay:
        with self._lock:
            if key is not None and key in self._entries:
                self._entries.move_to_end(key)
                return self._entries[key]
            return Replay()

    def put(self, key: ReplayKey | None, value: Replay) -> None:
        if key is None:
            return
        with self._lock:
            prior = self._entries.get(key, Replay())
            self._entries[key] = Replay(
                value.work if value.work is not None else prior.work,
                value.reply if value.reply is not None else prior.reply,
                value.timestamp if value.timestamp is not None else prior.timestamp,
            )
            self._entries.move_to_end(key)
            if len(self._entries) > 512:
                _ = self._entries.popitem(last=False)


def replay_key(agent: UUID, turn: HostTurnRecord) -> ReplayKey | None:
    if turn.status is HostTurnStatus.COMPLETED and turn.result is not None:
        return agent, turn.generation, turn.inbox_id, turn.inbox_operation_id, turn.result
    return None
