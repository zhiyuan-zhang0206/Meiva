from dataclasses import dataclass
from typing import Literal

from base.api_contracts.preparation import HookCallPlan, HookDelta, HookPayload, HookState


@dataclass(frozen=True)
class TurnFacts:
    newest_text: tuple[str, ...]
    recallable: bool
    compacted: bool
    direct_skill_inbound: bool = False
    peer_message: str | None = None
    has_assistant_reply: bool = False


@dataclass(frozen=True)
class Call:
    plan: HookCallPlan
    phase: Literal["pending", "dispatching", "result", "fallback", "skipped"] = "pending"
    result: HookPayload | None = None
    usage_unknown: bool = False

    @property
    def operation(self) -> str:
        intent = self.plan.intent
        return intent.key.phase


@dataclass(frozen=True)
class PlannedHook:
    base: HookState
    facts: HookPayload
    calls: tuple[Call, ...]


@dataclass(frozen=True)
class Attempt:
    compact_version: int
    planned: tuple[PlannedHook, ...]
    deltas: tuple[HookDelta, ...] | None = None
    note: str | None = None
    confirmed: bool = False


@dataclass(frozen=True)
class State:
    compact_version: int = 0
    hooks: tuple[HookState, ...] = ()
    imported_from: str | None = None
