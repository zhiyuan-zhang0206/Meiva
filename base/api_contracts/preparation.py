# meiva:link base/packages/plugins/docs/runtime-contributions.md

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import JsonValue

type HookPayload = dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class HookUpdate:
    payload: HookPayload | None = None
    note: str | None = None
    effects: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PreparationHook:
    name: str
    schema_version: int
    prepare: Callable[[HookPayload, int, HookPayload], HookUpdate]

    def __post_init__(self) -> None:
        if not self.name or self.schema_version < 1:
            raise ValueError("preparation hooks require a name and a positive schema version")


@dataclass(frozen=True, slots=True)
class HookState:
    plugin: str
    schema_version: int
    version: int
    payload: HookPayload
    settled_attempt_id: str | None = None


@dataclass(frozen=True, slots=True)
class HookDelta:
    attempt_id: str
    base: HookState
    update: HookUpdate


def _digest(value: JsonValue) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


@dataclass(frozen=True, slots=True)
class HookCallKey:
    agent_id: int
    epoch: int
    attempt_id: str
    plugin: str
    hook: str
    phase: str
    batch_id: str

    def provider_key(self) -> str:
        return "prepare-v1:" + _digest(
            [
                self.agent_id,
                self.epoch,
                self.attempt_id,
                self.plugin,
                self.hook,
                self.phase,
                self.batch_id,
            ]
        )


@dataclass(frozen=True, slots=True)
class HookCallIntent:
    key: HookCallKey
    schema_version: int
    base_version: int
    input_digest: str

    @classmethod
    def of(cls, key: HookCallKey, state: HookState, inputs: HookPayload) -> HookCallIntent:
        if key.plugin != state.plugin:
            raise ValueError("hook intent and state belong to different plugins")
        return cls(key, state.schema_version, state.version, _digest(inputs))


@dataclass(frozen=True, slots=True)
class HookCallReceipt:
    intent: HookCallIntent
    outcome: Literal["result", "fallback"]
    result_ref: str | None
    usage_ref: str | None
    usage_unknown: bool = False
