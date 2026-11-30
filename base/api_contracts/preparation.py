# meiva:link base/packages/plugins/docs/runtime-contributions.md

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from pydantic import JsonValue, TypeAdapter

type HookPayload = dict[str, JsonValue]
type HookInputValue = (
    str | int | float | bool | Mapping[str, HookInputValue] | tuple[HookInputValue, ...] | None
)
_PAYLOAD_ADAPTER = TypeAdapter[HookPayload](HookPayload)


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

    plan: Callable[[HookAttempt, HookState, int, HookPayload], tuple[HookCallPlan, ...]] | None = (
        None
    )
    settle: Callable[[HookState, int, tuple[HookCallPlan, ...], HookPayload], HookUpdate] | None = (
        None
    )

    apply_effect: Callable[[Path, str], None] | None = None

    def __post_init__(self) -> None:
        if not self.name or self.schema_version < 1:
            raise ValueError("preparation hooks require a name and a positive schema version")


@dataclass(frozen=True, slots=True)
class HookSettlement:
    attempt_id: str
    update: HookUpdate


@dataclass(frozen=True, slots=True)
class HookState:
    plugin: str
    hook: str
    schema_version: int
    version: int
    payload: HookPayload
    settled: HookSettlement | None = None


@dataclass(frozen=True, slots=True)
class HookDelta:
    attempt_id: str
    base: HookState
    update: HookUpdate


def _canonical_json(value: JsonValue) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(canonical_json: str) -> str:
    return hashlib.sha256(canonical_json.encode()).hexdigest()


def _freeze(value: JsonValue) -> HookInputValue:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


@dataclass(frozen=True, slots=True)
class HookAttempt:
    agent_id: int
    epoch: int
    attempt_id: str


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
            _canonical_json(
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
        )


@dataclass(frozen=True, slots=True)
class HookCallIntent:
    key: HookCallKey
    schema_version: int
    base_version: int
    input_digest: str

    @classmethod
    def of(cls, key: HookCallKey, state: HookState, inputs: HookPayload) -> HookCallIntent:
        if (key.plugin, key.hook) != (state.plugin, state.hook):
            raise ValueError("hook intent and state belong to different hooks")
        return cls(key, state.schema_version, state.version, _digest(_canonical_json(inputs)))


@dataclass(frozen=True, slots=True)
class HookCallPlan:
    intent: HookCallIntent
    inputs_json: str
    fallback: Literal["skip_recall", "allow_skill_ranking"]

    def __post_init__(self) -> None:
        if _digest(self.inputs_json) != self.intent.input_digest:
            raise ValueError("hook call inputs do not match the intent digest")

    @property
    def inputs(self) -> Mapping[str, HookInputValue]:
        payload = _PAYLOAD_ADAPTER.validate_json(self.inputs_json)
        return MappingProxyType({key: _freeze(value) for key, value in payload.items()})

    def require_state(self, state: HookState, *, phase: str) -> None:
        intent = self.intent
        key = intent.key
        if (key.plugin, key.hook, key.phase) != (state.plugin, state.hook, phase) or (
            intent.schema_version,
            intent.base_version,
        ) != (state.schema_version, state.version):
            raise ValueError("hook call plan belongs to a different state or phase")

    @classmethod
    def of(
        cls,
        attempt: HookAttempt,
        state: HookState,
        *,
        phase: str,
        batch_id: str,
        inputs: HookPayload,
        fallback: Literal["skip_recall", "allow_skill_ranking"],
    ) -> HookCallPlan:
        key = HookCallKey(
            attempt.agent_id,
            attempt.epoch,
            attempt.attempt_id,
            state.plugin,
            state.hook,
            phase,
            batch_id,
        )
        return cls(HookCallIntent.of(key, state, inputs), _canonical_json(inputs), fallback)


@dataclass(frozen=True, slots=True)
class HookCallReceipt:
    intent: HookCallIntent
    outcome: Literal["result", "fallback"]
    result_ref: str | None
    usage_ref: str | None
    usage_unknown: bool = False
