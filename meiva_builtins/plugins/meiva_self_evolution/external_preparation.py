from pathlib import Path

from base.api_contracts.preparation import HookPayload, HookUpdate, PreparationHook
from base.packages.plugins.extensions import PluginContributions

from .preparation import ensure_to_do_better, self_evolution_compact_reminder


def seed_workspace(_payload: HookPayload, _compact_version: int, _facts: HookPayload) -> HookUpdate:
    return HookUpdate(effects=("ensure_to_do_better",))


def apply_seed(workspace: Path, effect: str) -> None:
    if effect != "ensure_to_do_better":
        raise ValueError(f"unknown self-evolution preparation effect {effect!r}")
    ensure_to_do_better(workspace)


def contribute() -> PluginContributions:
    return PluginContributions(
        preparation=(
            PreparationHook("seed_to_do_better", 1, seed_workspace, apply_effect=apply_seed),
        ),
        compact_reminder_sections=(self_evolution_compact_reminder,),
    )
