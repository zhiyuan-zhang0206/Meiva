from __future__ import annotations

from meiva.support.context.extensions import FeatureContributions, PromptSection
from meiva_harness.agent.graph.hooks.cwd import ValidateCwdAfterInitHook as ValidateCwdAfterInitHook
from meiva_harness.agent.state import PluginStateHandle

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
