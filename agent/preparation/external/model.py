from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from json import dumps
from typing import Literal

from base.api_contracts.preparation import (
    HookCallIntent,
    HookCallPlan,
    HookDelta,
    HookPayload,
    HookState,
)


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
class CallReceipt:
    intent: HookCallIntent
    phase: Literal["result", "fallback", "skipped"]
    result_digest: str | None
    usage_unknown: bool


@dataclass(frozen=True)
class HookReceipt:
    plugin: str
    hook: str
    schema_version: int
    base_version: int
    calls: tuple[CallReceipt, ...]


@dataclass(frozen=True)
class Attempt:
    compact_version: int
    planned: tuple[PlannedHook, ...] = ()
    deltas: tuple[HookDelta, ...] | None = None
    note: str | None = None
    confirmed: bool = False
    receipts: tuple[HookReceipt, ...] = ()
    note_digest: str | None = None

    def confirm(self) -> Attempt:
        receipts: list[HookReceipt] = []
        for planned in self.planned:
            calls: list[CallReceipt] = []
            for call in planned.calls:
                if call.phase in ("pending", "dispatching"):
                    raise ValueError("cannot confirm External preparation with an open call")
                result = call.result
                result_digest = (
                    sha256(
                        dumps(result, sort_keys=True, separators=(",", ":")).encode()
                    ).hexdigest()
                    if result is not None
                    else None
                )
                calls.append(
                    CallReceipt(call.plan.intent, call.phase, result_digest, call.usage_unknown)
                )
            base = planned.base
            receipts.append(
                HookReceipt(base.plugin, base.hook, base.schema_version, base.version, tuple(calls))
            )
        return Attempt(
            self.compact_version,
            confirmed=True,
            receipts=tuple(receipts),
            note_digest=sha256(self.note.encode()).hexdigest() if self.note is not None else None,
        )


@dataclass(frozen=True)
class UnresolvedInput:
    row_id: int
    attempt_id: str
    claimed_at: datetime | None


type ActivationSource = Literal[
    "birth", "first_provider_epoch", "prior_epoch", "checkpoint", "empty_history"
]
type DiscardedCheckpointChannels = dict[str, int | tuple[str, ...]]


@dataclass(frozen=True)
class Activation:
    source_kind: ActivationSource
    source_id: str
    unresolved_attempts: tuple[UnresolvedInput, ...] = ()
    source_digest: str | None = None
    discarded_channels: DiscardedCheckpointChannels = field(default_factory=dict)


@dataclass(frozen=True)
class State:
    compact_version: int = 0
    hooks: tuple[HookState, ...] = ()
    imported_from: str | None = None
    has_assistant_reply: bool = False
    activation: Activation | None = None
