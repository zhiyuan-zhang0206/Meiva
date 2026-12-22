from __future__ import annotations

from pathlib import Path

from langchain_core.messages import HumanMessage
from langgraph.runtime import Runtime

from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults
from base.paths import meiva_home
from base.paths.home import resolve_meiva_home
from meiva.support.context import MeivaContext
from meiva.support.context.extensions import ExtensionRegistry
from meiva.support.context.tests.agents import fixture_identity
from meiva_harness.agent.graph.hooks.compact import compact_reminder
from meiva_harness.agent.state import AgentState
from meiva_harness.features.self_evolution import agent_runtime
from meiva_harness.features.self_evolution.agent_runtime import TO_DO_BETTER_FILENAME
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.tests.packages.model_catalog import with_compact_tuning


def _slices(*, workspace_in_system_prompt: bool = True) -> AgentSlices:
    return AgentSlices.resolve(
        {
            "llm_model": "deepseek-flash",
        },
        default_reader=defaults(agent__workspace_in_system_prompt=workspace_in_system_prompt),
    )


def _runtime(slices: AgentSlices) -> Runtime[MeivaContext]:
    return Runtime(
        context=MeivaContext(
            identity=fixture_identity(1),
            agent=slices,
            catalog=with_compact_tuning(
                build_model_catalog(home=meiva_home()), hard=0.4, soft=1e-6
            ),
            extensions=ExtensionRegistry((("meiva_self_evolution", agent_runtime.contribute()),)),
            clock_factory=system_clock,
            meiva_home=resolve_meiva_home(),
        )
    )


# meiva:note
# The compact-reminder hook returns `dict[str, Any]` in `agent`; taking it as `object` and narrowing
# keeps the `Any` out of the test, and the single injected note is narrowed to its text.
def _note_text(update: object) -> str:
    assert is_object_dict(update)
    messages = update["messages"]
    assert is_object_list(messages)
    [note] = messages
    assert isinstance(note, HumanMessage)
    assert isinstance(note.content, str)
    return note.content


def test_reminder_names_the_file_and_stays_optional() -> None:
    text = agent_runtime.self_evolution_compact_reminder(
        _slices(), catalog=build_model_catalog(home=meiva_home())
    )

    lowered = text.lower()
    assert TO_DO_BETTER_FILENAME in text
    assert "skip it when nothing qualifies" in lowered
    for mandatory in ("must ", "always ", "every window", "required"):
        assert mandatory not in lowered


def test_reminder_is_silent_when_the_workspace_is_not_in_the_prompt() -> None:
    text = agent_runtime.self_evolution_compact_reminder(
        _slices(workspace_in_system_prompt=False),
        catalog=build_model_catalog(home=meiva_home()),
    )

    assert text == ""


async def test_compact_reminder_carries_the_plugin_section() -> None:
    state = AgentState(messages=[HumanMessage(content="history " * 200)])
    text = _note_text(await compact_reminder(state, _runtime(_slices()), {}))

    assert "[meiva_self_evolution]" in text
    assert TO_DO_BETTER_FILENAME in text


async def test_compact_reminder_omits_the_section_without_a_workspace_path() -> None:
    state = AgentState(messages=[HumanMessage(content="history " * 200)])
    text = _note_text(
        await compact_reminder(state, _runtime(_slices(workspace_in_system_prompt=False)), {})
    )

    assert "[meiva_self_evolution]" not in text


async def test_before_turn_seeds_a_missing_file_and_keeps_an_existing_one(
    unit_home: Path,
) -> None:
    hook = agent_runtime.SeedToDoBetterHook()
    runtime = Runtime(
        context=MeivaContext(identity=fixture_identity(11), meiva_home=resolve_meiva_home())
    )
    path = unit_home / "workspaces" / "11" / TO_DO_BETTER_FILENAME

    assert await hook(AgentState(), runtime, {}) is None
    assert path.is_file()

    path.write_text("Lesson: check the failing shard first.", encoding="utf-8")
    await hook(AgentState(), runtime, {})
    assert path.read_text(encoding="utf-8") == "Lesson: check the failing shard first."


async def test_before_turn_without_an_identity_writes_nothing(unit_home: Path) -> None:
    hook = agent_runtime.SeedToDoBetterHook()

    assert (
        await hook(AgentState(), Runtime(context=MeivaContext(meiva_home=resolve_meiva_home())), {})
        is None
    )
    assert not (unit_home / "workspaces").exists()
