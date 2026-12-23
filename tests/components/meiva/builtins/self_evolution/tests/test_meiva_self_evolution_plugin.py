from __future__ import annotations

from pathlib import Path

from langgraph.runtime import Runtime

from base.paths.home import resolve_meiva_home
from meiva.support.context import MeivaContext
from meiva.support.context.tests.agents import fixture_identity
from meiva_harness.agent.state import AgentState
from meiva_harness.features.self_evolution import agent_runtime
from meiva_harness.features.self_evolution.agent_runtime import TO_DO_BETTER_FILENAME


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
