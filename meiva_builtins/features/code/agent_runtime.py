from __future__ import annotations

from agent.graph.hooks.cwd import ValidateCwdAfterInitHook as ValidateCwdAfterInitHook
from agent.state import PluginStateHandle
from base.agents.context.extensions import FeatureContributions, PromptSection

from ._prompt_sections import coding_tools_section, engineering_workflow_section
from ._state import MeivaCodeState


def state_handle() -> PluginStateHandle[MeivaCodeState]:
    return PluginStateHandle(MeivaCodeState, "meiva_code")


def contribute() -> FeatureContributions:
    return FeatureContributions(
        system_prompt_sections=(
            PromptSection(coding_tools_section),
            PromptSection(engineering_workflow_section),
        ),
        state=(MeivaCodeState,),
    )
