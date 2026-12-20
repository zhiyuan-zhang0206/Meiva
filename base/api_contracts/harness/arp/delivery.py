"""ARP delivery events."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

from pydantic import with_config

from base.api_contracts.harness.results import InputKey
from base.api_contracts.harness.version import ARP_CONFIG, Nonempty


# meiva:note
# The unified delivery vocabulary: what became of each input the session was handed, and which
# turns the harness ran. Every adapter translates its own protocol frames into exactly these events,
# so a consumer reads one contract. Inputs are identified by the caller's own `key`; a turn is named
# by the session's `turn_id`. Every event carries the process `generation` (1 for the first process a
# session starts, +1 for every respawn) and an adapter drops a frame that a previous generation's
# process emits late, so a consumer never sees a stale process speak.
# Two acknowledgements are different facts: `InputReceived` says the harness process has the input;
# `InputInContext` says it is a message the model can see, attributed to a turn. A turn ending is not a
# settlement: an input is settled only by `InputInContext`, `InputRejected` or `InputLost`.
# meiva:link meiva_meta_harness/harness/docs/delivery.md
class AckSignal(StrEnum):
    STRONG = "strong"
    WEAK = "weak"


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class InputReceived:
    key: InputKey
    signal: AckSignal
    generation: int
    type: Literal["input_received"] = field(default="input_received", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class InputInContext:
    key: InputKey
    turn_id: Nonempty
    generation: int
    type: Literal["input_in_context"] = field(default="input_in_context", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class InputRejected:
    key: InputKey
    reason: str
    generation: int
    type: Literal["input_rejected"] = field(default="input_rejected", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class InputLost:
    key: InputKey
    generation: int
    type: Literal["input_lost"] = field(default="input_lost", kw_only=True)


# meiva:note
# INPUT: the turn began because of inputs this session delivered, `keys` names them. HARNESS: the
# harness began it on its own (a revived queued message, a background-task wake-up, a timer).
class TurnOrigin(StrEnum):
    INPUT = "input"
    HARNESS = "harness"


# meiva:note
# Why the harness began a turn nobody here asked for. The CLI's own background tasks, timers and
# queued-message revival are first-class behaviour, so each such turn is observed in full and named
# by its cause, never dropped or folded into a neighbouring turn. UNKNOWN is for a turn the
# adapter can see but cannot explain.
# meiva:link meiva_meta_harness/harness/docs/delivery.md
class HarnessCause(StrEnum):
    QUEUED_INPUT_REVIVED = "queued_input_revived"
    BACKGROUND_TASK = "background_task"
    SCHEDULED_WAKE = "scheduled_wake"
    UNKNOWN = "unknown"


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class TurnStarted:
    turn_id: Nonempty
    origin: TurnOrigin
    keys: tuple[str, ...]
    generation: int
    cause: HarnessCause | None = None
    detail: str | None = None
    record_start: int | None = None
    record_reply: int | None = None
    provider_turn_id: str | None = None
    type: Literal["turn_started"] = field(default="turn_started", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class InterruptConfirmed:
    turn_id: Nonempty
    generation: int
    type: Literal["interrupt_confirmed"] = field(default="interrupt_confirmed", kw_only=True)
