# meiva:note
# Resolved slices remain fixed for one turn; lists become tuples. Unpinned reads use the owning
# module's defaults below, while pins win without leaking to another agent. ModelOverrides.from_pins
# reads only supplied pins. Plugin instances are cached within their own configuration view, not
# globally.
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import Field, dataclass, field, fields
from types import MappingProxyType
from typing import Literal, overload

from base.host.boundary.json_values import is_object_list
from base.host.env.agent_env import ModelOverrides as ModelOverrides
from base.host.env.agent_env import PromptCacheTtl as PromptCacheTtl
from base.host.env.agent_env import built_from_values

Cadence = Literal["once_per_compaction", "every_time"]

# meiva:note
# The owning defaults for the agent settings this module resolves. A value that has another owner
# stays there: model tuning defaults live in `base.api_contracts.harness.model.model_catalog.DEFAULT_TUNING` (the `None` entries
# below mean "leave the model's tuning resolved by the owner"), and the machine's identity comes
# from its `host.json` bootstrap. These are the per-agent settings of the retired config plane.
type SettingValue = bool | int | float | str | list[str] | None

AGENT_SETTING_DEFAULTS: Mapping[str, tuple[str, SettingValue]] = {
    "auto_compact_ceiling_tokens": ("agent", None),
    "auto_compact_fraction": ("agent", None),
    "checkpoint_interval": ("agent", 4),
    "claude_cache_ttl": ("lm", "1h"),
    "claude_thinking_budget_tokens": ("lm", None),
    "commands_enabled": ("agent", True),
    "compact_reminder_fraction": ("agent", None),
    "context_file_max_chars": ("agent", 30000),
    "exec_node_timeout_seconds": ("sandbox", 1200.0),
    "exec_output_accumulation_max_chars": ("sandbox", 1_000_000),
    "exec_output_crop_after_bytes": ("sandbox", 65536),
    "exec_output_crop_after_chars": ("sandbox", 65536),
    "exec_output_crop_after_lines": ("sandbox", 300),
    "exec_output_crop_archive_max_bytes": ("sandbox", 16_777_216),
    "exec_output_crop_head_lines": ("sandbox", 25),
    "exec_output_crop_tail_lines": ("sandbox", 25),
    "exec_output_max_chars": ("sandbox", 8000),
    "exec_timeout_seconds": ("sandbox", 300.0),
    "fast_acknowledgement": ("agent", False),
    "history_dump_enabled": ("agent", True),
    "history_dump_keep": ("agent", 5),
    "llm_fatal_provider_error_types": ("lm", "engine_overloaded_error"),
    "llm_override": ("lm", ""),
    "llm_retry_initial_interval_seconds": ("lm", 30.0),
    "llm_retry_max_attempts": ("lm", None),
    "llm_retry_max_interval_seconds": ("lm", 480.0),
    "llm_retry_max_total_seconds": ("lm", 420.0),
    "llm_stream_inter_chunk_timeout_seconds": ("lm", None),
    "llm_stream_total_timeout_seconds": ("lm", None),
    "llm_stream_ttft_timeout_seconds": ("lm", None),
    "memory_index_inject_enabled": ("agent", True),
    "memory_inherit_depth": ("agent", 1),
    "memory_inherit_max_block_chars": ("agent", 4000),
    "memory_inherit_max_total_chars": ("agent", 16000),
    "memory_per_agent_index_max_lines": ("agent", 200),
    "memory_per_agent_inject_enabled": ("agent", True),
    "memory_recall_cosine_pregate": ("agent", 0.60),
    "memory_recall_deadline_seconds": ("agent", 5.0),
    "memory_recall_inject_max": ("agent", 6),
    "memory_recall_inject_threshold": ("agent", 0.7),
    "message_timestamps": ("general", True),
    "node_stall_dump_seconds": ("agent", 0.0),
    "passive_memory_recall_enabled": ("agent", True),
    "prompt_action_caution_enabled": ("agent", None),
    "prompt_codeact_enabled": ("agent", True),
    "prompt_delegation_check_enabled": ("agent", None),
    "prompt_invest_future_enabled": ("agent", None),
    "prompt_keep_it_simple_enabled": ("agent", None),
    "prompt_knowledge_cutoff_enabled": ("agent", True),
    "prompt_memory_behavior_enabled": ("agent", None),
    "prompt_output_conciseness_enabled": ("agent", None),
    "prompt_prefer_sdk_enabled": ("agent", None),
    "prompt_sdk_overview_enabled": ("agent", True),
    "prompt_sequential_tool_calls_enabled": ("agent", False),
    "prompt_temporal_awareness_enabled": ("agent", None),
    "prompt_ui_delivery_enabled": ("agent", None),
    "prompt_user_tone_enabled": ("agent", None),
    "reasoning_effort": ("lm", None),
    "sdk_disable": ("agent", []),
    "sdk_expand_in_system_prompt": ("agent", ["shell", "files", "agents"]),
    "skill_recall_deadline_seconds": ("agent", 6.0),
    "skill_recall_enabled": ("agent", True),
    "skill_recall_max": ("agent", 8),
    "skill_recall_model": ("agent", "gemini-decision-2"),
    "skill_recall_peer_gate_deadline_seconds": ("agent", 6.0),
    "skill_recall_peer_gate_max_chars": ("agent", 4000),
    "skill_recall_peer_gate_work_floor": ("agent", 0.15),
    "skill_recall_peer_messages": ("agent", True),
    "skill_recall_peer_threshold": ("agent", 0.3),
    "skill_recall_threshold": ("agent", 0.3),
    "skills_to_expand_at_start": ("agent", []),
    "skills_to_inject_into_system_prompt": ("agent", ["*", "meiva-workflow.*"]),
    "system_prompt_extra": ("agent", []),
    "timeline_default_limit": ("display", 50),
    "to_user_limit_reminder_cadence": ("agent", "once_per_compaction"),
    "to_user_soft_limit_words": ("agent", 1500),
    "understanding_chunk_ratio": ("agent", 0.5),
    "understanding_enabled": ("agent", False),
    "workspace_in_system_prompt": ("agent", True),
    "max_chain_depth": ("to_user", 16),
    "max_document_bytes": ("to_user", 1_048_576),
    "max_open_range_bytes": ("to_user", 2_097_152),
    "max_references": ("to_user", 1024),
    "max_resource_bytes": ("to_user", 67_108_864),
}

SETTING_DOMAINS: Mapping[str, str] = {
    name: domain for name, (domain, _default) in AGENT_SETTING_DEFAULTS.items()
}


# meiva:note
# The owning default of one agent setting, copied so a caller cannot mutate the table.
def setting_default(name: str) -> object:
    value = AGENT_SETTING_DEFAULTS[name][1]
    return list(value) if isinstance(value, list) else value


# meiva:note
# The `(domain, field)` reader shape AgentSlices takes, backed by the owning defaults above.
def agent_default_reader(domain: str, name: str) -> object:
    expected, _ = AGENT_SETTING_DEFAULTS[name]
    if domain != expected:
        raise KeyError(f"agent setting {name!r} belongs to domain {expected!r}, not {domain!r}")
    return setting_default(name)


@dataclass(frozen=True)
class AgentBrain:
    llm_model: str


@dataclass(frozen=True)
class Prompt:
    system_prompt_extra: tuple[str, ...]
    skills_to_inject_into_system_prompt: tuple[str, ...]
    skills_to_expand_at_start: tuple[str, ...]
    prompt_codeact_enabled: bool
    prompt_sequential_tool_calls_enabled: bool
    fast_acknowledgement: bool
    sdk_disable: tuple[str, ...]
    to_user_soft_limit_words: int
    to_user_limit_reminder_cadence: Cadence


@dataclass(frozen=True)
class MemoryRecall:
    passive_memory_recall_enabled: bool
    memory_recall_cosine_pregate: float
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
    claude_cache_ttl: PromptCacheTtl


@dataclass(frozen=True)
class Sandbox:
    exec_timeout_seconds: float


@dataclass(frozen=True)
class AgentKernel:
    checkpoint_interval: int


def _value(
    pins: Mapping[str, object], name: str, default_reader: Callable[[str, str], object]
) -> object:

    value = pins[name] if name in pins else default_reader(SETTING_DOMAINS[name], name)
    return tuple(value) if is_object_list(value) else value


# meiva:note
# One setting of this agent: its pin if it has one, else the live default. The answer is `object`
# because a pin or a reader can hold any type; a caller narrows it to what it reads (lists come back
# as tuples).
def agent_setting(
    name: str,
    pins: Mapping[str, object] | None = None,
    *,
    default_reader: Callable[[str, str], object] = agent_default_reader,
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

    pins: Mapping[str, object]
    _default_reader: Callable[[str, str], object] = field(repr=False, compare=False)

    @classmethod
    def resolve(
        cls,
        pins: Mapping[str, object] | None = None,
        *,
        default_reader: Callable[[str, str], object] = agent_default_reader,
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
    "context_file_max_chars",
    "message_timestamps",
    *(field.name for field in fields(ModelOverrides)),
)


def child_settings(agent: AgentSlices) -> dict[str, object]:
    resolved = {name: agent.read(SETTING_DOMAINS[name], name) for name in CHILD_SETTING_NAMES}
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


# meiva:note
# The framework per-agent fields an overlay may name.
def per_agent_field_names() -> frozenset[str]:
    return frozenset(
        field_.name
        for slice_type in (
            Prompt,
            MemoryRecall,
            SkillRecall,
            HistoryDump,
            LlmCallPolicy,
            ModelOverrides,
            Sandbox,
            AgentKernel,
        )
        for field_ in fields(slice_type)
    )
