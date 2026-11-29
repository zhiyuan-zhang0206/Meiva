from base.packages.plugins.extensions import PluginContributions

from .preparation import FLEET_HANDOFF, fleet_compact_reminder


def contribute() -> PluginContributions:
    return PluginContributions(
        harness_contributions=(FLEET_HANDOFF,),
        compact_reminder_sections=(fleet_compact_reminder,),
    )
