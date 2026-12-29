from meiva_builtins.features.fleet.preparation import (
    fleet_compact_reminder as fleet_compact_reminder,
)
from meiva_builtins.features.fleet.preparation import fleet_self_section as fleet_self_section
from meiva_harness.context.extensions import FeatureContributions, PromptSection


def contribute() -> FeatureContributions:
    return FeatureContributions(
        system_prompt_sections=(PromptSection(fleet_self_section),),
        compact_reminder_sections=(fleet_compact_reminder,),
    )
