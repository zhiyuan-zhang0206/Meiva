from base.packages.plugins.extensions import PluginContributions, PromptSection

from .preparation import (
    FLEET_HANDOFF,
)
from .preparation import (
    fleet_compact_reminder as fleet_compact_reminder,
)
from .preparation import (
    fleet_self_section as fleet_self_section,
)


def contribute() -> PluginContributions:
    return PluginContributions(
        system_prompt_sections=(PromptSection(fleet_self_section),),
        compact_reminder_sections=(fleet_compact_reminder,),
        harness_contributions=(FLEET_HANDOFF,),
    )
