"""What the Bridge has read of one Codex thread and not yet handed to the Host.

All of it is in memory. After a restart it is read again from the thread's history, starting at
the newest turn the Host already holds.
"""

from dataclasses import dataclass, field

from base.api_contracts.external_bridge.wire import BridgePayload, BridgeProjection


@dataclass(slots=True)
class TurnView:
    started: bool = False
    completed: bool = False
    items: dict[str, BridgeProjection] = field(default_factory=dict)


@dataclass(slots=True)
class CodexReading:
    thread_id: str
    unsent: list[BridgePayload] = field(default_factory=list)
    # The input keys that the thread's history shows: the messages Codex has taken.
    inputs: set[str] = field(default_factory=set)
    turns: dict[str, TurnView] = field(default_factory=dict)
    # The history cursor of the newest turn read; None until the first read.
    anchor: str | None = None
    # The newest turn the Host held when this process started following the thread.
    host_turn: str | None = None
    usage_offset: int = 0
    # The status last reported to the Host.
    status: str = ""

    def turn(self, turn_id: str) -> TurnView:
        return self.turns.setdefault(turn_id, TurnView())
