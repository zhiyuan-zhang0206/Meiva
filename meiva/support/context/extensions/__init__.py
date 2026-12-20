"""What a built-in feature contributes to the agent graph, as plain values.

A feature is one of the built-in capabilities under `meiva_builtins/features/`. It declares, as a
`FeatureContributions` value, the system-prompt sections, compact-reminder sections, context notes,
`before_turn` hooks and graph-state classes it adds to the agent. The agent kernel never discovers
features: a caller holds an `ExtensionRegistry` (the static list `meiva_harness.features.registry`
builds, or `EMPTY`) and hands it to the graph.

This module owns only the value types; the kernel's own types live above it, so a graph hook is
typed by what it takes and returns loosely (`GraphHook`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Literal, Never, Protocol

from pydantic import BaseModel

from base.api_contracts.harness.model.operations import ModelFacts
from base.host.env.agent_slices import AgentSlices

NoteBuilder = Callable[..., object | None]


class SectionFn(Protocol):
    @property
    def __name__(self) -> str: ...

    def __call__(self, slices: AgentSlices, /, *, catalog: ModelFacts) -> str: ...


HookPoint = Literal["before_turn"]


# meiva:note
# A graph hook as the feature ABI declares it: a named async callable the kernel calls with its state,
# runtime and config. The kernel's own types live above this package, so the parameters are `Never`
# here: a hook written against the kernel's types (`AgentState`, `Runtime`, `RunnableConfig`) is
# assignable to it, and the kernel, which knows those types, narrows a hook back to its own view
# (`meiva_harness.agent.hooks`) before it calls it. The answer is the state update (or None).
class GraphHook(Protocol):
    @property
    def name(self) -> str: ...

    def __call__(
        self, state: Never, runtime: Never, config: Never, /
    ) -> Awaitable[Mapping[str, object] | None]: ...


FEATURE_WRITABLE_BASE_FIELDS: frozenset[str] = frozenset({"messages"})

SDK_WRITTEN_BASE_FIELDS: frozenset[str] = frozenset(
    {"attach", "skill_reads", "ended_with", "ended_with_reason", "cwd"}
)

DEFAULT_NOTE_RANK = 100
DEFAULT_SECTION_RANK = 100


@dataclass(frozen=True)
class PromptSection:
    build: SectionFn
    rank: int = DEFAULT_SECTION_RANK
    portable: bool = False


@dataclass(frozen=True)
class ContextNote:
    build: NoteBuilder
    rank: int = DEFAULT_NOTE_RANK


@dataclass(frozen=True)
class FeatureContributions:
    system_prompt_sections: tuple[PromptSection, ...] = ()
    compact_reminder_sections: tuple[SectionFn, ...] = ()
    context_notes: tuple[ContextNote, ...] = ()
    before_turn: tuple[GraphHook, ...] = ()
    state: tuple[type[BaseModel], ...] = ()

    def hooks(self, point: HookPoint) -> tuple[GraphHook, ...]:
        match point:
            case "before_turn":
                return self.before_turn


# meiva:note
# The built-in features whose contributions one graph carries, as `(feature, contributions)` in the
# order they were registered. The feature name is the attribution key of activation telemetry and the
# prefix of its graph-state channels (`<feature>__<field>`).
@dataclass(frozen=True)
class ExtensionRegistry:
    features: tuple[tuple[str, FeatureContributions], ...] = ()

    def hosted_prompt(self) -> ExtensionRegistry:
        """Standing contributions supported by every MMH harness."""
        return ExtensionRegistry(
            tuple(
                (
                    feature,
                    FeatureContributions(
                        system_prompt_sections=tuple(
                            section
                            for section in contributions.system_prompt_sections
                            if section.portable
                        ),
                        context_notes=contributions.context_notes,
                    ),
                )
                for feature, contributions in self.features
            )
        )

    def system_prompt_sections(self) -> Iterator[tuple[str, PromptSection]]:
        for feature, contributions in self.features:
            for section in contributions.system_prompt_sections:
                yield feature, section

    def context_notes(self) -> Iterator[tuple[str, ContextNote]]:
        for feature, contributions in self.features:
            for note in contributions.context_notes:
                yield feature, note

    def compact_reminder_sections(self) -> Iterator[tuple[str, SectionFn]]:
        for feature, contributions in self.features:
            for fn in contributions.compact_reminder_sections:
                yield feature, fn

    def hooks(self, point: HookPoint) -> Iterator[tuple[str, GraphHook]]:
        for feature, contributions in self.features:
            for hook in contributions.hooks(point):
                yield feature, hook

    def state_classes(self) -> Iterator[tuple[str, type[BaseModel]]]:
        for feature, contributions in self.features:
            for cls in contributions.state:
                yield feature, cls


EMPTY = ExtensionRegistry()
