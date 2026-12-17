from base.agents.context.extensions import FeatureContributions, PromptSection

from .preparation import (
    fleet_compact_reminder as fleet_compact_reminder,
)
from .preparation import (
    fleet_self_section as fleet_self_section,
)


def contribute() -> FeatureContributions:
    return FeatureContributions(
        system_prompt_sections=(PromptSection(fleet_self_section),),
        compact_reminder_sections=(fleet_compact_reminder,),
    )
