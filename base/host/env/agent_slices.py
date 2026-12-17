# meiva:note
# Resolved slices remain fixed for one turn; lists become tuples. Unpinned unsliced reads use the explicit owner live defaults, while pins win without leaking to another agent. ModelOverrides.from_pins reads only supplied pins, so the gateway need not own unrelated config domains. Plugin instances are cached within their own configuration view, not globally.
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import Field, dataclass, field, fields
from types import MappingProxyType
from typing import Literal, overload

from base.host.boundary.json_values import is_object_list
from base.host.env.agent_env import ModelOverrides as ModelOverrides
from base.host.env.agent_env import built_from_values
from base.host.env.config_lite_table import FIELD_DOMAINS

Cadence = Literal["once_per_compaction", "every_time"]


@dataclass(frozen=True)
class AgentBrain:
    llm_model: str


@dataclass(frozen=True)
class Prompt:
    system_prompt_extra: tuple[str, ...]
    skills_to_inject_into_system_prompt: tuple[str, ...]
    skills_to_expand_at_start: tuple[str, ...]
    user_delivery_mode: str
    prompt_codeact_enabled: bool
    prompt_sequential_tool_calls_enabled: bool
    fast_acknowledgement: bool
    sdk_disable: tuple[str, ...]
    to_user_soft_limit_words: int
    to_user_limit_reminder_cadence: Cadence


@dataclass(frozen=True)
class MemoryRecall:
    passive_memory_recall_enabled: bool
    memory_recall_inject_threshold: float
    memory_recall_inject_max: int
    memory_recall_deadline_seconds: float
    memory_inherit_depth: int


@dataclass(frozen=True)
class SkillRecall:
    skill_recall_enabled: bool
    skill_recall_model: str
    skill_recall_threshold: float
    skill_recall_peer_threshold: float
    skill_recall_max: int
    skill_recall_deadline_seconds: float
    skill_recall_peer_messages: bool
    skill_recall_peer_gate_work_floor: float
    skill_recall_peer_gate_max_chars: int
    skill_recall_peer_gate_deadline_seconds: float


@dataclass(frozen=True)
class HistoryDump:
    history_dump_enabled: bool
    history_dump_keep: int


@dataclass(frozen=True)
class LlmCallPolicy:
    llm_fatal_provider_error_types: str


@dataclass(frozen=True)
class Sandbox:
    eval_isolation: bool
    eval_network_allowlist: tuple[str, ...]
    exec_timeout_seconds: float


@dataclass(frozen=True)
class AgentKernel:
    checkpoint_interval: int


# meiva:note
# The knobs a hosted turn hands its external CLI. Separate from `kernel` because they
# decide how another program is launched, not how this agent's own loop runs, and they
# are the daemon-domain settings a turn resolves.
# meiva:link base/lm/harness/docs/harness.md
@dataclass(frozen=True)
class HarnessCli:
    harness_skip_permissions: bool


def _value(
    pins: Mapping[str, object], name: str, default_reader: Callable[[str, str], object]
) -> object:

    value = pins[name] if name in pins else default_reader(FIELD_DOMAINS[name], name)
    return tuple(value) if is_object_list(value) else value


# meiva:note
# One setting of this agent: its pin if it has one, else the live default. The answer is `object`
# because a pin or a reader can hold any type; a caller narrows it to what it reads (lists come back
# as tuples).
def agent_setting(
    name: str,
    pins: Mapping[str, object] | None = None,
    *,
    default_reader: Callable[[str, str], object],
) -> object:

    return _value(pins or {}, name, default_reader)


def _slice[S](
    slice_type: type[S],
    slice_fields: Iterable[Field[object]],
    pins: Mapping[str, object],
    default_reader: Callable[[str, str], object],
) -> S:
    return built_from_values(
        slice_type, {f.name: _value(pins, f.name, default_reader) for f in slice_fields}
    )


@dataclass(frozen=True)
class AgentSlices:
    _brain: AgentBrain | None
    prompt: Prompt
    memory: MemoryRecall
    skill_recall: SkillRecall
    history_dump: HistoryDump
    llm_policy: LlmCallPolicy
    overrides: ModelOverrides
    sandbox: Sandbox
    kernel: AgentKernel
    harness_cli: HarnessCli

    pins: Mapping[str, object]
    _default_reader: Callable[[str, str], object] = field(repr=False, compare=False)

    @classmethod
    def resolve(
        cls,
        pins: Mapping[str, object] | None = None,
        *,
        default_reader: Callable[[str, str], object],
        brain: AgentBrain | None = None,
    ) -> AgentSlices:

        pins = pins or {}
        model = pins.get("llm_model")
        return cls(
            _brain=brain
            if brain is not None
            else (AgentBrain(model) if isinstance(model, str) and model.strip() else None),
            prompt=_slice(Prompt, fields(Prompt), pins, default_reader),
            memory=_slice(MemoryRecall, fields(MemoryRecall), pins, default_reader),
            skill_recall=_slice(SkillRecall, fields(SkillRecall), pins, default_reader),
            history_dump=_slice(HistoryDump, fields(HistoryDump), pins, default_reader),
            llm_policy=_slice(LlmCallPolicy, fields(LlmCallPolicy), pins, default_reader),
            overrides=_slice(ModelOverrides, fields(ModelOverrides), pins, default_reader),
            sandbox=_slice(Sandbox, fields(Sandbox), pins, default_reader),
            kernel=_slice(AgentKernel, fields(AgentKernel), pins, default_reader),
            harness_cli=_slice(HarnessCli, fields(HarnessCli), pins, default_reader),
            pins=MappingProxyType(dict(pins)),
            _default_reader=default_reader,
        )

    @property
    def brain(self) -> AgentBrain:
        if self._brain is None:
            raise RuntimeError("agent slices have no configured llm_model")
        return self._brain

    @overload
    def read(
        self,
        domain: str,
        field: Literal[
            "understanding_chunk_ratio",
            "node_stall_dump_seconds",
            "harness_turn_stall_seconds",
            "exec_node_timeout_seconds",
            "exec_timeout_seconds",
            "llm_retry_max_total_seconds",
            "llm_retry_initial_interval_seconds",
            "llm_retry_max_interval_seconds",
        ],
    ) -> float: ...

    @overload
    def read(
        self,
        domain: str,
        field: Literal[
            "exec_output_max_chars",
            "llm_retry_max_attempts",
            "max_chain_depth",
            "max_document_bytes",
            "max_open_range_bytes",
            "max_references",
            "max_resource_bytes",
            "memory_inherit_max_block_chars",
            "memory_inherit_max_total_chars",
            "memory_per_agent_index_max_lines",
            "timeline_default_limit",
            "to_user_soft_limit_words",
        ],
    ) -> int: ...

    @overload
    def read(
        self,
        domain: str,
        field: Literal[
            "understanding_enabled",
            "message_timestamps",
            "workspace_in_system_prompt",
            "prompt_sdk_overview_enabled",
            "prompt_knowledge_cutoff_enabled",
            "memory_index_inject_enabled",
            "memory_per_agent_inject_enabled",
        ],
    ) -> bool: ...

    @overload
    def read(
        self,
        domain: str,
        field: Literal["prompt_memory_behavior_enabled"],
    ) -> bool | None: ...

    @overload
    def read(
        self,
        domain: str,
        field: Literal["sdk_expand_in_system_prompt"],
    ) -> list[str]: ...

    @overload
    def read(
        self,
        domain: str,
        field: Literal["llm_override"],
    ) -> str: ...

    @overload
    def read(self, domain: Literal["sandbox"], field: str) -> int: ...

    @overload
    def read(self, domain: str, field: str) -> object: ...

    def read(self, domain: str, field: str) -> object:

        if field in self.pins:
            return self.pins[field]
        return self._default_reader(domain, field)

    def overlay(self) -> dict[str, object]:

        return dict(self.pins)


# meiva:note
# The settings an exec child reads through `meiva.sdk_surface.settings.agent_setting` and the
# per-agent boot (`apply_per_agent_*`). The parent resolves each one for the agent (its pin, else
# the live default) and delivers the value in the request's launch block, so the child reads no
# configuration of its own. `llm_model` is the agent's brain, delivered the same way.
CHILD_SETTING_NAMES: tuple[str, ...] = (
    "sdk_disable",
    "eval_isolation",
    "eval_network_allowlist",
    "exec_output_max_chars",
    "message_timestamps",
    *(field.name for field in fields(ModelOverrides)),
)


def child_settings(agent: AgentSlices) -> dict[str, object]:
    resolved = {name: agent.read(FIELD_DOMAINS[name], name) for name in CHILD_SETTING_NAMES}
    return {"llm_model": agent.brain.llm_model, **resolved}


# meiva:note
# The agent settings a launch delivered, read by name. A name the launch did not deliver is a
# parent/child contract break, so it raises instead of falling back to a default.
@dataclass(frozen=True)
class LaunchedFields:
    values: Mapping[str, object]

    def service_field_value(self, name: str) -> object:
        if name not in self.values:
            raise KeyError(f"the exec launch delivered no {name!r} setting")
        return self.values[name]
