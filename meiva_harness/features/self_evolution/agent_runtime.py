from __future__ import annotations

from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime

from base.paths import workspace_dir
from meiva.support.context import MeivaContext
from meiva.support.context.extensions import FeatureContributions
from meiva_builtins.features.self_evolution.preparation import (
    TO_DO_BETTER_FILENAME as TO_DO_BETTER_FILENAME,
)
from meiva_builtins.features.self_evolution.preparation import (
    ensure_to_do_better as ensure_to_do_better,
)
from meiva_builtins.features.self_evolution.preparation import self_evolution_compact_reminder
from meiva_harness.agent.hooks import Hook
from meiva_harness.agent.state import AgentState


class SeedToDoBetterHook(Hook):
    async def __call__(
        self,
        _state: AgentState,
        runtime: Runtime[MeivaContext],
        _config: RunnableConfig,
        /,
    ) -> dict[str, object] | None:
        identity = runtime.context.identity
        agent_id = None if identity is None else identity.agent_id
        if agent_id is not None:
            ensure_to_do_better(workspace_dir(agent_id, home=runtime.context.require_meiva_home()))
        return None


def contribute() -> FeatureContributions:
    return FeatureContributions(
        compact_reminder_sections=(self_evolution_compact_reminder,),
        before_turn=(SeedToDoBetterHook(),),
    )
