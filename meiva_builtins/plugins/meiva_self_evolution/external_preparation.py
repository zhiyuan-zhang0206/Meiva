from base.api_contracts.preparation import HookPayload, HookUpdate, PreparationHook
from base.packages.plugins.extensions import PluginContributions

from .preparation import self_evolution_compact_reminder


def seed_workspace(_payload: HookPayload, _compact_version: int, _facts: HookPayload) -> HookUpdate:
    return HookUpdate(effects=("ensure_to_do_better",))


def contribute() -> PluginContributions:
    return PluginContributions(
        preparation=(PreparationHook("seed_to_do_better", 1, seed_workspace),),
        compact_reminder_sections=(self_evolution_compact_reminder,),
    )
