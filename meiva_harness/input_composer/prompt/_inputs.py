"""Values consumed by the system prompt's renderers."""

from dataclasses import dataclass

from base.agents.prompt.capabilities import McpServer
from base.agents.prompt.skill_selection import SkillView
from base.api_contracts.harness.model.model_catalog import resolve_setting
from base.host.env.agent_slices import AgentSlices
from meiva_harness.lm.catalog import ModelCatalog


@dataclass(frozen=True)
class LiveSdk:
    view: SkillView
    mcp_servers: tuple[McpServer, ...]


# meiva:note
# Everything a framework system-prompt section can decide on, handed to every section the same
# way: the frozen agent configuration, the model catalog and the live SDK reads. A section takes
# the bundle and ignores the parts it has no use for.
@dataclass(frozen=True)
class SectionInputs:
    slices: AgentSlices
    catalog: ModelCatalog
    live: LiveSdk
    sdk_reference: str = ""


def resolved_setting(setting: str, inputs: SectionInputs) -> object:
    return resolve_setting(
        setting,
        model=inputs.slices.brain.llm_model,
        models=inputs.catalog.models,
        explicit=inputs.slices.read("agent", setting),
    )


@dataclass(frozen=True)
class PromptSdk:
    overview: str | None
    live: LiveSdk
    expanded_reference: str
