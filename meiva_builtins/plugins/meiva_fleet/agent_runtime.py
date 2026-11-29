from base.packages.plugins.extensions import PluginContributions

from .preparation import (
    FLEET_HANDOFF,
)
from .preparation import (
    fleet_compact_reminder as fleet_compact_reminder,
)
from .preparation import (
    fleet_self_section as fleet_self_section,
)
from .preparation import (
    reduce_context_switch_section as reduce_context_switch_section,
)


def contribute() -> PluginContributions:
    return PluginContributions(
        system_prompt_sections=(fleet_self_section, reduce_context_switch_section),
        compact_reminder_sections=(fleet_compact_reminder,),
        harness_contributions=(FLEET_HANDOFF,),
    )
