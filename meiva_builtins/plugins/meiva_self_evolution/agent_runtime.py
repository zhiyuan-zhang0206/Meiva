from __future__ import annotations

from pathlib import Path

from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime

from agent.hooks import Hook
from agent.state import AgentState
from base.agents.context import MeivaContext
from base.packages.plugins.extensions import PluginContributions
from base.paths import workspace_dir

from .preparation import (
    TO_DO_BETTER_FILENAME as TO_DO_BETTER_FILENAME,
)
from .preparation import (
    self_evolution_compact_reminder,
)


# meiva:note
# Seeding creates only a missing file and never overwrites one: a lesson recorded in an earlier session survives every restart.
# meiva:link meiva_builtins/plugins/meiva_self_evolution/README.md
def ensure_to_do_better(workspace: Path) -> None:
    path = workspace / TO_DO_BETTER_FILENAME
    if not path.exists():
        path.touch()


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


def contribute() -> PluginContributions:
    return PluginContributions(
        compact_reminder_sections=(self_evolution_compact_reminder,),
        before_turn=(SeedToDoBetterHook(),),
    )
