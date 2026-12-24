"""What the Bridge has read of one Codex thread and not yet handed to the Host.

All of it is in memory. After a restart it is read again from the thread's history, starting at
the turn that the Host names.
"""

from dataclasses import dataclass, field

from base.api_contracts.external_bridge.wire import BridgeItemRef, BridgePayload, BridgeProjection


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
    # The item read last for the first time, which the next new one follows.
    newest: BridgeItemRef | None = None
    # The history cursor of the newest turn read; None until the first read.
    anchor: str | None = None
    # The turn the Host said to read on from when this process started following the thread.
    host_turn: str | None = None
    # The status last reported to the Host.
    status: str = ""

    def turn(self, turn_id: str) -> TurnView:
        return self.turns.setdefault(turn_id, TurnView())
